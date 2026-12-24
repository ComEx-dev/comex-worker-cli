"""Offline validation, doctor diagnostics and sanitized export."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .bundle import generated_file_hashes, worker_script_bytes
from .config import InstanceConfig
from .credentials import CredentialStore
from .errors import ErrorCode, WorkerError
from .fs import sha256_bytes, sha256_file
from .health import read_snapshot, health_from_dict
from .limits import DOCKER_PROBE_TIMEOUT_SECONDS, FIXED_SQL_DRIVER, NETWORK_TIMEOUT_SECONDS, RECOVERY_ACTIONS
from .logging_safe import SecretScrubber, read_log_records, sanitize_text
from .network import NetworkPolicy, probe_preflight
from .platform_types import ServiceAccessError, ServiceRecord
from .probe import PyodbcSqlAdapter, SqlProbeError, SqlAdapter
from .runtime_releases import verify_release_dir
from .runtime_state import FailureStore, read_service_state
from .sql import validate_sql_target
from .system import System


def _check(name: str, status: str, *, evidence: str = "measured", detail: str = "", cause: str | None = None, owner: str | None = None, retryable: bool = False, duration_ms: int = 0) -> dict[str, Any]:
    return {
        "name": name,
        "status": status,
        "evidence": evidence,
        "detail": detail,
        "cause": cause,
        "owner": owner,
        "retryable": retryable,
        "duration_ms": duration_ms,
    }


def _service_query(system: System, name: str) -> tuple[ServiceRecord | None, str | None]:
    try:
        return system.service_backend().query(name), None
    except ServiceAccessError:
        return None, "E_SERVICE_INACCESSIBLE"
    except WorkerError as exc:
        if exc.code is ErrorCode.NOT_WINDOWS:
            return None, "E_NOT_WINDOWS"
        return None, exc.code.value
    except Exception:
        return None, "E_SERVICE_OPERATION_FAILED"


def _expected_service_name(instance_dir: Path, instance_name: str) -> str:
    return "ComexConductorWorker" if instance_name == "default" else f"ComexConductorWorker-{instance_name}"


def validate_instance(
    system: System,
    root: Path,
    instance_dir: Path,
    instance_name: str,
    *,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    started = monotonic()
    checks.append(_check(
        "platform",
        "pass" if system.is_windows_x64() else "fail",
        detail="windows_x64" if system.is_windows_x64() else "not_windows_x64",
        cause=None if system.is_windows_x64() else ErrorCode.NOT_WINDOWS.value,
        owner="platform",
        duration_ms=int((monotonic() - started) * 1000),
    ))
    started = monotonic()
    py_ok = tuple(system.info().python_version[:2]) == (3, 12)
    checks.append(_check(
        "python",
        "pass" if py_ok else "fail",
        detail="python_3.12" if py_ok else "unsupported_python",
        cause=None if py_ok else ErrorCode.UNSUPPORTED_PYTHON.value,
        owner="platform",
        duration_ms=int((monotonic() - started) * 1000),
    ))
    started = monotonic()
    drivers = {d.lower() for d in system.odbc_drivers()}
    odbc_ok = FIXED_SQL_DRIVER.lower() in drivers
    checks.append(_check(
        "odbc_driver",
        "pass" if odbc_ok else "fail",
        detail="odbc18_present" if odbc_ok else "odbc18_missing",
        cause=None if odbc_ok else ErrorCode.MISSING_ODBC_DRIVER.value,
        owner="platform",
        duration_ms=int((monotonic() - started) * 1000),
    ))
    store = CredentialStore(instance_dir, None, system=system)
    config: InstanceConfig | None = None
    try:
        config = store.read_config_only()
        checks.append(_check("config", "pass", detail="config_valid"))
    except WorkerError as exc:
        checks.append(_check("config", "fail", detail=exc.code.value, cause=exc.code.value, owner="operator"))
    if config is None:
        return {"checks": checks, "ok": False, "failed": [c["name"] for c in checks if c["status"] == "fail"]}
    started = monotonic()
    root_match = str(Path(config.root)) == str(root) and str(Path(config.instance_dir)) == str(instance_dir)
    expected_instance = "default" if instance_name == "default" else instance_name
    identity_ok = root_match and config.instance == expected_instance and config.service.name == _expected_service_name(instance_dir, instance_name)
    checks.append(_check("config_identity", "pass" if identity_ok else "fail", detail="instance_matches_root" if identity_ok else "instance_path_or_service_mismatch", cause=None if identity_ok else ErrorCode.CONFIG_INVALID.value, owner="operator", duration_ms=int((monotonic() - started) * 1000)))
    started = monotonic()
    ca_ok = Path(config.ca_bundle).is_file()
    checks.append(_check("ca_bundle", "pass" if ca_ok else "fail", detail="readable" if ca_ok else "missing_or_unreadable", cause=None if ca_ok else ErrorCode.CA_BUNDLE_MISSING.value, owner="security", duration_ms=int((monotonic() - started) * 1000)))
    started = monotonic()
    sql_ok = config.sql is not None
    if sql_ok:
        try:
            validate_sql_target(config.sql)
            config.sql.connection_string()
        except WorkerError as exc:
            sql_ok = False
            sql_cause = exc.code.value
        else:
            sql_cause = None
    else:
        sql_cause = ErrorCode.CONFIG_INVALID.value
    checks.append(_check("sql_target", "pass" if sql_ok else "fail", detail="validated_integrated_odbc18" if sql_ok else "invalid_or_missing", cause=None if sql_ok else sql_cause, owner="operator", duration_ms=int((monotonic() - started) * 1000)))
    started = monotonic()
    release_ok = False
    release_detail = "runtime_release_missing"
    release_cause: str | None = ErrorCode.RUNTIME_NOT_FOUND.value
    if config.runtime_release:
        release_dir = root / "releases" / config.runtime_release
        ok, reason = verify_release_dir(release_dir, expected_worker_sha=config.installed_hashes.get("worker.py"))
        release_ok = ok
        release_detail = reason
        release_cause = None if ok else ErrorCode.RUNTIME_BUILD_FAILED.value
    checks.append(_check("runtime_release", "pass" if release_ok else "fail", detail=release_detail, cause=release_cause, owner="release", duration_ms=int((monotonic() - started) * 1000)))
    started = monotonic()
    drift_ok = True
    drift_detail = "generated_files_current"
    drift_cause: str | None = None
    bundled_service = generated_file_hashes(config).get("worker_service.py")
    for name in ("worker.py", "worker_service.py"):
        expected = config.installed_hashes.get(name)
        path = instance_dir / name
        if expected is None or not path.is_file():
            drift_ok = False
            drift_detail = f"missing:{name}"
            drift_cause = ErrorCode.DRIFT_DETECTED.value
            break
        try:
            actual = sha256_file(path)
        except OSError:
            drift_ok = False
            drift_detail = f"unreadable:{name}"
            drift_cause = ErrorCode.DRIFT_DETECTED.value
            break
        if actual != expected:
            drift_ok = False
            drift_detail = f"modified:{name}"
            drift_cause = ErrorCode.DRIFT_DETECTED.value
            break
    checks.append(_check("generated_files", "pass" if drift_ok else "fail", detail=drift_detail, cause=drift_cause, owner="operator", duration_ms=int((monotonic() - started) * 1000)))
    started = monotonic()
    cred_info = {"present": False, "valid_digest": False}
    try:
        cred_info = store.inspect_credential()
        cred_ok = bool(cred_info.get("present") and cred_info.get("valid_digest"))
        cred_status = "pass" if cred_ok else ("warn" if config.setup_phase == "initialized" else "fail")
        checks.append(_check("credential", cred_status, detail="present" if cred_ok else "missing_or_invalid", cause=None if cred_ok else ErrorCode.CREDENTIAL_ERROR.value, owner="security", duration_ms=int((monotonic() - started) * 1000)))
    except WorkerError as exc:
        checks.append(_check("credential", "fail", detail=exc.code.value, cause=exc.code.value, owner="security", duration_ms=int((monotonic() - started) * 1000)))
    started = monotonic()
    record, query_error = _service_query(system, config.service.name)
    if query_error:
        checks.append(_check("service", "fail", detail=query_error, cause=query_error, owner="operator", duration_ms=int((monotonic() - started) * 1000)))
    elif record is None:
        checks.append(_check("service", "info", detail="not_installed", evidence="measured", duration_ms=int((monotonic() - started) * 1000)))
    else:
        if record.install_id != config.service.install_id:
            checks.append(_check("service", "fail", detail="ownership_unknown", cause=ErrorCode.SERVICE_OWNERSHIP_UNKNOWN.value, owner="operator"))
        else:
            mismatch = []
            if config.service.image_path and record.image_path.lower() != config.service.image_path.lower():
                mismatch.append("image_path")
            if config.service.python_class and record.python_class.lower() != config.service.python_class.lower():
                mismatch.append("python_class")
            if config.service.account and record.account.lower() != config.service.account.lower():
                mismatch.append("account")
            if list(record.failure_actions) != list(RECOVERY_ACTIONS) or not record.failure_on_non_crash or record.failure_reset_seconds != 86400:
                mismatch.append("recovery")
            checks.append(_check("service", "pass" if not mismatch else "fail", detail="matches" if not mismatch else "mismatch:" + ",".join(mismatch), cause=None if not mismatch else ErrorCode.SERVICE_MISMATCH.value, owner="operator", duration_ms=int((monotonic() - started) * 1000)))
    failed = [c["name"] for c in checks if c["status"] == "fail"]
    return {"checks": checks, "ok": not failed, "failed": failed}


def run_doctor(
    system: System,
    root: Path,
    instance_dir: Path,
    instance_name: str,
    *,
    offline: bool = False,
    timeout_seconds: float = 30.0,
    transport=None,
    sql_adapter: SqlAdapter | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    started = monotonic()
    deadline = started + max(0.0, timeout_seconds)
    checks: list[dict[str, Any]] = []

    def add(name: str, status: str, *, evidence: str = "measured", detail: str = "", cause: str | None = None, owner: str | None = None, retryable: bool = False, duration_ms: int = 0) -> None:
        checks.append(_check(name, status, evidence=evidence, detail=detail, cause=cause, owner=owner, retryable=retryable, duration_ms=duration_ms))

    t = monotonic()
    add("platform", "pass" if system.is_windows_x64() else "fail", detail="windows_x64" if system.is_windows_x64() else "not_windows_x64", cause=None if system.is_windows_x64() else ErrorCode.NOT_WINDOWS.value, owner="platform", duration_ms=int((monotonic() - t) * 1000))
    t = monotonic()
    py_ok = tuple(system.info().python_version[:2]) == (3, 12)
    add("python", "pass" if py_ok else "fail", detail="python_3.12" if py_ok else "unsupported_python", cause=None if py_ok else ErrorCode.UNSUPPORTED_PYTHON.value, owner="platform", duration_ms=int((monotonic() - t) * 1000))
    t = monotonic()
    drivers = {d.lower() for d in system.odbc_drivers()}
    odbc_ok = FIXED_SQL_DRIVER.lower() in drivers
    add("odbc_driver", "pass" if odbc_ok else "fail", detail="odbc18_present" if odbc_ok else "odbc18_missing", cause=None if odbc_ok else ErrorCode.MISSING_ODBC_DRIVER.value, owner="platform", duration_ms=int((monotonic() - t) * 1000))

    store = CredentialStore(instance_dir, None, system=system)
    config: InstanceConfig | None = None
    t = monotonic()
    try:
        config = store.read_config_only()
        add("config", "pass", detail="config_valid", duration_ms=int((monotonic() - t) * 1000))
    except WorkerError as exc:
        add("config", "fail", detail=exc.code.value, cause=exc.code.value, owner="operator", duration_ms=int((monotonic() - t) * 1000))
    caller = system.current_user()
    service_context_state = "unavailable"
    service_context_evidence = "unavailable"
    configured_account = config.service.account if config is not None else None
    if configured_account and caller and caller.lower() == configured_account.lower():
        service_context_state = "measured"
        service_context_evidence = "measured"
    add(
        "service_context",
        "pass" if service_context_state == "measured" else "unknown",
        evidence=service_context_evidence,
        detail="configured_service_account" if service_context_state == "measured" else "not_running_under_configured_service_account",
        cause=None if service_context_state == "measured" else "service_identity_unavailable",
        owner="operator",
    )

    ca_ok = False
    if config is not None:
        t = monotonic()
        ca_ok = Path(config.ca_bundle).is_file()
        add("ca_bundle", "pass" if ca_ok else "fail", detail="readable" if ca_ok else "missing_or_unreadable", cause=None if ca_ok else ErrorCode.CA_BUNDLE_MISSING.value, owner="security", duration_ms=int((monotonic() - t) * 1000))
        if config.runtime_release:
            t = monotonic()
            release_dir = root / "releases" / config.runtime_release
            ok, reason = verify_release_dir(release_dir, expected_worker_sha=config.installed_hashes.get("worker.py"))
            add("runtime_release", "pass" if ok else "fail", detail=reason, cause=None if ok else ErrorCode.RUNTIME_BUILD_FAILED.value, owner="release", duration_ms=int((monotonic() - t) * 1000))
        else:
            add("runtime_release", "fail", detail="runtime_release_missing", cause=ErrorCode.RUNTIME_NOT_FOUND.value, owner="release")

    t = monotonic()
    try:
        cred_info = store.inspect_credential()
        cred_ok = bool(cred_info.get("present") and cred_info.get("valid_digest"))
        add("credential", "pass" if cred_ok else "fail", detail="present" if cred_ok else "missing_or_invalid", cause=None if cred_ok else ErrorCode.CREDENTIAL_ERROR.value, owner="security", duration_ms=int((monotonic() - t) * 1000))
    except WorkerError as exc:
        add("credential", "fail", detail=exc.code.value, cause=exc.code.value, owner="security", duration_ms=int((monotonic() - t) * 1000))

    t = monotonic()
    service_name = config.service.name if config is not None else _expected_service_name(instance_dir, instance_name)
    record, query_error = _service_query(system, service_name)
    if query_error:
        add("service_inventory", "fail", detail=query_error, cause=query_error, owner="operator", duration_ms=int((monotonic() - t) * 1000))
    elif record is None:
        add("service_inventory", "info", detail="not_installed", duration_ms=int((monotonic() - t) * 1000))
    else:
        ownership_ok = config is not None and record.install_id == config.service.install_id
        add("service_inventory", "pass" if ownership_ok else "fail", detail="owned" if ownership_ok else "ownership_unknown", cause=None if ownership_ok else ErrorCode.SERVICE_OWNERSHIP_UNKNOWN.value, owner="operator", duration_ms=int((monotonic() - t) * 1000))

    if offline:
        add("network_preflight", "skipped", evidence="unavailable", detail="offline_validation_no_requests", duration_ms=0)
    elif config is None or not ca_ok:
        add("network_preflight", "skipped", evidence="unavailable", detail="config_or_ca_unavailable", duration_ms=0)
    else:
        remaining = deadline - monotonic()
        if remaining <= 0.05:
            add("network_preflight", "fail", evidence="unavailable", detail="total_deadline_exceeded", cause=ErrorCode.NETWORK_TIMEOUT.value, owner="network", retryable=True)
        else:
            t = monotonic()
            policy = NetworkPolicy.from_config(config, system)
            client = None
            try:
                client = policy.create_client(system=system, transport=transport, timeout=min(NETWORK_TIMEOUT_SECONDS, max(0.1, remaining)))
                obs = probe_preflight(client, policy=policy, timeout=min(NETWORK_TIMEOUT_SECONDS, max(0.1, remaining)))
                duration = int((monotonic() - t) * 1000)
                if obs.ok:
                    add("network_preflight", "pass", detail="anonymous_401_http11_realm", duration_ms=duration)
                else:
                    add("network_preflight", "fail", detail=obs.category, cause=obs.code, owner="network", retryable=obs.retried, duration_ms=duration)
            except WorkerError as exc:
                add("network_preflight", "fail", detail=exc.code.value, cause=exc.code.value, owner=exc.owner, retryable=exc.retryable, duration_ms=int((monotonic() - t) * 1000))
            except Exception:
                add("network_preflight", "fail", detail="network_client_failed", cause=ErrorCode.NETWORK_UNEXPECTED.value, owner="network", retryable=True, duration_ms=int((monotonic() - t) * 1000))
            finally:
                if client is not None:
                    try:
                        client.close()
                    except Exception:
                        pass

    sql_check_status = "skipped"
    if offline:
        add("sql_probe", "skipped", evidence="unavailable", detail="offline_validation_no_requests", duration_ms=0)
    elif config is None or config.sql is None:
        add("sql_probe", "skipped", evidence="unavailable", detail="sql_target_unavailable", owner="operator", duration_ms=0)
    elif service_context_state != "measured":
        add("sql_probe", "unknown", evidence="unavailable", detail="service_identity_unavailable", cause="service_identity_unavailable", owner="operator")
    else:
        remaining = deadline - monotonic()
        t = monotonic()
        if remaining <= 0.05:
            add("sql_probe", "fail", evidence="unavailable", detail="total_deadline_exceeded", cause=ErrorCode.NETWORK_TIMEOUT.value, owner="operator", retryable=True)
        else:
            adapter = sql_adapter or PyodbcSqlAdapter()
            box: dict[str, Any] = {}
            def _run_sql() -> None:
                try:
                    adapter.run_probe(config.sql.connection_string())  # type: ignore[union-attr]
                    box["status"] = "pass"
                except SqlProbeError as exc:
                    box["exc"] = exc
                except Exception:
                    box["other"] = True
            worker = threading.Thread(target=_run_sql, name="doctor-sql", daemon=True)
            worker.start()
            worker.join(timeout=max(0.01, min(remaining, 35.0)))
            duration = int((monotonic() - t) * 1000)
            if worker.is_alive():
                add("sql_probe", "fail", detail="total_deadline_exceeded", cause=ErrorCode.NETWORK_TIMEOUT.value, owner="dba", retryable=True, duration_ms=duration)
            elif "exc" in box:
                exc = box["exc"]
                add("sql_probe", "fail", detail=exc.category, cause="sql:" + exc.category, owner="dba", retryable=not exc.terminal, duration_ms=duration)
            elif "other" in box:
                add("sql_probe", "fail", detail="sql_probe_failed", cause="sql:sql_error", owner="dba", retryable=True, duration_ms=duration)
            else:
                add("sql_probe", "pass", detail="read_only_probe_ok", duration_ms=duration)

    counts: dict[str, int] = {}
    for item in checks:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    elapsed = int((monotonic() - started) * 1000)
    failed = [c["name"] for c in checks if c["status"] == "fail"]
    return {
        "checks": checks,
        "counts": counts,
        "ok": not failed,
        "failed": failed,
        "offline": bool(offline),
        "caller": {"user": sanitize_text(caller, max_bytes=128), "service_context": service_context_state},
        "deadline_seconds": timeout_seconds,
        "duration_ms": elapsed,
        "deadline_exceeded": monotonic() > deadline,
        "evidence_labels": ["measured", "stale", "unavailable"],
    }


def build_export(
    system: System,
    root: Path,
    instance_dir: Path,
    instance_name: str,
    *,
    lines: int = 100,
    monotonic: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    scrubber = SecretScrubber()
    store = CredentialStore(instance_dir, None, system=system)
    config_summary: dict[str, Any] = {"available": False}
    try:
        config = store.read_config_only()
        config_summary = {
            "available": True,
            "instance": config.instance,
            "root": sanitize_text(config.root, scrubber=scrubber, max_bytes=512),
            "server_url": config.server_url,
            "task_type": config.task_type,
            "worker_id": config.worker_id,
            "http2_enabled": config.http2_enabled,
            "ca_bundle": sanitize_text(config.ca_bundle, scrubber=scrubber, max_bytes=512),
            "sql_target": {"host": sanitize_text(config.sql.host, scrubber=scrubber, max_bytes=256), "port": config.sql.port, "database": sanitize_text(config.sql.database, scrubber=scrubber, max_bytes=128)} if config.sql else None,
            "network": {"mode": config.network.mode, "proxy_present": bool(config.network.proxy_url)},
            "runtime_release": config.runtime_release,
            "config_revision": config.config_revision,
            "setup_phase": config.setup_phase,
            "service": {"name": config.service.name, "account_present": bool(config.service.account), "install_id": config.service.install_id},
        }
    except WorkerError:
        pass
    public_path = instance_dir / "state" / "public.json"
    public_status: dict[str, Any] | None = None
    try:
        raw = json.loads(public_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            public_status = raw
    except Exception:
        public_status = None
    health = None
    snapshot = read_snapshot(instance_dir)
    if snapshot is not None:
        try:
            health = health_from_dict(snapshot.to_dict()).to_dict()
        except WorkerError:
            health = None
    logs: list[dict[str, Any]] = []
    log_error: str | None = None
    try:
        logs = read_log_records(instance_dir / "logs" / "worker.log", max_lines=max(0, min(lines, 500)), scrubber=scrubber)
    except WorkerError as exc:
        log_error = exc.code.value
    except Exception:
        log_error = "log_read_failed"
    try:
        validate = validate_instance(system, root, instance_dir, instance_name)
    except Exception:
        validate = {"checks": [], "ok": False, "failed": ["validation_failed"]}
    info = system.info()
    service_state = read_service_state(instance_dir)
    failure_state = FailureStore(instance_dir).load()
    export = {
        "schema": "comex-worker-cli/diagnostic-export/v1",
        "generated_utc": system.now_utc(),
        "cli_version": "0.1.0",
        "platform": {"system": info.platform, "machine": sanitize_text(info.machine, max_bytes=64), "python": ".".join(str(x) for x in info.python_version), "elevated": info.elevated},
        "root": sanitize_text(str(root), scrubber=scrubber, max_bytes=512),
        "instance": sanitize_text(instance_name, scrubber=scrubber, max_bytes=64),
        "public_status": public_status,
        "config_summary": config_summary,
        "validation": validate,
        "health": health,
        "service_state": service_state,
        "failure_state": {"blocked": failure_state.get("blocked"), "events": len(failure_state.get("events", [])), "blocked_utc": failure_state.get("blocked_utc")},
        "logs": logs,
        "log_error": log_error,
        "data_policy": "sanitized allowlisted fields only; credentials and raw SDK/HTTP/SQL payloads excluded",
    }
    return export
