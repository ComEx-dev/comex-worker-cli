from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from comex_worker_cli.bundle import instance_service_class_string
from comex_worker_cli.credentials import CredentialStore
from comex_worker_cli.limits import RECOVERY_ACTIONS, RECOVERY_RESET_SECONDS

SERVICE = "ComexConductorWorker"
ACCOUNT = "CORP" + chr(92) + "svc-conductor-worker"
ROTATED_ACCOUNT = "CORP" + chr(92) + "svc-rotate"
FOREIGN_INSTALL_ID = "11111111-1111-1111-1111-111111111111"
SQL_FLAGS = ["--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB"]

NOT_INSTALLED = ("E_SERVICE_NOT_INSTALLED", 2)
DISABLED = ("E_SERVICE_DISABLED", 2)
MISMATCH = ("E_SERVICE_MISMATCH", 1)
OWNERSHIP_UNKNOWN = ("E_SERVICE_OWNERSHIP_UNKNOWN", 1)
INACCESSIBLE = ("E_SERVICE_INACCESSIBLE", 1)

STATES = [
    "absent",
    "partial_owned",
    "stopped_auto",
    "running_auto",
    "disabled_stopped",
    "disabled_running",
    "pending_start",
    "pending_stop",
    "mismatched",
    "inaccessible",
]
COMMANDS = ["install", "run", "start", "stop", "restart", "disable", "enable", "uninstall", "rotate-account"]

# Two consecutive invocations of each command against each state; the expected
# outcome (success/no_change) or (error code, exit code) follows
# docs/LIFECYCLE.md's state transition table.
EXPECTED: dict[tuple[str, str], tuple[Any, Any]] = {
    ("absent", "install"): ("success", "no_change"),
    ("absent", "run"): ("success", "no_change"),
    ("absent", "start"): (NOT_INSTALLED, NOT_INSTALLED),
    ("absent", "stop"): (NOT_INSTALLED, NOT_INSTALLED),
    ("absent", "restart"): (NOT_INSTALLED, NOT_INSTALLED),
    ("absent", "disable"): (NOT_INSTALLED, NOT_INSTALLED),
    ("absent", "enable"): (NOT_INSTALLED, NOT_INSTALLED),
    ("absent", "uninstall"): ("no_change", "no_change"),
    ("absent", "rotate-account"): (NOT_INSTALLED, NOT_INSTALLED),
    ("partial_owned", "install"): ("success", "no_change"),
    ("partial_owned", "run"): ("success", "no_change"),
    ("partial_owned", "start"): (NOT_INSTALLED, NOT_INSTALLED),
    ("partial_owned", "stop"): (NOT_INSTALLED, NOT_INSTALLED),
    ("partial_owned", "restart"): (NOT_INSTALLED, NOT_INSTALLED),
    ("partial_owned", "disable"): (NOT_INSTALLED, NOT_INSTALLED),
    ("partial_owned", "enable"): (NOT_INSTALLED, NOT_INSTALLED),
    ("partial_owned", "uninstall"): ("success", "no_change"),
    ("partial_owned", "rotate-account"): (NOT_INSTALLED, NOT_INSTALLED),
    ("stopped_auto", "install"): ("no_change", "no_change"),
    ("stopped_auto", "run"): ("success", "no_change"),
    ("stopped_auto", "start"): ("success", "no_change"),
    ("stopped_auto", "stop"): ("no_change", "no_change"),
    ("stopped_auto", "restart"): ("success", "success"),
    ("stopped_auto", "disable"): ("success", "no_change"),
    ("stopped_auto", "enable"): ("no_change", "no_change"),
    ("stopped_auto", "uninstall"): ("success", "no_change"),
    ("stopped_auto", "rotate-account"): ("success", "success"),
    ("running_auto", "install"): ("no_change", "no_change"),
    ("running_auto", "run"): ("no_change", "no_change"),
    ("running_auto", "start"): ("no_change", "no_change"),
    ("running_auto", "stop"): ("success", "no_change"),
    ("running_auto", "restart"): ("success", "success"),
    ("running_auto", "disable"): ("success", "no_change"),
    ("running_auto", "enable"): ("no_change", "no_change"),
    ("running_auto", "uninstall"): ("success", "no_change"),
    ("running_auto", "rotate-account"): ("success", "success"),
    ("disabled_stopped", "install"): ("no_change", "no_change"),
    ("disabled_stopped", "run"): (DISABLED, DISABLED),
    ("disabled_stopped", "start"): (DISABLED, DISABLED),
    ("disabled_stopped", "stop"): ("no_change", "no_change"),
    ("disabled_stopped", "restart"): (DISABLED, DISABLED),
    ("disabled_stopped", "disable"): ("no_change", "no_change"),
    ("disabled_stopped", "enable"): ("success", "no_change"),
    ("disabled_stopped", "uninstall"): ("success", "no_change"),
    ("disabled_stopped", "rotate-account"): ("success", "success"),
    ("disabled_running", "install"): ("no_change", "no_change"),
    ("disabled_running", "run"): (DISABLED, DISABLED),
    ("disabled_running", "start"): (DISABLED, DISABLED),
    ("disabled_running", "stop"): ("success", "no_change"),
    ("disabled_running", "restart"): (DISABLED, DISABLED),
    ("disabled_running", "disable"): ("success", "no_change"),
    ("disabled_running", "enable"): ("success", "no_change"),
    ("disabled_running", "uninstall"): ("success", "no_change"),
    ("disabled_running", "rotate-account"): ("success", "success"),
    ("pending_start", "install"): ("no_change", "no_change"),
    ("pending_start", "run"): ("success", "no_change"),
    ("pending_start", "start"): ("success", "no_change"),
    ("pending_start", "stop"): ("success", "no_change"),
    ("pending_start", "restart"): ("success", "success"),
    ("pending_start", "disable"): ("success", "no_change"),
    ("pending_start", "enable"): ("no_change", "no_change"),
    ("pending_start", "uninstall"): ("success", "no_change"),
    ("pending_start", "rotate-account"): ("success", "success"),
    ("pending_stop", "install"): ("no_change", "no_change"),
    ("pending_stop", "run"): ("success", "no_change"),
    ("pending_stop", "start"): ("success", "no_change"),
    ("pending_stop", "stop"): ("success", "no_change"),
    ("pending_stop", "restart"): ("success", "success"),
    ("pending_stop", "disable"): ("success", "no_change"),
    ("pending_stop", "enable"): ("no_change", "no_change"),
    ("pending_stop", "uninstall"): ("success", "no_change"),
    ("pending_stop", "rotate-account"): ("success", "success"),
    ("mismatched", "install"): (MISMATCH, MISMATCH),
    ("mismatched", "run"): (MISMATCH, MISMATCH),
    ("mismatched", "start"): (MISMATCH, MISMATCH),
    ("mismatched", "stop"): (MISMATCH, MISMATCH),
    ("mismatched", "restart"): (MISMATCH, MISMATCH),
    ("mismatched", "disable"): (MISMATCH, MISMATCH),
    ("mismatched", "enable"): (MISMATCH, MISMATCH),
    ("mismatched", "uninstall"): ("success", "no_change"),
    ("mismatched", "rotate-account"): ("success", "success"),
    ("inaccessible", "install"): (INACCESSIBLE, INACCESSIBLE),
    ("inaccessible", "run"): (INACCESSIBLE, INACCESSIBLE),
    ("inaccessible", "start"): (INACCESSIBLE, INACCESSIBLE),
    ("inaccessible", "stop"): (INACCESSIBLE, INACCESSIBLE),
    ("inaccessible", "restart"): (INACCESSIBLE, INACCESSIBLE),
    ("inaccessible", "disable"): (INACCESSIBLE, INACCESSIBLE),
    ("inaccessible", "enable"): (INACCESSIBLE, INACCESSIBLE),
    ("inaccessible", "uninstall"): (INACCESSIBLE, INACCESSIBLE),
    ("inaccessible", "rotate-account"): (INACCESSIBLE, INACCESSIBLE),
}


def _config(env):
    return CredentialStore(env.root, env.system.protector, system=env.system).read_config_only()


def _secret(env, name: str, value: str = "accountpass") -> str:
    path = env.tmp / name
    path.write_text(value + "\n", encoding="utf-8")
    path.chmod(0o600)
    return str(path)


def _seed(env, state: str) -> None:
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    cfg = _config(env)
    if state == "absent":
        return
    if state == "partial_owned":
        env.system.scm.install(
            name=cfg.service.name,
            display_name=cfg.service.display_name,
            description=cfg.service.description,
            image_path=str(env.system.locate_service_host()),
            python_class=instance_service_class_string(cfg),
            account=ACCOUNT,
            password="accountpass",
            install_id=cfg.service.install_id,
            start_type="auto",
        )
        return
    env.install()
    if state == "stopped_auto":
        return
    if state == "running_auto":
        env.ok(["run", "start", "--apply"])
        return
    if state == "disabled_stopped":
        env.ok(["run", "disable", "--apply"])
        return
    record = env.system.scm.query(SERVICE)
    assert record is not None
    if state == "disabled_running":
        env.ok(["run", "start", "--apply"])
        record = env.system.scm.query(SERVICE)
        assert record is not None
        env.system.scm.records[SERVICE] = replace(record, start_type="disabled")
        return
    if state == "pending_start":
        env.system.scm.records[SERVICE] = replace(record, state="start_pending")
        return
    if state == "pending_stop":
        env.system.scm.records[SERVICE] = replace(record, state="stop_pending")
        return
    if state == "mismatched":
        env.system.scm.records[SERVICE] = replace(record, account="CORP" + chr(92) + "other")
        return
    if state == "inaccessible":
        env.system.scm.inaccessible = True
        return
    raise AssertionError(f"unknown state {state}")


def _argv(env, command: str) -> list[str]:
    if command == "install":
        return ["run", "install", "--account", ACCOUNT, "--password-file", _secret(env, "matrix-install.txt"), "--apply"]
    if command == "run":
        return ["run", "--account", ACCOUNT, "--password-file", _secret(env, "matrix-run.txt"), "--apply"]
    if command == "rotate-account":
        return ["run", "rotate-account", "--account", ROTATED_ACCOUNT, "--password-file", _secret(env, "matrix-rotate.txt"), "--apply"]
    return ["run", command, "--apply"]


def _signature(env) -> tuple[Any, ...]:
    records = tuple(
        (
            name,
            rec.state,
            rec.start_type,
            rec.account,
            rec.image_path,
            rec.python_class,
            rec.install_id,
            rec.failure_actions,
            rec.failure_on_non_crash,
            rec.failure_reset_seconds,
        )
        for name, rec in sorted(env.system.scm.records.items())
    )
    cfg = _config(env)
    config_sig = (
        cfg.config_revision,
        cfg.setup_phase,
        cfg.service.account,
        cfg.service.image_path,
        cfg.service.python_class,
        cfg.active_pair_generation,
    )
    return records, config_sig


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("state", STATES)
def test_lifecycle_state_matrix_twice_per_command(env, state: str, command: str):
    _seed(env, state)
    argv = _argv(env, command)
    expectations = EXPECTED[(state, command)]
    for expected in expectations:
        before = _signature(env)
        calls_before = tuple(env.system.scm.calls)
        code, parsed, stdout, stderr = env.run(argv)
        if isinstance(expected, tuple):
            error_code, exit_code = expected
            assert code == exit_code, (state, command, expected, stdout, stderr)
            assert parsed["ok"] is False and parsed["error"]["code"] == error_code, (state, command, parsed)
        else:
            assert code == 0, (state, command, expected, stdout, stderr)
            assert parsed["ok"] is True and parsed["outcome"] == expected, (state, command, expected, parsed)
        if isinstance(expected, tuple) or expected == "no_change":
            assert _signature(env) == before, (state, command, expected)
            assert tuple(env.system.scm.calls) == calls_before, (state, command, expected)
    if state == "partial_owned" and command in ("install", "run"):
        cfg = _config(env)
        assert cfg.setup_phase == "installed"
        assert cfg.service.account == ACCOUNT
        assert cfg.service.image_path == str(env.system.locate_service_host())
        assert cfg.service.python_class == instance_service_class_string(cfg)


def test_partial_owned_install_forward_repairs_recovery_config_and_acls(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    cfg_before = _config(env)
    assert cfg_before.setup_phase == "authenticated"
    assert cfg_before.service.account is None and cfg_before.service.image_path is None and cfg_before.service.python_class is None
    image_path = str(env.system.locate_service_host())
    env.system.scm.install(
        name=cfg_before.service.name,
        display_name=cfg_before.service.display_name,
        description=cfg_before.service.description,
        image_path=image_path,
        python_class=instance_service_class_string(cfg_before),
        account=ACCOUNT,
        password="accountpass",
        install_id=cfg_before.service.install_id,
        start_type="auto",
    )
    stale = replace(
        env.system.scm.query(SERVICE),
        failure_actions=(("restart", 30),),
        failure_on_non_crash=False,
        failure_reset_seconds=60,
    )
    env.system.scm.records[SERVICE] = stale
    install_calls = sum(1 for action, _ in env.system.scm.calls if action == "install")
    acl_before = len(env.system.acl_calls)
    before_errors = _signature(env)
    # Non-install lifecycle commands fail while the install is incomplete; plan mode matches.
    for argv in (["run", "start", "--apply"], ["run", "stop", "--apply"], ["run", "rotate-account", "--account", ROTATED_ACCOUNT, "--password-file", _secret(env, "partial-rotate.txt"), "--apply"], ["plan", "run", "start"]):
        code, parsed = env.fail(argv, "E_SERVICE_NOT_INSTALLED")
        assert code == 2
        assert _signature(env) == before_errors
    # Plan previews forward repair without side effects.
    plan = env.ok(["plan", "run", "install"])
    actions = [effect["action"] for effect in plan["data"]["plan"]["effects"]]
    assert plan["outcome"] == "plan"
    assert "repair_service_recovery" in actions and "reconcile_instance_config" in actions
    assert len(env.system.acl_calls) == acl_before
    repaired = env.ok(["run", "install", "--apply"])
    assert repaired["outcome"] == "success" and repaired["data"]["changed"] is True
    assert repaired["data"]["registration"] == "unchanged"
    record = env.system.scm.query(SERVICE)
    assert record is not None
    assert record.failure_actions == RECOVERY_ACTIONS
    assert record.failure_on_non_crash is True and record.failure_reset_seconds == RECOVERY_RESET_SECONDS
    assert any(action == "set_recovery" for action, _ in env.system.scm.calls)
    assert sum(1 for action, _ in env.system.scm.calls if action == "install") == install_calls
    cfg_after = _config(env)
    assert cfg_after.setup_phase == "installed"
    assert cfg_after.config_revision == cfg_before.config_revision + 1
    assert cfg_after.active_pair_generation == cfg_before.active_pair_generation + 1
    assert cfg_after.service.account == ACCOUNT
    assert cfg_after.service.image_path == image_path
    assert cfg_after.service.python_class == instance_service_class_string(cfg_before)
    new_acls = env.system.acl_calls[acl_before:]
    assert any(call[0] == "grant" and call[2] == ACCOUNT for call in new_acls)
    # Second run is a no-op.
    again = env.ok(["run", "install", "--apply"])
    assert again["outcome"] == "no_change" and again["data"]["changed"] is False
    assert _config(env).config_revision == cfg_after.config_revision
    assert _config(env).active_pair_generation == cfg_after.active_pair_generation
    assert sum(1 for action, _ in env.system.scm.calls if action == "set_recovery") == 1


def test_partial_owned_run_forward_repairs_then_starts(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    cfg_before = _config(env)
    env.system.scm.install(
        name=cfg_before.service.name,
        display_name=cfg_before.service.display_name,
        description=cfg_before.service.description,
        image_path=str(env.system.locate_service_host()),
        python_class=instance_service_class_string(cfg_before),
        account=ACCOUNT,
        password="accountpass",
        install_id=cfg_before.service.install_id,
        start_type="auto",
    )
    stale = replace(
        env.system.scm.query(SERVICE),
        failure_actions=(("restart", 30),),
        failure_on_non_crash=False,
        failure_reset_seconds=60,
    )
    env.system.scm.records[SERVICE] = stale
    starts_before = sum(1 for action, _ in env.system.scm.calls if action == "start")
    installs_before = sum(1 for action, _ in env.system.scm.calls if action == "install")
    started = env.ok(["run", "--apply"])
    assert started["outcome"] == "success" and started["data"]["state"] == "running"
    assert started["data"]["registration"] == "unchanged"
    assert sum(1 for action, _ in env.system.scm.calls if action == "start") == starts_before + 1
    assert sum(1 for action, _ in env.system.scm.calls if action == "install") == installs_before
    record = env.system.scm.query(SERVICE)
    assert record is not None and record.state == "running"
    assert record.failure_actions == RECOVERY_ACTIONS and record.failure_on_non_crash is True
    cfg_after = _config(env)
    assert cfg_after.setup_phase == "installed" and cfg_after.service.account == ACCOUNT
    assert cfg_after.service.image_path == str(env.system.locate_service_host())
    again = env.ok(["run", "--apply"])
    assert again["outcome"] == "no_change" and again["data"]["state"] == "running"
    assert sum(1 for action, _ in env.system.scm.calls if action == "start") == starts_before + 1


def test_pending_start_waits_for_readback_without_duplicate_start(env):
    _seed(env, "stopped_auto")
    record = env.system.scm.query(SERVICE)
    env.system.scm.records[SERVICE] = replace(record, state="start_pending")
    # install must not issue a duplicate start while a start is already pending.
    installed = env.ok(["run", "install", "--apply"])
    assert installed["outcome"] == "no_change"
    assert env.system.scm.query(SERVICE).state == "start_pending"
    starts_before = sum(1 for action, _ in env.system.scm.calls if action == "start")
    started = env.ok(["run", "start", "--apply"])
    assert started["data"]["state"] == "running"
    assert sum(1 for action, _ in env.system.scm.calls if action == "start") == starts_before + 1
    again = env.ok(["run", "start", "--apply"])
    assert again["outcome"] == "no_change" and again["data"]["state"] == "running"
    assert sum(1 for action, _ in env.system.scm.calls if action == "start") == starts_before + 1


def test_pending_start_timeout_exits_1_without_retry_loop(env):
    _seed(env, "stopped_auto")
    env.system.scm.start_timeout = True
    for _ in range(2):
        before = sum(1 for action, _ in env.system.scm.calls if action == "start")
        code, parsed = env.fail(["run", "start", "--apply"], "E_SERVICE_TIMEOUT")
        assert code == 1
        assert parsed["error"]["details"]["observed_state"] == "start_pending"
        assert env.system.scm.query(SERVICE).state == "start_pending"
        assert sum(1 for action, _ in env.system.scm.calls if action == "start") == before + 1
    # worker run (ensure installed + started) also times out once per invocation without replay.
    before = sum(1 for action, _ in env.system.scm.calls if action == "start")
    installs_before = sum(1 for action, _ in env.system.scm.calls if action == "install")
    code, parsed = env.fail(["run", "--password-file", _secret(env, "pending-run.txt"), "--apply"], "E_SERVICE_TIMEOUT")
    assert code == 1 and parsed["error"]["details"]["observed_state"] == "start_pending"
    assert sum(1 for action, _ in env.system.scm.calls if action == "start") == before + 1
    assert sum(1 for action, _ in env.system.scm.calls if action == "install") == installs_before


def test_pending_stop_and_disable_timeout_abort_and_report_actual_state(env):
    _seed(env, "running_auto")
    record = env.system.scm.query(SERVICE)
    env.system.scm.records[SERVICE] = replace(record, state="stop_pending")
    stopped = env.ok(["run", "stop", "--apply"])
    assert stopped["data"]["state"] == "stopped"
    again = env.ok(["run", "stop", "--apply"])
    assert again["outcome"] == "no_change" and again["data"]["state"] == "stopped"
    env.ok(["run", "start", "--apply"])
    env.system.scm.stop_timeout = True
    env.system.scm.stop_timeout_state = "stop_pending"
    for _ in range(2):
        before = sum(1 for action, _ in env.system.scm.calls if action == "stop")
        code, parsed = env.fail(["run", "stop", "--apply"], "E_SERVICE_TIMEOUT")
        assert code == 1
        assert parsed["error"]["details"]["observed_state"] == "stop_pending"
        assert env.system.scm.query(SERVICE).state == "stop_pending"
        assert sum(1 for action, _ in env.system.scm.calls if action == "stop") == before + 1
    # restart stops first and must not start after a stop timeout.
    starts_before = sum(1 for action, _ in env.system.scm.calls if action == "start")
    code, parsed = env.fail(["run", "restart", "--apply"], "E_SERVICE_TIMEOUT")
    assert code == 1
    assert sum(1 for action, _ in env.system.scm.calls if action == "start") == starts_before
    # uninstall aborts before unregistering on stop timeout.
    code, parsed = env.fail(["run", "uninstall", "--apply"], "E_SERVICE_TIMEOUT")
    assert code == 1
    assert env.system.scm.query(SERVICE) is not None
    assert not any(action == "uninstall" for action, _ in env.system.scm.calls)
    # failed disable leaves the start type unchanged and reports the actual final state.
    code, parsed = env.fail(["run", "disable", "--apply"], "E_SERVICE_TIMEOUT")
    assert code == 1
    assert parsed["error"]["details"]["start_type_changed"] is False
    assert parsed["error"]["details"]["start_type"] == "auto"
    assert parsed["error"]["details"]["state"] == "stop_pending"
    assert env.system.scm.query(SERVICE).start_type == "auto"


def test_scm_inaccessible_mutations_and_plan_fail_without_changes(env):
    _seed(env, "stopped_auto")
    env.system.scm.inaccessible = True
    before = _signature(env)
    calls_before = tuple(env.system.scm.calls)
    secret = _secret(env, "inaccessible-rotate.txt")
    cases = [
        ["run", "install", "--account", ACCOUNT, "--password-file", secret, "--apply"],
        ["run", "--account", ACCOUNT, "--password-file", secret, "--apply"],
        ["run", "start", "--apply"],
        ["run", "stop", "--apply"],
        ["run", "restart", "--apply"],
        ["run", "disable", "--apply"],
        ["run", "enable", "--apply"],
        ["run", "uninstall", "--apply"],
        ["run", "rotate-account", "--account", ROTATED_ACCOUNT, "--password-file", secret, "--apply"],
        ["plan", "run", "start"],
        ["plan", "run", "install", "--account", ACCOUNT, "--password-file", secret],
    ]
    for argv in cases:
        code, parsed = env.fail(argv, "E_SERVICE_INACCESSIBLE")
        assert code == 1, (argv, code, parsed)
        assert parsed["error"]["code"] == "E_SERVICE_INACCESSIBLE"
    assert _signature(env) == before
    assert tuple(env.system.scm.calls) == calls_before


def test_force_cannot_own_and_disable_timeout_reports_actual_state(env):
    _seed(env, "stopped_auto")
    owned = env.system.scm.query(SERVICE)
    env.system.scm.records[SERVICE] = replace(owned, install_id=FOREIGN_INSTALL_ID)
    foreign = _signature(env)
    for argv in (
        ["run", "start", "--apply"],
        ["run", "disable", "--apply"],
        ["init", *SQL_FLAGS, "--ca-bundle", str(env.ca), "--force", "--apply"],
        ["plan", "run", "disable"],
    ):
        code, parsed = env.fail(argv, "E_SERVICE_OWNERSHIP_UNKNOWN")
        assert code in (1, 2), (argv, code, parsed)
    assert _signature(env) == foreign
    assert env.system.scm.query(SERVICE).install_id == FOREIGN_INSTALL_ID
    # Restore the owned registration and prove failed disable reports the actual state.
    env.system.scm.records[SERVICE] = owned
    env.ok(["run", "start", "--apply"])
    env.system.scm.stop_timeout = True
    env.system.scm.stop_timeout_state = "stop_pending"
    code, parsed = env.fail(["run", "disable", "--apply"], "E_SERVICE_TIMEOUT")
    assert code == 1
    assert parsed["error"]["details"]["start_type_changed"] is False
    assert parsed["error"]["details"]["state"] == "stop_pending"
    assert parsed["error"]["details"]["start_type"] == "auto"
    assert env.system.scm.query(SERVICE).start_type == "auto"
