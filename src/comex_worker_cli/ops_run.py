"""Lifecycle commands: run/install/start/stop/restart/enable/disable/uninstall/rotate-account/logs."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .bundle import instance_service_class_string
from .config import InstanceConfig, ServiceConfig
from .contract import CommandResult, Outcome, utc_now_iso
from .credentials import CredentialStore
from .errors import ErrorCode, WorkerError
from .fs import sha256_file
from .limits import RECOVERY_ACTIONS, RECOVERY_RESET_SECONDS, SERVICE_WAIT_SECONDS
from .logging_safe import BoundedLogWriter, EventLogger, SecretScrubber, format_log_human, parse_since, read_log_records
from .ops_common import (
    OperationContext,
    Resolved,
    apply_acls,
    instance_expected,
    plan_result,
    public_or_config_fields,
    query_service,
    read_config,
    read_config_safe,
    require_platform,
    resolve_paths,
    run_result,
    service_snapshot,
    store_for,
    validate_ownership,
)
from .platform_types import (
    ServiceAccessError,
    ServiceOperationError,
    ServiceRecord,
    ServiceTimeoutError,
)
from .runtime_releases import verify_release_dir
from .runtime_state import FailureStore, read_public_status, read_service_state, write_service_state
from .secret_input import is_gmsa, read_account_password, validate_account

EXIT_PRECONDITION_CREDENTIAL = 2


def _require_initialized(ctx: OperationContext, resolved: Resolved) -> tuple[InstanceConfig | None, dict[str, Any]]:
    config, fields = public_or_config_fields(ctx, resolved)
    return config, fields


def _credential_present(ctx: OperationContext, resolved: Resolved, config: InstanceConfig | None, fields: dict[str, Any]) -> bool:
    if config is not None:
        try:
            info = store_for(ctx, resolved.instance_dir).inspect_credential()
            return bool(info.get("present") and info.get("valid_digest"))
        except WorkerError:
            return bool(fields.get("credential_present"))
    return bool(fields.get("credential_present"))


def _check_runtime_and_drift(ctx: OperationContext, root: Path, instance_dir: Path, config: InstanceConfig) -> None:
    if config.runtime_release is None:
        raise WorkerError(ErrorCode.RUNTIME_NOT_FOUND, "No runtime release is selected for the instance.")
    release_dir = root / "releases" / config.runtime_release
    ok, reason = verify_release_dir(release_dir, expected_worker_sha=config.installed_hashes.get("worker.py"))
    if not ok:
        raise WorkerError(ErrorCode.RUNTIME_NOT_FOUND, "The selected runtime release failed verification.", details={"reason": reason, "release": config.runtime_release})
    for name in ("worker.py", "worker_service.py"):
        expected = config.installed_hashes.get(name)
        path = instance_dir / name
        if expected is None or not path.is_file():
            raise WorkerError(ErrorCode.DRIFT_DETECTED, "A generated instance file is missing; rerun init --apply.")
        try:
            actual = sha256_file(path)
        except OSError:
            raise WorkerError(ErrorCode.DRIFT_DETECTED, "A generated instance file is unreadable.") from None
        if actual != expected:
            raise WorkerError(ErrorCode.DRIFT_DETECTED, "A generated instance file was modified locally; rerun init --force --apply after review.")


def _assert_identity(fields: dict[str, Any], record: ServiceRecord, *, system=None, allow_mismatch: bool = False) -> list[str]:
    mismatches = validate_ownership(record, fields, system=system)
    if mismatches and not allow_mismatch:
        raise WorkerError(
            ErrorCode.SERVICE_MISMATCH,
            "The existing service does not match this instance; uninstall then reinstall it.",
            details={"mismatches": sorted(mismatches), "service": record.name},
        )
    return mismatches


def _require_install_complete(fields: dict[str, Any]) -> None:
    if (
        fields.get("setup_phase") != "installed"
        or not fields.get("image_path")
        or not fields.get("service_account")
    ):
        raise WorkerError(
            ErrorCode.SERVICE_NOT_INSTALLED,
            "The service installation is incomplete; rerun worker run install --apply to reconcile it.",
            exit_code=2,
        )


def _start_service(ctx: OperationContext, name: str) -> str:
    backend = ctx.system.service_backend()
    try:
        return backend.start(name, SERVICE_WAIT_SECONDS)
    except ServiceTimeoutError as exc:
        raise WorkerError(
            ErrorCode.SERVICE_TIMEOUT,
            "Service did not reach running state before the 30-second timeout.",
            exit_code=1,
            details={"observed_state": exc.state, "service": name, "hint": "Inspect worker run status and worker run logs; retry once."},
        ) from None
    except ServiceAccessError:
        raise WorkerError(ErrorCode.SERVICE_INACCESSIBLE, "The Windows service is not accessible.") from None
    except ServiceOperationError as exc:
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, str(exc), details={"service": name}) from None
    except WorkerError:
        raise
    except Exception:
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service start failed.") from None


def _stop_service(ctx: OperationContext, name: str) -> str:
    backend = ctx.system.service_backend()
    try:
        return backend.stop(name, SERVICE_WAIT_SECONDS)
    except ServiceTimeoutError as exc:
        raise WorkerError(
            ErrorCode.SERVICE_TIMEOUT,
            "Service did not reach stopped state before the 30-second timeout.",
            exit_code=1,
            details={"observed_state": exc.state, "service": name, "hint": "Inspect worker run status and worker run logs; no automatic retry loop is performed."},
        ) from None
    except ServiceAccessError:
        raise WorkerError(ErrorCode.SERVICE_INACCESSIBLE, "The Windows service is not accessible.") from None
    except WorkerError:
        raise
    except Exception:
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service stop failed.") from None


def _readback_record(ctx: OperationContext, name: str) -> ServiceRecord:
    record = query_service(ctx, name)
    if record is None:
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service registration was not found after mutation.")
    return record


def _read_stream_data(args: dict[str, Any]) -> tuple[bool, str | None]:
    return bool(args.get("password_stdin")), args.get("account_password_file")


def _install_plan(
    ctx: OperationContext,
    resolved: Resolved,
    config: InstanceConfig | None,
    fields: dict[str, Any],
    record: ServiceRecord | None,
    args: dict[str, Any],
    *,
    start: bool,
) -> CommandResult:
    effects: list[dict[str, Any]] = []
    requires = ["windows_x64", "elevated", "initialized_instance", "stored_credential"]
    credential_ok = _credential_present(ctx, resolved, config, fields)
    if not credential_ok:
        raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "No stored credential is available; run worker auth --apply first.", exit_code=EXIT_PRECONDITION_CREDENTIAL)
    if record is not None:
        mismatches = _assert_identity(fields, record, system=ctx.system)
        if record.start_type == "disabled" and start:
            raise WorkerError(ErrorCode.SERVICE_DISABLED, "Service is disabled; run worker run enable --apply before starting.", exit_code=2)
        if start and record.state != "running":
            effects.append({"action": "start_service", "detail": record.name})
        if record.failure_actions != RECOVERY_ACTIONS or not record.failure_on_non_crash or record.failure_reset_seconds != RECOVERY_RESET_SECONDS:
            effects.append({"action": "repair_service_recovery", "detail": record.name})
        if (
            fields.get("service_account") is None
            or fields.get("image_path") is None
            or fields.get("python_class") is None
            or fields.get("setup_phase") != "installed"
        ):
            effects.append({"action": "reconcile_instance_config", "detail": "persist service identity/account and ACLs"})
        if start:
            requires.append("service_account_if_missing")
        return plan_result(
            "run" if start else "run install",
            resolved.instance_key,
            effects,
            requires,
            extra={"service": record.name, "would_change": bool(effects), "account": fields.get("service_account") or args.get("account")},
        )
    account = args.get("account")
    if not account:
        raise WorkerError(ErrorCode.INVALID_INPUT, "An account is required to install the service (--account DOMAIN\\user).")
    validate_account(account)
    effects.append({"action": "register_service", "detail": f"{resolved.service_name} as {account} with automatic start and recovery 5/15/60s"})
    effects.append({"action": "grant_service_acls", "detail": "read config/credentials, execute approved code, write logs/state"})
    if start:
        effects.append({"action": "start_service", "detail": resolved.service_name})
    if not is_gmsa(account):
        requires.append("service_account_password_input")
    requires.append("service_account_if_missing")
    return plan_result(
        "run" if start else "run install",
        resolved.instance_key,
        effects,
        requires,
        extra={"service": resolved.service_name, "would_change": True, "account": account, "needs_secret_input": not is_gmsa(account)},
    )


def _apply_run_install(ctx: OperationContext, resolved: Resolved, args: dict[str, Any], *, start: bool) -> CommandResult:
    root = resolved.root
    instance_dir = resolved.instance_dir
    require_platform(ctx, elevation=True)
    config = read_config(ctx, instance_dir)
    if config.worker_id is None:
        raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Worker id is not configured; run worker auth --apply first.", exit_code=EXIT_PRECONDITION_CREDENTIAL)
    store = store_for(ctx, instance_dir, with_protector=True)
    try:
        pair = store.read_active_pair(require_credential=True, decrypt=True)
    except WorkerError as exc:
        if exc.code in (ErrorCode.CREDENTIAL_ERROR, ErrorCode.CONFIG_INVALID):
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Stored credentials are missing or unreadable; run worker auth --apply.", exit_code=EXIT_PRECONDITION_CREDENTIAL) from None
        raise
    _check_runtime_and_drift(ctx, root, instance_dir, config)
    fields = {
        "service_name": config.service.name,
        "install_id": config.service.install_id,
        "python_class": config.service.python_class or instance_service_class_string(config),
        "image_path": config.service.image_path,
        "service_account": config.service.account,
    }
    record = query_service(ctx, resolved.service_name) if ctx.system.is_windows_x64() else None
    if record is not None:
        mismatches = _assert_identity(fields, record, system=ctx.system)
        changed = False
        if record.failure_actions != RECOVERY_ACTIONS or not record.failure_on_non_crash or record.failure_reset_seconds != RECOVERY_RESET_SECONDS:
            try:
                ctx.system.service_backend().set_recovery(record.name, RECOVERY_ACTIONS, RECOVERY_RESET_SECONDS, True)
            except Exception:
                raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Could not repair the service recovery configuration.") from None
            changed = True
            record = _readback_record(ctx, resolved.service_name)
        # Reconcile interrupted installs: SCM registration may exist while the
        # config generation/ACLs were not persisted yet.
        reconciled_service = ServiceConfig(
            name=config.service.name,
            display_name=config.service.display_name,
            description=config.service.description,
            account=record.account,
            install_id=config.service.install_id,
            image_path=record.image_path,
            python_class=record.python_class,
        )
        phase = "installed" if config.setup_phase in ("initialized", "authenticated", "new") else config.setup_phase
        reconciled_config = config.with_changes(service=reconciled_service, setup_phase=phase)
        if reconciled_config.to_dict() != config.to_dict():
            blob = store.latest_credential_blob()
            pair = store.write_generation(reconciled_config, credential_blob=blob, increment_config_revision=True)
            config = pair.config
            changed = True
        apply_acls(ctx, root, instance_dir, config)
        if start:
            if record.start_type == "disabled":
                raise WorkerError(ErrorCode.SERVICE_DISABLED, "Service is disabled; run worker run enable --apply before starting.", exit_code=2)
            if record.state != "running":
                _start_service(ctx, record.name)
                changed = True
                record = _readback_record(ctx, record.name)
        data = {
            "instance": resolved.instance_key,
            "service": resolved.service_name,
            "account": record.account,
            "state": record.state,
            "start_type": record.start_type,
            "changed": changed,
            "registration": "unchanged",
            "worker_id": config.worker_id,
            "log_path": str(instance_dir / "logs" / "worker.log"),
        }
        outcome = Outcome.SUCCESS if changed else Outcome.NO_CHANGE
        human = "\n".join([
            f"[ok] service {resolved.service_name}: {record.state}",
            f"start: {record.start_type}",
            f"account: {record.account}",
            f"worker id: {config.worker_id}",
            f"log: {data['log_path']}",
        ])
        return run_result(data, outcome=outcome, human=human)

    # Fresh registration.
    account = args.get("account")
    if not account:
        raise WorkerError(ErrorCode.INVALID_INPUT, "An account is required to install the service (--account DOMAIN\\user).")
    account = validate_account(account)
    stdin_flag, password_file = _read_stream_data(args)
    password = read_account_password(ctx.system, account, stdin_flag=stdin_flag, password_file=password_file, no_input=ctx.no_input)
    try:
        image_path = str(ctx.system.locate_service_host())
    except WorkerError:
        raise
    if not Path(image_path).is_file():
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "The pywin32 service host executable is missing.")
    python_class = instance_service_class_string(config)
    backend = ctx.system.service_backend()
    try:
        backend.install(
            name=resolved.service_name,
            display_name=config.service.display_name,
            description=config.service.description,
            image_path=image_path,
            python_class=python_class,
            account=account,
            password=password,
            install_id=config.service.install_id,
            start_type="auto",
        )
    except ServiceOperationError:
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service registration failed.") from None
    except ServiceAccessError:
        raise WorkerError(ErrorCode.SERVICE_INACCESSIBLE, "The Windows service is not accessible.") from None
    except WorkerError:
        raise
    except Exception:
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service registration failed.") from None
    record = _readback_record(ctx, resolved.service_name)
    mismatches = validate_ownership(record, {"service_name": resolved.service_name, "install_id": config.service.install_id, "python_class": python_class, "image_path": image_path, "service_account": account}, system=ctx.system)
    if mismatches:
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service registration read-back did not match the expected identity/path/account.", details={"mismatches": sorted(mismatches)})
    if record.failure_actions != RECOVERY_ACTIONS or not record.failure_on_non_crash or record.failure_reset_seconds != RECOVERY_RESET_SECONDS or record.start_type != "auto":
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service read-back did not confirm automatic start and the 5/15/60s recovery policy.")
    # Persist service account/image/class and grant ACLs before starting the child.
    new_service = ServiceConfig(
        name=config.service.name,
        display_name=config.service.display_name,
        description=config.service.description,
        account=account,
        install_id=config.service.install_id,
        image_path=image_path,
        python_class=python_class,
    )
    new_config = config.with_changes(service=new_service, setup_phase="installed")
    blob = store.latest_credential_blob()
    new_pair = store.write_generation(new_config, credential_blob=blob, increment_config_revision=True)
    apply_acls(ctx, root, instance_dir, new_pair.config)
    changed = True
    if start:
        _start_service(ctx, resolved.service_name)
        record = _readback_record(ctx, resolved.service_name)
        if record.state != "running":
            raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service did not report running after start.", exit_code=1)
    data = {
        "instance": resolved.instance_key,
        "service": resolved.service_name,
        "account": record.account,
        "state": record.state,
        "start_type": record.start_type,
        "changed": changed,
        "registration": "installed",
        "worker_id": config.worker_id,
        "log_path": str(instance_dir / "logs" / "worker.log"),
    }
    human = "\n".join([
        f"[ok] registered {resolved.service_name} (auto start, recovery 5/15/60 s)",
        ("[ok] started" if start else "[ok] not started; run worker run start --apply"),
        f"account: {record.account}",
        f"worker id: {config.worker_id}",
        f"log: {data['log_path']}",
    ])
    return run_result(data, human=human)


def _plan_lifecycle(
    ctx: OperationContext,
    resolved: Resolved,
    args: dict[str, Any],
    record: ServiceRecord | None,
    fields: dict[str, Any],
    subcommand: str,
) -> CommandResult:
    service = resolved.service_name
    if subcommand == "start":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        _assert_identity(fields, record, system=ctx.system)
        _require_install_complete(fields)
        if record.start_type == "disabled":
            raise WorkerError(ErrorCode.SERVICE_DISABLED, "Service is disabled; run worker run enable --apply before starting.", exit_code=2)
        effects = [] if record.state == "running" else [{"action": "start_service", "detail": service}]
        return plan_result("run start", resolved.instance_key, effects, ["windows_x64", "elevated"], extra={"service": service, "would_change": bool(effects), "observed_state": record.state})
    if subcommand == "stop":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        _assert_identity(fields, record, system=ctx.system)
        _require_install_complete(fields)
        effects = [] if record.state == "stopped" else [{"action": "stop_service", "detail": service}]
        return plan_result("run stop", resolved.instance_key, effects, ["windows_x64", "elevated"], extra={"service": service, "would_change": bool(effects), "observed_state": record.state})
    if subcommand == "restart":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        _assert_identity(fields, record, system=ctx.system)
        _require_install_complete(fields)
        if record.start_type == "disabled":
            raise WorkerError(ErrorCode.SERVICE_DISABLED, "Service is disabled; run worker run enable --apply before starting.", exit_code=2)
        effects = [{"action": "stop_service", "detail": service}, {"action": "start_service", "detail": service}]
        return plan_result("run restart", resolved.instance_key, effects, ["windows_x64", "elevated"], extra={"service": service, "would_change": True})
    if subcommand == "disable":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        _assert_identity(fields, record, system=ctx.system)
        _require_install_complete(fields)
        effects: list[dict[str, Any]] = []
        if record.state != "stopped":
            effects.append({"action": "stop_service", "detail": service})
        if record.start_type != "disabled":
            effects.append({"action": "set_start_type_disabled", "detail": service})
        return plan_result("run disable", resolved.instance_key, effects, ["windows_x64", "elevated"], extra={"service": service, "would_change": bool(effects), "observed_state": record.state, "observed_start_type": record.start_type})
    if subcommand == "enable":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        _assert_identity(fields, record, system=ctx.system)
        _require_install_complete(fields)
        effects = [] if record.start_type == "auto" else [{"action": "set_start_type_auto", "detail": service}]
        return plan_result("run enable", resolved.instance_key, effects, ["windows_x64", "elevated"], extra={"service": service, "would_change": bool(effects), "observed_start_type": record.start_type})
    if subcommand == "uninstall":
        if record is None:
            return plan_result("run uninstall", resolved.instance_key, [], ["windows_x64", "elevated"], extra={"service": service, "would_change": False, "note": "service is already unregistered"})
        validate_ownership(record, fields, system=ctx.system)
        effects = []
        if record.state != "stopped":
            effects.append({"action": "stop_service", "detail": service})
        effects.append({"action": "unregister_service", "detail": service})
        return plan_result("run uninstall", resolved.instance_key, effects, ["windows_x64", "elevated"], extra={"service": service, "would_change": True, "files_removed": False})
    if subcommand == "rotate-account":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        identity_fields = {k: v for k, v in fields.items() if k != "service_account"}
        validate_ownership(record, identity_fields, system=ctx.system)
        _require_install_complete(fields)
        config_account = fields.get("service_account")
        account = args.get("account") or record.account or config_account
        if not account:
            raise WorkerError(ErrorCode.INVALID_INPUT, "No configured service account; pass --account.")
        account = validate_account(account)
        effects = [{"action": "change_service_account_or_password", "detail": f"{service}: {record.account} -> {account}"}]
        requires = ["windows_x64", "elevated"]
        if config_account and config_account.lower() != record.account.lower():
            effects.append({"action": "reconcile_config_account", "detail": f"persist observed SCM account {record.account} and ACLs"})
        if account != record.account:
            effects.append({"action": "update_acl_grants", "detail": f"remove old grants for {record.account}; grant {account}"})
            effects.append({"action": "write_config_generation", "detail": f"service.account={account}"})
        if not is_gmsa(account):
            requires.append("service_account_password_input")
        return plan_result("run rotate-account", resolved.instance_key, effects, requires, extra={"service": service, "would_change": True, "old_account": record.account, "new_account": account, "needs_secret_input": not is_gmsa(account)})
    if subcommand == "reset-failures":
        failure_store = FailureStore(resolved.instance_dir)
        state = failure_store.load()
        service_state = read_service_state(resolved.instance_dir)
        blocked = bool(state.get("blocked")) or bool(service_state and service_state.get("blocked"))
        effects = [{"action": "reset_failure_state", "detail": "clear failure counter and repeated-failure block"}] if (state.get("events") or blocked) else []
        return plan_result("run reset-failures", resolved.instance_key, effects, ["windows_x64", "elevated"], extra={"service": service, "would_change": bool(effects)})
    raise WorkerError(ErrorCode.USAGE, "Unknown run subcommand.")


def op_run(ctx: OperationContext, subcommand: str | None, args: dict[str, Any]) -> CommandResult:
    resolved = resolve_paths(ctx)
    if subcommand == "status":
        raise WorkerError(ErrorCode.USAGE, "status is dispatched separately")
    if subcommand == "logs":
        raise WorkerError(ErrorCode.USAGE, "logs is dispatched separately")
    config, fields = _require_initialized(ctx, resolved)
    record = query_service(ctx, resolved.service_name)
    plan_mode = ctx.is_plan
    if plan_mode:
        if subcommand in (None, "install"):
            return _install_plan(ctx, resolved, config, fields, record, args, start=subcommand is None)
        return _plan_lifecycle(ctx, resolved, args, record, fields, str(subcommand))
    require_platform(ctx, elevation=True)
    if subcommand in (None, "install"):
        return _apply_run_install(ctx, resolved, args, start=subcommand is None)
    # All remaining apply mutations require private config.
    config = read_config(ctx, resolved.instance_dir)
    fields = {
        "service_name": config.service.name,
        "install_id": config.service.install_id,
        "python_class": config.service.python_class or instance_service_class_string(config),
        "image_path": config.service.image_path,
        "service_account": config.service.account,
        "setup_phase": config.setup_phase,
    }
    if subcommand == "start":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        _assert_identity(fields, record, system=ctx.system)
        _require_install_complete(fields)
        if record.start_type == "disabled":
            raise WorkerError(ErrorCode.SERVICE_DISABLED, "Service is disabled; run worker run enable --apply before starting.", exit_code=2)
        if record.state == "running":
            return run_result({"instance": resolved.instance_key, "service": record.name, "state": record.state, "changed": False}, outcome=Outcome.NO_CHANGE, human=f"[ok] {record.name} is already running")
        _start_service(ctx, record.name)
        record = _readback_record(ctx, record.name)
        return run_result({"instance": resolved.instance_key, "service": record.name, "state": record.state, "start_type": record.start_type, "changed": True}, human=f"[ok] started {record.name}; state: {record.state}")
    if subcommand == "stop":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        _assert_identity(fields, record, system=ctx.system)
        _require_install_complete(fields)
        if record.state == "stopped":
            return run_result({"instance": resolved.instance_key, "service": record.name, "state": "stopped", "start_type": record.start_type, "changed": False}, outcome=Outcome.NO_CHANGE, human=f"[ok] {record.name} is already stopped; start type remains {record.start_type}")
        _stop_service(ctx, record.name)
        record = _readback_record(ctx, record.name)
        return run_result({"instance": resolved.instance_key, "service": record.name, "state": record.state, "start_type": record.start_type, "changed": True}, human=f"[ok] stopped {record.name}; start: {record.start_type} (stop is temporary)")
    if subcommand == "restart":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        _assert_identity(fields, record, system=ctx.system)
        _require_install_complete(fields)
        if record.start_type == "disabled":
            raise WorkerError(ErrorCode.SERVICE_DISABLED, "Service is disabled; run worker run enable --apply before starting.", exit_code=2)
        if record.state != "stopped":
            _stop_service(ctx, record.name)
        _start_service(ctx, record.name)
        record = _readback_record(ctx, record.name)
        return run_result({"instance": resolved.instance_key, "service": record.name, "state": record.state, "start_type": record.start_type, "changed": True}, human=f"[ok] restarted {record.name}; state: {record.state}")
    if subcommand == "disable":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        _assert_identity(fields, record, system=ctx.system)
        _require_install_complete(fields)
        changed = False
        if record.start_type == "disabled" and record.state == "stopped":
            return run_result({"instance": resolved.instance_key, "service": record.name, "state": "stopped", "start_type": "disabled", "changed": False}, outcome=Outcome.NO_CHANGE, human=f"[ok] {record.name} is already stopped and disabled")
        if record.state != "stopped":
            try:
                _stop_service(ctx, record.name)
                changed = True
            except WorkerError as exc:
                actual = query_service(ctx, record.name)
                details = {
                    "service": record.name,
                    "state": actual.state if actual else "unknown",
                    "start_type": actual.start_type if actual else record.start_type,
                    "start_type_changed": False,
                }
                if exc.code is ErrorCode.SERVICE_TIMEOUT:
                    raise WorkerError(ErrorCode.SERVICE_TIMEOUT, "Service did not stop in time; start type was left unchanged.", exit_code=1, details=details)
                raise WorkerError(exc.code, exc.message, exit_code=exc.exit_code, details={**exc.details, **details}) from None
        if record.start_type != "disabled":
            try:
                ctx.system.service_backend().set_start_type(record.name, "disabled")
            except Exception:
                actual = query_service(ctx, record.name)
                raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Could not set the service start type to disabled.", exit_code=1, details={"service": record.name, "state": actual.state if actual else "unknown", "start_type": actual.start_type if actual else record.start_type}) from None
            changed = True
        actual = _readback_record(ctx, record.name)
        if actual.start_type != "disabled":
            raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service read-back did not confirm disabled start type.", exit_code=1, details={"state": actual.state, "start_type": actual.start_type})
        return run_result({"instance": resolved.instance_key, "service": record.name, "state": actual.state, "start_type": actual.start_type, "changed": changed}, outcome=Outcome.SUCCESS if changed else Outcome.NO_CHANGE, human=f"[ok] {record.name}: state={actual.state}, start={actual.start_type}")
    if subcommand == "enable":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        _assert_identity(fields, record, system=ctx.system)
        _require_install_complete(fields)
        if record.start_type == "auto":
            return run_result({"instance": resolved.instance_key, "service": record.name, "state": record.state, "start_type": "auto", "changed": False}, outcome=Outcome.NO_CHANGE, human=f"[ok] {record.name} already has automatic start")
        try:
            ctx.system.service_backend().set_start_type(record.name, "auto")
        except Exception:
            raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Could not set the service start type to automatic.") from None
        actual = _readback_record(ctx, record.name)
        if actual.start_type != "auto":
            raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service read-back did not confirm automatic start type.")
        return run_result({"instance": resolved.instance_key, "service": record.name, "state": actual.state, "start_type": actual.start_type, "changed": True, "started": False}, human=f"[ok] start type: auto (not started)")
    if subcommand == "uninstall":
        if record is None:
            return run_result({"instance": resolved.instance_key, "service": resolved.service_name, "changed": False, "files_removed": False}, outcome=Outcome.NO_CHANGE, human="[ok] service was not registered; files kept")
        validate_ownership(record, fields, system=ctx.system)
        if record.state != "stopped":
            _stop_service(ctx, record.name)
        try:
            ctx.system.service_backend().uninstall(record.name)
        except Exception:
            raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service unregistration failed.") from None
        return run_result({"instance": resolved.instance_key, "service": record.name, "changed": True, "files_removed": False}, human=f"[ok] unregistered {record.name}; files, config and credentials kept")
    if subcommand == "rotate-account":
        if record is None:
            raise WorkerError(ErrorCode.SERVICE_NOT_INSTALLED, "The service is not installed for this instance.", exit_code=2)
        identity_fields = {k: v for k, v in fields.items() if k != "service_account"}
        validate_ownership(record, identity_fields, system=ctx.system)
        _require_install_complete(fields)
        store = store_for(ctx, resolved.instance_dir, with_protector=True)
        reconciled = False
        if config.service.account and config.service.account.lower() != record.account.lower():
            # Reconcile a previously interrupted rotate-account before retrying.
            old_account = config.service.account
            new_service = ServiceConfig(
                name=config.service.name,
                display_name=config.service.display_name,
                description=config.service.description,
                account=record.account,
                install_id=config.service.install_id,
                image_path=record.image_path,
                python_class=record.python_class,
            )
            blob = store.latest_credential_blob()
            pair = store.write_generation(config.with_changes(service=new_service), credential_blob=blob, increment_config_revision=True)
            apply_acls(ctx, resolved.root, resolved.instance_dir, pair.config, old_account=old_account)
            config = pair.config
            reconciled = True
        account = args.get("account") or config.service.account or record.account
        if not account:
            raise WorkerError(ErrorCode.INVALID_INPUT, "No configured service account; pass --account.")
        account = validate_account(account)
        if account == record.account and is_gmsa(account):
            return run_result({"instance": resolved.instance_key, "service": record.name, "account": account, "changed": reconciled}, outcome=Outcome.SUCCESS if reconciled else Outcome.NO_CHANGE, human="[ok] gMSA account unchanged" + (" (interrupted rotation reconciled)" if reconciled else ""))
        stdin_flag, password_file = _read_stream_data(args)
        password = read_account_password(ctx.system, account, stdin_flag=stdin_flag, password_file=password_file, no_input=ctx.no_input)
        try:
            ctx.system.service_backend().change_account(record.name, account, password)
        except Exception:
            raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "SCM account/password change failed.") from None
        changed = bool(account != config.service.account) or reconciled
        if account != config.service.account:
            old_account = config.service.account
            new_service = ServiceConfig(
                name=config.service.name,
                display_name=config.service.display_name,
                description=config.service.description,
                account=account,
                install_id=config.service.install_id,
                image_path=config.service.image_path or record.image_path,
                python_class=config.service.python_class or record.python_class,
            )
            new_config = config.with_changes(service=new_service)
            blob = store.latest_credential_blob()
            pair = store.write_generation(new_config, credential_blob=blob, increment_config_revision=True)
            apply_acls(ctx, resolved.root, resolved.instance_dir, pair.config, old_account=old_account)
            config = pair.config
        actual = _readback_record(ctx, record.name)
        if actual.account.lower() != account.lower():
            raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Service read-back did not confirm the account change.", exit_code=1, details={"service": record.name, "account_present": bool(actual.account)})
        return run_result(
            {"instance": resolved.instance_key, "service": record.name, "account": actual.account, "changed": changed, "restart_required": actual.state == "running", "credential_unchanged": True},
            human=f"[ok] service account/password updated for {record.name}; restart the service to apply",
        )
    if subcommand == "reset-failures":
        failure_store = FailureStore(resolved.instance_dir)
        state = failure_store.load()
        service_state = read_service_state(resolved.instance_dir)
        blocked = bool(state.get("blocked")) or bool(service_state and service_state.get("blocked"))
        if not state.get("events") and not blocked:
            return run_result({"instance": resolved.instance_key, "changed": False, "blocked": False}, outcome=Outcome.NO_CHANGE, human="[ok] no failure state to reset")
        failure_store.reset()
        if service_state is not None and service_state.get("blocked"):
            updated = dict(service_state)
            updated["blocked"] = False
            write_service_state(resolved.instance_dir, updated)
        try:
            scrubber = SecretScrubber()
            writer = BoundedLogWriter(resolved.instance_dir / "logs" / "worker.log", scrubber=scrubber)
            try:
                EventLogger(instance=resolved.instance_key, writer=writer, scrubber=scrubber).emit("failure_reset", instance=resolved.instance_key)
            finally:
                writer.close()
        except Exception:
            pass
        return run_result({"instance": resolved.instance_key, "changed": True, "blocked": False}, human="[ok] failure state reset; worker run start --apply may now start the service")
    raise WorkerError(ErrorCode.USAGE, "Unknown run subcommand.")


def resolve_log_request(ctx: OperationContext, args: dict[str, Any]) -> dict[str, Any]:
    resolved = resolve_paths(ctx)
    public = read_public_status(resolved.instance_dir)
    config, err = read_config_safe(ctx, resolved.instance_dir)
    if public is None and config is None:
        if err is not None and err.code is not ErrorCode.NOT_INITIALIZED:
            raise err
        raise WorkerError(ErrorCode.NOT_INITIALIZED, "The selected instance is not initialized.")
    lines_raw = args.get("lines", 50)
    try:
        lines = int(lines_raw)
    except (TypeError, ValueError):
        raise WorkerError(ErrorCode.INVALID_INPUT, "--lines must be an integer.") from None
    if lines < 0 or lines > 10000:
        raise WorkerError(ErrorCode.INVALID_INPUT, "--lines must be between 0 and 10000.")
    since = parse_since(args.get("since"))
    return {
        "instance": resolved.instance_key,
        "log_path": resolved.instance_dir / "logs" / "worker.log",
        "lines": lines,
        "since": since,
        "follow": bool(args.get("follow")),
    }


def op_logs(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    request = resolve_log_request(ctx, args)
    scrubber = SecretScrubber()
    records = read_log_records(request["log_path"], max_lines=request["lines"], since=request["since"], scrubber=scrubber)
    data = {"instance": request["instance"], "log_path": str(request["log_path"]), "lines": request["lines"], "since": args.get("since"), "records": records}
    human = "\n".join(format_log_human(record) for record in records) if records else "(no log records)"
    return run_result(data, human=human)
