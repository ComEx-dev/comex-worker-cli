"""Shared helpers for CLI operations."""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .bundle import instance_service_class_string
from .config import InstanceConfig, config_from_dict
from .contract import CommandResult, Outcome, utc_now_iso
from .credentials import CredentialStore
from .errors import ErrorCode, WorkerError
from .fs import sha256_file
from .limits import (
    DEFAULT_CA_BUNDLE,
    DEFAULT_ROOT,
    FIXED_SQL_DRIVER,
    NETWORK_TIMEOUT_SECONDS,
)
from .names import (
    instance_dir_for,
    service_name_for,
    validate_instance_name,
)
from .network import NetworkPolicy, ensure_preflight, probe_preflight
from .platform_types import ServiceAccessError, ServiceRecord
from .runtime_state import read_public_status
from .sql import SqlTarget, parse_sql_connection, validate_sql_target
from .system import System

USERS_SID = "*S-1-5-32-545"


@dataclass
class OperationContext:
    system: System
    root: str | Path = DEFAULT_ROOT
    instance: str | None = None
    no_input: bool = False
    plan_only: bool = False
    apply: bool = False
    transport: Any = None
    release_builder: Any = None
    sql_adapter: Any = None
    monotonic: Callable[[], float] = time.monotonic

    @property
    def is_plan(self) -> bool:
        return self.plan_only or not self.apply


@dataclass
class Resolved:
    root: Path
    instance_key: str
    instance_dir: Path
    service_name: str


def resolve_paths(ctx: OperationContext) -> Resolved:
    root = ctx.system.canonicalize_root(str(ctx.root) if ctx.root else DEFAULT_ROOT)
    instance_key = "default" if ctx.instance is None else validate_instance_name(ctx.instance)
    instance_dir = instance_dir_for(root, ctx.instance)
    return Resolved(root, instance_key, instance_dir, service_name_for(ctx.instance))


def require_platform(ctx: OperationContext, *, elevation: bool = False) -> None:
    system = ctx.system
    if not system.is_windows_x64():
        raise WorkerError(ErrorCode.NOT_WINDOWS, "This operation requires an approved x64 Windows host.")
    if tuple(system.info().python_version[:2]) != (3, 12):
        raise WorkerError(ErrorCode.UNSUPPORTED_PYTHON, "This CLI requires 64-bit CPython 3.12.")
    if elevation and not system.is_elevated():
        raise WorkerError(ErrorCode.NOT_ELEVATED, "This operation must run from an elevated operator context.")


def require_odbc(system: System) -> None:
    drivers = {d.lower() for d in system.odbc_drivers()}
    if FIXED_SQL_DRIVER.lower() not in drivers:
        raise WorkerError(ErrorCode.MISSING_ODBC_DRIVER, "ODBC Driver 18 for SQL Server is not installed.")


def require_ca(path_text: str) -> Path:
    path = Path(path_text)
    if not path.is_file():
        raise WorkerError(ErrorCode.CA_BUNDLE_MISSING, "Approved CA bundle is missing or unreadable.")
    return path


def store_for(ctx: OperationContext, instance_dir: Path, *, with_protector: bool = False) -> CredentialStore:
    protector = ctx.system.credential_protector() if with_protector else None
    return CredentialStore(instance_dir, protector, system=ctx.system, clock=utc_now_iso)


def read_config_safe(ctx: OperationContext, instance_dir: Path) -> tuple[InstanceConfig | None, WorkerError | None]:
    try:
        return store_for(ctx, instance_dir).read_config_only(), None
    except WorkerError as exc:
        return None, exc


def read_config(ctx: OperationContext, instance_dir: Path) -> InstanceConfig:
    config, error = read_config_safe(ctx, instance_dir)
    if config is None:
        raise error or WorkerError(ErrorCode.NOT_INITIALIZED, "The selected instance is not initialized.")
    return config


def service_backend(ctx: OperationContext):
    try:
        return ctx.system.service_backend()
    except WorkerError:
        raise
    except Exception:
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "The Windows service backend is unavailable.") from None


def query_service(ctx: OperationContext, name: str) -> ServiceRecord | None:
    backend = service_backend(ctx)
    try:
        return backend.query(name)
    except ServiceAccessError:
        raise WorkerError(ErrorCode.SERVICE_INACCESSIBLE, "The Windows service inventory is not accessible.") from None
    except WorkerError:
        raise
    except Exception:
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, "Windows service query failed.") from None


def public_or_config_fields(ctx: OperationContext, resolved: Resolved) -> tuple[InstanceConfig | None, dict[str, Any]]:
    config, error = read_config_safe(ctx, resolved.instance_dir)
    public = read_public_status(resolved.instance_dir) or {}
    if config is not None:
        fields = {
            "service_name": config.service.name,
            "install_id": config.service.install_id,
            "python_class": config.service.python_class or instance_service_class_string(config),
            "image_path": config.service.image_path,
            "service_account": config.service.account,
            "worker_id": config.worker_id,
            "config_revision": config.config_revision,
            "runtime_release": config.runtime_release,
            "setup_phase": config.setup_phase,
            "credential_present": bool(public.get("credential_present", False)),
        }
        return config, fields
    fields = {
        "service_name": public.get("service_name") or resolved.service_name,
        "install_id": public.get("install_id"),
        "python_class": public.get("python_class"),
        "image_path": public.get("image_path"),
        "service_account": public.get("service_account"),
        "worker_id": public.get("worker_id"),
        "config_revision": public.get("config_revision"),
        "runtime_release": public.get("runtime_release"),
        "setup_phase": public.get("setup_phase"),
        "credential_present": bool(public.get("credential_present", False)),
    }
    if not public and config is None:
        if error is not None and error.code in (ErrorCode.NOT_INITIALIZED,):
            raise error
        if error is not None and error.code is ErrorCode.CONFIG_INVALID:
            raise error
        raise WorkerError(ErrorCode.NOT_INITIALIZED, "The selected instance is not initialized.")
    return config, fields


def validate_ownership(record: ServiceRecord | None, fields: dict[str, Any], system: System | None = None) -> list[str]:
    """Validate service ownership/identity. Returns mismatch fields when owned."""
    if record is None:
        return []
    expected_install = fields.get("install_id")
    if not expected_install or record.install_id != expected_install:
        raise WorkerError(
            ErrorCode.SERVICE_OWNERSHIP_UNKNOWN,
            "A service with the selected name exists without matching CLI ownership.",
            details={"service": record.name, "observed_install_id_present": bool(record.install_id)},
        )
    mismatches: list[str] = []
    expected_name = fields.get("service_name")
    if expected_name and record.name != expected_name:
        mismatches.append("service_name")
    expected_class = fields.get("python_class")
    if expected_class and (record.python_class or "").lower() != str(expected_class).lower():
        mismatches.append("python_class")
    expected_image = fields.get("image_path")
    if expected_image and (record.image_path or "").lower() != str(expected_image).lower():
        mismatches.append("image_path")
    expected_account = fields.get("service_account")
    if expected_account and (record.account or "").lower() != str(expected_account).lower():
        mismatches.append("account")
    if system is not None and expected_account and record.account:
        try:
            expected_sid = system.resolve_service_account_sid(str(expected_account)).lstrip("*")
            observed_sid = system.resolve_service_account_sid(str(record.account)).lstrip("*")
            if expected_sid != observed_sid:
                mismatches.append("account_sid")
        except Exception:
            pass
    return mismatches


def service_snapshot(record: ServiceRecord | None) -> dict[str, Any]:
    if record is None:
        return {
            "installed": False,
            "state": "not_installed",
            "start_type": "unknown",
            "account": None,
            "image_path": None,
            "python_class": None,
            "install_id": None,
            "recovery_actions": [],
            "failure_on_non_crash": False,
            "failure_reset_seconds": 0,
        }
    return {
        "installed": True,
        "state": record.state,
        "start_type": record.start_type,
        "account": record.account,
        "image_path": record.image_path,
        "python_class": record.python_class,
        "install_id": record.install_id,
        "recovery_actions": [list(a) for a in record.failure_actions],
        "failure_on_non_crash": record.failure_on_non_crash,
        "failure_reset_seconds": record.failure_reset_seconds,
    }


def collect_config_dirs(root: Path) -> list[Path]:
    dirs: list[Path] = []
    if root.is_dir():
        dirs.append(root)
        instances = root / "instances"
        if instances.is_dir():
            for item in sorted(instances.iterdir()):
                if item.is_dir() and not item.name.startswith("."):
                    dirs.append(item)
    return dirs


def collect_configs(root: Path, system: System) -> list[tuple[Path, InstanceConfig]]:
    result: list[tuple[Path, InstanceConfig]] = []
    for directory in collect_config_dirs(root):
        try:
            store = CredentialStore(directory, None, system=system)
            cfg = store.read_config_only()
        except WorkerError:
            continue
        except Exception:
            continue
        result.append((directory, cfg))
    return result


def accounts_in_use(root: Path, system: System, extra: str | None = None) -> set[str]:
    accounts = {cfg.service.account for _d, cfg in collect_configs(root, system) if cfg.service.account}
    # Include public views so an unreadable config does not drop another
    # instance's service-account grants during a root ACL refresh.
    for directory in collect_config_dirs(root):
        public = read_public_status(directory)
        if public and isinstance(public.get("service_account"), str) and public["service_account"]:
            accounts.add(public["service_account"])
    if extra:
        accounts.add(extra)
    return {a for a in accounts if a}


def apply_acls(ctx: OperationContext, root: Path, instance_dir: Path, config: InstanceConfig | None, *, old_account: str | None = None, release_ids: set[str] | None = None) -> None:
    """Apply the documented restrictive ACL policy (idempotent)."""
    system = ctx.system
    accounts = accounts_in_use(root, system, extra=(config.service.account if config else None))
    # Root: SYSTEM/Administrators full, Users traverse/list, service accounts traverse/list.
    root.mkdir(parents=True, exist_ok=True)
    system.restrict_acl(root, "directory")
    system.grant_acl(root, USERS_SID, "read_execute", "directory")
    for account in sorted(accounts):
        system.grant_acl(root, account, "read_execute", "directory")

    # Releases: shared read/execute for active service accounts only.
    releases_dir = root / "releases"
    if releases_dir.is_dir():
        system.restrict_acl(releases_dir, "directory")
        for account in sorted(accounts):
            system.grant_acl(releases_dir, account, "read_execute", "directory")
        referenced = {cfg.runtime_release for _d, cfg in collect_configs(root, system) if cfg.runtime_release}
        if config is not None and config.runtime_release:
            referenced.add(config.runtime_release)
        if release_ids:
            referenced |= release_ids
        for release_id in sorted(referenced):
            release_dir = releases_dir / release_id
            if release_dir.is_dir():
                system.restrict_acl(release_dir, "directory")
                for account in sorted(accounts):
                    system.grant_acl(release_dir, account, "read_execute", "directory")

    # Instance dir: SYSTEM/Administrators full, Users traverse/list, service account traverse/read.
    instance_dir.mkdir(parents=True, exist_ok=True)
    system.restrict_acl(instance_dir, "directory")
    system.grant_acl(instance_dir, USERS_SID, "read_execute", "directory")
    current_account = config.service.account if config else None
    if current_account:
        system.grant_acl(instance_dir, current_account, "read_execute", "directory")

    logs_dir = instance_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    system.restrict_acl(logs_dir, "directory")
    system.grant_acl(logs_dir, USERS_SID, "read_execute", "directory")
    if current_account:
        system.grant_acl(logs_dir, current_account, "modify", "directory")

    state_dir = instance_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    system.restrict_acl(state_dir, "directory")
    system.grant_acl(state_dir, USERS_SID, "read_execute", "directory")
    if current_account:
        system.grant_acl(state_dir, current_account, "read_execute", "directory")

    runtime_dir = state_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    system.restrict_acl(runtime_dir, "directory")
    system.grant_acl(runtime_dir, USERS_SID, "read_execute", "directory")
    if current_account:
        system.grant_acl(runtime_dir, current_account, "modify", "directory")

    generations_dir = state_dir / "generations"
    if generations_dir.is_dir():
        system.restrict_acl(generations_dir, "directory")
        if current_account:
            system.grant_acl(generations_dir, current_account, "read_execute", "directory")

    # Secure existing generated/config files (never grants other users).
    protected_code = [instance_dir / "worker.py", instance_dir / "worker_service.py"]
    for path in protected_code:
        if path.is_file():
            system.restrict_acl(path, "file")
            if current_account:
                system.grant_acl(path, current_account, "read_execute", "file")
    protected_data: list[Path] = []
    for name in ("config.json", "credentials.bin", "state/active.json"):
        candidate = instance_dir / name
        if candidate.is_file():
            protected_data.append(candidate)
    if generations_dir.is_dir():
        for gen_dir in sorted(generations_dir.iterdir()):
            if not gen_dir.is_dir():
                continue
            for name in ("config.json", "credentials.bin"):
                candidate = gen_dir / name
                if candidate.is_file():
                    protected_data.append(candidate)
            snapshot_dir = gen_dir / "files"
            if snapshot_dir.is_dir():
                for snapshot in sorted(snapshot_dir.iterdir()):
                    if snapshot.is_file():
                        protected_data.append(snapshot)
    for path in protected_data:
        system.restrict_acl(path, "file")
        if current_account:
            system.grant_acl(path, current_account, "read", "file")
    # Public status explicitly readable by authenticated Users (no secrets).
    public = state_dir / "public.json"
    if public.is_file():
        system.restrict_acl(public, "file")
        system.grant_acl(public, USERS_SID, "read", "file")
    if old_account and old_account not in accounts:
        # Restricting/regranting dirs/files above removed old grants; explicitly
        # revoke any lingering old-account grant on this instance where present.
        for path in protected_code + protected_data:
            if path.is_file():
                try:
                    system.revoke_acl(path, old_account, "file")
                except WorkerError:
                    pass


def preflight(
    ctx: OperationContext,
    *,
    ca_bundle: str,
    network_mode: str,
    network_proxy: str | None,
) -> dict[str, Any]:
    policy = NetworkPolicy(mode=network_mode, proxy_url=network_proxy, ca_bundle=Path(ca_bundle))
    policy.validate()  # includes CA readability
    client = policy.create_client(system=ctx.system, transport=ctx.transport, timeout=NETWORK_TIMEOUT_SECONDS)
    try:
        observation = probe_preflight(client, policy=policy, timeout=NETWORK_TIMEOUT_SECONDS)
    finally:
        try:
            client.close()
        except Exception:
            pass
    ensure_preflight(observation)
    return observation.to_dict()


def plan_result(mutation: str, instance: str, effects: list[dict[str, Any]], requires: list[str], *, extra: dict[str, Any] | None = None, human: str | None = None) -> CommandResult:
    data = {
        "plan": {
            "mutation": mutation,
            "instance": instance,
            "effects": effects,
            "requires": requires,
            "writes": 0,
            "network_requests": 0,
            "side_effects": [],
        }
    }
    if extra:
        data.update(extra)
    if human is None:
        lines = [f"plan: {mutation} (instance {instance})"]
        if effects:
            for effect in effects:
                lines.append(f"  - {effect.get('action')}: {effect.get('detail', '')}".rstrip())
        else:
            lines.append("  - no changes")
        lines.append("requires: " + (", ".join(requires) if requires else "none"))
        lines.append("side effects: none (re-run with --apply to execute)")
        human = "\n".join(lines)
    return CommandResult(data=data, outcome=Outcome.PLAN, human=human)


def run_result(data: Any, *, outcome: Outcome = Outcome.SUCCESS, human: str | None = None, warnings=None, exit_code: int = 0) -> CommandResult:
    return CommandResult(data=data, outcome=outcome, human=human, warnings=warnings or [], exit_code=exit_code)


def new_install_id() -> str:
    return str(uuid.uuid4())


def local_timestamp_for_backup() -> str:
    return utc_now_iso().replace("-", "").replace(":", "").replace("T", "-").replace("Z", "Z")


def instance_expected(config: InstanceConfig) -> dict[str, Any]:
    return {
        "service_name": config.service.name,
        "install_id": config.service.install_id,
        "python_class": config.service.python_class or instance_service_class_string(config),
        "image_path": config.service.image_path,
        "service_account": config.service.account,
        "worker_id": config.worker_id,
        "runtime_release": config.runtime_release,
        "config_revision": config.config_revision,
        "setup_phase": config.setup_phase,
    }


def usable_sql_target(
    *,
    sql_connection: str | None,
    sql_host: str | None,
    sql_port: int | None,
    sql_database: str | None,
    existing: InstanceConfig | None,
) -> SqlTarget:
    provided_structured = any(v is not None for v in (sql_host, sql_port, sql_database))
    if sql_connection and provided_structured:
        raise WorkerError(ErrorCode.INVALID_INPUT, "Use either --sql-connection or structured SQL flags, not both.")
    if sql_connection:
        return parse_sql_connection(sql_connection)
    if provided_structured:
        host = sql_host or (existing.sql.host if existing and existing.sql else None)
        port = sql_port if sql_port is not None else (existing.sql.port if existing and existing.sql else 1433)
        database = sql_database or (existing.sql.database if existing and existing.sql else None)
        if not host or not database:
            raise WorkerError(ErrorCode.INVALID_INPUT, "Structured SQL input requires --sql-host and --sql-database.")
        return validate_sql_target(SqlTarget(host, int(port), database))
    if existing and existing.sql is not None:
        return validate_sql_target(existing.sql)
    raise WorkerError(ErrorCode.INVALID_INPUT, "SQL target is required (--sql-host/--sql-database or --sql-connection).")
