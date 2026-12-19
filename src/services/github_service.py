"""GitHub service for reading, checking and updating rule files."""

import asyncio
import base64
import io
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from github import Auth, BadAttributeException, Github, GithubException, InputGitAuthor
from loguru import logger

from ..config import Config
from ..utils.cache import TTLCache
from ..utils.domain_utils import extract_second_level_domain_for_rules
from ..utils.input_safety import sanitize_identity, validate_single_line_text
from ..utils.metrics import METRICS
from ..utils.privacy import log_reference
from ..utils.singleflight import SingleFlight

_MARKER = "# 以下域名待提交 PR"
_PREFIX = "DOMAIN-SUFFIX,"
_BEIJING_TZ = timezone(timedelta(hours=8))
_CLIENT_SOURCES = {"rule_bot_client_private", "rule_bot_client_community"}


@dataclass(frozen=True, slots=True)
class _RuleFile:
    """A single blob and its index. Published snapshots are never mutated."""

    content: str
    sha: str
    rule_index: dict[str, list[tuple[int, str]]]
    rule_count: int
    line_count: int
    marker_end: int | None
    marker_line: int

    @classmethod
    def parse(cls, content: str, sha: str) -> "_RuleFile":
        marker = content.find(_MARKER)
        marker_end = None
        line_count = content.count("\n") + 1
        marker_line = line_count + 1
        if marker >= 0:
            end = content.find("\n", marker)
            marker_end = len(content) if end < 0 else end
            marker_line = content.count("\n", 0, marker_end) + 1

        index: dict[str, list[tuple[int, str]]] = {}
        count = 0
        for number, raw in enumerate(io.StringIO(content), 1):
            line = raw.strip()
            if not line.startswith(_PREFIX):
                continue
            count += 1
            domain = line[len(_PREFIX) :].strip().lower()
            if domain:
                # Lines below the marker are counted from EOF. Inserting at
                # the marker never changes their stored positions.
                position = number if number <= marker_line else number - line_count - 1
                index.setdefault(domain, []).append((position, line))
        return cls(content, sha, index, count, line_count, marker_end, marker_line)

    def matches(self, domain: str) -> list[dict[str, Any]]:
        parts = domain.lower().strip().rstrip(".").split(".")
        matches = []
        for start in range(len(parts)):
            candidate = ".".join(parts[start:])
            for position, rule in self.rule_index.get(candidate, ()):
                number = position if position > 0 else self.line_count + 1 + position
                matches.append(
                    {
                        "line": number,
                        "rule": rule,
                        "type": "suffix_match" if start else "exact_match",
                    }
                )
        matches.sort(key=lambda match: match["line"])
        return matches

    def insert(self, domain: str, comment: str) -> "_RuleFile":
        rule = _PREFIX + domain
        addition = f"\n{comment}\n{rule}"
        end = self.marker_end
        line_count = self.line_count
        if end is None:
            end = len(self.content) + 1 + len(_MARKER)
            content = f"{self.content}\n{_MARKER}{addition}"
            line_count += 1
        else:
            content = "".join((self.content[:end], addition, self.content[end:]))

        index = self.rule_index.copy()
        index[domain] = [(self.marker_line - line_count - 1, rule)]
        # Only GitHub can supply the new blob SHA.
        return _RuleFile(
            content,
            "",
            index,
            self.rule_count + 1,
            line_count + 2,
            end,
            self.marker_line,
        )


def _commit_text(
    domain: str, user_name: str, description: str, force_add: bool, source: str
) -> tuple[str, str]:
    date = datetime.now(_BEIJING_TZ).strftime("%Y-%m-%d %H:%M:%S")
    prefix = f"{description} / " if description else ""
    if force_add:
        comment = f"# {prefix}force add by Admin: {user_name} / Date: {date}"
        title = f"feat(rules): force add direct domain {domain} by Admin (Telegram user: {user_name})"
    elif source in _CLIENT_SOURCES:
        comment = f"# add by Rule-Bot Client / Date: {date}"
        title = f"feat(rules): add direct domain {domain} by Rule-Bot (from Rule-Bot Client)"
    else:
        comment = f"# {prefix}add by Telegram user: {user_name} / Date: {date}"
        title = f"feat(rules): add direct domain {domain} by Telegram Bot (Telegram user: {user_name})"
    return comment, f"{title}\n\n{description}" if description else title


def _definite_rejection(error: GithubException) -> bool:
    status = error.status
    return isinstance(status, int) and 400 <= status < 500 and status != 408


class GitHubService:
    """GitHub 服务"""

    def __init__(self, config: Config):
        self.config = config
        # Only the repository URL is needed. A lazy handle avoids a blocking
        # repository metadata request during startup.
        self.github = Github(auth=Auth.Token(config.GITHUB_TOKEN), lazy=True)
        self.repo = self.github.get_repo(config.GITHUB_REPO)
        self._write_lock = asyncio.Lock()
        self._commit_task: asyncio.Task | None = None
        self._file_reads = SingleFlight("github.file_read", 32)
        self._file_generations: dict[str, int] = {}
        self._file_cache: TTLCache[str, _RuleFile] = TTLCache(
            getattr(config, "GITHUB_FILE_CACHE_SIZE", 0),
            getattr(config, "GITHUB_FILE_CACHE_TTL", 0),
        )

    def close(self) -> None:
        """Release the underlying HTTP session."""
        try:
            self.github.close()
        except (OSError, RuntimeError) as error:
            logger.debug("关闭 GitHub 客户端失败: {}", type(error).__name__)

    async def aclose(self) -> None:
        async with self._write_lock:
            await self._wait_for_commit()
            await self._file_reads.close()
            self.close()

    def _target_branch(self) -> str | None:
        branch = getattr(self.config, "GITHUB_BRANCH", "")
        return (branch or "").strip() or None

    def _cache_key(self, file_path: str) -> str:
        branch = self._target_branch()
        return f"{branch}:{file_path}" if branch else file_path

    def _invalidate_file(self, file_path: str) -> None:
        key = self._cache_key(file_path)
        self._file_generations[key] = self._file_generations.get(key, 0) + 1
        self._file_cache.pop(key)

    def cached_rule_count(self) -> int | None:
        """Return the current count without starting a read or parsing a file."""
        cached = self._file_cache.get(self._cache_key(self.config.DIRECT_RULE_FILE))
        return cached.rule_count if cached is not None else None

    def _read_file(self, file_path: str) -> _RuleFile:
        branch = self._target_branch()
        file = self.repo.get_contents(file_path, **({"ref": branch} if branch else {}))
        sha = getattr(file, "sha", None)
        if not isinstance(sha, str) or not sha:
            raise ValueError("GitHub omitted file SHA")
        # The Contents API omits content for large files. Read the exact blob.
        blob = (
            self.repo.get_git_blob(sha)
            if getattr(file, "encoding", None) == "none"
            else file
        )
        encoding = getattr(blob, "encoding", "base64")
        if isinstance(encoding, str) and encoding != "base64":
            raise ValueError("unsupported GitHub content encoding")
        encoded = getattr(blob, "content", None)
        if not isinstance(encoded, str):
            raise TypeError("GitHub omitted encoded file content")
        size = getattr(file, "size", None)
        if not encoded and isinstance(size, int) and size > 0:
            raise ValueError("GitHub omitted non-empty file content")
        raw = base64.b64decode("".join(encoded.split()), validate=True)
        if isinstance(size, int) and len(raw) != size:
            raise ValueError("GitHub rule file length does not match metadata")
        return _RuleFile.parse(raw.decode("utf-8"), sha)

    async def _get_snapshot(
        self, file_path: str, use_cache: bool = True
    ) -> _RuleFile | None:
        """Share reads and parsing. An older read cannot overwrite a newer write."""
        try:
            key = self._cache_key(file_path)
            if not use_cache:
                await self._wait_for_commit()
                self._invalidate_file(file_path)
            for _ in range(3):
                cached = self._file_cache.get(key)
                if cached is None and self._commit_task is not None:
                    await self._wait_for_commit()
                    cached = self._file_cache.get(key)
                if cached is not None:
                    METRICS.inc("github.cache.hit")
                    return cached
                METRICS.inc("github.cache.miss")
                generation = self._file_generations.get(key, 0)

                async def fetch(expected_generation=generation):
                    start = time.perf_counter()
                    data = await asyncio.to_thread(self._read_file, file_path)
                    if self._file_generations.get(key, 0) == expected_generation:
                        self._file_cache.set(key, data)
                    METRICS.record_request(
                        "github.get_contents", (time.perf_counter() - start) * 1000
                    )
                    return data

                data = await self._file_reads.run((key, generation), fetch)
                if self._file_generations.get(key, 0) == generation:
                    return data
            return None
        except GithubException as error:
            logger.error(
                "GitHub API 获取文件失败: {}, status={}", file_path, error.status
            )
        except (
            BadAttributeException,
            KeyError,
            OSError,
            ValueError,
            TypeError,
            RuntimeError,
        ) as error:
            logger.error(
                "获取规则文件失败: {}, error_type={}", file_path, type(error).__name__
            )
        METRICS.record_request("github.get_contents", 0.0, success=False)
        return None

    async def get_rule_file_data(
        self, file_path: str, use_cache: bool = True
    ) -> dict[str, Any] | None:
        snapshot = await self._get_snapshot(file_path, use_cache)
        if snapshot is None:
            return None
        return {"content": snapshot.content, "sha": snapshot.sha}

    async def check_domain_in_rules(
        self, domain: str, file_path: str | None = None
    ) -> dict[str, Any]:
        """检查域名是否已在规则文件中"""
        file_path = file_path or self.config.DIRECT_RULE_FILE
        snapshot = await self._get_snapshot(file_path)
        if snapshot is None:
            METRICS.record_request("github.check_rules", 0.0, success=False)
            return {"exists": None, "error": "暂时无法读取 GitHub 规则文件"}

        start = time.perf_counter()
        matches = snapshot.matches(domain)
        METRICS.record_request(
            "github.check_rules", (time.perf_counter() - start) * 1000
        )
        return {"exists": bool(matches), "matches": matches, "file_path": file_path}

    async def _wait_for_commit(self) -> None:
        # A cancelled caller releases _write_lock immediately. The actual
        # update_file thread and cache publication must still finish first.
        if self._commit_task is not None:
            await asyncio.wait((self._commit_task,))

    def _commit_finished(self, task: asyncio.Task) -> None:
        if self._commit_task is task:
            self._commit_task = None
        if not task.cancelled():
            task.exception()  # Retrieve errors even if the caller disconnected.

    def _update_file(
        self, path: str, message: str, content: str, sha: str
    ) -> tuple[str, str | None]:
        branch = self._target_branch()
        result = self.repo.update_file(
            path,
            message,
            content,
            sha,
            committer=InputGitAuthor(
                name=self.config.GITHUB_COMMIT_NAME,
                email=self.config.GITHUB_COMMIT_EMAIL,
            ),
            **({"branch": branch} if branch else {}),
        )
        # A lazy SDK field can raise even after update_file returned success.
        # Do not mistake a failed metadata lookup for rejection of the write.
        try:
            commit_sha = (
                getattr(result.get("commit"), "sha", None)
                if isinstance(result, dict)
                else None
            )
        except (BadAttributeException, GithubException) as error:
            raise ValueError("GitHub returned invalid commit metadata") from error
        if not isinstance(commit_sha, str) or not commit_sha:
            raise ValueError("GitHub omitted commit SHA")
        try:
            blob_sha = getattr(result.get("content"), "sha", None)
        except (
            BadAttributeException,
            GithubException,
            OSError,
            TypeError,
            ValueError,
            RuntimeError,
            KeyError,
        ):
            # Missing optional metadata must not turn a confirmed commit
            # into an error. Fall back to a fresh read on the next request.
            blob_sha = None
        return commit_sha, blob_sha

    async def _commit(
        self, path: str, message: str, updated: _RuleFile, old_sha: str
    ) -> str:
        start = time.perf_counter()
        success = False
        try:
            commit_sha, blob_sha = await asyncio.to_thread(
                self._update_file,
                path,
                message,
                updated.content,
                old_sha,
            )
            self._invalidate_file(path)
            if isinstance(blob_sha, str) and blob_sha:
                self._file_cache.set(
                    self._cache_key(path), replace(updated, sha=blob_sha)
                )
            success = True
            return commit_sha
        except GithubException as error:
            if error.status == 409 or not _definite_rejection(error):
                self._invalidate_file(path)
            raise
        except BaseException:
            self._invalidate_file(path)
            raise
        finally:
            METRICS.record_request(
                "github.update_file",
                (time.perf_counter() - start) * 1000,
                success=success,
            )

    async def add_domain_to_rules(
        self,
        domain: str,
        user_name: str,
        description: str = "",
        file_path: str | None = None,
        force_add: bool = False,
        source: str = "telegram",
    ) -> dict[str, Any]:
        """Serialize repository writes and make duplicate callbacks idempotent."""
        async with self._write_lock:
            await self._wait_for_commit()
            return await self._add_domain_to_rules_unlocked(
                domain,
                user_name,
                description,
                file_path,
                force_add,
                source,
            )

    async def _add_domain_to_rules_unlocked(
        self,
        domain: str,
        user_name: str,
        description: str = "",
        file_path: str | None = None,
        force_add: bool = False,
        source: str = "telegram",
    ) -> dict[str, Any]:
        commit_attempted = False
        try:
            normalized_domain = extract_second_level_domain_for_rules(domain)
            if not normalized_domain or normalized_domain != domain.strip().lower():
                return {"success": False, "error": "写入目标必须是允许添加的可注册域名"}
            domain = normalized_domain
            user_name = sanitize_identity(user_name)
            description = validate_single_line_text(description, 20)
            if source != "telegram" and source not in _CLIENT_SOURCES:
                return {"success": False, "error": "无效的规则提交来源"}

            file_path = file_path or self.config.DIRECT_RULE_FILE
            max_retries = 3
            for attempt in range(1, max_retries + 1):
                snapshot = await self._get_snapshot(file_path)
                if snapshot is None:
                    error_msg = f"无法获取规则文件内容: {file_path}。请检查文件是否存在，仓库访问权限是否正确。"
                    logger.error(error_msg)
                    return {"success": False, "error": error_msg}

                # An external edit may have added a covering suffix since
                # admission. Check the actual blob again on every 409 retry.
                if snapshot.matches(domain):
                    return {
                        "success": False,
                        "already_exists": True,
                        "error": f"域名已存在于规则文件中: {domain}",
                    }

                comment, message = _commit_text(
                    domain, user_name, description, force_add, source
                )
                updated = await asyncio.to_thread(snapshot.insert, domain, comment)
                task = asyncio.create_task(
                    self._commit(file_path, message, updated, snapshot.sha)
                )
                self._commit_task = task
                task.add_done_callback(self._commit_finished)
                commit_attempted = True
                try:
                    commit_sha = await asyncio.shield(task)
                except asyncio.CancelledError as error:
                    if not task.done():
                        self._invalidate_file(file_path)
                    error.submission_uncertain = True
                    raise
                except GithubException as error:
                    if error.status != 409:
                        raise
                    commit_attempted = False
                    if attempt == max_retries:
                        return {
                            "success": False,
                            "error": "GitHub 更新冲突，多次重试失败",
                        }
                    logger.warning("GitHub 更新冲突，准备重试")
                    await asyncio.sleep(0.5 * attempt)
                    continue

                logger.info(
                    "成功添加规则，domain_ref={}，commit={}",
                    log_reference(domain),
                    commit_sha,
                )
                return {
                    "success": True,
                    "domain": domain,
                    "file_path": file_path,
                    "commit_sha": commit_sha,
                    "commit_url": f"https://github.com/{self.config.GITHUB_REPO}/commit/{commit_sha}",
                }

        except ValueError as error:
            logger.warning("添加规则失败，error_type={}", type(error).__name__)
            result = {"success": False, "error": str(error)}
        except GithubException as error:
            details = error.data
            message = (
                details.get("message", str(error))
                if isinstance(details, dict)
                else str(error)
            )
            status = error.status or "unknown"
            logger.error("GitHub API 错误: status={}", status)
            result = {
                "success": False,
                "error": f"GitHub API 错误: {message} (状态码: {status})",
            }
            if _definite_rejection(error):
                commit_attempted = False
        except (
            BadAttributeException,
            OSError,
            RuntimeError,
            KeyError,
            TypeError,
        ) as error:
            logger.error("添加域名规则失败: {}", type(error).__name__)
            result = {"success": False, "error": "无法完成 GitHub 请求"}
        if commit_attempted:
            result["submission_uncertain"] = True
        return result

    async def get_file_stats(self, file_path: str | None = None) -> dict[str, Any]:
        """获取规则文件统计信息"""
        snapshot = await self._get_snapshot(file_path or self.config.DIRECT_RULE_FILE)
        if snapshot is None:
            return {"error": "无法获取文件内容"}
        return {"rule_count": snapshot.rule_count}
