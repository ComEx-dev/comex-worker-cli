from __future__ import annotations

import pytest


def test_gmsa_account_and_conflicting_status_selectors(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.system.prompt_values.clear()
    env.ok(["run", "install", "--account", "CORP" + chr(92) + "svc-worker$", "--apply"])
    record = env.system.scm.query("ComexConductorWorker")
    assert record.account == "CORP" + chr(92) + "svc-worker$"
    assert env.system.scm.passwords["ComexConductorWorker"] is None
    code, parsed = env.fail(["run", "status", "--all", "--instance", "win-sql-02"], "E_USAGE")
    assert code == 2
    code, parsed = env.fail(["run", "status", "--all", "--wait-ready"], "E_USAGE")
    assert code == 2
    code, parsed = env.fail(["run", "disable", "--all", "--apply"], "E_USAGE")
    assert code == 2
    secret = env.tmp / "noinput-pw.txt"
    secret.write_text("anotherpass\n")
    secret.chmod(0o600)
    result = env.ok(["auth", "--worker-id", "win-sql-03", "--no-input", "--password-file", str(secret), "--apply"])
    assert result["data"]["changed"] is True
