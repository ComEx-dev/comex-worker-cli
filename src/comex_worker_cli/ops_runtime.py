"""Runtime release and targeted secret-cleanup operations."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .contract import CommandResult, Outcome
from .credentials import CredentialStore
from .errors import ErrorCode, WorkerError
from .ops_common import (
    OperationContext,
    apply_acls,
    collect_config_dirs,
    collect_configs,
    plan_result,
    read_config,
    resolve_paths,
    run_result,
    store_for,
)
from .runtime_releases import RuntimeReleaseManager, verify_release_dir
from .runtime_state import read_public_status


def op_runtime_list(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    root = ctx.system.canonicalize_root(str(ctx.root))
    manager = RuntimeReleaseManager(root, ctx.system)
    releases = manager.list_releases()
    data = {"root": str(root), "releases": releases, "active_manifest": str(manager.shared_manifest_path) if manager.shared_manifest_path.is_file() else None}
    lines = [f"releases under {root}:"]
    if releases:
        for item in releases:
            lines.append(f"  {item.get('release_id')}  cli={item.get('cli_version')}  created={item.get('created_utc')}")
    else:
        lines.append("  (none recorded)")
    return run_result(data, human="\n".join(lines))


def op_runtime_rollback(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    resolved = resolve_paths(ctx)
    config = read_config(ctx, resolved.instance_dir)
    store_read = store_for(ctx, resolved.instance_dir, with_protector=True)
    previous = store_read._complete_generation_configs()
    if not previous:
        raise WorkerError(ErrorCode.CONFIG_INVALID, "No complete previous generation is available for rollback.")
    if ctx.is_plan:
        effects = [
            {"action": "activate_previous_complete_generation", "detail": f"restore generation prior to {config.active_pair_generation}"},
            {"action": "mark_pending_restart", "detail": "service restart required to load restored config/credential"},
        ]
        return plan_result("runtime rollback", resolved.instance_key, effects, ["windows_x64", "elevated", "initialized_instance"], extra={"instance": resolved.instance_key, "would_change": True, "previous_generations": previous[:5], "current_release": config.runtime_release})
    if not ctx.system.is_windows_x64():
        raise WorkerError(ErrorCode.NOT_WINDOWS, "This operation requires an approved x64 Windows host.")
    if not ctx.system.is_elevated():
        raise WorkerError(ErrorCode.NOT_ELEVATED, "This operation must run from an elevated operator context.")
    with ctx.system.lock(resolved.root / "locks" / "root.lock", timeout=120.0):
        store = store_for(ctx, resolved.instance_dir, with_protector=True)
        result = store.rollback_to_previous()
        restored_config = store.read_config_only()
        apply_acls(ctx, resolved.root, resolved.instance_dir, restored_config)
    data = {
        "instance": resolved.instance_key,
        "changed": True,
        "restart_required": True,
        "rolled_back_from": result["rolled_back_from"],
        "restored_generation": result["restored_generation"],
        "source_generation": result["source_generation"],
        "config_revision": result["config_revision"],
        "runtime_release": result["runtime_release"],
        "restored_files": result.get("restored_files", []),
    }
    return run_result(data, human=f"[ok] rolled back to generation {result['source_generation']} as generation {result['restored_generation']} (release {result['runtime_release']}); restart the service to apply")


def _referenced_releases_strict(root: Path, system) -> set[str]:
    referenced: set[str] = set()
    for directory in collect_config_dirs(root):
        public = read_public_status(directory)
        config = None
        try:
            store = CredentialStore(directory, None, system=system)
            config = store.read_config_only()
        except WorkerError:
            config = None
        if config is not None and config.runtime_release:
            referenced.add(config.runtime_release)
            continue
        if public and isinstance(public.get("runtime_release"), str) and public["runtime_release"]:
            referenced.add(public["runtime_release"])
            continue
        marker = any((directory / name).exists() for name in ("config.json", "state/active.json", "state/public.json"))
        if marker:
            raise WorkerError(ErrorCode.CONFIG_INVALID, "An instance configuration is unreadable; refusing to prune runtime releases.", exit_code=2)
    return referenced


def op_runtime_prune(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    root = ctx.system.canonicalize_root(str(ctx.root))
    manager = RuntimeReleaseManager(root, ctx.system)
    referenced = _referenced_releases_strict(root, ctx.system)
    existing = []
    if manager.releases_dir.is_dir():
        for item in sorted(manager.releases_dir.iterdir()):
            if item.is_dir():
                existing.append(item.name)
    unreferenced = sorted(name for name in existing if name not in referenced and not name.startswith("."))
    staging = sorted(name for name in existing if name.startswith("."))
    effects = []
    for name in unreferenced:
        effects.append({"action": "remove_runtime_release", "detail": name})
    for name in staging:
        effects.append({"action": "remove_incomplete_staging", "detail": name})
    if ctx.is_plan:
        return plan_result("runtime prune", "all", effects, ["windows_x64", "elevated"], extra={"referenced": sorted(referenced), "unreferenced": unreferenced, "staging": staging, "would_change": bool(effects), "removes_instance_data": False})
    if not ctx.system.is_windows_x64():
        raise WorkerError(ErrorCode.NOT_WINDOWS, "This operation requires an approved x64 Windows host.")
    if not ctx.system.is_elevated():
        raise WorkerError(ErrorCode.NOT_ELEVATED, "This operation must run from an elevated operator context.")
    with ctx.system.lock(root / "locks" / "root.lock", timeout=120.0):
        result = manager.prune_unreferenced(referenced=referenced, acquire_lock=False)
    data = {"root": str(root), "referenced": sorted(referenced), **result, "changed": bool(result.get("removed")), "removes_instance_data": False}
    outcome = Outcome.SUCCESS if result.get("removed") else Outcome.NO_CHANGE
    return run_result(data, outcome=outcome, human=f"[ok] runtime prune: removed {len(result.get('removed', []))} release(s); kept {len(result.get('kept', []))}")


def op_secrets_remove(ctx: OperationContext, args: dict[str, Any]) -> CommandResult:
    resolved = resolve_paths(ctx)
    config = read_config(ctx, resolved.instance_dir)
    store_read = store_for(ctx, resolved.instance_dir, with_protector=False)
    credential_files: list[Path] = []
    if store_read.root_credentials_path.is_file():
        credential_files.append(store_read.root_credentials_path)
    if store_read.generations_dir.is_dir():
        for gen_dir in sorted(store_read.generations_dir.iterdir()):
            candidate = gen_dir / "credentials.bin"
            if candidate.is_file():
                credential_files.append(candidate)
    try:
        info = store_read.inspect_credential()
        present = bool(info.get("present"))
    except WorkerError:
        present = False
    if ctx.is_plan:
        effects = []
        if credential_files or present:
            effects = [
                {"action": "delete_credential_generations", "detail": f"{len(credential_files)} stored credential file(s) for instance {resolved.instance_key}"},
                {"action": "activate_credential_free_generation", "detail": "config preserved; worker auth required before next start"},
            ]
        return plan_result("secrets remove", resolved.instance_key, effects, ["windows_x64", "elevated", "initialized_instance"], extra={"instance": resolved.instance_key, "would_change": bool(effects), "targets_other_instances": False})
    if not credential_files and not present:
        return run_result({"instance": resolved.instance_key, "changed": False, "removed_files": 0, "targets_other_instances": False}, outcome=Outcome.NO_CHANGE, human="[ok] no stored credentials to remove")
    if not ctx.system.is_windows_x64():
        raise WorkerError(ErrorCode.NOT_WINDOWS, "This operation requires an approved x64 Windows host.")
    if not ctx.system.is_elevated():
        raise WorkerError(ErrorCode.NOT_ELEVATED, "This operation must run from an elevated operator context.")
    with ctx.system.lock(resolved.root / "locks" / "root.lock", timeout=120.0):
        store = store_for(ctx, resolved.instance_dir, with_protector=False)
        result = store.purge_credentials()
        new_config = store.read_config_only()
        apply_acls(ctx, resolved.root, resolved.instance_dir, new_config)
    data = {
        "instance": resolved.instance_key,
        "changed": True,
        "removed_files": result["removed_files"],
        "generation": result["generation"],
        "config_revision": result["config_revision"],
        "targets_other_instances": False,
        "note": "Only this instance's credential files were removed; config and other instances are untouched.",
    }
    return run_result(data, human=f"[ok] removed {result['removed_files']} credential file(s) for {resolved.instance_key}; config preserved, worker auth required before next start")
