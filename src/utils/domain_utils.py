"""
域名处理工具
"""

import ipaddress
import re
from urllib.parse import urlparse

from publicsuffixlist import PublicSuffixList

_PSL = PublicSuffixList(accept_unknown=False)


def extract_domain(url_or_domain: str) -> str | None:
    """从URL或域名中提取域名"""
    if not isinstance(url_or_domain, str):
        return None
    domain = url_or_domain.strip().lower()

    # 移除协议前缀
    if domain.startswith(("http://", "https://", "ftp://", "ftps://")):
        try:
            parsed = urlparse(domain)
            domain = parsed.hostname or parsed.netloc
        except ValueError:
            return None
    elif "://" in domain:
        domain = domain.split("://", 1)[1].split("/", 1)[0]

    # 移除端口号、路径、查询参数和锚点
    for separator in ":/?#":
        domain = domain.partition(separator)[0]
    domain = domain.strip(" \t\n\r\f\v.,;")

    # Telegram accepts Unicode domains. Convert them to the ASCII form used
    # by DNS and rule providers before validation.
    try:
        domain = domain.encode("idna").decode("ascii")
    except UnicodeError:
        return None

    if not is_valid_domain(domain):
        return None

    # www can itself be the registrable label, as in www.co.uk or www.ck.
    if domain.startswith("www."):
        registrable = extract_second_level_domain(domain)
        if registrable and domain != registrable:
            domain = domain[4:]
    return domain


def extract_second_level_domain(domain: str) -> str | None:
    """提取二级域名 - 使用公共后缀规则"""
    if not isinstance(domain, str):
        return None
    domain = domain.strip().lower()

    if not is_valid_domain(domain):
        return None

    registrable = _PSL.privatesuffix(domain)
    public_suffix = _PSL.publicsuffix(domain)
    if not registrable or not public_suffix or registrable == public_suffix:
        return None
    return registrable


def is_valid_domain(domain: str) -> bool:
    """验证域名格式是否正确"""
    if not domain:
        return False

    domain = domain.rstrip(".")

    # 规则文件只接受可注册域名，不接受单标签主机名或 IP 地址。
    if len(domain) > 253 or "." not in domain:
        return False

    try:
        ipaddress.ip_address(domain)
        return False
    except ValueError:
        pass

    # 域名正则表达式
    pattern = r"^(?:[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)*[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$"

    return bool(re.match(pattern, domain))


def extract_second_level_domain_for_rules(url_or_domain: str) -> str | None:
    """专门用于规则添加的二级域名提取"""
    domain = extract_domain(url_or_domain)
    if not domain or domain.endswith(".cn"):
        return None
    return extract_second_level_domain(domain)


def is_cn_domain(domain: str) -> bool:
    """检查是否为.cn域名"""
    return isinstance(domain, str) and domain.lower().endswith(".cn")


def normalize_domain(domain: str) -> str | None:
    """标准化域名"""
    extracted = extract_domain(domain)
    if not extracted:
        return None

    return extracted.lower().strip()
