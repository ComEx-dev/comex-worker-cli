from __future__ import annotations

import json
from pathlib import Path

import pytest

from comex_worker_cli.config import config_from_dict, new_config, NetworkConfig
from comex_worker_cli.errors import ERROR_META, ErrorCode, WorkerError
from comex_worker_cli.contract import Outcome, build_envelope
from comex_worker_cli.names import validate_instance_name, validate_worker_id, service_name_for
from comex_worker_cli.probe import ProbeFailure, canonical_request_id, execute_probe, validate_probe_input
from comex_worker_cli.sql import SqlTarget, build_sql_connection, parse_sql_connection, validate_host


def test_every_error_code_has_meta_and_stable_codes():
    assert set(ERROR_META) == set(ErrorCode)
    for code, meta in ERROR_META.items():
        assert code.value.startswith("E_")
        assert meta.exit_code in (1, 2)
        assert meta.owner
        assert meta.next_step
        assert isinstance(meta.retryable, bool)


def test_json_envelope_is_single_utf8_object_and_error_shape():
    err = WorkerError(ErrorCode.NO_INPUT, "Interactive input is disabled.")
    env = build_envelope(command="auth", exit_code=2, error=err)
    assert env["schema_version"] == 1
    assert env["ok"] is False and env["outcome"] == "failed"
    assert env["error"]["code"] == "E_NO_INPUT" and env["error"]["retryable"] is False
    raw = json.dumps(env, ensure_ascii=False)
    assert "\n" not in raw


def test_plan_and_no_change_outcomes():
    env = build_envelope(command="init", exit_code=0, result=type("R", (), {"data": {}, "outcome": Outcome.PLAN, "warnings": [], "extra_meta": {}})())
    assert env["ok"] is True and env["outcome"] == "plan"


def test_worker_and_instance_name_rules_reject_windows_reserved_and_aliases():
    for bad in ("con", "CON", "prn.txt", "site.", "aux", "lpt1", "default", "a", "UPPER", "a/b", "../x", "a..b", "a b", "x" * 33):
        with pytest.raises(WorkerError):
            validate_instance_name(bad)
    for good in ("win-sql-02", "a1", "my_worker.1"):
        assert validate_instance_name(good) == good
    assert service_name_for(None) == "ComexConductorWorker"
    assert service_name_for("win-sql-02") == "ComexConductorWorker-win-sql-02"
    for bad in ("", "UPPER", "con", "a:b", "x"):
        with pytest.raises(WorkerError):
            validate_worker_id(bad)


def test_sql_connection_string_validation_and_injection_refusals():
    target = SqlTarget("sql.hecvncomex.com", 1433, "ComexDB")
    conn = build_sql_connection(target)
    assert parse_sql_connection(conn) == target
    assert "Trusted_Connection=yes" in conn and "Encrypt=yes" in conn and "TrustServerCertificate=no" in conn
    assert "PWD=" not in conn and "Password=" not in conn
    bad_strings = [
        "",
        conn.replace("Trusted_Connection=yes", "Trusted_Connection=no"),
        conn.replace("Encrypt=yes", "Encrypt=no"),
        conn.replace("TrustServerCertificate=no", "TrustServerCertificate=yes"),
        conn + "PWD=secret;",
        conn + "Password=secret;",
        conn + "Trusted_Connection=yes;",
        conn.replace("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server"),
        conn.replace("SERVER=tcp:sql.hecvncomex.com,1433", "SERVER=tcp:sql.hecvncomex.com;SERVER=tcp:other.example.com,1433"),
        conn.replace("Trusted_Connection=yes", "Trusted_Connection=yes;UID=sa"),
        "SERVER=tcp:sql.hecvncomex.com,1433;DATABASE=ComexDB",
        conn.replace("DATABASE=ComexDB", "DATABASE=ComexDB;PWD=x"),
    ]
    for bad in bad_strings:
        with pytest.raises(WorkerError):
            parse_sql_connection(bad)
    for bad_host in ("", "localhost", "-bad.example", "bad_host.example", "a..b", "host;DROP", "host.example,1433"):
        with pytest.raises(WorkerError):
            validate_host(bad_host)
    assert validate_host("10.0.0.5") == "10.0.0.5"


def test_config_roundtrip_and_unknown_schema_refusal(tmp_path: Path):
    cfg = new_config(root=tmp_path, instance_dir=tmp_path, instance=None, ca_bundle="C:\\trust\\ca.pem", sql=SqlTarget("sql.example.com", 1433, "Comex"), network=NetworkConfig("system"), now_utc="2026-12-24T00:00:00Z")
    data = cfg.to_dict()
    assert config_from_dict(data) == cfg
    future = dict(data, schema=2)
    with pytest.raises(WorkerError) as exc:
        config_from_dict(future)
    assert exc.value.code is ErrorCode.CONFIG_SCHEMA_UNSUPPORTED
    bad_fields = [
        dict(data, server_url="https://evil.example/api"),
        dict(data, http2_enabled=True),
        dict(data, task_type="other_task"),
        dict(data, setup_phase="unknown_phase"),
        dict(data, unknown_field=1),
        dict(data, worker_id="BAD"),
        dict(data, service=dict(data["service"], name="WrongName")),
        dict(data, network={"mode": "explicit", "proxy_url": "http://user:pass@proxy:8080"}),
    ]
    for bad in bad_fields:
        with pytest.raises(WorkerError):
            config_from_dict(bad)


def test_probe_contract_validation_idempotency_and_no_sql_on_invalid_input():
    calls: list[str] = []

    class FakeAdapter:
        def run_probe(self, connection_string: str) -> None:
            calls.append(connection_string)

    conn = build_sql_connection(SqlTarget("sql.example.com", 1433, "Comex"))
    rid = "123e4567-e89b-12d3-a456-426614174000"
    p1 = execute_probe(rid, FakeAdapter(), conn)
    p2 = execute_probe(rid.upper(), FakeAdapter(), conn)
    assert p1 == p2 == {"request_id": rid, "sql_ok": True}
    assert len(calls) == 2 and calls[0] == conn
    before = len(calls)
    for bad in ("not-a-uuid", "123e4567e89b12d3a456426614174000", "{123e4567-e89b-12d3-a456-426614174000}", None, 123, "x" * 100, "SECRET_MARKER"):
        with pytest.raises((ProbeFailure, Exception)):
            execute_probe(bad, FakeAdapter(), conn)
    assert len(calls) == before
    with pytest.raises((ProbeFailure, WorkerError)):
        execute_probe("123e4567-e89b-12d3-a456-426614174000", FakeAdapter(), "bad connection SECRET")
    assert len(calls) == before


def test_route_unavailable_is_retryable():
    from comex_worker_cli.probe import classify_pyodbc_error

    error = classify_pyodbc_error(RuntimeError("08001", "server was not found"))
    assert error.category == "route_unavailable"
    assert error.terminal is False
