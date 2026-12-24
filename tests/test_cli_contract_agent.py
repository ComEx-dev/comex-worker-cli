from __future__ import annotations

import io
import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from comex_worker_cli.cli import build_parser
from comex_worker_cli.command_catalog import COMMANDS, MUTATING_PATHS, catalog
from comex_worker_cli.logging_safe import BoundedLogWriter, EventLogger, SecretScrubber
from comex_worker_cli.contract import Outcome, build_envelope


def _leaf_parser(parser, path: tuple[str, ...]):
    current = parser
    for index, part in enumerate(path):
        subactions = [a for a in current._actions if hasattr(a, "choices") and a.choices]
        assert subactions, f"no subparser at {path[:index]}"
        choices = subactions[-1].choices
        assert part in choices, f"missing command path {path} (at {part}); have {sorted(choices)}"
        current = choices[part]
    return current


def test_catalog_matches_argparse_surface():
    parser = build_parser()
    contract = catalog()
    assert contract["command_schema_version"] == 1
    assert contract["cli_version"] == "0.1.0"
    assert set(contract["binaries"]) == {"worker", "comex-worker"}
    for item in COMMANDS:
        leaf = _leaf_parser(parser, tuple(item["path"]))
        options = set()
        for action in leaf._actions:
            options.update(action.option_strings)
        for opt in item.get("options", []):
            for flag in opt["flags"]:
                if flag.startswith("--"):
                    assert flag in options, f"{item['path']} catalog flag {flag} missing from parser"
        assert all(isinstance(part, str) and part for part in item["path"])
    # commands with required apply flag appear mutating
    for item in COMMANDS:
        if item.get("plan_available"):
            assert item["mutates"] is True
            assert item["requires_apply"] is True
            assert tuple(item["path"]) in MUTATING_PATHS
    assert any(c["path"] == ["auth"] for c in contract["commands"])


def test_commands_json_and_aliases_and_completion(env):
    code, parsed, stdout, stderr = env.run(["commands"])
    assert code == 0 and parsed["ok"] is True and parsed["data"]["command_schema_version"] == 1
    assert any(c["path"] == ["auth"] for c in parsed["data"]["commands"])
    assert stdout.count("\n") == 1
    alias = env.ok(["schema"])
    assert alias["data"]["command_schema_version"] == 1
    for shell in ("bash", "zsh", "fish", "powershell"):
        result = env.ok(["completion", shell])
        assert "worker" in result["data"]["script"]
        assert "install" in result["data"]["script"]
    help_code, _parsed, help_stdout, _err = env.run(["--help"], json_mode=False)
    assert help_code == 0
    assert "PowerShell" in help_stdout and "--apply" in help_stdout and "worker plan" in help_stdout
    init_help_code, _p, init_help, _e = env.run(["init", "--help"], json_mode=False)
    assert init_help_code == 0 and "--sql-host" in init_help and "--apply" in init_help


def test_version_and_module_entry(env):
    code, parsed, _out, _err = env.run(["--version"])
    assert code == 0 and parsed["data"]["version"] == "0.1.0" and parsed["ok"] is True
    code2, parsed2, _o2, _e2 = env.run(["version"])
    assert code2 == 0 and parsed2["data"]["cli_version"] == "0.1.0"
    proc = subprocess.run([sys.executable, "-m", "comex_worker_cli", "--version"], capture_output=True, text=True, env={"PYTHONPATH": str(Path.cwd() / "src")}, timeout=20)
    assert proc.returncode == 0 and "0.1.0" in proc.stdout


def test_invalid_syntax_and_errors_emit_one_json_object_without_echo(env):
    marker = "SECRET_MARKER_DO_NOT_ECHO"
    code, parsed, stdout, stderr = env.run(["frobnicate", marker])
    assert code == 2 and parsed["ok"] is False and parsed["error"]["code"] == "E_USAGE"
    assert stdout.count("\n") == 1
    assert marker not in stdout and marker not in stderr
    # Missing option value and bad choice also emit single JSON error.
    for argv in (["init", "--sql-port"], ["init", "--network-mode", marker], ["auth", "--worker-id", marker, "--verify", "--apply"]):
        code, parsed, stdout, stderr = env.run(argv)
        assert code in (1, 2), argv
        assert stdout.count("\n") == 1
        assert marker not in stdout and marker not in stderr
        assert parsed["schema_version"] == 1 and parsed["error"]["code"] in ("E_USAGE", "E_INVALID_INPUT")


def test_schema_outcomes_cover_success_no_change_denied_invalid_partial_timeout():
    from comex_worker_cli.errors import ErrorCode, WorkerError
    from comex_worker_cli.contract import CommandResult

    cases = [
        (Outcome.SUCCESS, 0, None),
        (Outcome.NO_CHANGE, 0, None),
        (Outcome.DENIED, 1, WorkerError(ErrorCode.DENIED, "denied")),
        (Outcome.INVALID, 2, WorkerError(ErrorCode.INVALID_INPUT, "invalid")),
        (Outcome.PARTIAL, 1, None),
        (Outcome.TIMEOUT, 1, WorkerError(ErrorCode.READY_TIMEOUT, "timeout")),
    ]
    for outcome, exit_code, error in cases:
        result = CommandResult(data={"x": 1}, outcome=outcome) if error is None else None
        env = build_envelope(command="test", exit_code=exit_code, result=result, error=error)
        assert env["schema_version"] == 1 and env["exit_code"] == exit_code
        assert env["outcome"] in {"success", "no_change", "plan", "failed", "denied", "invalid", "partial", "timeout", "cancelled"}
        json.dumps(env)


def test_no_input_closed_stdin_quick_and_no_writes(env):
    env.init("--apply")
    before = {str(p.relative_to(env.root)): p.read_bytes() for p in env.root.rglob("*") if p.is_file()}
    env.system.terminal = False
    started = time.monotonic()
    code, parsed, _o, _e = env.run(["auth", "--worker-id", "win-sql-03", "--no-input", "--apply"])
    assert code == 2 and parsed["error"]["code"] == "E_NO_INPUT"
    assert time.monotonic() - started < 2.0
    after = {str(p.relative_to(env.root)): p.read_bytes() for p in env.root.rglob("*") if p.is_file()}
    assert before == after


def test_non_admin_agent_can_plan_but_not_apply(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.install()
    env.system.elevated = False
    plan = env.ok(["plan", "run", "disable"])
    assert plan["outcome"] == "plan" and plan["data"]["plan"]["instance"] == "default"
    assert any(e["action"] == "set_start_type_disabled" for e in plan["data"]["plan"]["effects"])
    assert len(env.requests) == 2  # no new network requests for plan
    code, parsed, _o, _e = env.run(["run", "disable", "--apply"])
    assert code == 2 and parsed["error"]["code"] == "E_NOT_ELEVATED"
    # report/status/logs remain readable without elevation
    code, status, _o, _e = env.run(["run", "status"])
    assert parsed is not None and status is not None


def test_export_is_sanitized_and_excludes_secrets(env):
    env.init("--apply")
    env.auth("win-sql-03", "SUPER_SECRET_PASSWORD_123")
    env.install()
    # Add unparsed secret marker line and a valid record to the log.
    scrubber = SecretScrubber()
    writer = BoundedLogWriter(env.root / "logs" / "worker.log", scrubber=scrubber)
    EventLogger(instance="default", writer=writer, scrubber=scrubber).emit("worker_ready", instance="default", boot_id="b", pid=1)
    writer.close()
    with (env.root / "logs" / "worker.log").open("ab") as handle:
        handle.write(b"raw Authorization: Basic SECRET_MARKER_EXPORT\n")
    out_file = env.tmp / "export.json"
    result = env.ok(["export", "--output", str(out_file)])
    assert result["data"]["output_path"] == str(out_file)
    text = out_file.read_text(encoding="utf-8")
    assert "SUPER_SECRET_PASSWORD_123" not in text
    assert "SECRET_MARKER_EXPORT" not in text
    assert "password" not in json.dumps(result["data"]["export"]).lower() or "credential" in json.dumps(result["data"]["export"]).lower()
    export = json.loads(text)
    assert export["schema"] == "comex-worker-cli/diagnostic-export/v1"
    assert export["config_summary"]["instance"] == "default"
    assert export["data_policy"].startswith("sanitized")
    # inline export works too
    inline = env.ok(["export", "--lines", "5"])
    assert "logs" in inline["data"]["export"]


def test_logs_cli_jsonl_finite_and_follow_cancellation(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    log_path = env.root / "logs" / "worker.log"
    scrubber = SecretScrubber()
    writer = BoundedLogWriter(log_path, scrubber=scrubber)
    logger = EventLogger(instance="default", writer=writer, scrubber=scrubber, now_fn=lambda: "2026-12-24T00:00:00Z")
    logger.emit("worker_ready", instance="default", boot_id="b", pid=1)
    logger.emit("poll_completed", instance="default", ok=True, duration_ms=1, tasks_received=0)
    writer.close()
    # finite JSON envelope
    result = env.ok(["run", "logs", "--lines", "1"])
    assert len(result["data"]["records"]) == 1 and result["data"]["records"][0]["event"] == "poll_completed"
    # finite JSON Lines: one independently parseable record per line
    code, parsed, stdout, stderr = env.run(["run", "logs", "--jsonl", "--lines", "2"], json_mode=False)
    assert code == 0 and parsed is None
    lines = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    assert [line["event"] for line in lines] == ["worker_ready", "poll_completed"]
    # json + follow is rejected: streaming requires explicit JSONL mode
    code, parsed, _o, _e = env.run(["run", "logs", "--follow", "--json"])
    assert code == 2 and parsed["error"]["code"] == "E_USAGE"
    # follow JSONL streams records and exits on cancellation with stream_end
    stop_event = threading.Event()
    out = io.StringIO()
    err = io.StringIO()
    def target():
        from comex_worker_cli.cli import run_cli
        return run_cli(
            ["run", "logs", "--follow", "--jsonl", "--root", str(env.root)],
            system=env.system,
            stdout=out,
            stderr=err,
            stop_event=stop_event,
        )
    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    time.sleep(0.2)
    writer2 = BoundedLogWriter(log_path, scrubber=scrubber)
    EventLogger(instance="default", writer=writer2, scrubber=scrubber, now_fn=lambda: "2026-12-24T00:01:00Z").emit("worker_stopped", instance="default", reason="requested", in_flight=0)
    writer2.close()
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and "worker_stopped" not in out.getvalue():
        time.sleep(0.05)
    stop_event.set()
    thread.join(timeout=3)
    assert not thread.is_alive()
    records = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    assert any(r.get("event") == "worker_stopped" for r in records)
    assert records[-1]["type"] == "stream_end" and records[-1]["schema_version"] == 1
    # missing log file returns stable error
    env2 = env
    (log_path).unlink()
    code, parsed, _o, _e = env.run(["run", "logs", "--lines", "3"])
    assert code == 1 and parsed["error"]["code"] == "E_LOG_UNAVAILABLE"
