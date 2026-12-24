"""Hardened SDK transport and task runner patches used by the worker runtime."""

from __future__ import annotations

import json
import threading
import urllib.request
from typing import Any, Callable

import httpx
from six.moves.urllib.parse import urlencode

from .errors import ErrorCode
from .limits import FIXED_SERVER_URL
from .network import NetworkPolicy, classify_client_exception


class RuntimeProxySystem:
    """Minimal System surface needed for proxy resolution inside the worker."""

    def get_proxies(self) -> dict[str, str]:
        try:
            return {str(k): str(v) for k, v in urllib.request.getproxies().items()}
        except Exception:
            return {}


def _html_response(response: httpx.Response) -> bool:
    content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
    if content_type in {"text/html", "application/xhtml+xml"}:
        return True
    if response.status_code >= 300:
        try:
            body = response.content[:256].lstrip()
        except Exception:
            return False
        return body.startswith(b"<") and (b"<html" in body.lower() or b"<!doctype" in body.lower())
    return False


def classify_sdk_exception(exc: BaseException) -> tuple[str, str]:
    """Return (poll_outcome, event_category) without exposing raw text."""
    category = getattr(exc, "cwc_category", None)
    status = getattr(exc, "status", None)
    if category:
        if category in {"auth_failed"}:
            return "auth_failed", category
        if category in {"timeout"}:
            return "timeout", category
        if category in {"proxy_auth", "redirect", "html_block", "tls_failure", "dns_failure", "connect_failure", "bad_version", "protocol_error"}:
            return "network_error", category
        if category in {"rate_limited", "server_error", "bad_route", "http_error"}:
            return "http_error", category
        return "error", str(category)
    if status in (401, 403):
        return "auth_failed", "auth_failed"
    if status == 407:
        return "network_error", "proxy_auth"
    if status in (404, 405):
        return "http_error", "bad_route"
    if status == 429:
        return "http_error", "rate_limited"
    if isinstance(status, int) and 500 <= status <= 599:
        return "http_error", "server_error"
    if isinstance(status, int) and 300 <= status <= 399:
        return "network_error", "redirect"
    return "error", "sdk_error"


def install_sdk_policy(
    policy: NetworkPolicy,
    *,
    transport: httpx.BaseTransport | None = None,
) -> type:
    """Install a single-attempt, no-redirect HTTP/1.1 REST client into the SDK."""
    from conductor.client.http import rest as sdk_rest
    from conductor.client.http.rest import ApiException, AuthorizationException, RESTResponse

    class PolicyRestClient(sdk_rest.RESTClientObject):
        _policy = policy
        _transport = transport

        def __init__(self, connection=None):
            self._reset_lock = threading.Lock()
            self._http2_enabled = False
            self._http2_downgraded = False
            self._owns_connection = True
            self.connection = connection if connection is not None else self._new_client()

        def _new_client(self) -> httpx.Client:
            return self._policy.create_client(
                system=RuntimeProxySystem(),
                transport=self._transport,
                timeout=30.0,
                read_timeout=30.0,
            )

        def _create_default_httpx_client(self) -> httpx.Client:
            return self._new_client()

        def _is_client_closed(self) -> bool:
            try:
                return bool(getattr(self.connection, "is_closed", False))
            except Exception:
                return False

        def _reset_connection(self, expected=None, downgrade_http2=False) -> bool:
            with self._reset_lock:
                current = getattr(self, "connection", None)
                if expected is not None and current is not expected:
                    return False
                try:
                    if current is not None:
                        current.close()
                except Exception:
                    pass
                self.connection = self._new_client()
                self._owns_connection = True
                return True

        def close(self) -> None:
            if getattr(self, "_owns_connection", False) and getattr(self, "connection", None) is not None:
                try:
                    self.connection.close()
                except Exception:
                    pass

        def request(
            self,
            method,
            url,
            query_params=None,
            headers=None,
            body=None,
            post_params=None,
            _preload_content=True,
            _request_timeout=None,
        ):
            method = method.upper()
            headers = dict(headers or {})
            if post_params and body:
                raise ApiException(status=0, reason="invalid request shape")
            if _request_timeout is not None:
                if isinstance(_request_timeout, tuple):
                    timeout = httpx.Timeout(_request_timeout[1], connect=_request_timeout[0])
                else:
                    timeout = httpx.Timeout(_request_timeout)
            else:
                timeout = httpx.USE_CLIENT_DEFAULT
            request_url = url
            request_body = None
            has_body = method in {"POST", "PUT", "PATCH", "DELETE"}
            if has_body:
                if query_params:
                    request_url = url + "?" + urlencode(query_params, doseq=True)
                content_type = headers.get("Content-Type", "application/json")
                if "json" in content_type.lower() or isinstance(body, str):
                    if body is None:
                        request_body = "{}"
                    elif isinstance(body, str):
                        request_body = body
                    else:
                        request_body = json.dumps(body)
                else:
                    raise ApiException(status=0, reason="unsupported request content type")
            if self._is_client_closed():
                self._reset_connection()
            client = self.connection
            try:
                if has_body:
                    response = client.request(method, request_url, content=request_body, timeout=timeout, headers=headers)
                else:
                    response = client.request(method, url, params=query_params, timeout=timeout, headers=headers)
            except Exception as exc:
                code, _message = classify_client_exception(exc)
                category_map = {
                    ErrorCode.NETWORK_TLS: "tls_failure",
                    ErrorCode.NETWORK_DNS: "dns_failure",
                    ErrorCode.NETWORK_TIMEOUT: "timeout",
                    ErrorCode.NETWORK_PROXY: "proxy_auth",
                    ErrorCode.NETWORK_CONNECT: "connect_failure",
                    ErrorCode.NETWORK_REDIRECT: "redirect",
                    ErrorCode.NETWORK_HTML_BLOCK: "html_block",
                    ErrorCode.NETWORK_BAD_VERSION: "bad_version",
                }
                category = category_map.get(code, "protocol_error")
                # Heal the client for future requests without replaying this one.
                self._reset_connection()
                err = ApiException(status=0, reason=category)
                err.cwc_category = category
                raise err from None
            if _html_response(response):
                err = ApiException(status=response.status_code, reason="html_block")
                err.cwc_category = "html_block"
                raise err
            status = response.status_code
            if 300 <= status <= 399:
                err = ApiException(status=status, reason="redirect")
                err.cwc_category = "redirect"
                raise err
            if getattr(response, "http_version", "HTTP/1.1") != "HTTP/1.1":
                err = ApiException(status=status, reason="bad_version")
                err.cwc_category = "bad_version"
                raise err
            if status == 407:
                err = ApiException(status=407, reason="proxy_auth")
                err.cwc_category = "proxy_auth"
                raise err
            if status == 429:
                err = ApiException(status=429, reason="rate_limited")
                err.cwc_category = "rate_limited"
                raise err
            if status in (401, 403):
                raise AuthorizationException(status=status, reason="unauthorized")
            if status in (404, 405):
                err = ApiException(status=status, reason="bad_route")
                err.cwc_category = "bad_route"
                raise err
            if not 200 <= status <= 299:
                err = ApiException(status=status, reason="http_error")
                err.cwc_category = "server_error" if status >= 500 else "http_error"
                raise err
            if _preload_content:
                return RESTResponse(response)
            return response

    sdk_rest.RESTClientObject = PolicyRestClient
    return PolicyRestClient


def build_policy_task_runner(policy: NetworkPolicy, observer, *, transport: httpx.BaseTransport | None = None):
    """Return a TaskRunner subclass using single-attempt updates and observer callbacks."""
    install_sdk_policy(policy, transport=transport)
    from conductor.client.automator.task_runner import TaskRunner

    class PolicyTaskRunner(TaskRunner):
        def __init__(self, worker, configuration, obs):
            self._cwc_observer = obs
            super().__init__(worker, configuration, event_listeners=[obs])

        def run_once(self) -> None:
            # Stop new claims promptly when shutdown is requested (e.g. during a v2 handoff).
            if self._cwc_observer.stop_event.is_set():
                self._shutdown = True
                return
            super().run_once()

        def _TaskRunner__batch_poll_tasks(self, count):
            if self._cwc_observer.stop_event.is_set():
                self._shutdown = True
                return []
            return super()._TaskRunner__batch_poll_tasks(count)

        def _TaskRunner__update_task(self, task_result):
            try:
                next_task = self.task_client.update_task_v2(body=task_result)
            except Exception as exc:
                _outcome, category = classify_sdk_exception(exc)
                self._cwc_observer.on_update_failed(task_result, category)
                return None
            stopping = self._cwc_observer.stop_event.is_set()
            if stopping:
                self._shutdown = True
            self._cwc_observer.on_update_accepted(task_result, next_task)
            return None if stopping else next_task

    return PolicyTaskRunner
