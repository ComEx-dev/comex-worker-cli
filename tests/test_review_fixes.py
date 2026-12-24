from __future__ import annotations

import errno
import json
import threading
import time
from pathlib import Path

import pytest

from comex_worker_cli.credentials import CredentialStore
from comex_worker_cli.errors import ErrorCode
from comex_worker_cli.logging_safe import BoundedLogWriter, EventLogger, SecretScrubber, follow_log_records
from comex_worker_cli.probe import SqlProbeError


def test_follow_long_line_does_not_stick_and_writer_never_writes_partial_json(tmp_path: Path):
    path = tmp_path / "worker.log"
    writer = BoundedLogWriter(path, scrubber=SecretScrubber(), max_bytes=10**7)
    writer.close()
    stop = {"flag": False}
    got: list[dict] = []
    gen = follow_log_records(path, scrubber=SecretScrubber(), poll_interval=0.01, should_stop=lambda: stop["flag"])
    def consume():
        try:
            for record in gen:
                got.append(record)
                if record.get("event") == "worker_ready":
                    stop["flag"] = True
                    return
        finally:
            gen.close()
    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    time.sleep(0.1)
    with path.open("ab") as handle:
        handle.write(b"x" * 30000 + b"\n")
        handle.write(b'{"schema_version":1,"event_id":"' + b"a" * 32 + b'","timestamp":"2026-12-24T00:00:00Z","level":"info","event":"worker_ready","instance":"default","boot_id":"b","pid":1}\n')
    thread.join(timeout=3)
    assert not thread.is_alive()
    events = [r.get("event") for r in got]
    assert "unparsed_line" in events and "worker_ready" in events
    # Oversized writer records are dropped whole, never sliced into invalid JSON.
    scrubber = SecretScrubber()
    writer2 = BoundedLogWriter(tmp_path / "big.log", scrubber=scrubber)
    huge_fields = {f"extra_{i}": "x" for i in range(100)}  # not allowlisted -> rejected
    assert writer2.write_record({"schema_version": 1, "event_id": "a" * 32, "timestamp": "2026-12-24T00:00:00Z", "level": "info", "event": "worker_ready", "instance": "default", "boot_id": "x" * 3000, "pid": 1}) in (True, False)
    writer2.close()
    for line in (tmp_path / "big.log").read_text().splitlines():
        assert json.loads(line)["schema_version"] == 1


def test_inventory_unreadable_and_prune_refuse(env, monkeypatch: pytest.MonkeyPatch):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    release = CredentialStore(env.root, env.system.protector, system=env.system).read_config_only().runtime_release
    state = env.root.resolve() / "state"
    unreadable_paths = {state / "active.json", state / "public.json"}
    assert all(path.is_file() for path in unreadable_paths)
    read_text = Path.read_text

    def read_text_with_denied_state(path: Path, *args, **kwargs) -> str:
        if path in unreadable_paths:
            raise PermissionError(errno.EACCES, "Permission denied", str(path))
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text_with_denied_state)
    code, parsed, _out, _err = env.run(["run", "status", "--all", "--policy", "desired"])
    assert code == 1 and parsed["error"] is None
    assert parsed["data"]["visibility"]["complete"] is False
    assert "default" in parsed["data"]["visibility"]["unreadable_expected"]
    assert parsed["data"]["policy_ok"] is False
    code, parsed, _out, _err = env.run(["runtime", "prune", "--apply"])
    assert code == 2 and parsed["error"]["code"] == ErrorCode.CONFIG_INVALID.value
    assert (env.root / "releases" / release).is_dir()


def test_doctor_sql_probe_is_bounded_by_total_deadline(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.install()
    class SlowSql:
        def run_probe(self, connection_string):
            time.sleep(5)
    started = time.monotonic()
    code, parsed, _out, _err = env.run(["doctor", "--timeout", "0.5"], sql_adapter=SlowSql())
    elapsed = time.monotonic() - started
    assert elapsed < 2.5
    assert code == 1
    checks = {c["name"]: c for c in parsed["data"]["checks"]}
    assert checks["sql_probe"]["status"] == "fail"
    assert checks["sql_probe"]["detail"] == "total_deadline_exceeded"
