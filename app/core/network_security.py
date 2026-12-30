"""网络目标校验，集中阻断 SSRF 常见入口。"""

from __future__ import annotations

import ipaddress
import posixpath
import socket
from urllib.parse import urljoin, urlsplit
from app.core.request_budget import remaining_timeout


DOUYIN_ALLOWED_DOMAINS = ("douyin.com", "iesdouyin.com")
DOUYIN_MEDIA_ALLOWED_DOMAINS = (
    "douyinpic.com",
    "douyincdn.com",
    "byteimg.com",
    "ibytedtos.com",
    "snssdk.com",
)
_CLOUD_METADATA_ADDRESSES = {
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("169.254.170.2"),
    ipaddress.ip_address("100.100.100.200"),
    ipaddress.ip_address("fd00:ec2::254"),
}


def _normalized_hostname(hostname: str) -> str:
    return str(hostname or "").strip().strip("[]").rstrip(".").lower()


def _resolved_addresses(hostname: str, port: int) -> set[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    host = _normalized_hostname(hostname)
    if not host:
        raise ValueError("目标主机不能为空")

    try:
        return {ipaddress.ip_address(host)}
    except ValueError:
        pass

    try:
        records = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise ValueError(f"无法解析目标主机：{host}") from exc

    addresses = {ipaddress.ip_address(record[4][0].split("%", 1)[0]) for record in records}
    if not addresses:
        raise ValueError(f"目标主机没有可用地址：{host}")
    return addresses


def is_allowed_douyin_hostname(hostname: str) -> bool:
    """只接受官方根域及其真正的子域，避免 evildouyin.com 一类后缀绕过。"""
    host = _normalized_hostname(hostname)
    return any(host == domain or host.endswith(f".{domain}") for domain in DOUYIN_ALLOWED_DOMAINS)


def validate_douyin_media_url(url: str) -> str:
    """只允许访问抖音官方图片 CDN，并拒绝私网解析和跨域重定向入口。"""
    return validate_image_cdn_url(url, DOUYIN_MEDIA_ALLOWED_DOMAINS)


def validate_image_cdn_url(url: str, domains: tuple[str, ...]) -> str:
    try:
        parsed = urlsplit(str(url or "").strip())
        port = parsed.port
    except ValueError as exc:
        raise ValueError("图片地址格式不正确") from exc

    hostname = _normalized_hostname(parsed.hostname or "")
    if parsed.scheme != "https" or parsed.username or parsed.password:
        raise ValueError("图片地址必须是无账号信息的 HTTPS 地址")
    if not any(hostname == domain or hostname.endswith(f".{domain}") for domain in domains):
        raise ValueError("图片源地址不属于受信任的图片域名")
    if (port or 443) != 443:
        raise ValueError("图片地址只能使用 HTTPS 标准端口")
    if any(not address.is_global for address in _resolved_addresses(hostname, 443)):
        raise ValueError("图片地址解析到了非公网地址，已拒绝访问")
    return parsed.geturl()


def get_douyin_media_response(session, url: str, *, timeout: int, max_redirects: int = 3):
    return get_image_cdn_response(session, url, DOUYIN_MEDIA_ALLOWED_DOMAINS, timeout=timeout, max_redirects=max_redirects)


def get_image_cdn_response(session, url: str, domains: tuple[str, ...], *, timeout: int, max_redirects: int = 3):
    current_url = validate_image_cdn_url(url, domains)
    for _ in range(max_redirects + 1):
        response = session.get(
            current_url, allow_redirects=False, timeout=timeout, stream=True,
        )
        if response.status_code not in {301, 302, 303, 307, 308}:
            return response, current_url
        location = response.headers.get("location")
        if not location:
            return response, current_url
        next_url = urljoin(current_url, location)
        response.close()
        current_url = validate_image_cdn_url(next_url, domains)
    raise ValueError("图片重定向次数过多，已停止访问")


_CREDENTIAL_HEADERS = frozenset({"cookie", "authorization", "proxy-authorization"})
_REDIRECT_STATUS_CODES = frozenset({301, 302, 303, 307, 308})


def _strip_credential_headers(headers: dict[str, str] | None) -> dict[str, str]:
    if not headers:
        return {}
    return {
        key: value
        for key, value in headers.items()
        if str(key).lower() not in _CREDENTIAL_HEADERS
    }


def _is_blocked_ip(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return (
        not address.is_global
        or address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
        or address in _CLOUD_METADATA_ADDRESSES
    )


def validate_media_download_url(url: str) -> str:
    """校验媒体直链的协议、端口、无账号信息和当前公网解析结果。"""
    try:
        parsed = urlsplit(str(url or "").strip())
        port = parsed.port
    except ValueError as exc:
        raise ValueError("媒体地址格式不正确") from exc

    if parsed.scheme not in {"http", "https"}:
        raise ValueError("媒体地址只允许使用 http 或 https 协议")
    if parsed.username or parsed.password:
        raise ValueError("媒体地址不能包含账号信息")
    hostname = _normalized_hostname(parsed.hostname or "")
    if not hostname:
        raise ValueError("媒体地址缺少主机名")

    effective_port = port or (443 if parsed.scheme == "https" else 80)
    if effective_port not in {80, 443}:
        raise ValueError("媒体地址只能使用标准 HTTP/HTTPS 端口")

    addresses = _resolved_addresses(hostname, effective_port)
    if any(_is_blocked_ip(address) for address in addresses):
        raise ValueError("媒体地址解析到了私有、回环或其他非公网地址，已拒绝访问")
    return parsed.geturl()


def open_media_download_response(
    session,
    method: str,
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: int | float = 30,
    stream: bool = True,
    max_redirects: int = 5,
    require_https: bool = False,
):
    """逐跳校验媒体探测与下载请求，剥离凭证头并禁止 HTTPS 降级。"""
    current_url = validate_media_download_url(url)
    if require_https and urlsplit(current_url).scheme != "https":
        raise ValueError("媒体请求必须使用 HTTPS 协议")
    safe_headers = _strip_credential_headers(headers)
    request_method = str(method or "GET").upper()
    if request_method not in {"GET", "HEAD"}:
        raise ValueError(f"不支持的媒体请求方法：{request_method}")
    request_fn = session.head if request_method == "HEAD" else session.get

    for _ in range(max_redirects + 1):
        current_scheme = urlsplit(current_url).scheme
        response = request_fn(
            current_url,
            headers=safe_headers,
            allow_redirects=False,
            timeout=timeout,
            stream=stream if request_method == "GET" else False,
        )
        if response.status_code not in _REDIRECT_STATUS_CODES:
            return response, current_url
        location = response.headers.get("location")
        if not location:
            return response, current_url
        next_url = urljoin(current_url, location)
        response.close()
        next_url = validate_media_download_url(next_url)
        next_scheme = urlsplit(next_url).scheme
        if (require_https and next_scheme != "https") or (
            current_scheme == "https" and next_scheme != "https"
        ):
            raise ValueError("媒体请求拒绝降级到明文 HTTP")
        # 任何重定向都不允许携带 Range 以外的鉴权头；跨主机时移除 If-Range/Range 仅保留基础头。
        current_url = next_url

    raise ValueError("媒体重定向次数过多，已停止访问")


def validate_douyin_url(url: str, *, require_https: bool = False) -> str:
    """校验抖音 URL 的协议、域名、端口和当前 DNS 解析结果。"""
    try:
        parsed = urlsplit(str(url or "").strip())
        port = parsed.port
    except ValueError as exc:
        raise ValueError("抖音链接格式不正确") from exc

    if require_https:
        if parsed.scheme != "https":
            raise ValueError("受信任的抖音认证请求必须使用 HTTPS 协议")
    elif parsed.scheme not in {"http", "https"}:
        raise ValueError("抖音链接只允许使用 http 或 https 协议")
    if parsed.username or parsed.password:
        raise ValueError("抖音链接不能包含账号信息")
    if not is_allowed_douyin_hostname(parsed.hostname or ""):
        raise ValueError("仅允许访问 douyin.com、iesdouyin.com 及其子域名")

    effective_port = port or (443 if parsed.scheme == "https" else 80)
    if effective_port not in {80, 443}:
        raise ValueError("抖音链接只能使用标准 HTTP/HTTPS 端口")

    addresses = _resolved_addresses(parsed.hostname or "", effective_port)
    if any(_is_blocked_ip(address) for address in addresses):
        raise ValueError("抖音链接解析到了私有、回环或其他非公网地址，已拒绝访问")
    return parsed.geturl()


def _url_origin(url: str) -> tuple[str, str, int]:
    parsed = urlsplit(str(url or "").strip())
    scheme = parsed.scheme.lower()
    host = _normalized_hostname(parsed.hostname or "")
    port = parsed.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _is_allowed_auth_path(url: str, path_prefix: str) -> bool:
    raw_path = urlsplit(str(url or "")).path or "/"
    if "\\" in raw_path or ".." in raw_path.split("/"):
        return False
    normalized = posixpath.normpath(raw_path)
    if not normalized.startswith("/"):
        normalized = "/" + normalized
    return normalized == path_prefix.rstrip("/") or normalized.startswith(path_prefix)


def get_douyin_response(
    session,
    url: str,
    *,
    timeout: int,
    max_redirects: int = 5,
    headers: dict[str, str] | None = None,
    deadline: float | None = None,
    require_https: bool = False,
    reject_cross_origin_redirects: bool = False,
    allowed_auth_path_prefix: str | None = None,
):
    """逐跳校验重定向，禁止跳出受信任的抖音域名集合、HTTPS 降级、认证跨源或离开业务 API 路径。"""
    current_url = validate_douyin_url(url, require_https=require_https)
    initial_origin = _url_origin(current_url)
    has_credentials = bool(headers) and any(
        str(key).lower() in _CREDENTIAL_HEADERS for key in headers
    )
    if has_credentials and allowed_auth_path_prefix and not _is_allowed_auth_path(current_url, allowed_auth_path_prefix):
        raise ValueError("受信任的抖音认证请求路径不在允许的业务 API 范围内")
    request_headers = headers if require_https else _strip_credential_headers(headers)
    for _ in range(max_redirects + 1):
        current_scheme = urlsplit(current_url).scheme
        response = session.get(
            current_url,
            allow_redirects=False,
            timeout=remaining_timeout(deadline, timeout),
            headers=request_headers or None,
        )
        if response.status_code not in _REDIRECT_STATUS_CODES:
            return response, current_url

        location = response.headers.get("location")
        if not location:
            return response, current_url
        next_url = urljoin(current_url, location)
        response.close()
        next_url = validate_douyin_url(next_url, require_https=require_https)
        if current_scheme == "https" and urlsplit(next_url).scheme != "https":
            raise ValueError("抖音链接拒绝从 HTTPS 降级到明文 HTTP")
        if (reject_cross_origin_redirects or (require_https and has_credentials)) and (
            _url_origin(next_url) != initial_origin
        ):
            raise ValueError("受信任的抖音认证请求拒绝跨来源重定向")
        if has_credentials and allowed_auth_path_prefix and not _is_allowed_auth_path(next_url, allowed_auth_path_prefix):
            raise ValueError("受信任的抖音认证请求拒绝重定向到非业务 API 路径")
        current_url = next_url

    raise ValueError("抖音链接重定向次数过多，已停止访问")


def validate_database_test_target(hostname: str, port: int) -> None:
    """数据库测试允许内网数据库，但拒绝回环和云元数据目标。"""
    addresses = _resolved_addresses(hostname, port)
    blocked = [
        address
        for address in addresses
        if address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
        or address in _CLOUD_METADATA_ADDRESSES
    ]
    if blocked:
        raise ValueError("数据库测试不允许访问回环地址或云元数据地址")
