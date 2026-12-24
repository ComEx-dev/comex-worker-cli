from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from comex_worker_cli.config import InstanceConfig
from comex_worker_cli.credentials import CredentialStore
from comex_worker_cli.health import read_snapshot
from comex_worker_cli.runtime_state import FailureStore
from comex_worker_cli.system import default_system
from fakes import FakeSystem, make_health_snapshot, FakeProcess


def _store(env, instance=None):
    root = env.root
    if instance:
        root = root / "instances" / instance
    return CredentialStore(root, env.system.protector, system=env.system)


def _config(env, instance=None) -> InstanceConfig:
    return _store(env, instance).read_config_only()


def _tree(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and "locks" not in p.parts}


def test_init_plan_is_side_effect_free_and_apply_writes(env):
    plan = env.ok(["init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca)])
    assert plan["outcome"] == "plan"
    assert not env.root.exists()
    assert env.requests == []
    applied = env.init("--apply")
    assert applied["outcome"] == "success"
    assert len(env.requests) == 1
    req = env.requests[0]
    assert req.method == "GET" and req.url.path == "/api/tasks/poll/batch/comex_sql_probe"
    assert "authorization" not in {k.lower() for k in req.headers.keys()}
    assert (env.root / "config.json").is_file()
    assert (env.root / "worker.py").is_file() and (env.root / "worker_service.py").is_file()
    assert (env.root / "state" / "generations" / "1" / "config.json").is_file()
    cfg = _config(env)
    assert cfg.setup_phase == "initialized"
    assert cfg.runtime_release
    assert cfg.sql.host == "sql.hecvncomex.com"
    # Rerun is an idempotent no-op and does not reinstall/rewrite generations.
    before = _tree(env.root)
    rerun = env.init("--apply")
    assert rerun["outcome"] == "no_change"
    assert _tree(env.root) == before


def test_init_drift_and_force_backup(env):
    env.init("--apply")
    worker = env.root / "worker.py"
    original = worker.read_text()
    worker.write_text(original + "\n# local edit\n")
    code, parsed = env.fail(["init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca), "--apply"], "E_DRIFT_DETECTED")
    assert code == 2
    assert "# local edit" in worker.read_text()
    forced = env.ok(["init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca), "--force", "--apply"])
    assert forced["outcome"] == "success"
    assert "# local edit" not in worker.read_text()
    backups = list(env.root.glob("worker.py.bak-*"))
    assert len(backups) == 1 and "# local edit" in backups[0].read_text()


def test_auth_has_no_authenticated_poll_and_identical_is_noop(env):
    env.init("--apply")
    env.requests.clear()
    planned = env.ok(["auth", "--worker-id", "win-sql-03", "--password-file", str(env.tmp / "nope")])
    assert planned["outcome"] == "plan"
    assert env.requests == []
    assert not (env.root / "credentials.bin").exists()
    first = env.auth("win-sql-03", "secret123")
    assert first["data"]["credential_state"] == "stored_unverified"
    assert first["data"]["verification"] == "not_performed_no_authenticated_poll"
    assert len(env.requests) == 1
    assert "authorization" not in {k.lower() for k in env.requests[0].headers.keys()}
    assert all(r.url.path == "/api/tasks/poll/batch/comex_sql_probe" for r in env.requests)
    before = _tree(env.root)
    again = env.auth("win-sql-03", "secret123")
    assert again["outcome"] == "no_change"
    assert _tree(env.root) == before
    # No --verify flag exists anymore; it is rejected as invalid syntax.
    code, err, _stdout, _stderr = env.run(["auth", "--worker-id", "win-sql-03", "--verify", "--password-stdin"])
    assert code == 2 and err["error"]["code"] == "E_USAGE"
    # bad password never becomes verified/ready: only the normal runtime can verify.
    code, status, _out, _err = env.run(["run", "status"])
    assert code == 1 and status["error"] is None
    assert status["data"]["credential_state"] == "stored_unverified"
    assert status["data"]["credential_verification"] == "stored_unverified"


def test_password_boundary_72_bytes_and_no_input_fail_closed(env):
    env.init("--apply")
    pw72 = "a" * 72
    env.auth("win-sql-03", pw72)
    before = _tree(env.root)
    code, parsed = env.fail(["auth", "--worker-id", "win-sql-03", "--password-stdin", "--apply"], "E_INVALID_INPUT", stdin=["b" * 73])
    assert code == 2
    assert _tree(env.root) == before
    # --no-input with stdin closed fails fast with stable precondition and no writes.
    code, parsed = env.fail(["auth", "--worker-id", "win-sql-03", "--password-stdin", "--no-input", "--apply"], "E_NO_INPUT")
    assert code == 2
    assert _tree(env.root) == before
    # auth requires interactive password when no approved source is given; non-tty fails closed.
    env.system.terminal = False
    code, parsed = env.fail(["auth", "--worker-id", "win-sql-03", "--apply"], "E_NO_INPUT")
    assert code == 2


def test_apply_requires_elevation_but_plan_does_not(env):
    env.system.elevated = False
    plan = env.ok(["init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca)])
    assert plan["outcome"] == "plan"
    code, parsed = env.fail(["init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca), "--apply"], "E_NOT_ELEVATED")
    assert code == 2
    assert not env.root.exists()


def test_lifecycle_idempotence_and_desired_vs_strict_policy(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    installed = env.install()
    assert installed["data"]["registration"] == "installed"
    record = env.system.scm.query("ComexConductorWorker")
    assert record.state == "stopped" and record.start_type == "auto"
    assert record.failure_actions == (("restart", 5), ("restart", 15), ("restart", 60), ("none", 0))
    assert record.failure_on_non_crash is True and record.failure_reset_seconds == 86400
    assert env.system.scm.passwords["ComexConductorWorker"] == "accountpass"
    assert env.install()["outcome"] == "no_change"
    started = env.ok(["run", "start", "--apply"])
    assert started["data"]["state"] == "running"
    assert env.ok(["run", "start", "--apply"])["outcome"] == "no_change"
    status = env.ok(["run", "status"])
    assert status["data"]["state"] == "running" and status["data"]["installed"] is True
    assert env.ok(["run", "stop", "--apply"])["data"]["state"] == "stopped"
    assert env.ok(["run", "stop", "--apply"])["outcome"] == "no_change"
    disabled = env.ok(["run", "disable", "--apply"])
    assert disabled["data"]["state"] == "stopped" and disabled["data"]["start_type"] == "disabled"
    assert env.ok(["run", "disable", "--apply"])["outcome"] == "no_change"
    # disabled service cannot start without explicit enable
    code, parsed = env.fail(["run", "start", "--apply"], "E_SERVICE_DISABLED")
    assert code == 2
    enabled = env.ok(["run", "enable", "--apply"])
    assert enabled["data"]["start_type"] == "auto" and enabled["data"]["state"] == "stopped"
    assert env.ok(["run", "enable", "--apply"])["outcome"] == "no_change"
    env.ok(["run", "start", "--apply"])
    # second instance running, first instance disabled -> desired passes, strict fails
    env.init("--instance", "win-sql-02", "--apply")
    env.auth("win-sql-02", "secret123", instance="win-sql-02")
    svc_secret = env.tmp / "svc-win-sql-02.txt"
    svc_secret.write_text("accountpass\n")
    svc_secret.chmod(0o600)
    env.ok(["run", "install", "--instance", "win-sql-02", "--account", "CORP" + chr(92) + "svc-conductor-worker", "--password-file", str(svc_secret), "--apply"])
    env.ok(["run", "start", "--instance", "win-sql-02", "--apply"])
    env.ok(["run", "disable", "--apply"])
    strict = env.fail(["run", "status", "--all", "--policy", "strict"], None)
    assert strict[0] == 1 and strict[1]["data"]["policies"]["strict"]["ok"] is False
    desired = env.ok(["run", "status", "--all", "--policy", "desired"])
    assert desired["data"]["policies"]["desired"]["ok"] is True
    assert desired["data"]["counts"]["workers"] == 2 and desired["data"]["counts"]["disabled"] == 1
    assert desired["data"]["health"]["service_inventory_certifies_health"] is False
    # uninstall keeps files; absent uninstall is a no-op
    env.ok(["run", "uninstall", "--apply"])
    assert env.system.scm.query("ComexConductorWorker") is None
    assert (env.root / "config.json").is_file() and (env.root / "credentials.bin").is_file()
    assert env.ok(["run", "uninstall", "--apply"])["outcome"] == "no_change"


def test_service_mismatch_and_no_forced_ownership_takeover(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.install()
    record = env.system.scm.query("ComexConductorWorker")
    # create a foreign service with the reserved name and no matching ownership
    from dataclasses import replace
    env.system.scm.records["ComexConductorWorker-other"] = replace(record, name="ComexConductorWorker-other", install_id="00000000-0000-0000-0000-000000000000")
    env.system.scm.records["ComexConductorWorker"] = replace(record, account="CORP" + chr(92) + "other-account")
    code, parsed = env.fail(["run", "start", "--apply"], "E_SERVICE_MISMATCH")
    assert code == 1
    # Change install id -> unknown ownership; plan/apply must refuse and force cannot adopt.
    env.system.scm.records["ComexConductorWorker"] = replace(record, install_id="11111111-1111-1111-1111-111111111111")
    for argv in (["run", "start", "--apply"], ["run", "disable", "--apply"], ["init", "--force", "--apply", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca)]):
        code, parsed = env.fail(argv, "E_SERVICE_OWNERSHIP_UNKNOWN")
        assert code == 1
    # Inventory lists the foreign install separately and refuses unmanaged desired state.
    desired = env.fail(["run", "status", "--all", "--policy", "desired"], None)
    assert desired[1]["data"]["foreign"] or desired[1]["data"]["unmanaged"] or desired[1]["data"]["missing"]
    # Uninstall can still remove an owned registration; foreign ownership must not be removable.
    code, parsed = env.fail(["run", "uninstall", "--apply"], "E_SERVICE_OWNERSHIP_UNKNOWN")


def test_duplicate_worker_id_and_slot_validation(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.init("--instance", "win-sql-02", "--apply")
    # same worker id on another local instance is refused
    secret = env.tmp / "dup.txt"
    secret.write_text("secret123\n")
    secret.chmod(0o600)
    code, parsed = env.fail(["auth", "--instance", "win-sql-02", "--worker-id", "win-sql-03", "--password-file", str(secret), "--apply"], "E_DUPLICATE_WORKER_ID")
    assert code == 2
    assert not (env.root / "instances" / "win-sql-02" / "credentials.bin").exists()
    env.ok(["auth", "--instance", "win-sql-02", "--worker-id", "win-sql-02", "--password-file", str(secret), "--apply"])
    for bad in ("con", "prn.txt", "site.", "default", "aux", "lpt1"):
        code, parsed = env.fail(["init", "--instance", bad, "--apply", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca)], "E_INVALID_INSTANCE_NAME")
        assert code == 2


def test_plans_are_side_effect_free_after_setup(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.install()
    before = _tree(env.root)
    env.requests.clear()
    plans = [
        ["plan", "auth", "--worker-id", "win-sql-03"],
        ["plan", "run", "install", "--account", "CORP" + chr(92) + "svc-conductor-worker"],
        ["plan", "run", "start"],
        ["plan", "run", "stop"],
        ["plan", "run", "disable"],
        ["plan", "run", "enable"],
        ["plan", "run", "uninstall"],
        ["plan", "run", "rotate-account", "--account", "CORP" + chr(92) + "svc-conductor-worker"],
        ["plan", "runtime", "rollback"],
        ["plan", "secrets", "remove"],
    ]
    for argv in plans:
        result = env.ok(argv)
        assert result["outcome"] == "plan"
    assert env.requests == []
    assert _tree(env.root) == before
    # plan of non-mutating command is refused
    code, parsed = env.fail(["plan", "run", "status"], "E_USAGE")
    assert code == 2


def test_disable_stop_timeout_leaves_start_type_and_reports_actual_state(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.install()
    env.ok(["run", "start", "--apply"])
    env.system.scm.stop_timeout = True
    env.system.scm.stop_timeout_state = "running"
    code, parsed = env.fail(["run", "disable", "--apply"], "E_SERVICE_TIMEOUT")
    assert code == 1
    assert parsed["error"]["details"]["start_type_changed"] is False
    assert parsed["error"]["details"]["state"] == "running"
    assert env.system.scm.query("ComexConductorWorker").start_type == "auto"


def test_rotate_account_separately_from_gateway_credentials(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.install()
    old_cred = (env.root / "credentials.bin").read_bytes()
    new_pw = env.tmp / "svc2.txt"
    new_pw.write_text("newaccountpw\n")
    new_pw.chmod(0o600)
    result = env.ok(["run", "rotate-account", "--account", "CORP" + chr(92) + "svc-conductor-worker-2", "--password-file", str(new_pw), "--apply"])
    assert result["data"]["changed"] is True
    assert env.system.scm.query("ComexConductorWorker").account == "CORP" + chr(92) + "svc-conductor-worker-2"
    assert env.system.scm.passwords["ComexConductorWorker"] == "newaccountpw"
    assert (env.root / "credentials.bin").read_bytes() == old_cred
    cfg = _config(env)
    assert cfg.service.account == "CORP" + chr(92) + "svc-conductor-worker-2"
    # ACL calls grant new account and include a revoke for old account or full regrant.
    assert any(call[0] == "grant" and call[2] == "CORP" + chr(92) + "svc-conductor-worker-2" for call in env.system.acl_calls)


def test_credential_rollback_restores_previous_usable_generation(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret-one")
    env.auth("win-sql-03", "secret-two")
    store = _store(env)
    pair = store.read_active_pair(require_credential=True)
    assert pair.credential.password == "secret-two"
    rolled = env.ok(["runtime", "rollback", "--apply"])
    assert rolled["data"]["restart_required"] is True
    restored = store.read_active_pair(require_credential=True)
    assert restored.credential.password == "secret-one"
    assert restored.config.worker_id == "win-sql-03"


def test_secrets_remove_is_targeted_and_needs_config_only(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.init("--instance", "win-sql-02", "--apply")
    secret = env.tmp / "p2.txt"
    secret.write_text("secret123\n")
    secret.chmod(0o600)
    env.ok(["auth", "--instance", "win-sql-02", "--worker-id", "win-sql-02", "--password-file", str(secret), "--apply"])
    removed = env.ok(["secrets", "remove", "--instance", "win-sql-02", "--apply"])
    assert removed["data"]["targets_other_instances"] is False
    inst2 = env.root / "instances" / "win-sql-02"
    assert not (inst2 / "credentials.bin").exists()
    assert (inst2 / "config.json").is_file()
    # default credential remains intact and readable
    pair = _store(env).read_active_pair(require_credential=True)
    assert pair.credential.password == "secret123"
    # no credentials left for named instance
    info = _store(env, "win-sql-02").inspect_credential()
    assert info["present"] is False


def test_runtime_prune_removes_only_unreferenced_releases(env):
    env.init("--apply")
    release = _config(env).runtime_release
    extra = env.root / "releases" / "unreferenced-release"
    extra.mkdir()
    (extra / "file.txt").write_text("x")
    plan = env.ok(["plan", "runtime", "prune"])
    assert plan["outcome"] == "plan" and extra.is_dir()
    result = env.ok(["runtime", "prune", "--apply"])
    assert "unreferenced-release" in result["data"]["removed"]
    assert not extra.exists()
    assert (env.root / "releases" / release).is_dir()
    assert (env.root / "config.json").is_file()


def test_wait_ready_requires_fresh_evidence_and_never_claims_sql_success(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.install()
    env.ok(["run", "start", "--apply"])
    cfg = _config(env)
    # fresh empty poll -> polling readiness passes with SQL unknown
    make_health_snapshot(env.root, worker_id=cfg.worker_id, config_revision=cfg.config_revision, pair_generation=cfg.active_pair_generation, heartbeat="2026-12-24T00:00:00Z", poll_outcome="ok")
    ready = env.ok(["run", "status", "--wait-ready", "--timeout", "0.05"])
    assert ready["data"]["readiness"]["ready"] is True
    assert ready["data"]["readiness"]["polling_ready"] is True
    assert ready["data"]["readiness"]["sql_ok"] == "unknown"
    assert ready["data"]["readiness"]["end_to_end"] == "unknown"
    assert ready["data"]["credential_state"] == "verified"
    # stale snapshot fails readiness and wait times out with stable error
    env.system.set_time("2026-12-24T00:10:00Z")
    code, parsed = env.fail(["run", "status", "--wait-ready", "--timeout", "0.05"], "E_READY_TIMEOUT")
    assert code == 1
    assert parsed["error"]["details"]["readiness"]["ready"] is False
    # fresh auth_failed loop fails readiness (bad password never ready)
    make_health_snapshot(env.root, worker_id=cfg.worker_id, config_revision=cfg.config_revision, pair_generation=cfg.active_pair_generation, heartbeat="2026-12-24T00:10:00Z", poll_outcome="auth_failed")
    code, parsed = env.fail(["run", "status", "--wait-ready", "--timeout", "0.05"], "E_READY_TIMEOUT")
    assert parsed["error"]["details"]["readiness"]["checks"]
    assert any(c["name"] == "polling" and c["status"] == "fail" for c in parsed["error"]["details"]["readiness"]["checks"])
    # crashed child snapshot fails readiness
    make_health_snapshot(env.root, worker_id=cfg.worker_id, config_revision=cfg.config_revision, pair_generation=cfg.active_pair_generation, heartbeat="2026-12-24T00:10:00Z", poll_outcome="ok", state="failed", failure_category="child_exit")
    code, parsed = env.fail(["run", "status", "--wait-ready", "--timeout", "0.05"], "E_READY_TIMEOUT")
    assert any(c["name"] == "child_healthy" and c["status"] == "fail" for c in parsed["error"]["details"]["readiness"]["checks"])
    # newest accepted update with sql_ok true only then yields sql evidence true and end-to-end true
    make_health_snapshot(env.root, worker_id=cfg.worker_id, config_revision=cfg.config_revision, pair_generation=cfg.active_pair_generation, heartbeat="2026-12-24T00:10:00Z", poll_outcome="ok", last_accepted_update={"utc": "2026-12-24T00:10:00Z", "status": "COMPLETED", "sql_ok": True, "task_id": "t1"})
    ready = env.ok(["run", "status", "--wait-ready", "--timeout", "0.05"])
    assert ready["data"]["readiness"]["sql_ok"] == "true" and ready["data"]["readiness"]["end_to_end"] == "true"
