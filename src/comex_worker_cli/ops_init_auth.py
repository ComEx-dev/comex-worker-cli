"""init and auth operations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .bundle import instance_service_class_string, render_service_wrapper, worker_script_bytes
from .config import (
    InstanceConfig,
    NetworkConfig,
    config_from_dict,
    default_service_config,
    new_config,
    validate_network,
)
from .contract import CommandResult, Outcome, utc_now_iso
from .credentials import SecretCredential, CredentialStore
from .errors import ErrorCode, WorkerError
from .fs import atomic_write_bytes, sha256_bytes, sha256_file
from .limits import DEFAULT_CA_BUNDLE
from .names import instance_dir_for, service_name_for, validate_worker_id
from .ops_common import (
    OperationContext,
    Resolved,
    apply_acls,
    collect_configs,
    instance_expected,
    local_timestamp_for_backup,
    plan_result,
    preflight,
    public_or_config_fields,
    query_service,
    read_config,
    read_config_safe,
    require_ca,
    require_odbc,
    require_platform,
    resolve_paths,
    run_result,
    store_for,
    usable_sql_target,
    validate_ownership,
)
from .runtime_releases import RuntimeReleaseManager, verify_release_dir
from .runtime_state import read_public_status
from .secret_input import read_password
from .network import NetworkPolicy


def _secure_file(ctx: OperationContext, path: Path, account: str | None, access: str = "read") -> None:
    ctx.system.restrict_acl(path, "file")
    if account:
        ctx.system.grant_acl(path, account, access, "file")


def _write_instance_file(ctx: OperationContext, path: Path, data: bytes, account: str | None) -> None:
    def secure(tmp: Path) -> None:
        ctx.system.restrict_acl(tmp, "file")
        if account:
            ctx.system.grant_acl(tmp, account, "read_execute" if tmp.suffix == ".py" else "read", "file")

    atomic_write_bytes(path, data, mode=0o600, secure=secure)


def _effective_config_dict(config: InstanceConfig) -> dict[str, Any]:
    data = config.to_dict()
    for key in ("updated_utc", "config_revision", "active_pair_generation", "created_utc"):
        data.pop(key, None)
    return data


def op_init(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    resolved = resolve_paths(ctx)
    root = resolved.root
    instance_dir = resolved.instance_dir
    instance_key = resolved.instance_key
    instance_name_arg = args.get("instance")
    store_read = store_for(ctx, instance_dir)
    existing_config: InstanceConfig | None = None
    read_error: WorkerError | None = None
    try:
        existing_config = store_read.read_config_only()
    except WorkerError as exc:
        read_error = exc
        if exc.code not in (ErrorCode.NOT_INITIALIZED,):
            raise
    public = read_public_status(instance_dir)
    if existing_config is not None:
        if existing_config.instance != instance_key or str(Path(existing_config.root)) != str(root) or str(Path(existing_config.instance_dir)) != str(instance_dir):
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Existing configuration does not match the selected root/instance.")
    # Ownership: never take over an existing service that is not owned by this instance.
    existing_fields: dict[str, Any] = {}
    if existing_config is not None:
        existing_fields = {
            "service_name": existing_config.service.name,
            "install_id": existing_config.service.install_id,
            "python_class": existing_config.service.python_class or instance_service_class_string(existing_config),
            "image_path": existing_config.service.image_path,
            "service_account": existing_config.service.account,
        }
    elif public:
        existing_fields = {
            "service_name": public.get("service_name"),
            "install_id": public.get("install_id"),
            "python_class": public.get("python_class"),
            "image_path": public.get("image_path"),
            "service_account": public.get("service_account"),
        }
    record = query_service(ctx, resolved.service_name) if ctx.system.is_windows_x64() else None
    if record is not None:
        if not existing_fields:
            raise WorkerError(
                ErrorCode.SERVICE_OWNERSHIP_UNKNOWN,
                "A service with the selected name exists without matching CLI ownership; run the ownership repair procedure.",
                details={"service": record.name},
            )
        mismatches = validate_ownership(record, existing_fields, system=ctx.system)
        if mismatches:
            raise WorkerError(
                ErrorCode.SERVICE_MISMATCH,
                "The existing service does not match this instance; uninstall and reinstall it.",
                details={"mismatches": sorted(mismatches)},
            )

    # Resolve desired configuration inputs.
    sql_target = usable_sql_target(
        sql_connection=args.get("sql_connection"),
        sql_host=args.get("sql_host"),
        sql_port=args.get("sql_port"),
        sql_database=args.get("sql_database"),
        existing=existing_config,
    )
    ca_bundle = args.get("ca_bundle") or (existing_config.ca_bundle if existing_config else DEFAULT_CA_BUNDLE)
    if not isinstance(ca_bundle, str) or not ca_bundle.strip():
        raise WorkerError(ErrorCode.INVALID_INPUT, "CA bundle path must not be empty.")
    if args.get("network_mode") is not None or args.get("network_proxy") is not None:
        mode = args.get("network_mode") if args.get("network_mode") is not None else (existing_config.network.mode if existing_config else "system")
        proxy = args.get("network_proxy") if args.get("network_proxy") is not None else (existing_config.network.proxy_url if existing_config else None)
        if mode != "explicit":
            proxy = None
        network = validate_network(NetworkConfig(mode=mode, proxy_url=proxy))
    else:
        network = existing_config.network if existing_config else NetworkConfig()
    force = bool(args.get("force"))
    now = utc_now_iso()
    manager = RuntimeReleaseManager(root, ctx.system, builder=ctx.release_builder, clock=lambda: now)
    lock_bytes = manager.lock_bytes()
    release_id = manager.compute_release_id()
    release_dir = root / "releases" / release_id
    release_exists = False
    if release_dir.is_dir():
        ok, _reason = verify_release_dir(release_dir)
        release_exists = ok

    base_config = (
        existing_config.with_changes(
            ca_bundle=ca_bundle,
            sql=sql_target,
            network=network,
            runtime_release=release_id,
            runtime_lock_sha256=sha256_bytes(lock_bytes),
            setup_phase=existing_config.setup_phase if existing_config.setup_phase != "new" else "initialized",
        )
        if existing_config is not None
        else new_config(
            root=root,
            instance_dir=instance_dir,
            instance=instance_name_arg,
            ca_bundle=ca_bundle,
            sql=sql_target,
            network=network,
            now_utc=now,
        ).with_changes(
            runtime_release=release_id,
            runtime_lock_sha256=sha256_bytes(lock_bytes),
            setup_phase="initialized",
        )
    )
    service_bytes = render_service_wrapper(base_config)
    worker_bytes = worker_script_bytes()
    desired_files = {"worker.py": worker_bytes, "worker_service.py": service_bytes}
    desired_hashes = {name: sha256_bytes(data) for name, data in desired_files.items()}
    desired_config = base_config.with_changes(installed_hashes=desired_hashes)

    # Effects and drift/backups (no writes yet).
    effects: list[dict[str, Any]] = []
    backups: list[str] = []
    drift_error = False
    for name, data in desired_files.items():
        path = instance_dir / name
        desired_hash = desired_hashes[name]
        if path.exists():
            try:
                actual = sha256_file(path)
            except OSError:
                actual = ""
            recorded = existing_config.installed_hashes.get(name) if existing_config is not None else None
            if existing_config is not None and (recorded is None or actual != recorded):
                if force:
                    backup_path = f"{name}.bak-{local_timestamp_for_backup()}"
                    backups.append(str(instance_dir / backup_path))
                    effects.append({"action": "backup_modified_file", "detail": backup_path})
                else:
                    drift_error = True
                    effects.append({"action": "restore_generated_file_requires_force", "detail": name})
            if actual != desired_hash:
                effects.append({"action": "write_generated_file", "detail": name})
        else:
            effects.append({"action": "write_generated_file", "detail": name})
    if existing_config is None:
        effects.insert(0, {"action": "create_instance_directories", "detail": str(instance_dir)})
        effects.append({"action": "write_config_generation", "detail": "initial"})
    else:
        if _effective_config_dict(existing_config) != _effective_config_dict(desired_config):
            effects.append({"action": "write_config_generation", "detail": "config_changed"})
        # Ensure expected lifecycle directories exist.
        for sub in (instance_dir / "logs", instance_dir / "state", instance_dir / "state" / "runtime"):
            if not sub.is_dir():
                effects.append({"action": "create_directory", "detail": str(sub)})
    if not release_exists:
        effects.append({"action": "ensure_runtime_release", "detail": release_id})
    requires = ["windows_x64", "elevated", "python_3.12", "odbc_driver_18", "ca_bundle_readable", "anonymous_preflight"]
    if drift_error:
        requires.append("force_for_drifted_files")

    if ctx.is_plan:
        extra = {
            "instance_dir": str(instance_dir),
            "release_id": release_id,
            "release_reused": release_exists,
            "would_change": bool(effects),
            "drift_detected": drift_error,
            "next_step": f"worker auth --instance {instance_key} --worker-id <id> --apply" if instance_name_arg else "worker auth --worker-id <id> --apply",
        }
        human_lines = [
            f"plan: init instance {instance_key}",
            f"  root: {root}",
            f"  release: {release_id} ({'reused' if release_exists else 'will build/verify'})",
        ]
        for effect in effects:
            human_lines.append(f"  - {effect['action']}: {effect['detail']}")
        if not effects:
            human_lines.append("  - no changes")
        human_lines.append("requires: " + ", ".join(requires))
        human_lines.append("side effects: none (re-run with --apply to execute)")
        return plan_result("init", instance_key, effects, requires, extra=extra, human="\n".join(extra_lines for extra_lines in human_lines))

    if drift_error:
        raise WorkerError(ErrorCode.DRIFT_DETECTED, "Generated files were modified locally; rerun with --force --apply after review.")
    require_platform(ctx, elevation=True)
    require_odbc(ctx.system)
    require_ca(ca_bundle)
    if network.mode == "explicit" and not network.proxy_url:
        raise WorkerError(ErrorCode.INVALID_INPUT, "Explicit proxy mode requires a proxy URL.")
    NetworkPolicy(mode=network.mode, proxy_url=network.proxy_url, ca_bundle=Path(ca_bundle)).validate()
    # Anonymous preflight before any write (step 2 of the design).
    preflight(ctx, ca_bundle=ca_bundle, network_mode=network.mode, network_proxy=network.proxy_url)

    with ctx.system.lock(root / "locks" / "root.lock", timeout=120.0):
        root.mkdir(parents=True, exist_ok=True)
        ctx.system.restrict_acl(root, "directory")
        release = manager.ensure_release(acquire_lock=False)
        # Create/restrict lifecycle dirs before creating any files.
        instance_dir.mkdir(parents=True, exist_ok=True)
        apply_acls(ctx, root, instance_dir, existing_config or desired_config)
        for sub in (instance_dir / "logs", instance_dir / "state", instance_dir / "state" / "runtime", instance_dir / "state" / "generations"):
            sub.mkdir(parents=True, exist_ok=True)
        apply_acls(ctx, root, instance_dir, existing_config or desired_config)
        actions: list[str] = []
        for name, data in desired_files.items():
            path = instance_dir / name
            desired_hash = desired_hashes[name]
            if path.exists():
                try:
                    actual = sha256_file(path)
                except OSError:
                    actual = ""
                recorded = existing_config.installed_hashes.get(name) if existing_config is not None else None
                if existing_config is not None and (recorded is None or actual != recorded) and force:
                    backup_path = instance_dir / f"{name}.bak-{local_timestamp_for_backup()}"
                    atomic_write_bytes(backup_path, path.read_bytes(), mode=0o600, secure=lambda tmp: _secure_file(ctx, tmp, desired_config.service.account))
                    actions.append(f"backup:{backup_path.name}")
                if actual == desired_hash:
                    continue
            _write_instance_file(ctx, path, data, desired_config.service.account)
            actions.append(f"write:{name}")
        existing_blob = None
        try:
            existing_blob = store_read.latest_credential_blob()
        except WorkerError:
            existing_blob = None
        if existing_blob is not None and desired_config.worker_id is None:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Stored credential exists without a matching worker id.")
        store_write = store_for(ctx, instance_dir, with_protector=False)
        needs_config_write = existing_config is None or _effective_config_dict(existing_config) != _effective_config_dict(desired_config)
        if needs_config_write:
            new_pair = store_write.write_generation(
                desired_config,
                credential_blob=existing_blob,
                increment_config_revision=existing_config is not None,
            )
            final_config = new_pair.config
            actions.append("write:config_generation")
        else:
            final_config = existing_config if existing_config is not None else desired_config
            if not (instance_dir / "state" / "public.json").is_file():
                store_write.write_public_view(final_config, credential_present=existing_blob is not None)
                actions.append("write:public_status")
        apply_acls(ctx, root, instance_dir, final_config)
        changed = bool(actions) or not release.reused or existing_config is None
        data = {
            "instance": instance_key,
            "instance_dir": str(instance_dir),
            "root": str(root),
            "release_id": release.release_id,
            "release_reused": release.reused,
            "release_manifest_sha256": sha256_bytes(json_bytes(release.manifest)),
            "actions": actions,
            "changed": changed,
            "config_revision": final_config.config_revision,
            "setup_phase": final_config.setup_phase,
            "worker_id": final_config.worker_id,
            "installed_hashes": desired_hashes,
            "next_step": f"worker auth --instance {instance_key} --worker-id <id> --apply" if instance_name_arg else "worker auth --worker-id <id> --apply",
        }
        human = [
            f"[ok] instance: {instance_key}",
            f"[ok] runtime release: {release.release_id} ({'reused' if release.reused else 'built'})",
            f"[ok] files: {', '.join(actions) if actions else 'no changes'}",
            f"next: {data['next_step']}",
        ]
        return run_result(data, outcome=Outcome.SUCCESS if changed else Outcome.NO_CHANGE, human="\n".join(human))


def json_bytes(payload: Any) -> bytes:
    import json

    return (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def op_auth(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    resolved = resolve_paths(ctx)
    root = resolved.root
    instance_dir = resolved.instance_dir
    instance_key = resolved.instance_key
    config, config_error = read_config_safe(ctx, instance_dir)
    public = read_public_status(instance_dir)
    if config is None and public is None:
        if config_error is not None and config_error.code is not ErrorCode.NOT_INITIALIZED:
            raise config_error
        raise WorkerError(ErrorCode.NOT_INITIALIZED, "The selected instance is not initialized.")

    requested_id = args.get("worker_id")
    existing_id = config.worker_id if config is not None else (public.get("worker_id") if public else None)
    worker_id = requested_id or existing_id
    if ctx.is_plan:
        if not worker_id:
            raise WorkerError(ErrorCode.INVALID_INPUT, "Worker id is required (--worker-id or existing config).")
        validate_worker_id(worker_id)
        effects = [
            {"action": "anonymous_preflight", "detail": "single unauthenticated gateway check; no credentials sent"},
            {"action": "write_credential_generation", "detail": f"worker_id={worker_id}"},
            {"action": "update_config_worker_id", "detail": worker_id},
            {"action": "mark_pending_restart_if_running", "detail": "no service restart"},
        ]
        if instance_dir.exists():
            # Duplicate worker id detection is read-only and safe without credentials.
            try:
                for other_dir, other_cfg in collect_configs(root, ctx.system):
                    if other_dir != instance_dir and other_cfg.worker_id == worker_id:
                        raise WorkerError(ErrorCode.DUPLICATE_WORKER_ID, "Worker id is already used by another local instance.", details={"worker_id": worker_id})
            except WorkerError:
                raise
        requires = ["windows_x64", "elevated", "initialized_instance", "anonymous_preflight", "password_input"]
        extra = {
            "instance": instance_key,
            "worker_id": worker_id,
            "would_change": True,
            "no_authenticated_poll": True,
            "verified": False,
            "restart_service": False,
            "writes_htpasswd": False,
        }
        human = "\n".join([
            f"plan: auth instance {instance_key}",
            f"  - anonymous_preflight: single unauthenticated gateway check; no credentials sent",
            f"  - write_credential_generation: worker_id={worker_id}",
            f"  - update_config_worker_id: {worker_id}",
            "  - no authenticated poll, no htpasswd change, no service restart",
            "requires: " + ", ".join(requires),
            "side effects: none (re-run with --apply to execute)",
        ])
        return plan_result("auth", instance_key, effects, requires, extra=extra, human=human)

    require_platform(ctx, elevation=True)
    if config is None:
        raise config_error or WorkerError(ErrorCode.NOT_INITIALIZED, "The selected instance is not initialized.")
    if not worker_id:
        raise WorkerError(ErrorCode.INVALID_INPUT, "Worker id is required (--worker-id or existing config).")
    validate_worker_id(worker_id)
    # Duplicate local worker ids: unique per local instance.
    for other_dir, other_cfg in collect_configs(root, ctx.system):
        if other_dir != instance_dir and other_cfg.worker_id == worker_id:
            raise WorkerError(ErrorCode.DUPLICATE_WORKER_ID, "Worker id is already used by another local instance.", details={"worker_id": worker_id})
    # Read password only after validation; no plaintext in argv/logs.
    password = read_password(
        ctx.system,
        purpose="Worker gateway password",
        stdin_flag=bool(args.get("password_stdin")),
        password_file=args.get("password_file"),
        no_input=ctx.no_input,
        confirm=not bool(args.get("password_stdin") or args.get("password_file")),
    )
    require_ca(config.ca_bundle)
    # Fresh anonymous preflight (zero authenticated task requests).
    preflight(ctx, ca_bundle=config.ca_bundle, network_mode=config.network.mode, network_proxy=config.network.proxy_url)
    store = store_for(ctx, instance_dir, with_protector=True)
    current_credential = None
    current_pair = None
    try:
        current_pair = store.read_active_pair(require_credential=False, decrypt=True)
        current_credential = current_pair.credential
    except WorkerError as exc:
        if exc.code is ErrorCode.CREDENTIAL_ERROR:
            current_credential = None
        else:
            raise
    service_record = None
    service_accessible = True
    try:
        service_record = query_service(ctx, resolved.service_name)
    except WorkerError:
        service_accessible = False
    restart_required = bool(service_record is not None and service_record.state == "running")
    same = (
        current_credential is not None
        and current_credential.worker_id == worker_id
        and current_credential.password == password
        and config.worker_id == worker_id
    )
    if same and current_pair is not None and (instance_dir / "state" / "public.json").is_file():
        data = {
            "instance": instance_key,
            "worker_id": worker_id,
            "credential_generation": current_credential.credential_generation,
            "credential_state": "stored_unverified",
            "verification": "not_performed_no_authenticated_poll",
            "restart_required": restart_required,
            "changed": False,
            "notes": [
                "Identical credential already stored; nothing was written.",
                "Credentials are unverified until the normal worker provides fresh polling evidence.",
            ],
            "next_step": "worker run --apply" if service_record is None else "worker run status",
        }
        return run_result(data, outcome=Outcome.NO_CHANGE, human="\n".join([
            f"[ok] instance: {instance_key}",
            "[ok] identical credential already stored; no changes",
            f"worker id: {worker_id}",
            "credential: stored (unverified)",
        ]))
    previous_generation = current_credential.credential_generation if current_credential is not None else 0
    new_credential = SecretCredential(
        worker_id=worker_id,
        password=password,
        credential_generation=previous_generation + 1,
        created_utc=utc_now_iso(),
    )
    phase = config.setup_phase if config.setup_phase not in ("new", "initialized") else "authenticated"
    new_config = config.with_changes(worker_id=worker_id, setup_phase=phase)
    new_pair = store.write_generation(new_config, credential=new_credential, increment_config_revision=True)
    apply_acls(ctx, root, instance_dir, new_pair.config)
    data = {
        "instance": instance_key,
        "worker_id": worker_id,
        "credential_generation": new_credential.credential_generation,
        "config_revision": new_pair.config.config_revision,
        "credential_state": "stored_unverified",
        "verification": "not_performed_no_authenticated_poll",
        "restart_required": restart_required,
        "changed": True,
        "notes": [
            "The worker id becomes visible to Conductor on the first authenticated poll from the worker process.",
            "The VPS htpasswd must already contain this worker id; the CLI did not modify it.",
            "No authenticated poll was sent during auth; a bad password never yields verified or ready.",
            "A running service must be restarted to read the new credential.",
        ],
        "next_step": f"worker run --instance {instance_key} --account <DOMAIN\\user> --apply" if instance_key != "default" else "worker run --account <DOMAIN\\user> --apply",
    }
    human = "\n".join([
        f"[ok] saved worker id and DPAPI credential (generation {new_credential.credential_generation})",
        "[ok] anonymous preflight passed; no authenticated poll was sent",
        "note: the VPS htpasswd must already contain the worker id",
        "note: a running service needs a restart to use the new credential",
        f"next: {data['next_step']}",
    ])
    return run_result(data, human=human)
