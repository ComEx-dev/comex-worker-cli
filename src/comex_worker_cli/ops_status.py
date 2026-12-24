"""Status, inventory, validate, doctor, export and docker operations."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .bundle import instance_service_class_string
from .contract import CommandResult, Outcome
from .diagnostics import build_export, run_doctor, validate_instance
from .docker_checks import docker_summary, run_docker_checks
from .errors import ErrorCode, WorkerError
from .fs import atomic_write_json
from .health import HealthThresholds, ServiceEvaluator, parse_utc, read_snapshot, wait_ready
from .limits import FIXED_SERVER_URL, HEARTBEAT_CRITICAL_SECONDS, HEARTBEAT_WARNING_SECONDS, READINESS_MAX_SNAPSHOT_AGE_SECONDS
from .names import instance_dir_for, validate_instance_name
from .ops_common import (
    OperationContext,
    collect_config_dirs,
    public_or_config_fields,
    query_service,
    read_config_safe,
    resolve_paths,
    run_result,
    service_snapshot,
    store_for,
)
from .platform_types import ServiceAccessError, ServiceRecord
from .runtime_state import FailureStore, read_public_status, read_service_state

PREFIX = "ComexConductorWorker"


def _parse_now(system) -> datetime:
    parsed = parse_utc(system.now_utc())
    return parsed or datetime.now(timezone.utc)


def _collect_status(ctx: OperationContext, resolved) -> dict[str, Any]:
    config, err = read_config_safe(ctx, resolved.instance_dir)
    public = read_public_status(resolved.instance_dir) or {}
    if config is None and not public:
        if err is not None and err.code != ErrorCode.NOT_INITIALIZED:
            raise err
        raise WorkerError(ErrorCode.NOT_INITIALIZED, "The selected instance is not initialized.")
    fields: dict[str, Any] = {}
    if config is not None:
        fields = {
            "service_name": config.service.name,
            "install_id": config.service.install_id,
            "python_class": config.service.python_class or instance_service_class_string(config),
            "image_path": config.service.image_path,
            "service_account": config.service.account,
            "worker_id": config.worker_id,
            "config_revision": config.config_revision,
            "pair_generation": config.active_pair_generation,
            "runtime_release": config.runtime_release,
            "setup_phase": config.setup_phase,
            "credential_present": bool(public.get("credential_present", False)),
        }
    else:
        fields = {
            "service_name": public.get("service_name") or resolved.service_name,
            "install_id": public.get("install_id"),
            "python_class": public.get("python_class"),
            "image_path": public.get("image_path"),
            "service_account": public.get("service_account"),
            "worker_id": public.get("worker_id"),
            "config_revision": public.get("config_revision"),
            "pair_generation": public.get("pair_generation"),
            "runtime_release": public.get("runtime_release"),
            "setup_phase": public.get("setup_phase"),
            "credential_present": bool(public.get("credential_present", False)),
        }
    service_name = fields.get("service_name") or resolved.service_name
    record: ServiceRecord | None = None
    service_accessible = True
    service_error: str | None = None
    try:
        record = query_service(ctx, service_name)
    except WorkerError as exc:
        service_accessible = False
        service_error = exc.code.value
        record = None
    cred_present = bool(fields.get("credential_present"))
    if config is not None:
        try:
            info = store_for(ctx, resolved.instance_dir).inspect_credential()
            cred_present = bool(info.get("present") and info.get("valid_digest"))
        except WorkerError:
            pass
    service_state = read_service_state(resolved.instance_dir)
    failure_store = FailureStore(resolved.instance_dir)
    failure_blocked = failure_store.is_blocked() or bool(service_state and service_state.get("blocked"))
    snapshot = read_snapshot(resolved.instance_dir)
    now = _parse_now(ctx.system)
    evaluator = ServiceEvaluator(
        now=now,
        thresholds=HealthThresholds(
            warning_seconds=HEARTBEAT_WARNING_SECONDS,
            critical_seconds=HEARTBEAT_CRITICAL_SECONDS,
            readiness_max_age_seconds=READINESS_MAX_SNAPSHOT_AGE_SECONDS,
        ),
    )
    readiness = evaluator.evaluate(
        snapshot,
        record if service_accessible else None,
        expected_worker_id=fields.get("worker_id"),
        expected_config_revision=fields.get("config_revision"),
        expected_pair_generation=fields.get("pair_generation"),
        service_failure_class=(service_state.get("failure_class") if service_state else None),
        failure_blocked=failure_blocked,
    )
    fresh = readiness.get("evidence", {}).get("snapshot") == "measured"
    credential_state = "stored_unverified"
    if not cred_present:
        credential_state = "missing"
    elif fresh and snapshot is not None and snapshot.worker_id == fields.get("worker_id") and snapshot.poll_outcome == "ok":
        credential_state = "verified"
    elif fresh and snapshot is not None and snapshot.poll_outcome == "auth_failed":
        credential_state = "rejected"
    pending_restart = any(c.get("name") == "active_inputs" and c.get("status") != "pass" for c in readiness.get("checks", []))
    service_info = service_snapshot(record) if service_accessible else {
        "installed": None,
        "state": "inaccessible",
        "start_type": "unknown",
        "account": None,
        "image_path": None,
        "python_class": None,
        "install_id": None,
        "recovery_actions": [],
        "failure_on_non_crash": False,
        "failure_reset_seconds": 0,
        "error": service_error,
    }
    installed = bool(record is not None) if service_accessible else None
    if not service_accessible:
        observed_state = "inaccessible"
    elif record is None:
        observed_state = "not_installed"
    else:
        observed_state = record.state
    return {
        "instance": resolved.instance_key,
        "instance_dir": str(resolved.instance_dir),
        "root": str(resolved.root),
        "installed": installed,
        "service": service_info,
        "service_accessible": service_accessible,
        "service_error": service_error,
        "state": observed_state,
        "start_type": record.start_type if record is not None else "unknown",
        "account": record.account if record is not None else fields.get("service_account"),
        "worker_id": fields.get("worker_id"),
        "credential_present": cred_present,
        "credential_state": credential_state,
        "credential_verification": "verified_by_runtime_evidence" if credential_state == "verified" else ("rejected_by_runtime_evidence" if credential_state == "rejected" else "stored_unverified"),
        "config_revision": fields.get("config_revision"),
        "pair_generation": fields.get("pair_generation"),
        "generations": {
            "active_config_revision": fields.get("config_revision"),
            "active_pair_generation": fields.get("pair_generation"),
            "runtime_config_revision": snapshot.config_revision if snapshot is not None else None,
            "runtime_pair_generation": snapshot.pair_generation if snapshot is not None else None,
            "runtime_credential_generation": snapshot.credential_generation if snapshot is not None else None,
            "pending_restart": pending_restart,
        },
        "setup_phase": fields.get("setup_phase"),
        "active_release": fields.get("runtime_release"),
        "pending_restart": pending_restart,
        "readiness": readiness,
        "service_state": service_state,
        "failure_blocked": failure_blocked,
        "log_path": str(resolved.instance_dir / "logs" / "worker.log"),
        "expected": fields,
    }


def _status_human(data: dict[str, Any]) -> str:
    lines = [
        f"instance: {data['instance']}",
        f"installed: {'yes' if data['installed'] else ('unknown' if data['installed'] is None else 'no')}",
        f"state: {data['state']}",
        f"start: {data['start_type']}",
        f"account: {data['account'] or 'unknown'}",
        f"worker id: {data['worker_id'] or 'unknown'}",
        f"credentials: {'present' if data['credential_present'] else 'missing'} ({data['credential_state']})",
        f"active release: {data['active_release'] or 'none'}",
        f"pending restart: {'yes' if data['pending_restart'] else 'no'}",
        f"ready: {'yes' if data['readiness']['ready'] else 'no'} (sql: {data['readiness']['sql_ok']}, end-to-end: {data['readiness']['end_to_end']})",
        f"log: {data['log_path']}",
    ]
    if data.get("service_error"):
        lines.append(f"service error: {data['service_error']}")
    return "\n".join(lines)


def op_status(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    if args.get("all"):
        if ctx.instance is not None:
            raise WorkerError(ErrorCode.USAGE, "Conflicting selectors: --all cannot be combined with --instance.")
        if args.get("wait_ready"):
            raise WorkerError(ErrorCode.USAGE, "Conflicting options: --all is a read-only inventory; --wait-ready targets one instance.")
        return op_status_all(ctx, args)
    resolved = resolve_paths(ctx)
    wait = bool(args.get("wait_ready"))
    timeout_raw = args.get("timeout", 30.0)
    try:
        timeout = float(timeout_raw)
    except (TypeError, ValueError):
        raise WorkerError(ErrorCode.INVALID_INPUT, "--timeout must be a number of seconds.") from None
    if timeout < 0:
        raise WorkerError(ErrorCode.INVALID_INPUT, "--timeout must not be negative.")
    if wait:
        def _evaluate() -> dict[str, Any]:
            try:
                return _collect_status(ctx, resolved)
            except WorkerError:
                raise
        report, timed_out = wait_ready(lambda: _evaluate()["readiness"], timeout_seconds=timeout, poll_interval=min(0.5, max(0.05, timeout / 20.0)), clock=ctx.monotonic, sleep=time.sleep)
        last = _evaluate()
        last["wait_ready"] = {"ready": report.get("ready", False), "timed_out": timed_out, "timeout_seconds": timeout}
        if not report.get("ready"):
            raise WorkerError(
                ErrorCode.READY_TIMEOUT,
                "Service did not become ready within the deadline.",
                exit_code=1,
                details={"instance": resolved.instance_key, "readiness": report, "status": {k: v for k, v in last.items() if k != "readiness"}},
            )
        data = last
        return run_result(data, human=_status_human(data) + "\n[ok] ready")
    data = _collect_status(ctx, resolved)
    running = data["service_accessible"] and data["state"] == "running"
    return run_result(
        data,
        outcome=Outcome.SUCCESS if running else Outcome.FAILED,
        exit_code=0 if running else 1,
        human=_status_human(data),
    )


def _expected_instance_dirs(root: Path, system) -> tuple[dict[str, dict[str, Any]], list[str]]:
    expected: dict[str, dict[str, Any]] = {}
    unreadable: list[str] = []
    for directory in collect_config_dirs(root):
        public = read_public_status(directory)
        config = None
        try:
            config, _err = read_config_safe_for_root(directory, system)
        except Exception:
            config = None
        if public is None and config is None:
            marker = any((directory / name).exists() for name in ("config.json", "state/active.json", "state/public.json"))
            if marker:
                name = "default" if directory == root else directory.name
                unreadable.append(name)
                expected[name] = {
                    "instance": name,
                    "service_name": None,
                    "install_id": None,
                    "python_class": None,
                    "image_path": None,
                    "service_account": None,
                    "worker_id": "unknown",
                    "runtime_release": None,
                    "setup_phase": "unknown",
                    "config_revision": None,
                    "pair_generation": None,
                    "source": "unreadable",
                }
            continue
        if config is not None:
            name = config.instance
            fields = {
                "instance": name,
                "service_name": config.service.name,
                "install_id": config.service.install_id,
                "python_class": config.service.python_class or instance_service_class_string(config),
                "image_path": config.service.image_path,
                "service_account": config.service.account,
                "worker_id": config.worker_id,
                "runtime_release": config.runtime_release,
                "setup_phase": config.setup_phase,
                "config_revision": config.config_revision,
                "pair_generation": config.active_pair_generation,
                "source": "config",
            }
        else:
            name = public.get("instance") or ("default" if directory == root else directory.name)
            fields = {
                "instance": name,
                "service_name": public.get("service_name"),
                "install_id": public.get("install_id"),
                "python_class": public.get("python_class"),
                "image_path": public.get("image_path"),
                "service_account": public.get("service_account"),
                "worker_id": public.get("worker_id"),
                "runtime_release": public.get("runtime_release"),
                "setup_phase": public.get("setup_phase"),
                "config_revision": public.get("config_revision"),
                "pair_generation": public.get("pair_generation"),
                "source": "public_view",
            }
        expected[name] = fields
    return expected, unreadable


def read_config_safe_for_root(directory: Path, system):
    from .credentials import CredentialStore

    try:
        return CredentialStore(directory, None, system=system).read_config_only(), None
    except WorkerError as exc:
        return None, exc


def _parse_service_instance(name: str) -> tuple[str | None, bool]:
    if name == PREFIX:
        return "default", True
    prefix = PREFIX + "-"
    if not name.startswith(prefix):
        return None, False
    suffix = name[len(prefix):]
    try:
        validate_instance_name(suffix)
        return suffix, True
    except WorkerError:
        return None, False


def op_status_all(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    root = ctx.system.canonicalize_root(str(ctx.root))
    policy = args.get("policy") or "strict"
    if policy not in {"strict", "desired"}:
        raise WorkerError(ErrorCode.INVALID_INPUT, "--policy must be strict or desired.")
    expected, unreadable_expected = _expected_instance_dirs(root, ctx.system)
    visibility: dict[str, Any] = {
        "root": str(root),
        "scm_available": True,
        "scm_error": None,
        "expected_sources": ["root", "instances/*"],
        "observed_services_count": 0,
        "unreadable_expected": unreadable_expected,
        "complete": not unreadable_expected,
    }
    names: list[str] = []
    try:
        names = sorted(ctx.system.service_backend().list_names(PREFIX))
    except ServiceAccessError:
        visibility["scm_available"] = False
        visibility["scm_error"] = ErrorCode.SERVICE_INACCESSIBLE.value
        visibility["complete"] = False
    except WorkerError as exc:
        visibility["scm_available"] = False
        visibility["scm_error"] = exc.code.value
        visibility["complete"] = False
    except Exception:
        visibility["scm_available"] = False
        visibility["scm_error"] = ErrorCode.SERVICE_OPERATION_FAILED.value
        visibility["complete"] = False
    rows: list[dict[str, Any]] = []
    for name in names:
        instance, valid_name = _parse_service_instance(name)
        record: ServiceRecord | None = None
        accessible = True
        query_error: str | None = None
        try:
            record = query_service(ctx, name)
        except WorkerError as exc:
            accessible = False
            query_error = exc.code.value
        exp = expected.get(instance) if instance is not None else None
        exp_unreadable = bool(exp is not None and exp.get("source") == "unreadable")
        ownership = "foreign"
        kind = "foreign"
        if exp_unreadable:
            kind = "unknown"
            ownership = "unknown"
        elif not valid_name:
            kind = "foreign"
            ownership = "foreign_prefix"
        elif not accessible or record is None:
            kind = "unknown"
            ownership = "unknown"
        elif exp is None:
            kind = "unmanaged"
            ownership = "unmanaged"
        elif record.install_id != exp.get("install_id"):
            kind = "foreign"
            ownership = "foreign_install_id"
        else:
            kind = "managed"
            ownership = "owned"
        mismatch: list[str] = []
        if kind == "managed" and record is not None and exp is not None:
            if exp.get("image_path") and (record.image_path or "").lower() != str(exp["image_path"]).lower():
                mismatch.append("image_path")
            if exp.get("python_class") and (record.python_class or "").lower() != str(exp["python_class"]).lower():
                mismatch.append("python_class")
            if exp.get("service_account") and (record.account or "").lower() != str(exp["service_account"]).lower():
                mismatch.append("account")
        worker_id = exp.get("worker_id") if exp is not None else "unknown"
        rows.append({
            "service_name": name,
            "instance": instance if valid_name else "foreign",
            "kind": kind,
            "ownership": ownership,
            "expected_slot": valid_name and instance in expected,
            "accessible": accessible,
            "state": record.state if record is not None else "unknown",
            "start_type": record.start_type if record is not None else "unknown",
            "install_id": record.install_id if record is not None else None,
            "worker_id": worker_id if worker_id is not None else "unknown",
            "mismatches": mismatch,
            "error": query_error,
        })
    visibility["observed_services_count"] = len(rows)
    managed_rows = [row for row in rows if row["kind"] == "managed"]
    foreign_rows = [row for row in rows if row["kind"] == "foreign"]
    unmanaged_rows = [row for row in rows if row["kind"] == "unmanaged"]
    unknown_rows = [row for row in rows if row["kind"] == "unknown"]
    observed_instances = {row["instance"] for row in managed_rows}
    missing = sorted(name for name in expected if name not in observed_instances)
    visibility["complete"] = bool(visibility["scm_available"] and not unknown_rows and not unreadable_expected)
    state_counts: dict[str, int] = {}
    start_counts: dict[str, int] = {}
    for row in managed_rows:
        state_counts[row["state"]] = state_counts.get(row["state"], 0) + 1
        start_counts[row["start_type"]] = start_counts.get(row["start_type"], 0) + 1
    counts = {
        "workers": len(managed_rows),
        "running": sum(1 for r in managed_rows if r["state"] == "running"),
        "stopped": sum(1 for r in managed_rows if r["state"] == "stopped"),
        "disabled": sum(1 for r in managed_rows if r["start_type"] == "disabled"),
        "expected_total": len(expected),
        "observed_total": len(rows),
        "foreign_count": len(foreign_rows),
        "unmanaged_count": len(unmanaged_rows),
        "unknown_count": len(unknown_rows),
        "missing_count": len(missing),
        "state_counts": state_counts,
        "start_type_counts": start_counts,
    }
    strict_failures: list[str] = []
    if not visibility["scm_available"]:
        strict_failures.append("scm_unavailable")
    if unreadable_expected:
        strict_failures.append("incomplete_visibility")
    if not rows:
        strict_failures.append("no_matching_services")
    for row in rows:
        if not row["accessible"] or row["state"] != "running":
            strict_failures.append(f"{row['service_name']}:{row['state']}")
    desired_failures: list[str] = []
    if not visibility["scm_available"]:
        desired_failures.append("scm_unavailable")
    if unreadable_expected:
        desired_failures.append("incomplete_visibility")
    for name in unreadable_expected:
        desired_failures.append(f"unreadable_instance:{name}")
    if unknown_rows:
        desired_failures.append("unknown_rows")
    for row in foreign_rows:
        desired_failures.append(f"foreign:{row['service_name']}")
    for row in unmanaged_rows:
        desired_failures.append(f"unmanaged:{row['service_name']}")
    for name in missing:
        desired_failures.append(f"missing:{name}")
    for row in managed_rows:
        if row["mismatches"]:
            desired_failures.append(f"mismatch:{row['service_name']}:{','.join(row['mismatches'])}")
        if row["start_type"] == "disabled":
            if row["state"] != "stopped":
                desired_failures.append(f"{row['service_name']}:disabled_not_stopped")
        elif row["start_type"] == "auto":
            if row["state"] != "running":
                desired_failures.append(f"{row['service_name']}:enabled_not_running")
        else:
            desired_failures.append(f"{row['service_name']}:unsupported_start_type:{row['start_type']}")
    if not expected:
        desired_failures.append("no_expected_instances")
    policies = {
        "strict": {"ok": not strict_failures, "failures": strict_failures},
        "desired": {"ok": not desired_failures, "failures": desired_failures},
    }
    selected_ok = policies[policy]["ok"]
    health = {
        "evaluated": False,
        "status": "unknown",
        "service_inventory_certifies_health": False,
        "note": "Service inventory does not certify credentials, polling or SQL success; use worker status/--wait-ready for readiness evidence.",
    }
    data = {
        "policy": policy,
        "policy_ok": selected_ok,
        "visibility": visibility,
        "expected": sorted(expected.keys()),
        "missing": missing,
        "services": rows,
        "foreign": foreign_rows,
        "unmanaged": unmanaged_rows,
        "unknown": unknown_rows,
        "counts": counts,
        "policies": policies,
        "health": health,
        "totals": {"workers": counts["workers"], "running": counts["running"], "stopped": counts["stopped"], "disabled": counts["disabled"]},
        "workers": counts["workers"],
        "running": counts["running"],
        "stopped": counts["stopped"],
        "disabled": counts["disabled"],
    }
    lines = ["service                            instance     state      start     worker id     ownership"]
    for row in rows:
        lines.append(f"{row['service_name']:<34} {str(row['instance']):<12} {row['state']:<10} {row['start_type']:<9} {str(row['worker_id']):<13} {row['ownership']}")
    lines.append(f"workers: {counts['workers']}   running: {counts['running']}   stopped: {counts['stopped']}   disabled: {counts['disabled']}")
    lines.append(f"expected: {counts['expected_total']}   observed: {counts['observed_total']}   missing: {counts['missing_count']}   foreign: {counts['foreign_count']}   unmanaged: {counts['unmanaged_count']}   unknown: {counts['unknown_count']}")
    lines.append(f"policy {policy}: {'PASS' if selected_ok else 'FAIL'}" + ("" if selected_ok else " (" + "; ".join(policies[policy]["failures"]) + ")"))
    if not visibility["scm_available"]:
        lines.append(f"visibility: incomplete ({visibility['scm_error']})")
    return run_result(
        data,
        outcome=Outcome.SUCCESS if selected_ok else Outcome.FAILED,
        exit_code=0 if selected_ok else 1,
        human="\n".join(lines),
    )


def op_validate(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    resolved = resolve_paths(ctx)
    report = validate_instance(ctx.system, resolved.root, resolved.instance_dir, resolved.instance_key, monotonic=ctx.monotonic)
    lines = [f"{'PASS' if c['status']=='pass' else c['status'].upper():<5} {c['name']}: {c['detail']}" for c in report["checks"]]
    if not report["ok"]:
        lines.append("failed: " + ", ".join(report["failed"]))
    return run_result(
        {"instance": resolved.instance_key, **report},
        outcome=Outcome.SUCCESS if report["ok"] else Outcome.FAILED,
        exit_code=0 if report["ok"] else 2,
        human="\n".join(lines),
    )


def op_doctor(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    resolved = resolve_paths(ctx)
    timeout = args.get("timeout", 30.0)
    try:
        timeout = float(timeout)
    except (TypeError, ValueError):
        raise WorkerError(ErrorCode.INVALID_INPUT, "--timeout must be a number of seconds.") from None
    report = run_doctor(
        ctx.system,
        resolved.root,
        resolved.instance_dir,
        resolved.instance_key,
        offline=bool(args.get("offline")),
        timeout_seconds=timeout,
        transport=ctx.transport,
        sql_adapter=ctx.sql_adapter,
        monotonic=ctx.monotonic,
    )
    lines = []
    for item in report["checks"]:
        status = str(item["status"]).upper()
        extra = f" [{item['evidence']}]" if item.get("evidence") else ""
        cause = f" cause={item['cause']}" if item.get("cause") else ""
        lines.append(f"{item['name']:<18} {status:<8}{extra:<14} {item['detail']}{cause} ({item['duration_ms']} ms)")
    lines.append(f"deadline: {report['deadline_seconds']}s   elapsed: {report['duration_ms']} ms   offline: {report['offline']}")
    if report["failed"]:
        lines.append("failed: " + ", ".join(report["failed"]))
    return run_result(
        {"instance": resolved.instance_key, **report},
        outcome=Outcome.SUCCESS if report["ok"] else Outcome.FAILED,
        exit_code=0 if report["ok"] else 1,
        human="\n".join(lines),
    )


def op_export(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    resolved = resolve_paths(ctx)
    lines_raw = args.get("lines", 100)
    try:
        lines = int(lines_raw)
    except (TypeError, ValueError):
        raise WorkerError(ErrorCode.INVALID_INPUT, "--lines must be an integer.") from None
    if lines < 0 or lines > 500:
        raise WorkerError(ErrorCode.INVALID_INPUT, "--lines must be between 0 and 500 for exports.")
    export = build_export(ctx.system, resolved.root, resolved.instance_dir, resolved.instance_key, lines=lines, monotonic=ctx.monotonic)
    output_path = args.get("output")
    data: dict[str, Any] = {"instance": resolved.instance_key, "export": export}
    human = "diagnostic export generated (sanitized; credentials and raw payloads excluded)"
    if output_path:
        path = Path(output_path)
        atomic_write_json(path, export, mode=0o600)
        data["output_path"] = str(path)
        human += f"\nfile: {path}"
    return run_result(data, human=human)


def op_docker(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    checks = run_docker_checks(ctx.system, monotonic=ctx.monotonic)
    summary = docker_summary(checks)
    lines = []
    for item in checks:
        remedy = f"  fix: {item['remedy']}" if item.get("remedy") else ""
        lines.append(f"{item['name']:<18} {item['status']:<5} {item['detail']}{remedy}")
    counts = summary["counts"]
    lines.append(f"summary: PASS={counts['PASS']} WARN={counts['WARN']} FAIL={counts['FAIL']} SKIPPED={counts['SKIPPED']} INFO={counts['INFO']}")
    return run_result(
        summary,
        outcome=Outcome.SUCCESS if summary["ok"] else Outcome.FAILED,
        exit_code=0 if summary["ok"] else 1,
        human="\n".join(lines),
    )
