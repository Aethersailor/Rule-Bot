"""
域名检查服务
综合检查域名的各种信息
"""

import asyncio
from math import ceil
from typing import Any

from loguru import logger

from ..utils.domain_utils import extract_second_level_domain, normalize_domain
from ..utils.privacy import log_reference
from .dns_service import DNSResolutionFailed, DNSService, DNSUnavailable
from .geoip_service import GeoIPService


class DomainChecker:
    """域名检查器"""

    NS_MIN_RESOLVER_ANSWERS = 2
    NS_MIN_CHINA_HOSTS = 2
    NS_CHINA_QUORUM_NUMERATOR = 2
    NS_CHINA_QUORUM_DENOMINATOR = 3

    def __init__(self, dns_service: DNSService, geoip_service: GeoIPService):
        self.dns_service = dns_service
        self.geoip_service = geoip_service

    async def check_domain_comprehensive(self, domain: str) -> dict[str, Any]:
        """查询入口需要展示完整的 IP 和 NS 证据。"""
        return await self._check_domain(domain, admission_only=False)

    async def check_domain_for_admission(self, domain: str) -> dict[str, Any]:
        """添加入口仅在域名 IP 不足以决定准入时查询 NS。"""
        return await self._check_domain(domain, admission_only=True)

    async def _check_domain(
        self, domain: str, *, admission_only: bool
    ) -> dict[str, Any]:
        normalized = normalize_domain(domain)
        if not normalized:
            return {"error": "无效的域名格式"}
        registered = extract_second_level_domain(normalized)
        ns_domain = registered or normalized
        result = {
            "normalized_domain": normalized,
            "second_level_domain": registered,
            "domain_ips": [],
            "second_level_ips": [],
            "ns_servers": [],
            "ns_ips": [],
            "ns_resolved_hosts": 0,
            "ns_china_hosts": 0,
            "ns_mixed_hosts": 0,
            "ns_conflict_hosts": 0,
            "ns_incomplete_hosts": 0,
            "domain_china_status": False,
            "second_level_china_status": False,
            "ns_china_status": False,
            "lookup_status": "pending",
            "recommendation": "",
            "details": [],
        }
        # A and NS are independent admission paths. A failure in an optional
        # branch must not cancel a valid result from the other branch.
        failures: set[str] = set()

        async def records(query, name: str) -> list[str]:
            try:
                return await query(name)
            except DNSUnavailable:
                failures.add("temporary_error")
            except DNSResolutionFailed:
                failures.add("temporary_dns")
            return []

        async def addresses():
            host = self.dns_service.query_a_record
            if not registered or registered == normalized:
                return await records(host, normalized), []
            async with asyncio.TaskGroup() as group:
                first = group.create_task(records(host, normalized))
                parent = group.create_task(records(host, registered))
            return first.result(), parent.result()

        try:
            async with asyncio.TaskGroup() as group:
                address_task = group.create_task(addresses())
                query_ns = self.dns_service.query_ns_records
                # Give fast A answers a head start. Once the wait exceeds a
                # normal round trip, overlap NS resolution with a slow A lookup.
                nameservers = None
                if admission_only:
                    await asyncio.wait([address_task], timeout=0.15)
                if not admission_only or not address_task.done():
                    nameservers = group.create_task(records(query_ns, ns_domain))
                result["domain_ips"], result["second_level_ips"] = await address_task
                if admission_only:
                    self._describe_addresses(result)
                    if (
                        result["domain_china_status"]
                        or result["second_level_china_status"]
                    ):
                        if nameservers is not None:
                            nameservers.cancel()
                        return self._finish(result)
                    result["details"].clear()
                if nameservers is None:
                    nameservers = group.create_task(records(query_ns, ns_domain))
                servers = await nameservers

            # 同一主机的大小写变体不能重复计入集群门槛。
            result["ns_servers"] = list(
                dict.fromkeys(ns.rstrip(".").lower() for ns in servers)
            )
            async with asyncio.TaskGroup() as group:
                lookups = {
                    ns: group.create_task(self.dns_service.query_a_record_evidence(ns))
                    for ns in result["ns_servers"]
                }

            # 等待网络请求期间可能发生热重载。所有归属使用同一份数据，中间不挂起。
            self._describe_addresses(result)
            if lookups:
                self._describe_nameservers(
                    result, {ns: task.result() for ns, task in lookups.items()}
                )
            else:
                result["details"].append("无法查询到 NS 记录")

            if self._has_china_signal(result):
                return self._finish(result)
            if "temporary_error" in failures:
                raise DNSUnavailable("解析器不可用，暂时无法判断域名归属")
            if result.get("error"):
                return result
            if not (
                result["domain_ips"] or result["second_level_ips"] or result["ns_ips"]
            ):
                status = await self.dns_service.classify_domain_resolution(ns_domain)
                return self._unresolved(result, status)
            if "temporary_dns" in failures:
                return self._unresolved(result, "unknown")
            return self._finish(result)
        # TaskGroup can wrap failures of multiple resolvers. Handle only
        # operational errors, preserving cancellation and unrelated failures.
        except* (OSError, RuntimeError, ValueError) as errors:
            logger.error(
                "域名检查失败，domain_ref={}，error_type={}",
                log_reference(domain),
                type(errors.exceptions[0]).__name__,
            )
            # Local or transport failures are retryable at the HTTP boundary
            # and never consume a queued domain's DNS retry budget.
            result.update(
                lookup_status="unknown",
                error_code="temporary_error",
                error="网络归属检查暂不可用",
            )
        return result

    def _describe_addresses(self, result: dict[str, Any]) -> None:
        def describe(addresses, label):
            china_count = 0
            for ip in addresses:
                location = self.geoip_service.get_location_info(ip)
                if location["is_china"]:
                    china_count += 1
                result["details"].append(f"{label} IP {ip}: {location['country_name']}")
            if china_count:
                result["details"].append(f"{label}有 {china_count} 个中国 IP")
            if not addresses:
                result["details"].append(f"无法解析{label} IP")
            return china_count > 0

        result["domain_china_status"] = describe(result["domain_ips"], "域名")
        registered = result["second_level_domain"]
        if registered and registered != result["normalized_domain"]:
            result["second_level_china_status"] = describe(
                result["second_level_ips"], "可注册域名"
            )

    def _describe_nameservers(
        self, result: dict[str, Any], evidence_by_host: dict
    ) -> None:
        required_resolvers = min(
            self.NS_MIN_RESOLVER_ANSWERS, max(1, len(self.dns_service.doh_servers))
        )
        possible_extra_china_hosts = 0
        details = []
        for ns, evidence in evidence_by_host.items():
            usable = [ips for ips in evidence.values() if ips]
            addresses = dict.fromkeys(ip for ips in usable for ip in ips)
            result["ns_ips"].extend(addresses)
            china = conflict = foreign = 0
            for ip in addresses:
                location = self.geoip_service.get_location_info(ip)
                if location.get("baseline_error"):
                    if (
                        result["domain_china_status"]
                        or result["second_level_china_status"]
                    ):
                        result["ns_unavailable"] = True
                        result["details"].append("严格基线暂不可用，已按域名 IP 判断。")
                        return
                    raise RuntimeError("GeoIP 严格基线查询失败")
                if location["strict_is_china"]:
                    china += 1
                elif location["is_china"]:
                    conflict += 1
                else:
                    foreign += 1

            complete = len(usable) >= required_resolvers
            result["ns_resolved_hosts" if complete else "ns_incomplete_hosts"] += 1
            if china == len(addresses):
                if complete:
                    result["ns_china_hosts"] += 1
                else:
                    possible_extra_china_hosts += 1
            elif china:
                result["ns_mixed_hosts"] += 1
            elif conflict:
                result["ns_conflict_hosts"] += 1

            if not complete:
                details.append(f"{ns}: 多解析器证据不足")
            elif conflict:
                details.append(f"{ns}: {conflict} 个归属冲突 IP")
            elif china and foreign:
                details.append(f"{ns}: {china} 个严格中国 IP + {foreign} 个海外 IP")
            elif china:
                details.append(f"{ns}: {china} 个严格中国 IP")
            else:
                details.append(f"{ns}: {foreign} 个海外 IP")

        minimum = max(
            self.NS_MIN_CHINA_HOSTS,
            ceil(
                len(evidence_by_host)
                * self.NS_CHINA_QUORUM_NUMERATOR
                / self.NS_CHINA_QUORUM_DENOMINATOR
            ),
        )
        complete = not result["ns_incomplete_hosts"]
        consistent = not result["ns_mixed_hosts"] and not result["ns_conflict_hosts"]
        china_hosts = result["ns_china_hosts"]
        result["ns_china_status"] = complete and consistent and china_hosts >= minimum
        result["details"].append(
            f"NS 严格判定: {china_hosts}/{result['ns_resolved_hosts']} 个主机在中国大陆"
        )
        for key, label in (
            ("ns_conflict_hosts", "NS 归属数据冲突"),
            ("ns_mixed_hosts", "NS 国内外地址混合"),
            ("ns_incomplete_hosts", "NS 多解析器证据不足"),
        ):
            if result[key]:
                result["details"].append(f"{label}: {result[key]} 个主机")
        result["details"].extend(details)

        # 仅补齐缺失证据仍有可能满足准入条件时才安排重试。
        if (
            not complete
            and consistent
            and not result["domain_china_status"]
            and not result["second_level_china_status"]
            and china_hosts + possible_extra_china_hosts >= minimum
        ):
            if any(
                len(replies) < required_resolvers
                for replies in evidence_by_host.values()
            ):
                raise RuntimeError("可用的 NS 地址解析器不足")
            result.update(
                lookup_status="unknown",
                error_code="temporary_dns",
                error="NS 多解析器证据不足，请稍后重试",
                recommendation="⚠️ 当前无法可靠判断 NS 归属，请稍后重试",
            )

    @staticmethod
    def _unresolved(result: dict[str, Any], status: str) -> dict[str, Any]:
        if status == "nxdomain":
            result.update(
                lookup_status="nxdomain",
                error_code="nxdomain",
                error="域名不存在",
                recommendation="⚠️ 域名不存在，无法加入规则",
            )
        elif status == "empty":
            result.update(
                lookup_status="empty",
                error_code="empty_dns",
                error="域名没有可用于归属判断的地址记录",
                recommendation="⚠️ 域名没有地址记录，不加入规则",
            )
        else:
            result.update(
                lookup_status="unknown",
                error_code="temporary_dns",
                error="暂时无法获取有效的 DNS 地址数据，请稍后重试",
                recommendation="⚠️ 当前无法可靠判断域名归属，请稍后重试",
            )
        return result

    def _finish(self, result: dict[str, Any]) -> dict[str, Any]:
        result["lookup_status"] = "ok"
        result["recommendation"] = self._generate_recommendation(result)
        return result

    @staticmethod
    def _generate_recommendation(check_result: dict[str, Any]) -> str:
        target = check_result["second_level_domain"]
        if not target:
            return "无法提取可注册域名，不能添加直连规则"
        if (
            check_result["domain_china_status"]
            or check_result["second_level_china_status"]
        ):
            return f"✅ 添加可注册域名 {target}：域名 IP 在中国大陆"
        if check_result["ns_china_status"]:
            return f"✅ 添加可注册域名 {target}：NS 服务器在中国大陆"
        return f"❌ 不建议添加可注册域名 {target}：域名 IP 和 NS 服务器都不在中国大陆"

    @staticmethod
    def _has_china_signal(check_result: dict[str, Any]) -> bool:
        return any(
            check_result.get(key) is True
            for key in (
                "domain_china_status",
                "second_level_china_status",
                "ns_china_status",
            )
        )

    def should_reject(self, check_result: dict[str, Any]) -> bool:
        """查询失败不作为明确的境外判定，也不能据此写入。"""
        if (
            not isinstance(check_result, dict)
            or check_result.get("error")
            or check_result.get("lookup_status") != "ok"
        ):
            return False
        return not self._has_china_signal(check_result)

    def get_target_domain_to_add(self, check_result: dict[str, Any]) -> str | None:
        if not isinstance(check_result, dict):
            return None
        if check_result.get("error") or check_result.get("lookup_status") != "ok":
            return None
        if self._has_china_signal(check_result):
            return check_result.get("second_level_domain")
        return None
