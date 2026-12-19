"""GeoIP 和中国 IPv4 CIDR 查询，热重载成功后统一切换数据库句柄与缓存。"""

import asyncio
import ipaddress
import socket
from bisect import bisect_right
from pathlib import Path
from typing import Any

from loguru import logger

from ..utils.cache import TTLCache

try:
    import geoip2.database
    import geoip2.errors

    GEOIP2_AVAILABLE = True
except ImportError:
    GEOIP2_AVAILABLE = False
    logger.warning("geoip2 库未安装，GeoIP 功能将受限")


_COUNTRY_NAMES = {
    "CN": "中国",
    "US": "美国",
    "JP": "日本",
    "KR": "韩国",
    "SG": "新加坡",
    "HK": "香港",
    "TW": "台湾",
    "GB": "英国",
    "DE": "德国",
    "FR": "法国",
}


class GeoIPService:
    """GeoIP 服务"""

    def __init__(
        self,
        geoip_file_path: str,
        cn_ipv4_file_path: str | None = None,
        cache_size: int = 4096,
        cache_ttl: int = 21600,
        baseline_geoip_file_path: str | None = None,
        *,
        baseline_available: bool = True,
    ):
        self.geoip_file = Path(geoip_file_path)
        self.cn_ipv4_file = Path(cn_ipv4_file_path) if cn_ipv4_file_path else None
        self.baseline_geoip_file = (
            Path(baseline_geoip_file_path) if baseline_geoip_file_path else None
        )
        self.reader = None
        self.baseline_reader = None
        self._cn_ipv4_ranges = []
        self._cn_ipv4_range_starts = []
        self._location_cache = TTLCache(cache_size, cache_ttl)
        self._closed = False
        self._load_data(baseline_available)

    @staticmethod
    def _open_reader(path: Path | None):
        if GEOIP2_AVAILABLE and path:
            return geoip2.database.Reader(str(path))
        return None

    def _load_data(self, baseline_available: bool) -> None:
        """初始化时各数据源独立加载，缺少严格基线时仍可执行普通查询。"""
        try:
            self.reader = self._open_reader(self.geoip_file)
        except FileNotFoundError as error:
            logger.warning("未配置可用的 GeoIP 文件，将使用 CIDR 回退: {}", error)
        if baseline_available:
            try:
                self.baseline_reader = self._open_reader(self.baseline_geoip_file)
            except (OSError, ValueError, RuntimeError) as error:
                logger.warning("无法加载 GeoIP 严格基线: {}", error)
        try:
            self._cn_ipv4_ranges, self._cn_ipv4_range_starts = (
                self._read_cn_ipv4_ranges()
            )
        except (OSError, ValueError) as error:
            logger.warning("加载中国 IPv4 CIDR 数据失败: {}", error)
        if self.reader is None and not self._cn_ipv4_ranges:
            logger.error("GeoIP 和中国 IPv4 CIDR 数据均不可用")

    def _read_cn_ipv4_ranges(self):
        if self.cn_ipv4_file is None:
            return [], []
        ranges = []
        with self.cn_ipv4_file.open("r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                network = ipaddress.IPv4Network(line, strict=False)
                ranges.append(
                    (int(network.network_address), int(network.broadcast_address))
                )
        if not ranges:
            raise ValueError("中国 IPv4 CIDR 数据为空")
        ranges.sort()
        merged = []
        for start, end in ranges:
            if not merged or start > merged[-1][1] + 1:
                merged.append((start, end))
            elif end > merged[-1][1]:
                merged[-1] = (merged[-1][0], end)
        return merged, [start for start, _ in merged]

    def _replace_data(self, ranges, starts, baseline_available: bool) -> bool:
        if self._closed:
            return False
        new_reader = self._open_reader(self.geoip_file)
        try:
            baseline = (
                self._open_reader(self.baseline_geoip_file)
                if baseline_available
                else None
            )
        except Exception:
            self._close_reader(new_reader)
            raise
        if not new_reader and not ranges:
            self._close_reader(baseline)
            raise ValueError("GeoIP 和中国 IPv4 CIDR 数据均不可用")

        old_reader, old_baseline = self.reader, self.baseline_reader
        self.reader, self.baseline_reader = new_reader, baseline
        self._cn_ipv4_ranges, self._cn_ipv4_range_starts = ranges, starts
        self._location_cache.clear()
        self._close_reader(old_reader)
        self._close_reader(old_baseline)
        logger.info("GeoIP/CIDR 数据已热重载，严格基线可用: {}", baseline is not None)
        return True

    def reload(self, *, baseline_available: bool = True) -> bool:
        """保留同步入口，失败时旧数据库句柄和对应缓存保持一致。"""
        try:
            return self._replace_data(*self._read_cn_ipv4_ranges(), baseline_available)
        except (OSError, ValueError, RuntimeError) as error:
            logger.error("GeoIP/CIDR 热重载失败，继续使用旧数据: {}", error)
            return False

    async def reload_async(self, *, baseline_available: bool = True) -> bool:
        """耗时的 CIDR 预处理在线程完成，数据库句柄的创建、替换和关闭都在事件循环中。"""
        try:
            ranges, starts = await asyncio.to_thread(self._read_cn_ipv4_ranges)
            return self._replace_data(ranges, starts, baseline_available)
        except (OSError, ValueError, RuntimeError) as error:
            logger.error("GeoIP/CIDR 热重载失败，继续使用旧数据: {}", error)
            return False

    @staticmethod
    def _close_reader(reader) -> None:
        if reader is not None:
            try:
                reader.close()
            except (OSError, ValueError, RuntimeError, BufferError) as error:
                logger.warning("关闭 GeoIP reader 失败: {}", type(error).__name__)

    def close(self) -> None:
        self._closed = True
        self._close_reader(self.reader)
        self._close_reader(self.baseline_reader)
        self.reader = self.baseline_reader = None
        self._location_cache.clear()

    @staticmethod
    def _country(reader, ip: str):
        if reader is None:
            return None, None
        try:
            response = reader.country(ip)
        except geoip2.errors.AddressNotFoundError:
            return None, None
        code = (
            response.country.iso_code
            or response.registered_country.iso_code
            or response.represented_country.iso_code
        )
        return code, response.country

    def get_location_info(self, ip: str) -> dict[str, Any]:
        if self._closed or (self.reader is None and not self._cn_ipv4_ranges):
            raise RuntimeError("GeoIP 不可用")
        cached = self._location_cache.get(ip)
        if cached is not None:
            return cached.copy()

        try:
            packed = socket.inet_pton(socket.AF_INET, ip)
        except OSError:
            return {"country_name": "未知", "is_china": False, "strict_is_china": False}

        # 只有“无记录”才使用 CIDR 回退。数据库句柄异常必须让本次检查失败，不能缓存或放行。
        code, country = self._country(self.reader, ip)
        if not code and self._cn_ipv4_ranges:
            address = int.from_bytes(packed, "big")
            index = bisect_right(self._cn_ipv4_range_starts, address) - 1
            if index >= 0 and address <= self._cn_ipv4_ranges[index][1]:
                code = "CN"

        name = country and (country.names.get("zh-CN") or country.name)
        result = {
            "country_name": name or _COUNTRY_NAMES.get(code, "未知"),
            "is_china": code == "CN",
            "strict_is_china": False,
        }
        # 主库已判为境外时，基线不可能产生严格大陆信号。
        if code == "CN" and self.baseline_geoip_file is not None:
            if self.baseline_reader is None:
                result["baseline_error"] = True
                return result
            try:
                baseline_code, _ = self._country(self.baseline_reader, ip)
                result["strict_is_china"] = baseline_code == "CN"
            except (OSError, ValueError, RuntimeError) as error:
                logger.warning("查询 GeoIP 严格基线失败: {}", type(error).__name__)
                # A lookup failure is not evidence of conflicting locations.
                # Ordinary domain-IP decisions do not need the strict baseline.
                result["baseline_error"] = True
                return result
        self._location_cache.set(ip, result)
        return result.copy()

    def __del__(self):
        if not getattr(self, "_closed", True):
            self.close()
