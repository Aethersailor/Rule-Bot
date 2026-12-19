"""下载、验证并热更新 GeoIP 和 GeoSite 数据。"""

import asyncio
import hashlib
import ipaddress
import json
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from os import stat_result
from pathlib import Path
from typing import Any

import aiohttp
from loguru import logger

from .config import Config
from .utils.cache import TTLCache
from .utils.memory import trim_memory
from .utils.metrics import METRICS

MAX_DOWNLOAD_BYTES = {
    "geoip": 64 * 1024 * 1024,
    "geoip_baseline": 64 * 1024 * 1024,
    "cn_ipv4": 16 * 1024 * 1024,
    "geosite": 64 * 1024 * 1024,
}

# Bump when the semantic validators change. Cached metrics are usable only for
# the exact validated bytes, label and schema; integrity is checked every time.
VALIDATION_CACHE_VERSION = 1
_COUNTRY_CODE = re.compile(r"[A-Z]{2}")
_INVALID_GEOSITE_DOMAIN = re.compile(r"""[\s<>{}\[\]"'\\/:]""")


@dataclass(frozen=True)
class _Source:
    label: str
    path: Path
    meta_path: Path
    urls: list[str]


@dataclass(frozen=True)
class _LocalData:
    digest: str
    metric: int
    meta: dict
    stat: stat_result

    def unchanged(self, path: Path) -> bool:
        try:
            current = path.stat()
        except OSError:
            return False
        return (
            current.st_ino == self.stat.st_ino
            and current.st_size == self.stat.st_size
            and current.st_mtime_ns == self.stat.st_mtime_ns
            and current.st_ctime_ns == self.stat.st_ctime_ns
        )

    def fresh(self, source: _Source, interval: int) -> bool:
        # 304 和相同内容的 200 也算成功检查，文件本身无需改写。
        now = time.time()
        modified = self.stat.st_mtime
        if self.meta.get("source") not in source.urls:
            return 0 <= now - modified <= interval
        try:
            updated = datetime.fromisoformat(self.meta["updated_at"]).timestamp()
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            # Older metadata may lack a usable check time. Trust the file mtime.
            updated = modified
        checked = updated if modified <= updated <= now else modified
        return 0 <= now - checked <= interval


class DataManager:
    """数据管理器"""

    def __init__(self, config: Config):
        self.config = config
        self.geosite_exact_domains: set[str] = set()
        self.geosite_suffixes: set[str] = set()
        self.geosite_keywords: list[str] = []
        self.geosite_regex_patterns: list[re.Pattern[str]] = []
        self._update_lock = asyncio.Lock()
        self._loaded_hashes: dict[str, str | None] = {}
        self.baseline_available = False
        self._scheduler_task: asyncio.Task | None = None
        self._session: aiohttp.ClientSession | None = None
        self._update_callbacks: list[Callable[[dict[str, bool]], Awaitable[None]]] = []
        self._geosite_cache = TTLCache(
            config.GEOSITE_CACHE_SIZE, config.GEOSITE_CACHE_TTL
        )
        self._geosite_ready = False
        # 默认使用容器内目录，不强制持久化
        self.data_dir = self._resolve_data_dir()
        logger.info("数据目录: {}", self.data_dir)
        self.geoip_file = self.data_dir / "geoip" / "Country-without-asn.mmdb"
        self.geoip_baseline_file = self.data_dir / "geoip" / "GeoLite2-Country.mmdb"
        self.cn_ipv4_file = self.data_dir / "geoip" / "cn-ipv4.txt"
        self.geosite_file = self.data_dir / "geosite" / "direct-list.txt"
        self.geoip_meta = self.geoip_file.with_suffix(
            self.geoip_file.suffix + ".meta.json"
        )
        self.geoip_baseline_meta = self.geoip_baseline_file.with_suffix(
            self.geoip_baseline_file.suffix + ".meta.json"
        )
        self.cn_ipv4_meta = self.cn_ipv4_file.with_suffix(
            self.cn_ipv4_file.suffix + ".meta.json"
        )
        self.geosite_meta = self.geosite_file.with_suffix(
            self.geosite_file.suffix + ".meta.json"
        )
        self._sources = (
            _Source("geoip", self.geoip_file, self.geoip_meta, config.GEOIP_URLS),
            _Source(
                "geoip_baseline",
                self.geoip_baseline_file,
                self.geoip_baseline_meta,
                config.GEOIP_BASELINE_URLS,
            ),
            _Source(
                "cn_ipv4", self.cn_ipv4_file, self.cn_ipv4_meta, config.CN_IPV4_URLS
            ),
            _Source(
                "geosite", self.geosite_file, self.geosite_meta, [config.GEOSITE_URL]
            ),
        )

        # 确保目录存在
        self.data_dir.mkdir(parents=True, exist_ok=True)
        (self.data_dir / "geoip").mkdir(parents=True, exist_ok=True)
        (self.data_dir / "geosite").mkdir(parents=True, exist_ok=True)

    def _resolve_data_dir(self) -> Path:
        """解析数据目录（默认容器内路径，必要时回退到临时目录）"""
        configured = (self.config.DATA_DIR or "").strip()
        if configured:
            path = Path(configured)
            path.mkdir(parents=True, exist_ok=True)
            return path

        preferred = Path("/app/data")
        try:
            preferred.mkdir(parents=True, exist_ok=True)
            return preferred
        except OSError as e:
            logger.warning("默认数据目录不可用: {} ({})，改用临时目录", preferred, e)

        fallback = Path(tempfile.gettempdir()) / "rule-bot"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session and not self._session.closed:
            return self._session
        connector = aiohttp.TCPConnector(
            limit=4, limit_per_host=2, ttl_dns_cache=300, use_dns_cache=True
        )
        self._session = aiohttp.ClientSession(
            connector=connector, timeout=aiohttp.ClientTimeout(total=60, connect=10)
        )
        return self._session

    async def close(self):
        """关闭后台任务与共享 Session"""
        if self._scheduler_task and not self._scheduler_task.done():
            self._scheduler_task.cancel()
            try:
                await self._scheduler_task
            except asyncio.CancelledError:
                # 预期中的异常：关闭时取消后台调度任务，无需向上传播
                logger.debug("后台调度任务在关闭过程中被取消")
        self._scheduler_task = None

        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    def register_update_callback(
        self,
        callback: Callable[[dict[str, bool]], Awaitable[None]],
    ) -> None:
        """Register a listener that reloads services after atomic data updates."""
        if callback not in self._update_callbacks:
            self._update_callbacks.append(callback)

    async def _notify_updates(self, changes: dict[str, bool]) -> bool:
        success = True
        for callback in list(self._update_callbacks):
            try:
                await callback(changes)
            except (OSError, ValueError, RuntimeError) as error:
                success = False
                logger.error("数据更新回调失败，下轮重试: {}", error)
        return success

    async def initialize(self):
        try:
            await self._download_initial_data()
            self._start_scheduled_updates()
            logger.info("数据管理器初始化完成")
        except (Exception, asyncio.CancelledError):
            await self.close()
            raise

    async def _refresh_source(self, source: _Source, initial: bool) -> str | None:
        """每轮仅校验一次本地文件。即使尚未过期，损坏的数据也必须重新下载。"""
        local = await asyncio.to_thread(self._inspect_existing_data, source)
        if initial and local and local.fresh(source, self.config.DATA_UPDATE_INTERVAL):
            return local.digest
        try:
            return await self._download_with_fallback(source, local)
        except (RuntimeError, OSError, aiohttp.ClientError) as error:
            if local and local.unchanged(source.path):
                logger.warning(
                    "{} 更新失败，继续使用已验证的本地数据: {}", source.label, error
                )
                return local.digest
            logger.warning("{} 暂无可用的本地数据: {}", source.label, error)
            return None

    async def _refresh_sources(self, *, initial: bool) -> dict[str, str | None]:
        results = await asyncio.gather(
            *(self._refresh_source(source, initial) for source in self._sources),
            return_exceptions=True,
        )
        hashes = {}
        for source, result in zip(self._sources, results):
            if isinstance(result, BaseException):
                logger.error("{} 刷新异常: {}", source.label, result)
                result = None
            hashes[source.label] = result
        return hashes

    async def _download_initial_data(self):
        hashes = await self._refresh_sources(initial=True)
        missing = [
            name
            for name, digest in hashes.items()
            if not digest and name != "geoip_baseline"
        ]
        if missing:
            raise RuntimeError("初始数据不可用: " + ", ".join(missing))
        self.baseline_available = bool(hashes["geoip_baseline"])
        if not self.baseline_available:
            logger.warning("GeoIP 严格基线不可用，暂停 NS 严格判定")
        await self._load_geosite_data()
        self._loaded_hashes = hashes
        trim_memory("初始化后内存修剪")

    async def _load_geosite_data(self):
        # 读取失败时保留旧快照。赋值和清空缓存均在同一事件循环内完成。
        (
            exact,
            suffixes,
            keywords,
            regex_patterns,
            include_count,
        ) = await asyncio.to_thread(self._parse_geosite_file)
        self.geosite_exact_domains = exact
        self.geosite_suffixes = suffixes
        self.geosite_keywords = keywords
        self.geosite_regex_patterns = regex_patterns
        self._geosite_cache.clear()
        self._geosite_ready = True
        logger.info(
            "GeoSite 数据加载完成，域名: {}, 关键字: {}, 正则: {}, include: {}",
            len(exact) + len(suffixes),
            len(keywords),
            len(regex_patterns),
            include_count,
        )
        if include_count:
            logger.warning("检测到 GeoSite include 规则，当前未展开解析")

    def _parse_geosite_file(
        self,
    ) -> tuple[set[str], set[str], list[str], list[re.Pattern[str]], int]:
        """Parse the potentially large GeoSite file outside the event loop."""
        exact: set[str] = set()
        suffixes: set[str] = set()
        keywords: list[str] = []
        regex_patterns: list[re.Pattern[str]] = []
        include_count = 0

        with self.geosite_file.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue
                prefix, separator, value = line.partition(":")
                if not separator:
                    suffixes.add(line.lower())
                    continue
                value = value.strip()
                if prefix == "full":
                    exact.add(value.lower())
                elif prefix == "domain":
                    suffixes.add(value.lower())
                elif prefix == "keyword":
                    keywords.append(value.lower())
                elif prefix == "regexp":
                    regex_patterns.append(re.compile(value, re.IGNORECASE))
                elif prefix in {"include", "geosite"}:
                    include_count += 1

        return exact, suffixes, keywords, regex_patterns, include_count

    async def is_domain_in_geosite(self, domain: str) -> bool:
        """仅在快照可用且查询成功时返回布尔值，异常不能视为未命中。"""
        if not self._geosite_ready:
            raise RuntimeError("GeoSite 尚未加载")
        domain = domain.lower().strip()
        if not domain:
            return False
        cached = self._geosite_cache.get(domain)
        if cached is not None:
            METRICS.inc("geosite.cache.hit")
            return cached
        METRICS.inc("geosite.cache.miss")
        matched = self._matches_geosite(domain)
        self._geosite_cache.set(domain, matched)
        return matched

    def _matches_geosite(self, domain: str) -> bool:
        if domain in self.geosite_exact_domains:
            return True
        suffix = domain
        while suffix:
            if suffix in self.geosite_suffixes:
                return True
            suffix = suffix.partition(".")[2]
        return any(keyword in domain for keyword in self.geosite_keywords) or any(
            pattern.search(domain) for pattern in self.geosite_regex_patterns
        )

    def _start_scheduled_updates(self):
        """启动定时更新任务"""
        if self._scheduler_task and not self._scheduler_task.done():
            logger.info("定时更新任务已在运行")
            return
        self._scheduler_task = asyncio.create_task(self._scheduled_update_loop())
        logger.info("定时更新任务已启动")

    async def _scheduled_update_loop(self):
        """异步定时更新循环（与主事件循环一致）"""
        update_interval = self.config.DATA_UPDATE_INTERVAL
        while True:
            try:
                await asyncio.sleep(update_interval)
                await self._update_data_guarded()
            except asyncio.CancelledError:
                logger.info("定时更新任务已停止")
                raise
            except (OSError, RuntimeError, ValueError, aiohttp.ClientError) as error:
                logger.error("定时更新失败，下轮重试: {}", type(error).__name__)

    async def _update_data_guarded(self):
        if self._update_lock.locked():
            logger.info("已有更新任务在执行，跳过本次更新")
            return
        async with self._update_lock:
            await self._update_data()

    async def _update_data(self):
        hashes = await self._refresh_sources(initial=False)
        # 比较的是已加载的数据与本轮校验通过的数据。即便上游一直返回
        # 304，之前落盘成功但热重载失败的数据也会再次尝试加载。
        changes = {
            name: digest != self._loaded_hashes.get(name)
            for name, digest in hashes.items()
        }
        if not hashes["geosite"]:
            changes["geosite"] = False
        elif changes["geosite"]:
            try:
                await self._load_geosite_data()
                self._loaded_hashes["geosite"] = hashes["geosite"]
            except (
                OSError,
                ValueError,
                re.error,
                OverflowError,
                RuntimeError,
            ) as error:
                logger.error("GeoSite 热重载失败，保留旧快照并在下轮重试: {}", error)
                changes["geosite"] = False

        # 数据库和 CIDR 作为一组切换，避免打开未通过校验的旧文件。
        # A mirror outage must not demote an already validated live baseline.
        missing_baseline = (
            self._loaded_hashes.get("geoip_baseline") and not hashes["geoip_baseline"]
        )
        if not hashes["geoip"] or not hashes["cn_ipv4"] or missing_baseline:
            changes["geoip"] = changes["geoip_baseline"] = changes["cn_ipv4"] = False
        if not any(changes.values()):
            return
        previous_baseline = self.baseline_available
        if changes["geoip"] or changes["geoip_baseline"] or changes["cn_ipv4"]:
            self.baseline_available = bool(hashes["geoip_baseline"])
        if await self._notify_updates(changes):
            for name, changed in changes.items():
                if changed:
                    self._loaded_hashes[name] = hashes[name]
        else:
            self.baseline_available = previous_baseline
        trim_memory("数据更新后内存修剪")

    def _load_meta(self, meta_path: Path) -> dict[str, Any]:
        if not meta_path.exists():
            return {}
        try:
            with meta_path.open("r", encoding="utf-8") as handle:
                meta = json.load(handle)
                return meta if isinstance(meta, dict) else {}
        except (ValueError, OSError):
            return {}

    def _save_meta(self, meta_path: Path, meta: dict[str, Any]) -> None:
        tmp_path = meta_path.with_suffix(meta_path.suffix + ".tmp")
        try:
            meta_path.parent.mkdir(parents=True, exist_ok=True)
            with tmp_path.open("w", encoding="utf-8") as handle:
                json.dump(meta, handle, ensure_ascii=False, indent=2)
            tmp_path.replace(meta_path)
        except OSError as error:
            logger.warning("保存 meta 失败: {}", error)
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as cleanup_error:
                logger.debug("清理临时 meta 失败: {}", cleanup_error)

    @staticmethod
    def _sha256_file(path: Path) -> str:
        with path.open("rb") as handle:
            return hashlib.file_digest(handle, "sha256").hexdigest()

    @staticmethod
    def _validation(label: str, metric: int) -> dict:
        return {"version": VALIDATION_CACHE_VERSION, "label": label, "metric": metric}

    def _inspect_existing_data(self, source: _Source) -> _LocalData | None:
        """始终核对完整文件 hash，仅对相同内容和校验版本复用语义校验结果。"""
        path = source.path
        try:
            stat = path.stat()
            digest = self._sha256_file(path)
            meta = self._load_meta(source.meta_path)
            expected = meta.get("sha256")
            if expected and digest != expected:
                raise ValueError("文件 hash 与 meta 不一致")
            validation = meta.get("validation", {})
            if (
                expected == digest
                and meta.get("size") == stat.st_size
                and isinstance(validation, dict)
                and validation.get("version") == VALIDATION_CACHE_VERSION
                and validation.get("label") == source.label
                and type(validation.get("metric")) is int
                and validation["metric"] > 0
            ):
                metric = validation["metric"]
            else:
                metric = self._validate_download(path, source.label)
                meta.update(
                    sha256=digest,
                    size=stat.st_size,
                    validation=self._validation(source.label, metric),
                )
                self._save_meta(source.meta_path, meta)
            local = _LocalData(digest, metric, meta, stat)
            if local.unchanged(path):
                return local
        except FileNotFoundError:
            return None
        except (
            OSError,
            ValueError,
            TypeError,
            re.error,
            OverflowError,
            RuntimeError,
        ) as error:
            logger.warning(
                "{} 现有数据校验失败，将尝试重新下载: {}", source.label, error
            )
        return None

    @staticmethod
    def _validate_download(path: Path, label: str) -> int:
        """Reject truncated or wrong-content upstream responses before replace."""
        if label in {"geoip", "geoip_baseline"}:
            size = path.stat().st_size
            if size < 100_000:
                raise ValueError("GeoIP 文件过小")
            import maxminddb

            # Tree deduplication changes bytes/node count without losing addresses.
            # Admission uses IPv4, so compare decoded IPv4 country coverage.
            coverage = 0
            with maxminddb.open_database(str(path)) as reader:
                if "Country" not in reader.metadata().database_type:
                    raise ValueError("GeoIP 数据库类型不是 Country")
                for network, record in reader:
                    if not isinstance(record, dict):
                        raise TypeError("GeoIP 记录格式无效")
                    location = (
                        record.get("country") or record.get("registered_country") or {}
                    )
                    if not isinstance(location, dict):
                        raise TypeError("GeoIP 国家信息格式无效")
                    country = location.get("iso_code")
                    if (
                        network.version == 4
                        and isinstance(country, str)
                        and _COUNTRY_CODE.fullmatch(country)
                    ):
                        coverage += network.num_addresses
            if coverage == 0:
                raise ValueError("GeoIP 数据库没有有效的 IPv4 国家记录")
            return coverage

        if label == "cn_ipv4":
            valid = 0
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    ipaddress.IPv4Network(line, strict=False)
                    valid += 1
            if valid < 100:
                raise ValueError("中国 IPv4 CIDR 数据有效条目不足")
            return valid

        if label == "geosite":
            valid = 0
            with path.open("r", encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line or line.startswith("#"):
                        continue
                    if len(line) > 4096 or "\x00" in line:
                        raise ValueError("GeoSite 数据包含异常长行或空字节")

                    prefix, separator, value = line.partition(":")
                    if separator and prefix in {
                        "full",
                        "domain",
                        "keyword",
                        "regexp",
                        "include",
                        "geosite",
                    }:
                        value = value.strip()
                        if not value:
                            raise ValueError(f"GeoSite {prefix} 规则内容为空")
                        if prefix == "regexp":
                            re.compile(value, re.IGNORECASE)
                        elif prefix in {"full", "domain"}:
                            DataManager._validate_geosite_domain(value)
                    else:
                        DataManager._validate_geosite_domain(line)
                    valid += 1
            if valid < 100:
                raise ValueError("GeoSite 数据有效条目不足")
            return valid

        raise ValueError(f"未知的数据类型: {label}")

    @staticmethod
    def _validate_geosite_domain(value: str) -> None:
        """做宽松格式校验，拒绝 HTML/JSON 等明显错误响应。"""
        if not value or _INVALID_GEOSITE_DOMAIN.search(value):
            raise ValueError("GeoSite 数据包含非域名格式条目")

    @staticmethod
    def _validate_conservative_shrink(
        label: str,
        new_metric: int,
        old_metric: int | None,
    ) -> None:
        """已有有效基线时，拒绝一次缩减超过一半的可疑上游数据。"""
        if old_metric and new_metric * 2 < old_metric:
            raise ValueError(f"{label} 数据规模异常缩减: {old_metric} -> {new_metric}")

    async def _download_with_fallback(
        self, source: _Source, local: _LocalData | None
    ) -> str:
        """按顺序尝试镜像。ETag 和 Last-Modified 仅对原 URL 生效。"""
        session = await self._get_session()
        started = time.perf_counter()
        metric = f"data.download.{source.label}"
        last_error = None
        for url in source.urls:
            headers = {}
            if local and local.meta.get("source") == url:
                for key, header in (
                    ("etag", "If-None-Match"),
                    ("last_modified", "If-Modified-Since"),
                ):
                    value = local.meta.get(key)
                    if isinstance(value, str) and value:
                        headers[header] = value
            try:
                while True:
                    async with session.get(url, headers=headers) as response:
                        if response.status == 304:
                            if not headers or not local:
                                raise ValueError("无条件请求收到了 304")
                            if not local.unchanged(source.path):
                                headers = {}
                                continue
                            self._save_meta(
                                source.meta_path,
                                {**local.meta, "updated_at": self._now()},
                            )
                            digest = local.digest
                        elif response.status == 200:
                            digest = await self._install_response(
                                source, local, url, response
                            )
                        else:
                            raise ValueError(f"HTTP {response.status}")
                    METRICS.record_request(
                        metric, (time.perf_counter() - started) * 1000
                    )
                    return digest
            except (
                aiohttp.ClientError,
                OSError,
                ValueError,
                TypeError,
                re.error,
                OverflowError,
                RuntimeError,
            ) as error:
                last_error = error
                logger.warning("{} 数据下载失败: {} ({})", source.label, url, error)
        METRICS.record_request(
            metric, (time.perf_counter() - started) * 1000, success=False
        )
        raise RuntimeError(f"{source.label} 下载失败: {last_error or '所有地址不可用'}")

    @staticmethod
    def _now() -> str:
        return datetime.now(UTC).isoformat().replace("+00:00", "Z")

    async def _install_response(
        self,
        source: _Source,
        local: _LocalData | None,
        url: str,
        response: aiohttp.ClientResponse,
    ) -> str:
        limit = MAX_DOWNLOAD_BYTES[source.label]
        declared = response.headers.get("Content-Length")
        if declared is not None and not 0 <= int(declared) <= limit:
            raise ValueError(f"{source.label} 响应超过 {limit} 字节上限")

        tmp = source.path.with_suffix(source.path.suffix + ".tmp")
        try:
            digest = hashlib.sha256()
            size = 0
            with tmp.open("wb") as handle:
                async for chunk in response.content.iter_chunked(64 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise ValueError(f"{source.label} 响应超过 {limit} 字节上限")
                    handle.write(chunk)
                    digest.update(chunk)

            new_hash = digest.hexdigest()
            if local and new_hash == local.digest:
                metric = local.metric
            else:
                # 取消网络任务不会停止运行中的线程，等校验释放文件后再清理。
                validation = asyncio.create_task(
                    asyncio.to_thread(self._validate_download, tmp, source.label)
                )
                try:
                    metric = await asyncio.shield(validation)
                except asyncio.CancelledError:
                    await asyncio.gather(validation, return_exceptions=True)
                    raise
                if local:
                    self._validate_conservative_shrink(
                        source.label, metric, local.metric
                    )
            if (
                not local
                or new_hash != local.digest
                or not local.unchanged(source.path)
            ):
                tmp.replace(source.path)
                logger.info("{} 数据下载完成", source.label)

            self._save_meta(
                source.meta_path,
                {
                    "etag": response.headers.get("ETag"),
                    "last_modified": response.headers.get("Last-Modified"),
                    "sha256": new_hash,
                    "size": size,
                    "updated_at": self._now(),
                    "source": url,
                    "validation": self._validation(source.label, metric),
                },
            )
            return new_hash
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as error:
                logger.debug("清理临时下载文件失败 {}: {}", tmp, error)
