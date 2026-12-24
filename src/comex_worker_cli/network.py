"""Approved network policy: fixed endpoint, CA, HTTP/1.1, no redirects, no replay."""

from __future__ import annotations

import re
import socket
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .config import InstanceConfig, NetworkConfig
from .errors import ErrorCode, WorkerError
from .limits import FIXED_GATEWAY_REALM, FIXED_HOST, FIXED_SERVER_URL, FIXED_TASK_TYPE, NETWORK_TIMEOUT_SECONDS
from .system import System

PREFLIGHT_PATH = f"/tasks/poll/batch/{FIXED_TASK_TYPE}"
APPROVED_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "comex-worker-cli/0.1.0",
}


def _extract_realm(header_value: str | None) -> str | None:
    if not header_value:
        return None
    match = re.search(r"realm\s*=\s*\"?([^\",]+)\"?", header_value, re.IGNORECASE)
    return match.group(1).strip() if match else None


def _looks_html(response: httpx.Response) -> bool:
    content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type in {"text/html", "application/xhtml+xml"}:
        return True
    try:
        body = response.content[:512]
    except Exception:
        return False
    if not body:
        return False
    stripped = body.lstrip()
    return stripped.startswith(b"<") and (b"<html" in stripped.lower() or b"<!doctype" in stripped.lower() or b"<head" in stripped.lower())


def _exception_chain(exc: BaseException):
    seen = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def classify_client_exception(exc: BaseException) -> tuple[ErrorCode, str]:
    text_parts: list[str] = []
    for item in _exception_chain(exc):
        text_parts.append(f"{type(item).__name__} {item}")
        if isinstance(item, ssl.SSLError):
            return ErrorCode.NETWORK_TLS, "TLS verification failed."
        if isinstance(item, socket.gaierror):
            return ErrorCode.NETWORK_DNS, "DNS lookup failed."
    text = " ".join(text_parts).lower()
    if isinstance(exc, httpx.TimeoutException) or "timeout" in text or "timed out" in text:
        return ErrorCode.NETWORK_TIMEOUT, "Network request timed out."
    if "certificate" in text or "ssl" in text or "tls" in text:
        return ErrorCode.NETWORK_TLS, "TLS verification failed."
    if "getaddrinfo" in text or "name or service not known" in text or "nodename nor servname" in text:
        return ErrorCode.NETWORK_DNS, "DNS lookup failed."
    if "proxy" in text:
        return ErrorCode.NETWORK_PROXY, "Proxy connection failed or rejected the request."
    if isinstance(exc, httpx.ConnectError):
        return ErrorCode.NETWORK_CONNECT, "Could not connect to the approved gateway."
    return ErrorCode.NETWORK_UNEXPECTED, "Network request failed before a gateway response."


@dataclass(frozen=True)
class NetworkObservation:
    ok: bool
    code: str | None
    category: str
    message: str
    status: int | None = None
    http_version: str | None = None
    realm_match: bool | None = None
    duration_ms: int = 0
    retried: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "category": self.category,
            "status": self.status,
            "http_version": self.http_version,
            "realm_match": self.realm_match,
            "duration_ms": self.duration_ms,
            "retried": self.retried,
        }


_TRANSPORT_CATEGORIES = {
    ErrorCode.NETWORK_DNS: "dns_failure",
    ErrorCode.NETWORK_CONNECT: "connect_failure",
    ErrorCode.NETWORK_PROXY: "proxy_auth",
    ErrorCode.NETWORK_TLS: "tls_failure",
    ErrorCode.NETWORK_TIMEOUT: "timeout",
    ErrorCode.NETWORK_REDIRECT: "redirect",
    ErrorCode.NETWORK_HTML_BLOCK: "html_block_page",
    ErrorCode.NETWORK_RATE_LIMITED: "rate_limited",
    ErrorCode.NETWORK_SERVER_ERROR: "server_error",
    ErrorCode.NETWORK_BAD_ROUTE: "wrong_route_or_method",
    ErrorCode.NETWORK_BAD_VERSION: "http_version",
    ErrorCode.NETWORK_REALM: "unexpected_realm",
    ErrorCode.NETWORK_UNEXPECTED: "unexpected_failure",
}


def _fail_observation(code: ErrorCode, category: str, message: str, elapsed_ms: int, **extra: Any) -> NetworkObservation:
    return NetworkObservation(False, code.value, category, message, duration_ms=elapsed_ms, **extra)


def classify_response(response: httpx.Response, *, elapsed_ms: int, expected_status: int = 401) -> NetworkObservation:
    status = response.status_code
    version = response.http_version
    if 300 <= status <= 399:
        return _fail_observation(ErrorCode.NETWORK_REDIRECT, "redirect", "Gateway returned a redirect; redirects are blocked.", elapsed_ms, status=status, http_version=version)
    if _looks_html(response):
        return _fail_observation(ErrorCode.NETWORK_HTML_BLOCK, "html_block_page", "An HTML interception or browser challenge page was returned.", elapsed_ms, status=status, http_version=version)
    if version != "HTTP/1.1":
        return _fail_observation(ErrorCode.NETWORK_BAD_VERSION, "http_version", "Gateway response was not HTTP/1.1.", elapsed_ms, status=status, http_version=version)
    if status == 407:
        return _fail_observation(ErrorCode.NETWORK_PROXY, "proxy_auth", "Forwarding proxy rejected authentication (407).", elapsed_ms, status=status, http_version=version)
    if status == 429:
        return _fail_observation(ErrorCode.NETWORK_RATE_LIMITED, "rate_limited", "Gateway returned HTTP 429.", elapsed_ms, status=status, http_version=version)
    if 500 <= status <= 599:
        return _fail_observation(ErrorCode.NETWORK_SERVER_ERROR, "server_error", f"Gateway returned HTTP {status}.", elapsed_ms, status=status, http_version=version)
    if status in (404, 405):
        return _fail_observation(ErrorCode.NETWORK_BAD_ROUTE, "wrong_route_or_method", f"Gateway returned HTTP {status} for the fixed route/method.", elapsed_ms, status=status, http_version=version)
    if expected_status == 401:
        if status != 401:
            return _fail_observation(ErrorCode.NETWORK_UNEXPECTED, "unexpected_status", f"Expected anonymous 401, got HTTP {status}.", elapsed_ms, status=status, http_version=version)
        realm = _extract_realm(response.headers.get("www-authenticate"))
        realm_match = realm == FIXED_GATEWAY_REALM
        if not realm_match:
            return _fail_observation(ErrorCode.NETWORK_REALM, "unexpected_realm", "Gateway authentication realm did not match the approved realm.", elapsed_ms, status=status, http_version=version, realm_match=False)
        return NetworkObservation(True, None, "ok", "Anonymous HTTP/1.1 401 with approved realm.", status=status, http_version=version, realm_match=True, duration_ms=elapsed_ms, retried=False)
    return _fail_observation(ErrorCode.NETWORK_UNEXPECTED, "unexpected_status", f"Unexpected HTTP status {status}.", elapsed_ms, status=status, http_version=version)


class NetworkPolicy:
    """One policy object shared by the CLI and the service child runtime."""

    def __init__(self, *, mode: str, proxy_url: str | None, ca_bundle: Path, base_url: str = FIXED_SERVER_URL) -> None:
        self.mode = mode
        self.proxy_url = proxy_url
        self.ca_bundle = Path(ca_bundle)
        self.base_url = base_url.rstrip("/")

    @classmethod
    def from_config(cls, config: InstanceConfig, system: System | None = None) -> "NetworkPolicy":
        return cls(
            mode=config.network.mode,
            proxy_url=config.network.proxy_url,
            ca_bundle=Path(config.ca_bundle),
        )

    @classmethod
    def from_env(cls, env: dict[str, str], ca_bundle: str) -> "NetworkPolicy":
        mode = env.get("COMEX_WORKER_NETWORK_MODE", "system")
        proxy = env.get("COMEX_WORKER_NETWORK_PROXY") or None
        return cls(mode=mode, proxy_url=proxy, ca_bundle=Path(ca_bundle))

    def validate(self) -> None:
        if self.base_url != FIXED_SERVER_URL:
            raise WorkerError(ErrorCode.INVALID_INPUT, "Only the fixed worker gateway URL is allowed.")
        if self.mode not in {"system", "explicit", "none"}:
            raise WorkerError(ErrorCode.INVALID_INPUT, "Unsupported network mode.")
        if not self.ca_bundle.is_file():
            raise WorkerError(ErrorCode.CA_BUNDLE_MISSING, "Approved CA bundle is missing or unreadable.")
        if self.mode == "explicit":
            if not self.proxy_url:
                raise WorkerError(ErrorCode.INVALID_INPUT, "Explicit proxy mode requires a proxy URL.")
            parsed = urlsplit(self.proxy_url)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise WorkerError(ErrorCode.INVALID_INPUT, "Proxy URL must be an http(s) URL without embedded credentials.")
        if not self.proxy_url and self.mode != "system":
            self.proxy_url = None

    def resolve_proxy(self, system: System) -> str | None:
        if self.mode == "none":
            return None
        if self.mode == "explicit":
            proxy = self.proxy_url
        elif self.mode == "system":
            proxies = system.get_proxies() or {}
            lowered = {str(k).lower(): str(v) for k, v in proxies.items() if v}
            no_proxy = lowered.get("no_proxy", "")
            for entry in [e.strip() for e in no_proxy.split(",") if e.strip()]:
                if entry == "*" or FIXED_HOST == entry.lstrip(".") or FIXED_HOST.endswith("." + entry.lstrip(".")):
                    return None
            proxy = lowered.get("https") or lowered.get("all") or lowered.get("http")
        else:
            raise WorkerError(ErrorCode.INVALID_INPUT, "Unsupported network mode.")
        if not proxy:
            return None
        parsed = urlsplit(proxy)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
            raise WorkerError(ErrorCode.INVALID_INPUT, "Proxy URL must be an http(s) URL without embedded credentials.")
        return proxy

    def create_client(
        self,
        *,
        system: System | None = None,
        transport: httpx.BaseTransport | None = None,
        timeout: float = NETWORK_TIMEOUT_SECONDS,
        read_timeout: float | None = None,
    ) -> httpx.Client:
        self.validate()
        if transport is None:
            proxy = self.resolve_proxy(system) if system is not None else (self.proxy_url if self.mode == "explicit" else None)
            try:
                ssl_context = ssl.create_default_context(cafile=str(self.ca_bundle))
            except (ssl.SSLError, OSError, ValueError):
                raise WorkerError(ErrorCode.CA_BUNDLE_MISSING, "Approved CA bundle is not a valid PEM certificate bundle.") from None
            ssl_context.check_hostname = True
            ssl_context.verify_mode = ssl.CERT_REQUIRED
            transport = httpx.HTTPTransport(
                verify=ssl_context,
                http2=False,
                http1=True,
                retries=0,
                trust_env=False,
                proxy=proxy,
                limits=httpx.Limits(max_connections=4, max_keepalive_connections=2, keepalive_expiry=30.0),
            )
        return httpx.Client(
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            http2=False,
            http1=True,
            timeout=httpx.Timeout(
                timeout=read_timeout if read_timeout is not None else timeout,
                connect=min(5.0, timeout),
                write=min(10.0, timeout),
                pool=min(5.0, timeout),
            ),
            headers={},
        )


def probe_preflight(
    client: httpx.Client,
    *,
    policy: NetworkPolicy | None = None,
    timeout: float = NETWORK_TIMEOUT_SECONDS,
    transport_for_tests: httpx.BaseTransport | None = None,
    clock=time.monotonic,
) -> NetworkObservation:
    base = policy.base_url if policy is not None else FIXED_SERVER_URL
    url = f"{base}{PREFLIGHT_PATH}"
    started = clock()
    try:
        response = client.get(
            url,
            params={"count": 1, "timeout": 100},
            headers=dict(APPROVED_HEADERS),
            timeout=httpx.Timeout(timeout, connect=min(5.0, timeout)),
        )
    except Exception as exc:
        elapsed = int((clock() - started) * 1000)
        code, message = classify_client_exception(exc)
        return _fail_observation(code, _TRANSPORT_CATEGORIES.get(code, "unexpected_failure"), message, elapsed)
    elapsed = int((clock() - started) * 1000)
    return classify_response(response, elapsed_ms=elapsed)


def ensure_preflight(observation: NetworkObservation) -> None:
    if observation.ok:
        return
    code = ErrorCode(observation.code) if observation.code else ErrorCode.PREFLIGHT_FAILED
    raise WorkerError(code, observation.message, details=observation.to_dict())
