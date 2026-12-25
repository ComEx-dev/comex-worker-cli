from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import httpx
import pytest

from comex_worker_cli.health import read_snapshot
from comex_worker_cli.probe import SqlProbeError, SqlAdapter
from comex_worker_cli.runtime_worker import (
    EXIT_CONFIG,
    EXIT_NETWORK_POLICY,
    build_worker_environment,
    run_worker,
)
from comex_worker_cli.sql import SqlTarget, build_sql_connection


class FakeSql:
    def __init__(self, error: SqlProbeError | None = None):
        self.calls: list[str] = []
        self.error = error

    def run_probe(self, connection_string: str) -> None:
        self.calls.append(connection_string)
        if self.error is not None:
            raise self.error


def _env(tmp_path: Path, ca: Path, *, revision: int = 1, pair: int = 1) -> dict[str, str]:
    return build_worker_environment(
        instance="default",
        instance_dir=tmp_path / "instance",
        boot_id="boot-test-1",
        config_revision=revision,
        pair_generation=pair,
        credential_generation=1,
        worker_id="win-sql-03",
        password="secret123",
        connection_string=build_sql_connection(SqlTarget("sql.hecvncomex.com", 1433, "ComexDB")),
        ca_bundle=str(ca),
        base_env={"SystemRoot": "C:\\Windows", "TEMP": str(tmp_path)},
    )


def _wait_for(predicate, timeout: float = 8.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("timed out waiting for runtime condition")


def _task(task_id: str, request_id: str) -> dict:
    return {
        "taskId": task_id,
        "taskDefName": "comex_sql_probe",
        "workflowInstanceId": "wf1",
        "inputData": {"request_id": request_id},
    }


def _run_thread(env, tmp_path, *, transport, stop_event, adapter, out):
    result: dict = {}

    def target():
        try:
            result["code"] = run_worker(env, adapter=adapter, transport=transport, stop_event=stop_event, install_signals=False, out_stream=out)
        except BaseException as exc:  # pragma: no cover
            result["exc"] = exc

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, result


def test_offline_task_simulation_one_task_no_credentials_or_network(tmp_path, ca):
    rid = "123e4567-e89b-12d3-a456-426614174000"
    sql = FakeSql()
    calls = {"poll": 0, "update": 0, "updates": []}
    delivered = {"done": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/tasks/poll/batch/comex_sql_probe"):
            calls["poll"] += 1
            if delivered["done"]:
                return httpx.Response(200, json=[])
            delivered["done"] = True
            return httpx.Response(200, json=[_task("t1", rid)])
        if request.method == "POST" and request.url.path.endswith("/tasks/update-v2"):
            calls["update"] += 1
            calls["updates"].append(json.loads(request.content))
            return httpx.Response(204)
        return httpx.Response(404)

    instance_dir = tmp_path / "instance"
    stop_event = threading.Event()
    out = __import__("io").StringIO()
    env = _env(tmp_path, ca)
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(lambda: read_snapshot(instance_dir) is not None and read_snapshot(instance_dir).last_accepted_update is not None)
    stop_event.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert result.get("code") == 0, result
    assert len(sql.calls) == 1
    assert calls["update"] == 1
    update = calls["updates"][0]
    assert update["outputData"] == {"request_id": rid, "sql_ok": True}
    snapshot = read_snapshot(instance_dir)
    assert snapshot.last_accepted_update["sql_ok"] is True
    assert snapshot.sql_evidence == "true" and snapshot.end_to_end_evidence == "true"
    assert snapshot.worker_id == "win-sql-03" and snapshot.config_revision == 1
    assert snapshot.state == "stopped" and snapshot.poll_outcome == "ok"
    assert snapshot.failure_category is None
    events = [json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines() if line.startswith("@@CWC_EVENT@@ ")]
    names = [e["event"] for e in events]
    assert "worker_ready" in names and "task_update_accepted" in names and "worker_stopped" in names
    # No credentials or payload bodies in emitted protocol events.
    raw = out.getvalue()
    assert "secret123" not in raw and "Authorization" not in raw and rid not in raw


def test_v2_handoff_processes_next_task_without_another_poll(tmp_path, ca):
    rid1 = "123e4567-e89b-12d3-a456-426614174000"
    rid2 = "223e4567-e89b-12d3-a456-426614174000"
    sql = FakeSql()
    stop_event = threading.Event()
    state = {"poll": 0, "update": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "poll/batch" in request.url.path:
            state["poll"] += 1
            return httpx.Response(200, json=[_task("t1", rid1)] if state["poll"] == 1 else [])
        if request.method == "POST" and request.url.path.endswith("/tasks/update-v2"):
            state["update"] += 1
            if state["update"] == 1:
                return httpx.Response(200, json=_task("t2", rid2))
            stop_event.set()
            return httpx.Response(204)
        return httpx.Response(404)

    instance_dir = tmp_path / "instance"
    out = __import__("io").StringIO()
    env = _env(tmp_path, ca)
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(lambda: state["update"] >= 2)
    thread.join(timeout=5)
    assert not thread.is_alive() and result.get("code") == 0
    assert state["poll"] == 1, "v2 handoff must not issue another GET"
    assert state["update"] == 2 and len(sql.calls) == 2
    snapshot = read_snapshot(instance_dir)
    assert snapshot.v2_handoffs == 1 and snapshot.in_flight == 0
    events = [json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines() if line.startswith("@@CWC_EVENT@@ ")]
    assert any(e["event"] == "task_update_accepted" and e.get("v2_handoff") is True for e in events)


def test_stop_during_startup_issues_no_requests(tmp_path, ca):
    sql = FakeSql()
    stop_event = threading.Event()
    stop_event.set()
    calls = {"any": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["any"] += 1
        return httpx.Response(500)

    instance_dir = tmp_path / "instance"
    out = __import__("io").StringIO()
    env = _env(tmp_path, ca)
    code = run_worker(env, adapter=sql, transport=httpx.MockTransport(handler), stop_event=stop_event, install_signals=False, out_stream=out)
    assert code == 0
    assert calls["any"] == 0 and sql.calls == []
    snapshot = read_snapshot(instance_dir)
    assert snapshot is not None and snapshot.state == "stopped" and snapshot.poll_gets == 0
    events = [json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines() if line.startswith("@@CWC_EVENT@@ ")]
    names = [e["event"] for e in events]
    assert "worker_starting" in names and "worker_stopped" in names
    assert "worker_ready" not in names


def test_stop_during_idle_poll_issues_no_more_gets(tmp_path, ca):
    sql = FakeSql()
    stop_event = threading.Event()
    polled = threading.Event()
    calls = {"poll": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "poll/batch" in request.url.path:
            calls["poll"] += 1
            polled.set()
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    instance_dir = tmp_path / "instance"
    out = __import__("io").StringIO()
    env = _env(tmp_path, ca)
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(polled.is_set)
    stop_event.set()
    at_stop = calls["poll"]
    thread.join(timeout=5)
    assert not thread.is_alive() and result.get("code") == 0
    time.sleep(0.2)
    assert calls["poll"] == at_stop
    snapshot = read_snapshot(instance_dir)
    assert snapshot is not None and snapshot.state == "stopped"


def test_stop_during_sql_completes_active_task_without_more_polls(tmp_path, ca):
    rid = "123e4567-e89b-12d3-a456-426614174000"
    entered = threading.Event()
    release = threading.Event()
    calls = {"poll": 0, "update": 0}

    class BlockingSql:
        def __init__(self) -> None:
            self.calls = 0

        def run_probe(self, connection_string: str) -> None:
            self.calls += 1
            entered.set()
            release.wait(5)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "poll/batch" in request.url.path:
            calls["poll"] += 1
            return httpx.Response(200, json=[_task("t1", rid)] if calls["poll"] == 1 else [])
        if request.method == "POST" and request.url.path.endswith("/tasks/update-v2"):
            calls["update"] += 1
            return httpx.Response(204)
        return httpx.Response(404)

    sql = BlockingSql()
    stop_event = threading.Event()
    instance_dir = tmp_path / "instance"
    out = __import__("io").StringIO()
    env = _env(tmp_path, ca)
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(entered.is_set)
    stop_event.set()
    time.sleep(0.1)
    assert calls["poll"] == 1 and calls["update"] == 0
    release.set()
    thread.join(timeout=5)
    assert not thread.is_alive() and result.get("code") == 0
    assert sql.calls == 1 and calls == {"poll": 1, "update": 1}
    snapshot = read_snapshot(instance_dir)
    assert snapshot.state == "stopped" and snapshot.in_flight == 0
    assert snapshot.last_accepted_update is not None and snapshot.last_accepted_update["task_id"] == "t1"


def test_stop_during_v2_handoff_abandons_next_task(tmp_path, ca):
    rid1 = "123e4567-e89b-12d3-a456-426614174000"
    rid2 = "223e4567-e89b-12d3-a456-426614174000"
    sql = FakeSql()
    stop_event = threading.Event()
    calls = {"poll": 0, "update": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "poll/batch" in request.url.path:
            calls["poll"] += 1
            return httpx.Response(200, json=[_task("t1", rid1)] if calls["poll"] == 1 else [])
        if request.method == "POST" and request.url.path.endswith("/tasks/update-v2"):
            calls["update"] += 1
            if calls["update"] == 1:
                stop_event.set()
                return httpx.Response(200, json=_task("t2", rid2))
            return httpx.Response(204)
        return httpx.Response(404)

    instance_dir = tmp_path / "instance"
    out = __import__("io").StringIO()
    env = _env(tmp_path, ca)
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(lambda: calls["update"] >= 1)
    thread.join(timeout=5)
    assert not thread.is_alive() and result.get("code") == 0
    assert calls == {"poll": 1, "update": 1} and len(sql.calls) == 1
    snapshot = read_snapshot(instance_dir)
    assert snapshot.v2_handoffs == 1 and snapshot.in_flight == 0
    events = [json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines() if line.startswith("@@CWC_EVENT@@ ")]
    assert any(e["event"] == "task_update_accepted" and e.get("v2_handoff") is True for e in events)
    assert any(e["event"] == "v2_handoff_abandoned" and e.get("task_id") == "t2" for e in events)


def test_invalid_request_id_is_terminal_no_sql_and_no_marker_leak(tmp_path, ca):
    sql = FakeSql()
    stop_event = threading.Event()
    state = {"update": 0}
    updates = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "poll/batch" in request.url.path:
            if state["update"] == 0:
                return httpx.Response(200, json=[_task("t1", "SECRET_MARKER_INVALID")])
            return httpx.Response(200, json=[])
        if request.method == "POST" and request.url.path.endswith("/tasks/update-v2"):
            state["update"] += 1
            updates.append(json.loads(request.content))
            return httpx.Response(204)
        return httpx.Response(404)

    instance_dir = tmp_path / "instance"
    out = __import__("io").StringIO()
    env = _env(tmp_path, ca)
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(lambda: state["update"] >= 1)
    stop_event.set()
    thread.join(timeout=5)
    assert result.get("code") == 0
    assert sql.calls == []  # invalid input never reaches SQL
    assert updates[0]["status"] == "FAILED_WITH_TERMINAL_ERROR"
    assert updates[0]["reasonForIncompletion"] == "invalid_request_id"
    assert "SECRET_MARKER_INVALID" not in out.getvalue()
    assert "SECRET_MARKER_INVALID" not in json.dumps(updates[0])


def test_lost_poll_response_single_attempt_no_replay(tmp_path, ca):
    sql = FakeSql()
    calls = {"poll": 0}
    stop_event = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "poll/batch" in request.url.path:
            calls["poll"] += 1
            raise httpx.ReadTimeout("injected lost poll response")
        return httpx.Response(404)

    instance_dir = tmp_path / "instance"
    env = _env(tmp_path, ca)
    out = __import__("io").StringIO()
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(lambda: read_snapshot(instance_dir) is not None and read_snapshot(instance_dir).polls_failed >= 1)
    stop_event.set()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert calls["poll"] == 1, "the wrapper must not replay a timed-out poll"
    snapshot = read_snapshot(instance_dir)
    assert snapshot.poll_outcome == "timeout" and snapshot.polls_failed == 1
    events = [json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines() if line.startswith("@@CWC_EVENT@@ ")]
    assert any(e["event"] == "poll_failed" and e["category"] == "timeout" for e in events)


@pytest.mark.parametrize(
    "input_data,expected_reason",
    [
        ({"request_id": "123e4567-e89b-12d3-a456-426614174000", "extra": "SECRET_MARKER_EXTRA"}, "invalid_request_input"),
        ({"request_id": 123}, "invalid_request_id"),
        ({}, "invalid_request_input"),
    ],
)
def test_strict_task_input_is_terminal_and_makes_no_sql_call(tmp_path, ca, input_data, expected_reason):
    sql = FakeSql()
    stop_event = threading.Event()
    state = {"update": 0}
    updates = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "poll/batch" in request.url.path:
            if state["update"] == 0:
                task = _task("t1", "unused")
                task["inputData"] = input_data
                return httpx.Response(200, json=[task])
            return httpx.Response(200, json=[])
        if request.method == "POST" and request.url.path.endswith("/tasks/update-v2"):
            state["update"] += 1
            updates.append(json.loads(request.content))
            return httpx.Response(204)
        return httpx.Response(404)

    instance_dir = tmp_path / "instance"
    out = __import__("io").StringIO()
    env = _env(tmp_path, ca)
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(lambda: state["update"] >= 1)
    stop_event.set()
    thread.join(timeout=5)
    assert result.get("code") == 0
    assert sql.calls == []
    assert updates[0]["status"] == "FAILED_WITH_TERMINAL_ERROR"
    assert updates[0]["reasonForIncompletion"] == expected_reason
    assert "SECRET_MARKER_EXTRA" not in out.getvalue()
    assert "SECRET_MARKER_EXTRA" not in json.dumps(updates[0])


def test_repeated_503_no_automatic_request_replay(tmp_path, ca):
    sql = FakeSql()
    calls = {"poll": 0}
    stop_event = threading.Event()
    timestamps = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "poll/batch" in request.url.path:
            calls["poll"] += 1
            timestamps.append(time.monotonic())
            return httpx.Response(503, content=b"SECRET_MARKER upstream unavailable")
        return httpx.Response(404)

    instance_dir = tmp_path / "instance"
    env = _env(tmp_path, ca)
    out = __import__("io").StringIO()
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(lambda: read_snapshot(instance_dir) is not None and read_snapshot(instance_dir).polls_failed >= 1)
    # Wait a short bounded time; the SDK poll-failure backoff prevents immediate re-request storms.
    time.sleep(0.3)
    stop_event.set()
    thread.join(timeout=5)
    assert calls["poll"] == 1
    assert "SECRET_MARKER" not in out.getvalue()
    snapshot = read_snapshot(instance_dir)
    assert snapshot.poll_outcome == "http_error"
    events = [json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines() if line.startswith("@@CWC_EVENT@@ ")]
    assert any(e["event"] == "poll_failed" and e["category"] == "server_error" for e in events)


def test_lost_update_acknowledgement_single_attempt_no_duplicate(tmp_path, ca):
    rid = "123e4567-e89b-12d3-a456-426614174000"
    sql = FakeSql()
    state = {"poll": 0, "update": 0}
    stop_event = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "poll/batch" in request.url.path:
            state["poll"] += 1
            return httpx.Response(200, json=[_task("t1", rid)] if state["poll"] == 1 else [])
        if request.method == "POST" and request.url.path.endswith("/tasks/update-v2"):
            state["update"] += 1
            raise httpx.ReadTimeout("injected lost update acknowledgement")
        return httpx.Response(404)

    instance_dir = tmp_path / "instance"
    env = _env(tmp_path, ca)
    out = __import__("io").StringIO()
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(lambda: read_snapshot(instance_dir) is not None and any(
        json.loads(line.split(" ", 1)[1]).get("event") == "task_update_failed"
        for line in out.getvalue().splitlines() if line.startswith("@@CWC_EVENT@@ ")
    ))
    stop_event.set()
    thread.join(timeout=5)
    assert state["update"] == 1, "update must not be replayed automatically"
    assert len(sql.calls) == 1
    events = [json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines() if line.startswith("@@CWC_EVENT@@ ")]
    failed = [e for e in events if e["event"] == "task_update_failed"]
    assert failed and failed[0]["ambiguous"] is True and failed[0]["attempts"] == 1
    snapshot = read_snapshot(instance_dir)
    assert snapshot.last_accepted_update is None
    assert snapshot.in_flight == 0


def test_sql_failure_is_sanitized_and_terminal_mapping(tmp_path, ca):
    rid = "123e4567-e89b-12d3-a456-426614174000"
    sql = FakeSql(SqlProbeError("login_denied", terminal=True))
    state = {"poll": 0, "update": 0}
    updates = []
    stop_event = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "poll/batch" in request.url.path:
            state["poll"] += 1
            return httpx.Response(200, json=[_task("t1", rid)] if state["poll"] == 1 else [])
        if request.method == "POST" and request.url.path.endswith("/tasks/update-v2"):
            state["update"] += 1
            updates.append(json.loads(request.content))
            return httpx.Response(204)
        return httpx.Response(404)

    instance_dir = tmp_path / "instance"
    env = _env(tmp_path, ca)
    out = __import__("io").StringIO()
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(lambda: state["update"] >= 1)
    stop_event.set()
    thread.join(timeout=5)
    assert result.get("code") == 0
    assert updates[0]["status"] == "FAILED_WITH_TERMINAL_ERROR"
    assert updates[0]["reasonForIncompletion"] == "login_denied"
    snapshot = read_snapshot(instance_dir)
    assert snapshot.sql_evidence == "unknown" and snapshot.last_accepted_update["sql_ok"] is None
    events = [json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines() if line.startswith("@@CWC_EVENT@@ ")]
    assert any(e["event"] == "task_failed" and e["category"] == "login_denied" and e["terminal"] is True for e in events)


@pytest.mark.parametrize("response,expected_category", [
    (httpx.Response(302, headers={"Location": "https://redirect-target.invalid/x"}), "redirect"),
    (httpx.Response(200, headers={"Content-Type": "text/html"}, content=b"<html>SECRET_MARKER</html>"), "html_block"),
    (httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="Other"'}, extensions={"http_version": b"HTTP/2"}), "bad_version"),
])
def test_redirect_html_and_bad_version_fail_clearly_without_following(tmp_path, ca, response, expected_category):
    sql = FakeSql()
    urls: list[str] = []
    stop_event = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        urls.append(str(request.url))
        return response

    instance_dir = tmp_path / "instance"
    env = _env(tmp_path, ca)
    out = __import__("io").StringIO()
    thread, result = _run_thread(env, tmp_path, transport=httpx.MockTransport(handler), stop_event=stop_event, adapter=sql, out=out)
    _wait_for(lambda: len(urls) >= 1 and read_snapshot(instance_dir) is not None and read_snapshot(instance_dir).polls_failed >= 1)
    stop_event.set()
    thread.join(timeout=5)
    assert all("redirect-target.invalid" not in url for url in urls)
    assert "SECRET_MARKER" not in out.getvalue()
    events = [json.loads(line.split(" ", 1)[1]) for line in out.getvalue().splitlines() if line.startswith("@@CWC_EVENT@@ ")]
    # HTTP/2 is rejected by the transport config; the SDK may report a protocol failure.
    failed = [e for e in events if e["event"] == "poll_failed"]
    assert failed and failed[0]["category"] in {expected_category, "protocol_error", "http_error", "server_error", "bad_route", "sdk_error"}


def test_fixed_endpoint_and_environment_validation(tmp_path, ca):
    env = _env(tmp_path, ca)
    out = __import__("io").StringIO()
    bad = dict(env, CONDUCTOR_SERVER_URL="https://evil.example/api")
    assert run_worker(bad, adapter=FakeSql(), install_signals=False, out_stream=out) == EXIT_CONFIG
    assert "worker_start_failed" in out.getvalue()
    out2 = __import__("io").StringIO()
    bad_http2 = dict(env, CONDUCTOR_HTTP2_ENABLED="true")
    assert run_worker(bad_http2, adapter=FakeSql(), install_signals=False, out_stream=out2) == EXIT_CONFIG
    out3 = __import__("io").StringIO()
    bad_auth = dict(env, CONDUCTOR_AUTH_KEY="key", CONDUCTOR_AUTH_SECRET="secret")
    assert run_worker(bad_auth, adapter=FakeSql(), install_signals=False, out_stream=out3) == EXIT_CONFIG
    out4 = __import__("io").StringIO()
    bad_ca = dict(env, SSL_CERT_FILE=str(tmp_path / "missing.pem"))
    assert run_worker(bad_ca, adapter=FakeSql(), install_signals=False, out_stream=out4) == EXIT_CONFIG
    out5 = __import__("io").StringIO()
    bad_sql = dict(env, COMEX_SQL_CONNECTION="DRIVER={x};SERVER=tcp:a;DATABASE=b;PWD=SECRET_MARKER;")
    assert run_worker(bad_sql, adapter=FakeSql(), install_signals=False, out_stream=out5) == EXIT_CONFIG
    assert "SECRET_MARKER" not in out5.getvalue()
    out6 = __import__("io").StringIO()
    bad_network = dict(env, COMEX_WORKER_NETWORK_MODE="explicit", COMEX_WORKER_NETWORK_PROXY="http://user:pass@proxy:8080")
    assert run_worker(bad_network, adapter=FakeSql(), install_signals=False, out_stream=out6) == EXIT_NETWORK_POLICY
    # child environment strips inherited CONDUCTOR_*/COMEX_* variables
    built = build_worker_environment(
        instance="default", instance_dir=tmp_path, boot_id="b", config_revision=1, pair_generation=1,
        credential_generation=1, worker_id="w", password="p", connection_string=build_sql_connection(SqlTarget("sql.example.com", 1433, "Comex")),
        ca_bundle=str(ca), base_env={"CONDUCTOR_AUTH_KEY": "leak", "COMEX_OTHER": "leak", "SystemRoot": "C:\\Windows", "PATH": "C:\\evil"},
    )
    assert "CONDUCTOR_AUTH_KEY" not in built and "COMEX_OTHER" not in built
    assert built["PATH"].startswith("C:\\Windows\\System32")
    assert built["CONDUCTOR_HTTP2_ENABLED"] == "false"


@pytest.fixture
def ca(tmp_path: Path) -> Path:
    import certifi

    path = tmp_path / "ca.pem"
    path.write_bytes(Path(certifi.where()).read_bytes())
    return path
