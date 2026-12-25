from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest

from comex_worker_cli.docker_checks import run_docker_checks
from comex_worker_cli.platform_types import SubprocessResult
from comex_worker_cli.probe import SqlProbeError
from comex_worker_cli.config import InstanceConfig
from comex_worker_cli.credentials import CredentialStore
from comex_worker_cli.health import read_snapshot
from fakes import FakeSystem, make_health_snapshot


class RaisingSql:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    def run_probe(self, connection_string):
        self.calls += 1
        raise self.exc


def _setup_installed(env, *, account="CORP" + chr(92) + "svc-conductor-worker"):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.install(account=account)


def test_validate_makes_zero_network_requests(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.requests.clear()
    env.ok(["validate"], transport=None) if False else None
    result = env.ok(["validate"], transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(AssertionError("network used"))))
    assert env.requests == []
    assert result["data"]["ok"] is True
    assert all(c["name"] != "network_preflight" for c in result["data"]["checks"])
    # Drift is detected offline and fails validation with exit 2.
    worker = env.root / "worker.py"
    worker.write_text(worker.read_text() + "\n# edit")
    code, parsed = env.fail(["validate"], None, transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(AssertionError("network used"))))
    assert code == 2 and parsed["error"] is None
    assert "generated_files" in parsed["data"]["failed"]


def test_doctor_offline_makes_no_requests(env):
    _setup_installed(env)
    env.system.user = "CORP" + chr(92) + "not-the-service-account"
    sql = RaisingSql(SqlProbeError("login_denied", terminal=True))
    result = env.ok(["doctor", "--offline"], transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(AssertionError("network used"))), sql_adapter=sql)
    assert result["data"]["offline"] is True
    assert sql.calls == 0
    names = [c["name"] for c in result["data"]["checks"]]
    assert "network_preflight" in names and "sql_probe" in names
    for item in result["data"]["checks"]:
        for key in ("name", "status", "evidence", "detail", "cause", "owner", "retryable", "duration_ms"):
            assert key in item
    assert result["data"]["caller"]["service_context"] == "unavailable"


@pytest.mark.parametrize(
    "handler,expected_code,expected_category",
    [
        (lambda r: (_ for _ in ()).throw(httpx.ConnectError("getaddrinfo failed")), "E_NETWORK_DNS", "dns_failure"),
        (lambda r: httpx.Response(407), "E_NETWORK_PROXY", "proxy_auth"),
        (lambda r: httpx.Response(302, headers={"Location": "https://redirect-target.invalid/"}), "E_NETWORK_REDIRECT", "redirect"),
        (lambda r: httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<html>SECRET_MARKER browser challenge</html>"), "E_NETWORK_HTML_BLOCK", "html_block_page"),
        (lambda r: httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="Other"'}), "E_NETWORK_REALM", "unexpected_realm"),
        (lambda r: (_ for _ in ()).throw(httpx.ConnectError("SSL certificate verify failed")), "E_NETWORK_TLS", "tls_failure"),
        (lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("timed out")), "E_NETWORK_TIMEOUT", "timeout"),
        (lambda r: httpx.Response(429), "E_NETWORK_RATE_LIMITED", "rate_limited"),
        (lambda r: httpx.Response(503, content=b"SECRET_MARKER"), "E_NETWORK_SERVER_ERROR", "server_error"),
    ],
)
def test_doctor_network_failures_are_distinguishable_and_sanitized(env, handler, expected_code, expected_category):
    _setup_installed(env)
    seen = []
    def wrapped(request):
        seen.append(request)
        return handler(request)
    env.system.user = "CORP" + chr(92) + "someone-else"  # service context unavailable -> no SQL probe
    code, parsed = env.fail(["doctor"], None, transport=httpx.MockTransport(wrapped))
    assert code == 1
    checks = {c["name"]: c for c in parsed["data"]["checks"]}
    net = checks["network_preflight"]
    assert net["status"] == "fail"
    assert net["cause"] == expected_code and net["detail"] == expected_category
    assert net["owner"] == "network"
    assert "SECRET_MARKER" not in json.dumps(parsed)
    assert "redirect-target.invalid" not in json.dumps(parsed)
    assert all("authorization" not in {k.lower() for k in r.headers.keys()} for r in seen)
    assert checks["sql_probe"]["evidence"] == "unavailable"
    assert checks["sql_probe"]["status"] == "unknown"
    assert parsed["data"]["deadline_seconds"] == 30.0


def test_doctor_service_context_sql_classification(env):
    _setup_installed(env)
    observed = []
    class RecSql:
        def __init__(self, exc=None): self.exc = exc; self.calls = 0
        def run_probe(self, conn):
            self.calls += 1; observed.append(conn)
            if self.exc: raise self.exc
    success = env.ok(["doctor"], sql_adapter=RecSql())
    checks = {c["name"]: c for c in success["data"]["checks"]}
    assert checks["service_context"]["status"] == "pass" and checks["service_context"]["evidence"] == "measured"
    assert checks["sql_probe"]["status"] == "pass" and checks["sql_probe"]["detail"] == "read_only_probe_ok"
    assert len(observed) == 1 and "Trusted_Connection=yes" in observed[0] and "Encrypt=yes" in observed[0]
    for category, terminal in [("tls_failure", True), ("login_denied", True), ("route_unavailable", False), ("database_unavailable", True), ("timeout", False)]:
        code, parsed = env.fail(["doctor"], None, sql_adapter=RecSql(SqlProbeError(category, terminal=terminal)))
        checks = {c["name"]: c for c in parsed["data"]["checks"]}
        assert checks["sql_probe"]["status"] == "fail"
        assert checks["sql_probe"]["detail"] == category
        assert checks["sql_probe"]["cause"] == "sql:" + category
        assert checks["sql_probe"]["retryable"] is (not terminal)
        assert checks["sql_probe"]["owner"] == "dba"


def test_doctor_total_deadline_reports_bounded_timeout(env):
    _setup_installed(env)
    code, parsed = env.fail(["doctor", "--timeout", "0"], None)
    assert code == 1
    net = {c["name"]: c for c in parsed["data"]["checks"]}["network_preflight"]
    assert net["status"] == "fail" and net["detail"] == "total_deadline_exceeded"
    assert net["cause"] == "E_NETWORK_TIMEOUT"
    assert parsed["data"]["deadline_seconds"] == 0.0


def _docker_system(platform="win32", responses=None):
    system = FakeSystem()
    system.windows = platform == "win32"
    system.respond = responses or {}
    def handler(args):
        key = tuple(args)
        if key in system.respond:
            value = system.respond[key]
            if isinstance(value, Exception):
                raise value
            return value
        return SubprocessResult(127, "", "not found", False)
    system.subprocess_handler = handler
    return system


BASE_DOCKER = {
    ("docker", "--version"): SubprocessResult(0, "Docker version 27.3.1, build abc\n", "", False),
    ("docker", "context", "show"): SubprocessResult(0, "desktop-linux\n", "", False),
    ("docker", "context", "inspect", "desktop-linux", "--format", "{{json .Endpoints.docker.Host}}"): SubprocessResult(0, '"npipe:////./pipe/dockerDesktopLinuxEngine"\n', "", False),
    ("docker", "info", "--format", "{{.ServerVersion}}"): SubprocessResult(0, "27.3.1\n", "", False),
    ("docker", "compose", "version", "--short"): SubprocessResult(0, "2.29.7\n", "", False),
    ("docker", "ps", "-q"): SubprocessResult(0, "abc123\n", "", False),
    ("docker", "info", "--format", "{{.OSType}}"): SubprocessResult(0, "linux\n", "", False),
    ("wsl", "-l", "-v"): SubprocessResult(0, "  NAME            STATE           VERSION\n* Ubuntu          Running         2\n", "", False),
}


def test_docker_missing_cli_fails_and_skips_daemon_checks():
    system = _docker_system()
    checks = {c["name"]: c for c in run_docker_checks(system)}
    assert checks["docker-cli"]["status"] == "FAIL"
    assert all(checks[name]["status"] == "SKIPPED" for name in ("context", "docker-daemon", "docker-compose", "docker-run", "linux-containers", "wsl2-backend"))
    assert all(args[0] != "docker" or args == ["docker", "--version"] for args in system.subprocess_calls)


def test_docker_stopped_daemon_honest_independent_results():
    responses = dict(BASE_DOCKER)
    responses[("docker", "info", "--format", "{{.ServerVersion}}")] = SubprocessResult(1, "", "Cannot connect to the Docker daemon", False)
    responses[("docker", "ps", "-q")] = SubprocessResult(1, "", "Cannot connect", False)
    system = _docker_system(responses=responses)
    checks = {c["name"]: c for c in run_docker_checks(system)}
    assert checks["docker-cli"]["status"] == "PASS"
    assert checks["docker-daemon"]["status"] == "FAIL"
    assert checks["docker-compose"]["status"] == "PASS"
    assert checks["docker-run"]["status"] == "FAIL"
    assert checks["linux-containers"]["status"] == "SKIPPED"
    assert checks["wsl2-backend"]["status"] == "PASS"
    assert any("worker does not require Docker" in item.get("remedy", "") for item in checks.values())


def test_docker_remote_context_is_skipped_without_daemon_contact():
    responses = dict(BASE_DOCKER)
    responses[("docker", "context", "show")] = SubprocessResult(0, "remote-ctx\n", "", False)
    responses[("docker", "context", "inspect", "remote-ctx", "--format", "{{json .Endpoints.docker.Host}}")] = SubprocessResult(0, '"tcp://10.0.0.9:2375"\n', "", False)
    system = _docker_system(responses=responses)
    checks = {c["name"]: c for c in run_docker_checks(system)}
    assert checks["context"]["status"] == "INFO" and "remote" in checks["context"]["detail"]
    assert checks["docker-daemon"]["status"] == "SKIPPED"
    assert checks["docker-run"]["status"] == "SKIPPED"
    assert checks["docker-compose"]["status"] == "PASS"
    assert not any(args[:3] == ["docker", "info", "--format"] for args in system.subprocess_calls)
    assert not any(args == ["docker", "ps", "-q"] for args in system.subprocess_calls)


def test_docker_non_wsl_backend_is_warn_not_fail():
    responses = dict(BASE_DOCKER)
    responses[("wsl", "-l", "-v")] = SubprocessResult(0, "  NAME     STATE     VERSION\n* Ubuntu   Running   1\n", "", False)
    system = _docker_system(responses=responses)
    checks = {c["name"]: c for c in run_docker_checks(system)}
    assert checks["wsl2-backend"]["status"] == "WARN"
    assert checks["wsl2-backend"]["detail"] == "wsl_default_version=1"
    assert checks["linux-containers"]["status"] == "PASS"


def test_docker_healthy_and_non_windows_platform_honest():
    system = _docker_system(responses=dict(BASE_DOCKER))
    checks = {c["name"]: c for c in run_docker_checks(system)}
    assert all(item["status"] in ("PASS", "INFO") for item in checks.values())
    linux = _docker_system(platform="linux", responses=dict(BASE_DOCKER))
    checks2 = {c["name"]: c for c in run_docker_checks(linux)}
    assert checks2["wsl2-backend"]["status"] == "WARN" and checks2["wsl2-backend"]["detail"] == "not_windows_host"


def test_status_credential_state_rejected_and_inventory_inaccessible(env):
    _setup_installed(env)
    env.ok(["run", "start", "--apply"])
    cfg = CredentialStore(env.root, env.system.protector, system=env.system).read_config_only()
    make_health_snapshot(env.root, worker_id=cfg.worker_id, config_revision=cfg.config_revision, pair_generation=cfg.active_pair_generation, heartbeat=env.system.now_utc(), poll_outcome="auth_failed")
    result = env.ok(["run", "status"])
    assert result["data"]["credential_state"] == "rejected"
    assert result["data"]["readiness"]["ready"] is False
    env.ok(["run", "stop", "--apply"])
    env.system.scm.list_inaccessible = True
    code, parsed = env.fail(["run", "status", "--all", "--policy", "desired"], None)
    assert code == 1 and parsed["error"] is None
    assert parsed["data"]["visibility"]["scm_available"] is False
    assert parsed["data"]["visibility"]["complete"] is False
    assert parsed["data"]["policy_ok"] is False
    assert parsed["data"]["health"]["service_inventory_certifies_health"] is False
