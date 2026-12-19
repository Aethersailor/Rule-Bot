"""使用 DoH 查询地址和 NS。普通查询取首个有效答案，NS 归属保留各解析器证据。"""

import asyncio
import base64
import time
from typing import Literal, NamedTuple

import aiohttp
import dns.asyncresolver
import dns.edns
import dns.exception
import dns.flags
import dns.message
import dns.rcode
import dns.rdatatype
import dns.resolver
from loguru import logger

from ..utils.cache import TTLCache
from ..utils.metrics import METRICS
from ..utils.privacy import log_reference
from ..utils.singleflight import SingleFlight

MAX_DNS_RESPONSE_BYTES = 65535
_DOH_HEADERS = {
    "Accept": "application/dns-message",
    "User-Agent": "Rule-Bot DNS Client/1.0",
}
Resolution = Literal["exists", "empty", "nxdomain", "unknown"]


class DNSUnavailable(RuntimeError):
    """No resolver delivered a usable DNS packet."""


class DNSResolutionFailed(RuntimeError):
    """Resolvers replied with SERVFAIL instead of a positive or negative answer."""


class _Query(NamedTuple):
    message: dns.message.QueryMessage
    encoded: str


class _Answer(NamedTuple):
    rcode: int
    records: list[str]
    has_alias: bool = False


def _distinct_servers(servers: dict[str, str]) -> dict[str, str]:
    # 配置同一 URL 的多个别名不能制造多个独立的解析结果。
    unique = {}
    for name, url in servers.items():
        unique.setdefault(url, name)
    return {name: url for url, name in unique.items()}


class DNSService:
    """DNS 服务"""

    def __init__(
        self,
        doh_servers: dict[str, str],
        ns_doh_servers: dict[str, str] | None = None,
        cache_size: int = 1024,
        cache_ttl: int = 60,
        ns_cache_size: int = 512,
        ns_cache_ttl: int = 300,
        max_concurrency: int = 20,
        conn_limit: int = 30,
        conn_limit_per_host: int = 10,
        timeout_total: int = 10,
        timeout_connect: int = 3,
    ):
        self.doh_servers = doh_servers
        self.ns_doh_servers = ns_doh_servers or doh_servers
        self._address_servers = _distinct_servers(self.doh_servers)
        self._nameservers = _distinct_servers(self.ns_doh_servers)
        self.session: aiohttp.ClientSession | None = None
        self._a_cache = TTLCache(cache_size, cache_ttl)
        self._a_evidence_cache = TTLCache(cache_size, cache_ttl)
        self._ns_cache = TTLCache(ns_cache_size, ns_cache_ttl)
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._conn_limit = conn_limit
        self._conn_limit_per_host = conn_limit_per_host
        self._timeout_total = timeout_total
        self._timeout_connect = timeout_connect
        self._queries = SingleFlight("dns.lookup")

    async def start(self):
        """启动 DNS 服务，初始化共享 Session"""
        if not self.session or self.session.closed:
            connector = aiohttp.TCPConnector(
                limit=self._conn_limit,
                limit_per_host=self._conn_limit_per_host,
                ttl_dns_cache=300,
                use_dns_cache=True,
            )
            self.session = aiohttp.ClientSession(
                connector=connector,
                timeout=aiohttp.ClientTimeout(
                    total=self._timeout_total, connect=self._timeout_connect
                ),
            )
            logger.info("DNS 服务已启动，Session 已初始化")

    async def close(self):
        """关闭 DNS 服务"""
        await self._queries.close()
        if self.session and not self.session.closed:
            await self.session.close()
            logger.info("DNS 服务已关闭，Session 已释放")

    async def query_a_record(
        self, domain: str, use_edns_china: bool = True
    ) -> list[str]:
        key = (domain, use_edns_china)
        cached = self._a_cache.get(key)
        if cached is not None:
            METRICS.inc("dns.cache.a.hit")
            return list(cached)
        records = await self._queries.run(
            ("a", *key),
            lambda: self._first_answer(domain, dns.rdatatype.A, use_edns_china),
        )
        return list(records)

    async def query_ns_records(self, domain: str) -> list[str]:
        cached = self._ns_cache.get(domain)
        if cached is not None:
            METRICS.inc("dns.cache.ns.hit")
            return list(cached)
        records = await self._queries.run(
            ("ns", domain),
            lambda: self._first_answer(domain, dns.rdatatype.NS, False),
        )
        return list(records)

    async def query_a_record_evidence(
        self, domain: str, use_edns_china: bool = True
    ) -> dict[str, list[str]]:
        key = (domain, use_edns_china)
        result = self._a_evidence_cache.get(key)
        if result is None:
            result = await self._queries.run(
                ("evidence", *key),
                lambda: self._query_a_record_evidence(domain, use_edns_china),
            )
        else:
            METRICS.inc("dns.cache.a_evidence.hit")
        return {name: list(ips) for name, ips in result.items()}

    async def classify_domain_resolution(self, domain: str) -> Resolution:
        return await self._queries.run(
            ("rcode", domain), lambda: self._classify_domain_resolution(domain)
        )

    async def _first_answer(
        self, domain: str, record_type: int, use_edns_china: bool
    ) -> list[str]:
        is_ns = record_type == dns.rdatatype.NS
        kind = "ns" if is_ns else "a"
        servers = self._nameservers if is_ns else self._address_servers
        METRICS.inc(f"dns.cache.{kind}.miss")
        start = time.perf_counter()
        tasks = []
        records = []
        received_reply = definitive = False
        try:
            await self.start()
            query = self._build_dns_query(domain, use_edns_china, record_type)
            tasks = [
                asyncio.create_task(self._exchange(url, query))
                for url in servers.values()
            ]
            for future in asyncio.as_completed(tasks):
                answer = await future
                if answer is None:
                    continue
                received_reply = True
                if answer.rcode == dns.rcode.SERVFAIL:
                    continue
                definitive = True
                if answer.records:
                    records = answer.records
                    break
            if is_ns and not records:
                fallback = await self._system_answer(domain, dns.rdatatype.NS)
                if fallback:
                    received_reply = definitive = True
                    records = fallback.records
            if not received_reply:
                raise DNSUnavailable("没有收到有效的 DNS 响应")
            if not definitive:
                raise DNSResolutionFailed("解析器返回 SERVFAIL")
            if records:
                if is_ns:
                    self._ns_cache.set(domain, records)
                else:
                    self._a_cache.set((domain, use_edns_china), records)
            return records
        except (
            dns.exception.DNSException,
            ValueError,
            OSError,
            aiohttp.ClientError,
        ) as error:
            logger.warning(
                "DNS 查询失败，domain_ref={}，error_type={}",
                log_reference(domain),
                type(error).__name__,
            )
            raise DNSUnavailable("DNS 查询不可用") from error
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            METRICS.record_request(
                f"dns.query_{kind}",
                (time.perf_counter() - start) * 1000,
                success=bool(records),
            )

    async def _query_a_record_evidence(
        self, domain: str, use_edns_china: bool = True
    ) -> dict[str, list[str]]:
        METRICS.inc("dns.cache.a_evidence.miss")
        start = time.perf_counter()
        evidence = {}
        try:
            await self.start()
            query = self._build_dns_query(domain, use_edns_china)
            responses = await asyncio.gather(
                *(self._exchange(url, query) for url in self._address_servers.values())
            )
            # An empty list means a DNS reply without usable addresses.
            # An absent key means the resolver could not be reached or trusted.
            evidence = {
                name: response.records
                for name, response in zip(self._address_servers, responses)
                if response is not None
            }
            # 暂时不可用的解析器下次必须重新查询，避免缓存不完整的证据。
            if (
                evidence
                and len(evidence) == len(self._address_servers)
                and all(evidence.values())
            ):
                self._a_evidence_cache.set((domain, use_edns_china), evidence)
            return evidence
        except (
            dns.exception.DNSException,
            ValueError,
            OSError,
            aiohttp.ClientError,
        ) as error:
            logger.warning(
                "DNS 证据查询失败，domain_ref={}，error_type={}",
                log_reference(domain),
                type(error).__name__,
            )
            return {}
        finally:
            METRICS.record_request(
                "dns.query_a_evidence",
                (time.perf_counter() - start) * 1000,
                success=any(evidence.values()),
            )

    async def _classify_domain_resolution(self, domain: str) -> Resolution:
        # 状态查询不带 ECS，不能复用普通 A 查询的空结果来确认 NXDOMAIN。
        await self.start()
        try:
            query = self._build_dns_query(domain, False)
        except (ValueError, dns.exception.DNSException) as error:
            raise RuntimeError("无法构造 DNS 状态查询") from error
        answers = await asyncio.gather(
            *(self._exchange(url, query) for url in self._address_servers.values()),
            self._system_answer(domain, dns.rdatatype.A),
        )
        nxdomain = empty = servfail = 0
        for answer in answers:
            if not answer:
                continue
            if answer.rcode == dns.rcode.NOERROR:
                if answer.records or answer.has_alias:
                    return "exists"
                empty += 1
            elif answer.rcode == dns.rcode.NXDOMAIN:
                nxdomain += 1
            elif answer.rcode == dns.rcode.SERVFAIL:
                servfail += 1
        if nxdomain >= 2:
            return "nxdomain"
        if empty >= 2:
            return "empty"
        # A single negative response falls short only because the other
        # resolvers were unavailable. Do not charge the domain for that.
        if not servfail and nxdomain + empty < 2:
            raise DNSUnavailable("DNS 状态查询缺少独立响应")
        return "unknown"

    async def _system_answer(self, domain: str, record_type: int) -> _Answer | None:
        """使用可取消的系统解析器，和 DoH 共用并发上限。"""
        try:
            async with self._semaphore:
                resolver = dns.asyncresolver.Resolver()
                resolver.timeout = 3
                resolver.lifetime = 6
                answer = await resolver.resolve(
                    domain, record_type, raise_on_no_answer=False
                )
                return _Answer(dns.rcode.NOERROR, self._records(answer, record_type))
        except dns.resolver.NXDOMAIN:
            return _Answer(dns.rcode.NXDOMAIN, [])
        except (dns.exception.DNSException, ValueError, OSError) as error:
            logger.debug("系统 DNS 查询失败，error_type={}", type(error).__name__)
            return None

    @staticmethod
    def _build_dns_query(
        domain: str, use_edns_china: bool = True, record_type: int = dns.rdatatype.A
    ) -> _Query:
        message = dns.message.make_query(domain, record_type)
        if use_edns_china:
            message.use_edns(
                payload=4096, options=[dns.edns.ECSOption("219.0.0.0", 24, 0)]
            )
        encoded = (
            base64.urlsafe_b64encode(message.to_wire()).decode("ascii").rstrip("=")
        )
        return _Query(message, encoded)

    async def _exchange(self, url: str, query: _Query) -> _Answer | None:
        """空答案和 NXDOMAIN 是有效响应。仅对传输异常或无效响应重试。"""
        for attempt in range(2):
            try:
                async with (
                    self._semaphore,
                    self.session.get(
                        url, params={"dns": query.encoded}, headers=_DOH_HEADERS
                    ) as response,
                ):
                    if response.status == 200:
                        data = await self._read_dns_response(response)
                        return self._parse_answer(query.message, data)
            except (
                dns.exception.DNSException,
                ValueError,
                OSError,
                aiohttp.ClientError,
            ) as error:
                logger.debug("DoH 查询失败，error_type={}", type(error).__name__)
            if attempt == 0:
                await asyncio.sleep(0.5)
        return None

    @staticmethod
    def _records(rrset, record_type: int) -> list[str]:
        if record_type == dns.rdatatype.NS:
            return list(
                dict.fromkeys(str(item.target).rstrip(".").lower() for item in rrset)
            )
        return list(dict.fromkeys(item.address for item in rrset))

    @classmethod
    def _parse_answer(cls, query: dns.message.QueryMessage, data: bytes) -> _Answer:
        response = dns.message.from_wire(data)
        if not query.is_response(response) or response.flags & dns.flags.TC:
            raise ValueError("DNS 响应与查询不符或已截断")
        code = response.rcode()
        # SERVFAIL is a response about this query, unlike an HTTP failure,
        # timeout or malformed packet. Never accept records from an error.
        if code == dns.rcode.SERVFAIL:
            return _Answer(code, [])
        if code not in (dns.rcode.NOERROR, dns.rcode.NXDOMAIN):
            raise ValueError("解析器返回错误")
        # 只使用问题对应的答案（含 CNAME 链），不得混入其他名称的地址。
        chain = response.resolve_chaining()
        if response.answer and not chain.answer and not chain.cnames:
            raise ValueError("DNS 响应没有当前问题的答案")
        records = cls._records(chain.answer or (), query.question[0].rdtype)
        return _Answer(code, records, bool(chain.cnames))

    @staticmethod
    async def _read_dns_response(response: aiohttp.ClientResponse) -> bytes:
        data = bytearray()
        async for chunk in response.content.iter_chunked(8192):
            if len(data) + len(chunk) > MAX_DNS_RESPONSE_BYTES:
                raise ValueError("DoH 响应超过 DNS 消息大小上限")
            data.extend(chunk)
        return bytes(data)
