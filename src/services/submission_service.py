"""Shared admission policy and the only path from a reviewed target to a write."""

import asyncio
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal, Required, TypedDict

from loguru import logger

from ..config import Config
from ..data_manager import DataManager
from ..utils.domain_utils import (
    extract_second_level_domain_for_rules,
    is_cn_domain,
    normalize_domain,
)
from ..utils.metrics import METRICS
from ..utils.rate_limit import HourlyLimit
from .deferred_domain_service import DeferredDomainService
from .domain_checker import DomainChecker
from .github_service import GitHubService


class Decision(StrEnum):
    READY = "ready"
    RULES = "rules"
    GEOSITE = "geosite"
    REJECTED = "rejected"
    ERROR = "error"


@dataclass(frozen=True, slots=True)
class Review:
    decision: Decision
    message: str
    error_code: str = ""


class SubmissionResult(TypedDict, total=False):
    """Shared by the Telegram, HTTP and retry adapters."""

    action: Required[Literal["added", "exists", "rejected", "error"]]
    message: str
    error_code: str
    reason: str
    target_domain: str
    commit_sha: str
    commit_url: str
    rate_limit_remaining: int
    rate_limited: bool
    submission_uncertain: bool


class SubmissionService:
    TELEGRAM_LIMIT = 50

    def __init__(
        self,
        config: Config,
        data: DataManager,
        github: GitHubService,
        checker: DomainChecker,
    ):
        self.config = config
        self.data = data
        self.github = github
        self.checker = checker
        self.quota = HourlyLimit()
        self.deferred_domains = None
        if (
            config.RULE_BOT_CLIENT_PRIVATE_API_ENABLED
            or config.RULE_BOT_CLIENT_COMMUNITY_API_ENABLED
        ):
            self.deferred_domains = DeferredDomainService(
                data.data_dir / "deferred_domains.sqlite3", self
            )

    async def query(self, domain: str) -> tuple[dict, bool | None, dict]:
        """A read-only query always shows network details, even for existing rules."""

        async with asyncio.TaskGroup() as group:
            rules = group.create_task(self.github.check_domain_in_rules(domain))
            site = group.create_task(self._geosite(domain))
            network = group.create_task(self.checker.check_domain_comprehensive(domain))
        return rules.result(), site.result(), network.result()

    async def _geosite(self, domain: str) -> bool | None:
        try:
            return await self.data.is_domain_in_geosite(domain)
        except (RuntimeError, ValueError, OSError) as exc:
            logger.warning("GeoSite 查询失败: {}", type(exc).__name__)
            return None

    async def review(self, domain: str) -> Review:
        """Only evaluate the exact registrable domain that would be written."""
        if not domain or extract_second_level_domain_for_rules(domain) != domain:
            return Review(Decision.ERROR, "无法识别可注册域名。", "invalid_domain")
        rules = await self.github.check_domain_in_rules(domain)
        if rules.get("error") or rules.get("exists") is None:
            return Review(Decision.ERROR, "暂时无法读取 GitHub 规则，请稍后重试。")
        if rules["exists"]:
            matches = rules.get("matches")
            line = f"（第 {matches[0]['line']} 行）" if matches else ""
            return Review(Decision.RULES, f"GitHub 规则已覆盖{line}，无需重复添加。")
        covered = await self._geosite(domain)
        if covered is None:
            return Review(Decision.ERROR, "暂时无法核对 GeoSite，请稍后重试。")
        if covered:
            return Review(Decision.GEOSITE, "GEOSITE:CN 已覆盖，无需重复添加。")

        info = await self.checker.check_domain_for_admission(domain)
        if "error" in info or info.get("lookup_status") != "ok":
            code = info.get("error_code", "")
            message = {
                "nxdomain": "域名不存在，请检查拼写。",
                "empty_dns": "没有可判断归属的地址记录。",
            }.get(code, "暂时无法确定网络归属，请稍后重试。")
            return Review(Decision.ERROR, message, code)
        if info.get("second_level_domain") != domain:
            return Review(Decision.ERROR, "检查结果与目标域名不一致，请重新检查。")
        if self.checker.should_reject(info):
            return Review(Decision.REJECTED, "IP 和 NS 的检查结果均未达到直连条件。")
        if self.checker.get_target_domain_to_add(info) != domain:
            return Review(Decision.ERROR, "无法确认规则目标，请重新检查。")
        reason = (
            "域名 IP 位于中国大陆。"
            if info.get("domain_china_status")
            else "NS 服务器通过多解析器和归属校验。"
        )
        return Review(Decision.READY, reason)

    async def check_and_add_domain_auto(
        self,
        domain: str,
        username: str,
        description: str = "",
        *,
        user_id: object,
        source: str = "telegram",
        max_adds: int | None = None,
        force_add: bool = False,
    ) -> SubmissionResult:
        """Recheck coverage and policy at submission, including after a long preview."""
        if force_add and (
            source != "telegram" or user_id not in self.config.ADMIN_USER_IDS
        ):
            return {"action": "error", "message": "当前账号没有管理员权限。"}
        try:
            review = await self.review(domain)
        except (OSError, RuntimeError) as exc:
            logger.warning("提交检查失败: {}", type(exc).__name__)
            return {"action": "error", "message": "暂时无法完成检查，请稍后重试。"}

        if review.decision in (Decision.GEOSITE, Decision.RULES):
            return {
                "action": "exists",
                "reason": review.decision.value,
                "message": review.message,
            }
        if review.decision == Decision.ERROR:
            return {
                "action": "error",
                "message": review.message,
                "error_code": review.error_code,
            }
        if review.decision == Decision.REJECTED and not force_add:
            return {"action": "rejected", "message": review.message}

        limit = max_adds if max_adds is not None else self.TELEGRAM_LIMIT
        reservation = self.quota.reserve(user_id, limit)
        if reservation is None:
            return {
                "action": "error",
                "rate_limited": True,
                "message": "过去一小时的添加次数已用完，请稍后重试。",
            }
        try:
            result = await self.github.add_domain_to_rules(
                domain, username, description, source=source, force_add=force_add
            )
        except asyncio.CancelledError as exc:
            if not getattr(exc, "submission_uncertain", False):
                self.quota.rollback(user_id, reservation)
            raise
        except (OSError, RuntimeError) as exc:
            logger.warning("无法确认 GitHub 写入结果: {}", type(exc).__name__)
            result = {"submission_uncertain": True}

        if result.get("success"):
            METRICS.inc("submission.added")
            return {
                "action": "added",
                "target_domain": domain,
                "commit_sha": result["commit_sha"],
                "commit_url": result["commit_url"],
                "rate_limit_remaining": self.quota.remaining(user_id, limit),
            }
        if result.get("submission_uncertain"):
            METRICS.inc("submission.uncertain")
            return {
                "action": "error",
                "submission_uncertain": True,
                "message": "暂时无法确认写入结果，请先查看 GitHub 提交记录，避免重复提交。",
            }
        self.quota.rollback(user_id, reservation)
        if result.get("already_exists"):
            return {
                "action": "exists",
                "reason": "rules",
                "message": "规则已存在，无需重复添加。",
            }
        return {"action": "error", "message": "暂时无法写入 GitHub 规则，请稍后再试。"}

    async def submit_rule_bot_client_domain(
        self,
        domain_input: str,
        *,
        source: str,
        rate_key: object,
        max_adds: int,
    ) -> dict:
        """Normalize and submit one API domain through the Telegram business rules."""
        normalized = normalize_domain(domain_input)
        if not normalized:
            return {"status": "invalid_domain"}
        if is_cn_domain(normalized):
            return {"status": "ignored_cn", "domain": normalized}
        domain = extract_second_level_domain_for_rules(normalized)
        if not domain:
            return {"status": "invalid_domain"}

        deferred = self.deferred_domains
        if deferred and await deferred.contains(domain, source):
            # An earlier request may have timed out before receiving its durable
            # handoff. Do not repeat slow DNS work before acknowledging the retry.
            return {"status": "rejected_policy", "domain": domain, "deferred": True}

        result = await self.check_and_add_domain_auto(
            domain,
            "Rule-Bot Client",
            user_id=rate_key,
            source=source,
            max_adds=max_adds,
        )
        if result.get("action") == "added":
            return {
                "status": "added",
                "domain": result.get("target_domain", domain),
                "commit_url": result.get("commit_url", ""),
            }
        if result.get("action") == "exists":
            return {
                "status": (
                    "exists_geosite"
                    if result.get("reason") == "geosite"
                    else "exists_rules"
                ),
                "domain": domain,
            }
        if result.get("action") == "rejected":
            return {"status": "rejected_policy", "domain": domain}
        if result.get("rate_limited"):
            return {"status": "rate_limited", "domain": domain}
        if result.get("error_code") == "nxdomain":
            return {"status": "invalid_domain", "domain": domain}
        if result.get("error_code") == "empty_dns":
            return {"status": "rejected_policy", "domain": domain}
        # Old clients ignore the extra field. Acknowledge only after the durable queue commits.
        if (
            result.get("error_code") == "temporary_dns"
            and deferred
            and await deferred.enqueue(domain, source)
        ):
            return {"status": "rejected_policy", "domain": domain, "deferred": True}
        return {"status": "temporary_error", "domain": domain}
