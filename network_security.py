"""Bounded public HTTP transport; no proxies, redirects, or DNS re-resolution."""

import http.client
import ipaddress
import json
import logging
import re
import socket
import ssl
import threading
import time
from collections import OrderedDict, deque
from contextvars import ContextVar
from functools import wraps
from urllib.parse import urlsplit, urlunsplit

import requests

CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 10.0
REQUEST_TIMEOUT = 30.0
MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_API_BYTES = 256 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_IMAGE_SIDE = 10_000
_TASK_DEADLINE = ContextVar("public_fetch_deadline", default=None)


def network_budget(seconds=90.0):
    """Share a cooperative network deadline across an article and its images.

    This bounds subsequent I/O, not CPU work or the OS DNS resolver.
    """
    def decorate(function):
        @wraps(function)
        def wrapped(*args, **kwargs):
            deadline = time.monotonic() + seconds
            previous = _TASK_DEADLINE.get()
            token = _TASK_DEADLINE.set(min(deadline, previous) if previous is not None else deadline)
            try:
                return function(*args, **kwargs)
            finally:
                _TASK_DEADLINE.reset(token)
        return wrapped
    return decorate


class FetchRejected(ValueError):
    """The target or response violates the public-fetch policy."""


def public_url(url: str) -> str:
    """Validate URL syntax, without making a DNS request."""
    if not isinstance(url, str) or len(url) > 8192:
        raise FetchRejected("URL 无效或过长")
    if any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
        raise FetchRejected("URL 包含不允许的字符")
    try:
        parsed = urlsplit(url)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
            raise ValueError
        if parsed.username is not None or parsed.password is not None:
            raise ValueError
        host = parsed.hostname.encode("idna").decode("ascii").lower()
        port = parsed.port
        if "%" in host or port not in (None, 80 if parsed.scheme == "http" else 443):
            raise ValueError
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            # DNS answers are checked immediately before the socket is opened.
            pass
        else:
            _require_public_address(address)
    except (ValueError, UnicodeError) as exc:
        raise FetchRejected("只支持无认证信息、标准端口的公网 HTTP(S) URL") from exc
    authority = f"[{host}]" if ":" in host else host
    return urlunsplit((parsed.scheme.lower(), authority, parsed.path or "/", parsed.query, ""))


def _require_public_address(address):
    if (not address.is_global or address.is_multicast or address.is_unspecified
            or address.is_reserved or address.is_loopback or address.is_link_local
            or getattr(address, "ipv4_mapped", None) is not None
            or getattr(address, "sixtofour", None) is not None
            or getattr(address, "teredo", None) is not None):
        raise FetchRejected("拒绝非公网或地址转换目标")
    # Reject well-known NAT64 prefixes, including globally routable 64:ff9b::/96.
    if address.version == 6 and any(address in ipaddress.ip_network(prefix) for prefix in (
        "64:ff9b::/96", "64:ff9b:1::/48",
    )):
        raise FetchRejected("拒绝地址转换目标")


class _PinnedConnection(http.client.HTTPConnection):
    def __init__(self, host, port, endpoint, *, tls, timeout):
        super().__init__(host, port, timeout=timeout)
        self.endpoint = endpoint
        self.tls_context = ssl.create_default_context() if tls else None

    def connect(self):
        family, socktype, proto, _, sockaddr = self.endpoint
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(self.timeout)
            sock.connect(sockaddr)  # Exact validated sockaddr; never resolve host again.
            if self.tls_context is not None:
                sock = self.tls_context.wrap_socket(sock, server_hostname=self.host)
            self.sock = sock
        except BaseException:
            sock.close()
            raise


def _resolve_public_endpoints(host, port, deadline):
    endpoints = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not endpoints:
        raise FetchRejected("域名解析为空")
    # Clash-compatible DNS uses 198.18.0.0/15 as synthetic routing addresses.
    # Never connect to these addresses. Resolve over authenticated HTTPS instead.
    synthetic = ipaddress.ip_network("198.18.0.0/15")
    addresses = [ipaddress.ip_address(endpoint[4][0]) for endpoint in endpoints]
    if not all(address.version == 4 and address in synthetic for address in addresses):
        for address in addresses:
            _require_public_address(address)
        return endpoints

    resolved = []
    with requests.Session() as session:
        session.trust_env = False
        for record_type in (1, 28):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("安全域名解析超时")
            # This is a fixed trusted resolver endpoint, never a user URL.
            with session.get(
                "https://cloudflare-dns.com/dns-query",
                params={"name": host, "type": record_type},
                headers={"Accept": "application/dns-json", "Accept-Encoding": "identity"},
                timeout=(min(CONNECT_TIMEOUT, remaining), min(READ_TIMEOUT, remaining)),
                allow_redirects=False, stream=True,
            ) as response:
                if response.status_code != 200:
                    raise FetchRejected("安全域名解析失败")
                body = bytearray()
                for chunk in response.iter_content(8192):
                    if time.monotonic() >= deadline:
                        raise TimeoutError("安全域名解析超时")
                    body.extend(chunk)
                    if len(body) > 65536:
                        raise FetchRejected("安全域名解析响应过大")
                payload = json.loads(body)
            if payload.get("Status") != 0:
                raise FetchRejected("安全域名解析未返回有效记录")
            for answer in payload.get("Answer", []):
                if answer.get("type") not in (1, 28):
                    continue
                address = ipaddress.ip_address(answer["data"])
                _require_public_address(address)
                family = socket.AF_INET if address.version == 4 else socket.AF_INET6
                sockaddr = (str(address), port) if address.version == 4 else (str(address), port, 0, 0)
                resolved.append((family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr))
    if not resolved:
        raise FetchRejected("安全域名解析为空")
    return resolved


def bounded_request(url, *, method="GET", headers=None, max_bytes=MAX_API_BYTES,
                    timeout=REQUEST_TIMEOUT, data=None, files=None, json_body=None):
    """Return (body, content-type). Redirects and compressed responses fail closed.

    DNS resolution uses the OS resolver and has no portable hard deadline. After
    resolution, the selected validated IP is pinned for TCP and TLS; all DNS
    answers must be public. No environment proxy or netrc settings are consulted.
    """
    deadline = time.monotonic() + min(float(timeout), REQUEST_TIMEOUT)
    task_deadline = _TASK_DEADLINE.get()
    if task_deadline is not None:
        deadline = min(deadline, task_deadline)
    if time.monotonic() >= deadline:
        raise TimeoutError("文章抓取的网络时间预算已用尽")
    url = public_url(url)
    parsed = urlsplit(url)
    port = 443 if parsed.scheme == "https" else 80
    endpoints = _resolve_public_endpoints(parsed.hostname, port, deadline)

    def remaining(limit):
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("HTTP 请求超时")
        return min(limit, seconds)

    request_headers = dict(headers or {})
    request_headers["Accept-Encoding"] = "identity"
    # Prepare only: this builds JSON/multipart bodies, without sending requests.
    prepared = requests.Request(method, url, headers=request_headers, data=data,
                                files=files, json=json_body).prepare()
    connection = _PinnedConnection(parsed.hostname, port, endpoints[0],
                                   tls=parsed.scheme == "https",
                                   timeout=remaining(CONNECT_TIMEOUT))
    response = None
    timer = None
    try:
        connection.connect()
        # HTTPConnection may clear .sock for Connection: close responses; retain
        # the exact socket while HTTPResponse still owns its buffered reader.
        active_socket = connection.sock

        def abort_request():
            try:
                active_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

        timer = threading.Timer(remaining(REQUEST_TIMEOUT), abort_request)
        timer.daemon = True
        timer.start()
        active_socket.settimeout(remaining(READ_TIMEOUT))
        connection.request(method, prepared.path_url, body=prepared.body,
                           headers=dict(prepared.headers))
        active_socket.settimeout(remaining(READ_TIMEOUT))
        response = connection.getresponse()
        if 300 <= response.status < 400:
            raise FetchRejected("为防止 SSRF，不跟随 HTTP 重定向；请提供最终地址")
        if not 200 <= response.status < 300:
            raise FetchRejected(f"远端 HTTP 状态异常：{response.status}")
        if response.getheader("Content-Encoding", "identity").lower() not in ("", "identity"):
            raise FetchRejected("拒绝压缩响应，请提供支持 identity 编码的地址")
        declared = response.getheader("Content-Length")
        if declared is not None and (not declared.isdecimal() or int(declared) > max_bytes):
            raise FetchRejected("响应体超过大小限制或长度无效")
        content_type = response.getheader("Content-Type", "")
        if method == "GET":
            media_type = content_type.split(";", 1)[0].strip().lower()
            if max_bytes == MAX_HTML_BYTES and media_type not in ("text/html", "application/xhtml+xml"):
                raise FetchRejected("目标未返回 HTML")
            if max_bytes == MAX_IMAGE_BYTES and not media_type.startswith("image/"):
                raise FetchRejected("目标未返回图片")
        body = bytearray()
        while True:
            # read1 avoids unbounded inner read loops for slow/chunked senders.
            active_socket.settimeout(remaining(READ_TIMEOUT))
            chunk = response.read1(min(64 * 1024, max_bytes + 1 - len(body)))
            if not chunk:
                break
            body.extend(chunk)
            if len(body) > max_bytes:
                raise FetchRejected("下载超过大小限制")
        remaining(READ_TIMEOUT)
        return bytes(body), content_type
    finally:
        if timer is not None:
            timer.cancel()
        if response is not None:
            response.close()
        connection.close()


def bounded_json_request(url, **kwargs):
    body, _ = bounded_request(url, **kwargs)
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise FetchRejected("API 返回格式无效")
    return payload


class RedactingFormatter(logging.Formatter):
    def __init__(self, wrapped, secrets):
        super().__init__()
        self.wrapped = wrapped or logging.Formatter()
        self.secrets = tuple(value for value in secrets if value)

    def format(self, record):
        text = self.wrapped.format(record)
        for secret in self.secrets:
            text = text.replace(secret, "[REDACTED]")
        text = re.sub(r"(?i)(?:bot)?\d{5,}:[A-Za-z0-9_-]{20,}", "[BOT_TOKEN]", text)
        text = re.sub(r"(?i)((?:access_token|token|api[_-]?key|key|authorization|secret|password|cookie|session|signature)[\"']?\s*[:=]\s*[\"']?)[^\s&\"'<>]+",
                      r"\1[REDACTED]", text)
        text = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1[REDACTED]@", text)
        text = re.sub(r"(https?://[^\s?#]+)[?#][^\s]+", r"\1?[REDACTED]", text)
        return text


def install_log_redaction(secrets):
    # Format the complete output (including exception tracebacks), not just msg.
    for handler in logging.getLogger().handlers:
        handler.setFormatter(RedactingFormatter(handler.formatter, secrets))
    for name in ("httpx", "httpcore", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)


class PublicRateLimiter:
    """Single-process sliding windows; bounded state; no user allowlist."""
    def __init__(self, per_user=5, global_limit=30, window=60.0, max_users=10000):
        self.per_user = per_user
        self.global_limit = global_limit
        self.window = window
        self.max_users = max_users
        self.users = OrderedDict()
        self.global_events = deque()

    def allow(self, user_id):
        now = time.monotonic()
        cutoff = now - self.window
        while self.global_events and self.global_events[0] <= cutoff:
            self.global_events.popleft()
        while self.users and next(iter(self.users.values()))[-1] <= cutoff:
            self.users.popitem(last=False)
        events = self.users.get(user_id)
        if events is None:
            if len(self.users) >= self.max_users:
                return False
            events = deque()
        while events and events[0] <= cutoff:
            events.popleft()
        if len(events) >= self.per_user or len(self.global_events) >= self.global_limit:
            return False
        events.append(now)
        self.users[user_id] = events
        self.users.move_to_end(user_id)
        self.global_events.append(now)
        return True
