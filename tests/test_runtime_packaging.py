from __future__ import annotations

import json
import shutil
import threading
from pathlib import Path

import pytest

from comex_worker_cli.credentials import CredentialStore
from comex_worker_cli.errors import ErrorCode, WorkerError
from comex_worker_cli.runtime_releases import RuntimeReleaseManager, verify_release_dir
from comex_worker_cli import runtime_releases
from fakes import FakeRuntimeBuilder, FakeSystem


def test_runtime_release_stage_verify_reuse_and_corruption_recovery(tmp_path: Path):
    root = tmp_path / "root"
    system = FakeSystem()
    system.host_file(tmp_path / "host")
    builder = FakeRuntimeBuilder()
    manager = RuntimeReleaseManager(root, system, builder=builder)
    first = manager.ensure_release()
    assert first.reused is False and builder.builds == 1
    assert first.release_id.startswith("0.1.0-")
    manifest = json.loads((first.path / "manifest.json").read_text())
    assert manifest["release_id"] == first.release_id
    assert manifest["lock_sha256"] and manifest["worker_asset_sha256"]
    assert (first.path / "site" / "comex_worker_cli" / "runtime_worker.py").is_file()
    assert verify_release_dir(first.path, expected_worker_sha=manifest["worker_asset_sha256"])[0] is True
    assert (root / "runtime" / "manifest.json").is_file()
    # Reuse does not rebuild.
    second = manager.ensure_release()
    assert second.reused is True and second.release_id == first.release_id and builder.builds == 1
    # Tampering with an immutable file is detected; ensure rebuilds clean.
    target = first.path / "site" / "comex_worker_cli" / "cli.py"
    target.write_text("tampered")
    assert verify_release_dir(first.path)[0] is False
    third = manager.ensure_release()
    assert third.reused is False and builder.builds == 2
    assert (third.path / "site" / "comex_worker_cli" / "cli.py").read_text() != "tampered"
    assert verify_release_dir(third.path)[0] is True


def test_runtime_build_failure_leaves_existing_release_intact(tmp_path: Path, monkeypatch):
    root = tmp_path / "root"
    system = FakeSystem()
    system.host_file(tmp_path / "host")
    builder = FakeRuntimeBuilder()
    manager = RuntimeReleaseManager(root, system, builder=builder)
    first = manager.ensure_release()
    # A failing new release build must not disturb the existing one.
    lock2 = tmp_path / "lock2"
    lock2.write_text("new-lock-content\n", encoding="utf-8")
    monkeypatch.setattr(runtime_releases, "LOCK_ASSET", lock2)
    failing = FakeRuntimeBuilder(fail_always=True)
    manager2 = RuntimeReleaseManager(root, system, builder=failing)
    with pytest.raises(WorkerError) as exc:
        manager2.ensure_release()
    assert exc.value.code is ErrorCode.RUNTIME_BUILD_FAILED
    assert (first.path / "manifest.json").is_file()
    assert verify_release_dir(first.path)[0] is True
    assert not list((root / "releases").glob(".staging-*"))
    # Retry with a working builder succeeds and old release is still present.
    manager3 = RuntimeReleaseManager(root, system, builder=FakeRuntimeBuilder())
    second = manager3.ensure_release()
    assert second.release_id != first.release_id and second.reused is False
    assert verify_release_dir(first.path)[0] is True


def test_runtime_prune_keeps_referenced_and_removes_orphans(tmp_path: Path):
    root = tmp_path / "root"
    system = FakeSystem()
    system.host_file(tmp_path / "host")
    manager = RuntimeReleaseManager(root, system, builder=FakeRuntimeBuilder())
    keep = manager.ensure_release()
    orphan = root / "releases" / "orphan-1"
    orphan.mkdir()
    staging = root / "releases" / ".staging-old"
    staging.mkdir()
    result = manager.prune_unreferenced({keep.release_id}, acquire_lock=False)
    assert keep.release_id in result["kept"] and "orphan-1" in result["removed"]
    assert not orphan.exists() and not staging.exists() and keep.path.is_dir()
    shared = json.loads((root / "runtime" / "manifest.json").read_text())
    assert keep.release_id in shared["releases"] and "orphan-1" not in shared["releases"]


def test_credential_generation_write_interruption_preserves_previous_pair(tmp_path: Path):
    from comex_worker_cli.config import NetworkConfig, new_config
    from comex_worker_cli.credentials import SecretCredential
    from comex_worker_cli.sql import SqlTarget
    from fakes import FakeProtector

    root = tmp_path / "instance"
    protector = FakeProtector()
    system = FakeSystem()
    store = CredentialStore(root, protector, system=system)
    cfg = new_config(root=root, instance_dir=root, instance=None, ca_bundle="C:\\ca.pem", sql=SqlTarget("sql.example.com", 1433, "Comex"), network=NetworkConfig(), now_utc="2026-12-24T00:00:00Z")
    first_cfg = cfg.with_changes(worker_id="win-sql-03")
    cred1 = SecretCredential("win-sql-03", "one-secret", 1, "2026-12-24T00:00:00Z")
    pair1 = store.write_generation(first_cfg, credential=cred1)
    # Simulate interruption while writing the activation pointer for a second generation.
    original_write_pointer = store._write_pointer
    def fail_pointer(payload, account):
        raise OSError("injected interruption before activation")
    store._write_pointer = fail_pointer  # type: ignore[method-assign]
    with pytest.raises(OSError):
        store.write_generation(store.read_config_only(), credential=SecretCredential("win-sql-03", "two-secret", 2, "2026-12-24T00:01:00Z"), increment_config_revision=True)
    store._write_pointer = original_write_pointer  # type: ignore[method-assign]
    active = store.read_active_pair(require_credential=True)
    assert active.generation == pair1.generation
    assert active.credential.password == "one-secret"
    # An orphan complete generation directory exists but is never read as active.
    assert (root / "state" / "generations" / "2" / "config.json").is_file()
    # Corrupted active generation is refused, never silently half-read.
    cfg_path = root / "state" / "generations" / str(active.generation) / "config.json"
    cfg_path.write_text("{}")
    with pytest.raises(WorkerError):
        store.read_active_pair(require_credential=True)


def test_cli_upgrade_failure_keeps_other_instance_and_rollback_restores(env, monkeypatch):
    env.init("--apply")
    env.auth("win-sql-03", "secret-a")
    env.init("--apply", instance="win-sql-02")
    env.auth("win-sql-02", "secret-b", instance="win-sql-02")
    cfg_a = CredentialStore(env.root, env.system.protector, system=env.system).read_config_only()
    cfg_b = CredentialStore(env.root / "instances" / "win-sql-02", env.system.protector, system=env.system).read_config_only()
    assert cfg_a.runtime_release == cfg_b.runtime_release
    release_a = cfg_a.runtime_release
    cred_a_before = (env.root / "credentials.bin").read_bytes()
    cred_b_before = (env.root / "instances" / "win-sql-02" / "credentials.bin").read_bytes()
    # Simulate a newer release definition with a failing builder.
    lock2 = env.tmp / "requirements-v2.lock"
    lock2.write_text("conductor-python==2.1.0\n", encoding="utf-8")
    monkeypatch.setattr(runtime_releases, "LOCK_ASSET", lock2)
    failing = FakeRuntimeBuilder(fail_always=True)
    code, parsed, _out, _err = env.run(
        ["init", "--instance", "win-sql-02", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca), "--apply"],
        release_builder=failing,
    )
    assert code == 1 and parsed["error"]["code"] == "E_RUNTIME_BUILD_FAILED"
    # A (polling) and B keep their previous config, release and credentials.
    cfg_a2 = CredentialStore(env.root, env.system.protector, system=env.system).read_config_only()
    cfg_b2 = CredentialStore(env.root / "instances" / "win-sql-02", env.system.protector, system=env.system).read_config_only()
    assert cfg_a2.runtime_release == release_a and cfg_b2.runtime_release == release_a
    assert (env.root / "credentials.bin").read_bytes() == cred_a_before
    assert (env.root / "instances" / "win-sql-02" / "credentials.bin").read_bytes() == cred_b_before
    # Successful upgrade switches only B; A remains on its release.
    working = FakeRuntimeBuilder()
    upgraded = env.ok(["init", "--instance", "win-sql-02", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca), "--apply"], release_builder=working)
    cfg_b3 = CredentialStore(env.root / "instances" / "win-sql-02", env.system.protector, system=env.system).read_config_only()
    cfg_a3 = CredentialStore(env.root, env.system.protector, system=env.system).read_config_only()
    assert cfg_b3.runtime_release != release_a and cfg_a3.runtime_release == release_a
    assert upgraded["data"]["release_id"] == cfg_b3.runtime_release
    _ca, status_a, _oa, _ea = env.run(["run", "status"])
    assert status_a["data"]["active_release"] == release_a
    _cb, status_b, _ob, _eb = env.run(["run", "status", "--instance", "win-sql-02"])
    assert status_b["data"]["active_release"] == cfg_b3.runtime_release
    # Rollback restores B's previous usable generation (release and credential).
    rolled = env.ok(["runtime", "rollback", "--instance", "win-sql-02", "--apply"])
    assert rolled["data"]["runtime_release"] == release_a
    cfg_b4 = CredentialStore(env.root / "instances" / "win-sql-02", env.system.protector, system=env.system).read_config_only()
    pair_b4 = CredentialStore(env.root / "instances" / "win-sql-02", env.system.protector, system=env.system).read_active_pair(require_credential=True)
    assert cfg_b4.runtime_release == release_a
    assert pair_b4.credential.password == "secret-b"
    _c2, status_b2, _o2, _e2 = env.run(["run", "status", "--instance", "win-sql-02"])
    assert status_b2["data"]["active_release"] == release_a
    _c3, status_a2, _o3, _e3 = env.run(["run", "status"])
    assert status_a2["data"]["active_release"] == release_a


def test_rollback_restores_snapshotted_generated_files(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    original = (env.root / "worker.py").read_bytes()
    (env.root / "worker.py").write_bytes(original + b"\n# changed after generation\n")
    rolled = env.ok(["rollback", "--apply"])
    assert "restored_files" in rolled["data"]
    assert (env.root / "worker.py").read_bytes() == original
    cfg = CredentialStore(env.root, env.system.protector, system=env.system).read_config_only()
    from comex_worker_cli.fs import sha256_file
    assert sha256_file(env.root / "worker.py") == cfg.installed_hashes["worker.py"]


def test_release_site_layout_is_importable_and_wrapper_resolves_host(env):
    import os
    import subprocess
    import sys

    env.init("--apply")
    cfg = CredentialStore(env.root, env.system.protector, system=env.system).read_config_only()
    site = env.root / "releases" / cfg.runtime_release / "site"
    assert (site / "comex_worker_cli" / "runtime_worker.py").is_file()
    assert (site / "comex_worker_cli" / "service_host.py").is_file()
    # Verify the release site imports the runtime package from a clean cwd with no
    # source checkout on sys.path.
    code = "import sys; sys.path.insert(0, sys.argv[1]); import comex_worker_cli.runtime_worker as r; print(r.SOURCE_REVISION)"
    proc = subprocess.run([sys.executable, "-c", code, str(site)], cwd=str(env.tmp), capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "")}, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert "comex-worker-cli" in proc.stdout
    # Generated worker.py inserts COMEX_WORKER_SITE_DIR before importing; generated
    # worker_service.py inserts the release site path before importing service_host.
    worker_src = (env.root / "worker.py").read_text()
    assert "COMEX_WORKER_SITE_DIR" in worker_src
    wrapper_src = (env.root / "worker_service.py").read_text()
    assert str(site) in wrapper_src and "sys.path.insert" in wrapper_src
    wrapper_proc = subprocess.run(
        [sys.executable, "-c", "import runpy, sys; sys.argv=['worker_service.py']; runpy.run_path(sys.argv[0], run_name='worker_service_import_test')", str(env.root / "worker_service.py")],
        cwd=str(env.root), capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "")}, timeout=30,
    )
    assert wrapper_proc.returncode == 0, wrapper_proc.stderr
