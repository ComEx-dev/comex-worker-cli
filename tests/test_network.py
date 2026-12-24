from __future__ import annotations

import json
import socket
import ssl
from pathlib import Path

import httpx
import pytest

from comex_worker_cli.config import NetworkConfig
from comex_worker_cli.errors import ErrorCode, WorkerError
from comex_worker_cli.network import NetworkPolicy, classify_response, probe_preflight
from comex_worker_cli.ops_common import OperationContext
from comex_worker_cli.ops_status import op_doctor


def _ok_handler(request):
    return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="ComEx worker"'})


def test_network_policy_client_is_hardened(env):
    policy = NetworkPolicy(mode="none", proxy_url=None, ca_bundle=env.ca)
    client = policy.create_client(system=env.system, timeout=5)
    assert client.follow_redirects is False
    assert client.trust_env is False
    transport = client._transport
    assert getattr(transport._pool, "_http2", None) is False
    ssl_ctx = transport._pool._ssl_context
    assert isinstance(ssl_ctx, ssl.SSLContext)
    assert ssl_ctx.verify_mode == ssl.CERT_REQUIRED and ssl_ctx.check_hostname is True
    client.close()


def test_proxy_policy_modes_and_no_credentials(env):
    env.system.proxies = {"https": "http://proxy.corp.example:8080"}
    policy_system = NetworkPolicy(mode="system", proxy_url=None, ca_bundle=env.ca)
    assert policy_system.resolve_proxy(env.system) == "http://proxy.corp.example:8080"
    env.system.proxies["no_proxy"] = "worker.hecvncomex.com"
    assert policy_system.resolve_proxy(env.system) is None
    env.system.proxies = {"https": "http://user:pass@proxy.corp.example:8080"}
    with pytest.raises(WorkerError):
        policy_system.resolve_proxy(env.system)
    policy_none = NetworkPolicy(mode="none", proxy_url=None, ca_bundle=env.ca)
    env.system.proxies = {"https": "http://proxy.corp.example:8080"}
    assert policy_none.resolve_proxy(env.system) is None
    policy_explicit = NetworkPolicy(mode="explicit", proxy_url="http://proxy.corp.example:8080", ca_bundle=env.ca)
    assert policy_explicit.resolve_proxy(env.system) == "http://proxy.corp.example:8080"
    with pytest.raises(WorkerError):
        NetworkPolicy(mode="explicit", proxy_url="http://u:p@proxy:8080", ca_bundle=env.ca).validate()
    with pytest.raises(WorkerError):
        NetworkPolicy(mode="none", proxy_url=None, ca_bundle=env.tmp / "missing.pem").validate()


def _preflight(handler, ca):
    transport = httpx.MockTransport(handler)
    policy = NetworkPolicy(mode="none", proxy_url=None, ca_bundle=ca)
    client = policy.create_client(transport=transport, timeout=2)
    try:
        return probe_preflight(client, policy=policy, timeout=2)
    finally:
        client.close()


def test_preflight_success_asserts_http11_401_realm_without_authorization(env):
    seen = []
    def handler(request):
        seen.append(request)
        return _ok_handler(request)
    obs = _preflight(handler, env.ca)
    assert obs.ok is True and obs.category == "ok" and obs.status == 401
    assert obs.http_version == "HTTP/1.1" and obs.realm_match is True
    assert len(seen) == 1
    assert "authorization" not in {k.lower() for k in seen[0].headers.keys()}
    assert str(seen[0].url).startswith("https://worker.hecvncomex.com/api/tasks/poll/batch/comex_sql_probe")
    assert obs.retried is False


def test_response_classification_matrix(env):
    cases = [
        ("redirect", lambda r: httpx.Response(302, headers={"Location": "https://evil.example/next"}), ErrorCode.NETWORK_REDIRECT),
        ("html", lambda r: httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<html>SECRET_MARKER login</html>"), ErrorCode.NETWORK_HTML_BLOCK),
        ("html_401", lambda r: httpx.Response(401, headers={"Content-Type": "text/html", "WWW-Authenticate": 'Basic realm="ComEx worker"'}, content=b"<!doctype html><html>blocked</html>"), ErrorCode.NETWORK_HTML_BLOCK),
        ("proxy", lambda r: httpx.Response(407), ErrorCode.NETWORK_PROXY),
        ("rate", lambda r: httpx.Response(429), ErrorCode.NETWORK_RATE_LIMITED),
        ("server", lambda r: httpx.Response(503, content=b"SECRET_MARKER upstream down"), ErrorCode.NETWORK_SERVER_ERROR),
        ("route", lambda r: httpx.Response(404), ErrorCode.NETWORK_BAD_ROUTE),
        ("method", lambda r: httpx.Response(405), ErrorCode.NETWORK_BAD_ROUTE),
        ("realm", lambda r: httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="Other realm"'}), ErrorCode.NETWORK_REALM),
        ("no_realm", lambda r: httpx.Response(401), ErrorCode.NETWORK_REALM),
        ("unexpected", lambda r: httpx.Response(200, headers={"Content-Type": "application/json"}, content=b"{}"), ErrorCode.NETWORK_UNEXPECTED),
        ("http2", lambda r: httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="ComEx worker"'}, extensions={"http_version": b"HTTP/2"}), ErrorCode.NETWORK_BAD_VERSION),
    ]
    for name, factory, expected in cases:
        seen = []
        def handler(request, factory=factory, seen=seen):
            seen.append(request)
            return factory(request)
        obs = _preflight(handler, env.ca)
        assert obs.ok is False, name
        assert obs.code == expected.value, (name, obs)
        assert "SECRET_MARKER" not in json.dumps(obs.to_dict()), name
        assert len(seen) == 1, name  # no redirect target or replay
        if name == "redirect":
            assert "evil.example" not in str(seen[0].url)


def test_transport_error_classification(env):
    class DnsError(httpx.ConnectError):
        pass
    def raise_dns(request):
        raise httpx.ConnectError("getaddrinfo failed")
    obs = _preflight(raise_dns, env.ca)
    assert obs.code == ErrorCode.NETWORK_DNS.value

    def raise_tls(request):
        raise httpx.ConnectError("SSL certificate verify failed")
    obs = _preflight(raise_tls, env.ca)
    assert obs.code == ErrorCode.NETWORK_TLS.value

    def raise_timeout(request):
        raise httpx.ReadTimeout("timed out")
    obs = _preflight(raise_timeout, env.ca)
    assert obs.code == ErrorCode.NETWORK_TIMEOUT.value

    def raise_connect(request):
        raise httpx.ConnectError("connection refused")
    obs = _preflight(raise_connect, env.ca)
    assert obs.code == ErrorCode.NETWORK_CONNECT.value

    def raise_proxy(request):
        raise httpx.ProxyError("proxy tunnel failed")
    obs = _preflight(raise_proxy, env.ca)
    assert obs.code == ErrorCode.NETWORK_PROXY.value


def test_queued_task_untouched_by_init_auth_diagnostics(env):
    state = {"queued": ["task-1"], "claimed": False, "authenticated_requests": 0}
    def handler(request):
        env.requests.append(request)
        auth = request.headers.get("authorization")
        if auth:
            state["authenticated_requests"] += 1
            if request.method == "GET" and "poll/batch" in request.url.path:
                state["claimed"] = True
                if state["queued"]:
                    state["queued"].pop(0)
                return httpx.Response(200, json={"taskId": "t1"})
        return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="ComEx worker"'})
    transport = httpx.MockTransport(handler)
    env.ok(["init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca), "--apply"], transport=transport)
    env.ok(["auth", "--worker-id", "win-sql-03", "--password-stdin", "--apply"], transport=transport, stdin=["secret123"])
    env.ok(["validate"], transport=transport)
    env.ok(["doctor", "--offline"], transport=transport)
    env.ok(["doctor"], transport=transport)
    assert state["claimed"] is False
    assert state["authenticated_requests"] == 0
    assert state["queued"] == ["task-1"]
    assert all("authorization" not in {k.lower() for k in r.headers.keys()} for r in env.requests)
