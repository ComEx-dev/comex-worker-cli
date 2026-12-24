from __future__ import annotations

import io
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from comex_worker_cli.errors import ErrorCode, WorkerError
from comex_worker_cli.logging_safe import (
    PROTOCOL_PREFIX,
    BoundedLogWriter,
    EventLogger,
    SecretScrubber,
    follow_log_records,
    format_log_human,
    read_log_records,
    sanitize_record,
    sanitize_text,
)
from comex_worker_cli.runtime_state import FailureStore, read_service_state
from comex_worker_cli.supervisor import Supervisor, pump_child_output
from comex_worker_cli.config import InstanceConfig
from comex_worker_cli.credentials import CredentialStore
from comex_worker_cli.health import read_snapshot
from fakes import FakeJob, FakeProcess, make_health_snapshot


def test_event_logger_allowlist_and_sanitization(tmp_path: Path):
    scrubber = SecretScrubber()
    scrubber.add_secret("SUPER_SECRET_PASSWORD")
    writer = BoundedLogWriter(tmp_path / "worker.log", scrubber=scrubber)
    logger = EventLogger(instance="default", writer=writer, scrubber=scrubber)
    with pytest.raises(ValueError):
        logger.build("unknown_event")
    with pytest.raises(ValueError):
        logger.build("poll_failed", category="x", extra="not-allowed")
    logger.emit("task_started", instance="default", task_id="t1\n\x1b[31mSUPER_SECRET_PASSWORD", in_flight=1)
    record = read_log_records(tmp_path / "worker.log", max_lines=10, scrubber=scrubber)[0]
    text = record["task_id"]
    assert "SUPER_SECRET_PASSWORD" not in text
    assert "\\x0a" in text and "\\x1b" in text
    assert "\x1b" not in text
    writer.close()


def test_bounded_writer_rotation_and_disk_pressure(tmp_path: Path, monkeypatch):
    scrubber = SecretScrubber()
    path = tmp_path / "worker.log"
    writer = BoundedLogWriter(path, max_bytes=700, backup_count=2, scrubber=scrubber)
    logger = EventLogger(instance="default", writer=writer, scrubber=scrubber)
    for index in range(40):
        logger.emit("poll_completed", instance="default", ok=True, duration_ms=index, tasks_received=0)
    writer.close()
    files = sorted(tmp_path.glob("worker.log*"))
    assert path.is_file()
    assert any(p.name.endswith(".1") for p in files)
    assert not any(p.name.endswith(".3") for p in files)
    for file in files:
        lines = file.read_text(encoding="utf-8").splitlines()
        assert lines
        for line in lines:
            assert json.loads(line)["schema_version"] == 1
    # Disk pressure: write failures are counted and never raised/hung.
    import comex_worker_cli.logging_safe as ls

    def boom(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(ls.os, "write", boom)
    assert writer.write_record(logger.build("worker_ready", instance="default", boot_id="b", pid=1)) is False
    assert writer.dropped_events >= 1
    writer.close()


def test_read_logs_filters_lines_since_unicode_and_long_lines(tmp_path: Path):
    scrubber = SecretScrubber()
    path = tmp_path / "worker.log"
    writer = BoundedLogWriter(path, scrubber=scrubber)
    logger = EventLogger(instance="default", writer=writer, scrubber=scrubber, now_fn=lambda: "2026-12-24T00:00:00Z")
    logger.emit("worker_ready", instance="default", boot_id="bé-unicode-✓", pid=1)
    with path.open("ab") as handle:
        handle.write(b"raw SECRET_MARKER line\n")
        handle.write(b"x" * 50000 + b"\n")
    logger.now_fn = lambda: "2026-12-24T01:00:00Z"
    logger.emit("worker_stopped", instance="default", reason="requested", in_flight=0)
    writer.close()
    records = read_log_records(path, max_lines=10, scrubber=scrubber)
    assert any(r.get("boot_id") == "bé-unicode-✓" for r in records)
    raw_records = [r for r in records if r.get("event") == "unparsed_line"]
    assert raw_records and all("raw" not in json.dumps(r) and "SECRET_MARKER" not in json.dumps(r) for r in raw_records)
    assert any(r.get("truncated") is True for r in raw_records)
    since = datetime(2026, 12, 24, 0, 30, tzinfo=timezone.utc)
    filtered = read_log_records(path, max_lines=10, since=since, scrubber=scrubber)
    assert [r.get("event") for r in filtered if "event" in r] == ["worker_stopped"]
    limited = read_log_records(path, max_lines=1, scrubber=scrubber)
    assert len(limited) == 1
    assert isinstance(format_log_human(limited[0]), str)
    with pytest.raises(WorkerError):
        read_log_records(tmp_path / "missing.log", max_lines=5)


def test_follow_log_reopens_rotated_file_and_cancels(tmp_path: Path):
    path = tmp_path / "worker.log"
    scrubber = SecretScrubber()
    writer = BoundedLogWriter(path, scrubber=scrubber)
    logger = EventLogger(instance="default", writer=writer, scrubber=scrubber, now_fn=lambda: "2026-12-24T00:00:00Z")
    logger.emit("worker_ready", instance="default", boot_id="b1", pid=1)
    writer.close()
    stop = {"flag": False}
    got = []
    gen = follow_log_records(path, scrubber=scrubber, poll_interval=0.01, should_stop=lambda: stop["flag"])
    def consume():
        try:
            for record in gen:
                got.append(record)
                if record.get("event") == "worker_stopped":
                    stop["flag"] = True
                    return
        finally:
            gen.close()
    thread = threading.Thread(target=consume, daemon=True)
    thread.start()
    time.sleep(0.1)
    path.rename(tmp_path / "worker.log.1")
    writer2 = BoundedLogWriter(path, scrubber=scrubber)
    EventLogger(instance="default", writer=writer2, scrubber=scrubber).emit("worker_stopped", instance="default", reason="requested", in_flight=0)
    writer2.close()
    thread.join(timeout=3)
    assert not thread.is_alive(), "follow consumer must exit on cancellation"
    assert any(r.get("event") == "worker_stopped" for r in got)
    assert stop["flag"] is True


def test_pump_suppresses_raw_child_output_and_invalid_protocol(tmp_path: Path):
    scrubber = SecretScrubber()
    scrubber.add_secret("CHILD_SECRET_MARKER")
    path = tmp_path / "worker.log"
    writer = BoundedLogWriter(path, scrubber=scrubber)
    logger = EventLogger(instance="default", writer=writer, scrubber=scrubber)
    good = {"schema_version": 1, "event_id": "a" * 32, "timestamp": "2026-12-24T00:00:00Z", "level": "info", "event": "worker_ready", "instance": "default", "boot_id": "b", "pid": 1}
    stream = io.BytesIO(
        (PROTOCOL_PREFIX + json.dumps(good) + "\n").encode()
        + b"raw CHILD_SECRET_MARKER output\n"
        + (PROTOCOL_PREFIX + "not json SECRET_MARKER\n").encode()
        + b"x" * 30000 + b"\n"
    )
    pump_child_output(stream, instance="default", writer=writer, logger=logger, scrubber=scrubber)
    writer.close()
    data = path.read_text(encoding="utf-8")
    assert "CHILD_SECRET_MARKER" not in data and "SECRET_MARKER" not in data
    records = read_log_records(path, max_lines=50, scrubber=scrubber)
    events = [r.get("event") for r in records]
    assert "worker_ready" in events
    assert events.count("child_output_suppressed") >= 2
    assert "child_protocol_invalid" in events


def _setup_service(env):
    env.init("--apply")
    env.auth("win-sql-03", "secret123")
    env.install()
    return env


def _start_supervisor(
    env,
    *,
    stdout_bytes: bytes = b"",
    stdout_stream=None,
    exit_code=None,
    hang_on_stop=False,
    stop_grace=0.2,
    job_fail=False,
    base_env=None,
    on_spawn=None,
    stop_event=None,
):
    instance_dir = env.root
    holder = {}
    stop_event = stop_event or threading.Event()

    def process_factory(args, envv, cwd):
        p = FakeProcess(pid=5001, stdout_bytes=stdout_bytes, exit_code=exit_code, hang_on_stop=hang_on_stop)
        if stdout_stream is not None:
            p.stdout = stdout_stream
        holder["p"] = p
        if on_spawn is not None:
            on_spawn(p)
        return p
    def job_factory():
        j = FakeJob()
        j.process = holder.get("p")
        j.fail_assign = job_fail
        holder["j"] = j
        return j
    env.system.process_factory = process_factory
    supervisor = Supervisor(
        system=env.system,
        instance_dir=instance_dir,
        instance_name="default",
        job_factory=job_factory,
        base_env=base_env if base_env is not None else {"SystemRoot": "C:\\Windows", "TEMP": str(env.tmp), "CONDUCTOR_AUTH_KEY": "LEAK", "COMEX_OTHER": "LEAK"},
        stop_grace_seconds=stop_grace,
        poll_interval=0.01,
    )
    result = {}
    thread = threading.Thread(target=lambda: result.__setitem__("code", supervisor.run(stop_event)), daemon=True)
    thread.start()
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and "p" not in holder and "j" not in holder:
        time.sleep(0.01)
    return supervisor, thread, stop_event, result, holder


def test_supervisor_clean_stop_containment_and_no_secret_leak(env):
    _setup_service(env)
    good = {"schema_version": 1, "event_id": "b" * 32, "timestamp": "2026-12-24T00:00:00Z", "level": "info", "event": "worker_ready", "instance": "default", "boot_id": "boot-test-1", "pid": 1}
    stdout = (PROTOCOL_PREFIX + json.dumps(good) + "\n").encode() + b"raw secret123 CHILD_SECRET_MARKER\n"
    supervisor, thread, stop_event, result, holder = _start_supervisor(env, stdout_bytes=stdout)
    # Wait for running state
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and read_service_state(env.root) is None:
        time.sleep(0.01)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and read_service_state(env.root)["state"] != "running":
        time.sleep(0.01)
    assert read_service_state(env.root)["state"] == "running"
    spawn = env.system.spawn_calls[-1]
    assert spawn["args"][1] == "-I" and spawn["args"][2] == "-u"
    assert spawn["env"]["CONDUCTOR_HTTP2_ENABLED"] == "false"
    assert spawn["env"]["COMEX_WORKER_USER"] == "win-sql-03"
    assert "CONDUCTOR_AUTH_KEY" not in spawn["env"] and "COMEX_OTHER" not in spawn["env"]
    assert "COMEX_WORKER_SITE_DIR" in spawn["env"]
    job = holder["j"]
    assert job.assigned == [5001]
    stop_event.set()
    thread.join(timeout=5)
    assert not thread.is_alive() and result["code"] == 0
    assert holder["p"].stop_requested is True and holder["p"].poll() == 0
    assert job.closed is True
    state = read_service_state(env.root)
    assert state["state"] == "stopped" and state["failure_class"] == "clean_stop" and state["exit_code"] == 0
    records = read_log_records(env.root / "logs" / "worker.log", max_lines=50)
    events = [r.get("event") for r in records]
    assert "service_started" in events and "service_stop_requested" in events and "service_stopped" in events
    raw = (env.root / "logs" / "worker.log").read_text(encoding="utf-8")
    assert "secret123" not in raw and "CHILD_SECRET_MARKER" not in raw
    failure = FailureStore(env.root).load()
    assert failure.get("events", []) == [] and not failure.get("blocked")


def test_supervisor_stop_during_startup_leaves_no_child_or_failure(env):
    _setup_service(env)
    stop_event = threading.Event()
    original_boot_id = env.system.boot_id

    def boot_id():
        stop_event.set()
        return original_boot_id()

    env.system.boot_id = boot_id
    supervisor = Supervisor(
        system=env.system,
        instance_dir=env.root,
        instance_name="default",
        base_env={"SystemRoot": "C:\\Windows", "TEMP": str(env.tmp)},
        stop_grace_seconds=0.05,
        poll_interval=0.01,
    )
    assert supervisor.run(stop_event) == 0
    assert env.system.spawn_calls == []
    state = read_service_state(env.root)
    assert state["state"] == "stopped" and state["failure_class"] == "clean_stop"
    events = [r.get("event") for r in read_log_records(env.root / "logs" / "worker.log", max_lines=50)]
    assert "service_stopped" in events and "service_started" not in events
    failure = FailureStore(env.root).load()
    assert failure.get("events", []) == [] and not failure.get("blocked")


def test_supervisor_stop_with_silent_child_output_does_not_block(env):
    _setup_service(env)

    class SilentStream:
        def __init__(self) -> None:
            self.release = threading.Event()

        def read(self, size: int) -> bytes:
            self.release.wait(5)
            return b""

    stream = SilentStream()
    supervisor, thread, stop_event, result, holder = _start_supervisor(env, stdout_stream=stream, stop_grace=0.05)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and (read_service_state(env.root) or {}).get("state") != "running":
        time.sleep(0.01)
    assert read_service_state(env.root)["state"] == "running"
    stop_event.set()
    thread.join(timeout=4)
    stream.release.set()
    assert not thread.is_alive() and result["code"] == 0
    assert holder["p"].stop_requested is True and holder["j"].closed is True
    state = read_service_state(env.root)
    assert state["state"] == "stopped" and state["failure_class"] == "clean_stop"
    failure = FailureStore(env.root).load()
    assert failure.get("events", []) == [] and not failure.get("blocked")


def test_supervisor_planned_stop_wins_over_simultaneous_child_exit(env):
    _setup_service(env)
    stop_event = threading.Event()
    supervisor, thread, _, result, holder = _start_supervisor(
        env,
        exit_code=0,
        stop_event=stop_event,
        on_spawn=lambda _process: stop_event.set(),
    )
    thread.join(timeout=5)
    assert not thread.is_alive() and result["code"] == 0
    state = read_service_state(env.root)
    assert state["state"] == "stopped" and state["failure_class"] == "clean_stop"
    failure = FailureStore(env.root).load()
    assert failure.get("events", []) == [] and not failure.get("blocked")


def test_supervisor_stop_leaves_second_instance_running(env):
    names = ("alpha", "beta")
    worker_ids = {"alpha": "win-sql-01", "beta": "win-sql-02"}
    for name in names:
        env.init("--apply", instance=name)
        env.auth(worker_ids[name], "secret123", instance=name)
        env.install(instance=name)
    processes = {}

    def process_factory(args, envv, cwd):
        name = envv["COMEX_WORKER_INSTANCE"]
        process = FakeProcess(pid=5101 if name == "alpha" else 5102)
        processes[name] = process
        return process

    env.system.process_factory = process_factory

    def start(name):
        instance_dir = env.root / "instances" / name
        holder = {}

        def job_factory():
            job = FakeJob()
            job.process = processes.get(name)
            holder["p"] = job.process
            holder["j"] = job
            return job

        supervisor = Supervisor(
            system=env.system,
            instance_dir=instance_dir,
            instance_name=name,
            job_factory=job_factory,
            base_env={"SystemRoot": "C:\\Windows", "TEMP": str(env.tmp)},
            stop_grace_seconds=0.2,
            poll_interval=0.01,
        )
        stop_event = threading.Event()
        result = {}
        thread = threading.Thread(target=lambda: result.__setitem__("code", supervisor.run(stop_event)), daemon=True)
        thread.start()
        return supervisor, thread, stop_event, result, holder, instance_dir

    started = {name: start(name) for name in names}
    try:
        for name, (_supervisor, _thread, _stop, _result, _holder, instance_dir) in started.items():
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and (read_service_state(instance_dir) or {}).get("state") != "running":
                time.sleep(0.01)
            assert read_service_state(instance_dir)["state"] == "running", name
        _sa, alpha_thread, alpha_stop, alpha_result, alpha_holder, alpha_dir = started["alpha"]
        _sb, beta_thread, beta_stop, beta_result, beta_holder, beta_dir = started["beta"]
        alpha_stop.set()
        alpha_thread.join(timeout=5)
        assert not alpha_thread.is_alive() and alpha_result["code"] == 0
        assert alpha_holder["p"].stop_requested is True
        assert alpha_holder["j"].closed is True
        assert beta_holder["p"].stop_requested is False
        assert beta_holder["p"].terminated is False and beta_holder["p"].killed is False
        assert beta_holder["j"].terminated is False and beta_holder["j"].closed is False
        assert read_service_state(beta_dir)["state"] == "running"
        assert read_service_state(alpha_dir)["failure_class"] == "clean_stop"
        beta_stop.set()
        beta_thread.join(timeout=5)
        assert not beta_thread.is_alive() and beta_result["code"] == 0
    finally:
        for _supervisor, _thread, stop_event, _result, _holder, _instance_dir in started.values():
            stop_event.set()


def test_supervisor_stop_timeout_terminates_job_tree(env):
    _setup_service(env)
    supervisor, thread, stop_event, result, holder = _start_supervisor(env, hang_on_stop=True, stop_grace=0.05)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and read_service_state(env.root) is None:
        time.sleep(0.01)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and read_service_state(env.root)["state"] != "running":
        time.sleep(0.01)
    stop_event.set()
    thread.join(timeout=5)
    assert not thread.is_alive() and result["code"] == 0
    job = holder["j"]
    assert job.terminated is True and job.closed is True
    assert holder["p"].terminated is True
    assert read_service_state(env.root)["state"] == "stopped"


def test_supervisor_failure_classes_and_block_cap(env):
    _setup_service(env)
    # crash: child exits 1 without stop -> failure_class crash
    supervisor, thread, stop_event, result, holder = _start_supervisor(env, exit_code=1)
    thread.join(timeout=5)
    assert not thread.is_alive() and result["code"] == 1
    state = read_service_state(env.root)
    assert state["failure_class"] == "crash" and state["failure_category"] == "child_exit"
    # reported error: child exits 10 -> reported_error/config_error
    supervisor, thread, stop_event, result, holder = _start_supervisor(env, exit_code=10)
    thread.join(timeout=5)
    assert result["code"] == 1
    state = read_service_state(env.root)
    assert state["failure_class"] == "reported_error" and state["failure_category"] == "config_error"
    # third reported error blocks repeated failures
    supervisor, thread, stop_event, result, holder = _start_supervisor(env, exit_code=10)
    thread.join(timeout=5)
    assert result["code"] == 1
    state = read_service_state(env.root)
    assert state["blocked"] is True
    failure = FailureStore(env.root).load()
    assert failure["blocked"] is True and len(failure["events"]) == 3
    # subsequent start is blocked cleanly without spawning a child
    spawns_before = len(env.system.spawn_calls)
    supervisor, thread, stop_event, result, holder = _start_supervisor(env)
    thread.join(timeout=5)
    assert result["code"] == 0
    assert len(env.system.spawn_calls) == spawns_before
    # reset-failures clears the block and allows a new run
    env.ok(["run", "reset-failures", "--apply"])
    assert FailureStore(env.root).load()["blocked"] is False
    supervisor, thread, stop_event, result, holder = _start_supervisor(env)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and read_service_state(env.root)["state"] != "running":
        time.sleep(0.01)
    assert read_service_state(env.root)["state"] == "running"
    stop_event.set()
    thread.join(timeout=5)
    assert result["code"] == 0


def test_supervisor_bad_config_and_job_assign_failure(env):
    _setup_service(env)
    # corrupt worker.py -> reported drift/bad config failure
    worker = env.root / "worker.py"
    original = worker.read_bytes()
    worker.write_bytes(original + b"\n# drift\n")
    supervisor, thread, stop_event, result, holder = _start_supervisor(env)
    thread.join(timeout=5)
    assert result["code"] == 1
    state = read_service_state(env.root)
    assert state["failure_class"] == "reported_error"
    assert state["failure_category"] in {"drift_detected", "bad_config"}
    worker.write_bytes(original)
    # reset failure block to test job assign failure cleanly
    env.ok(["run", "reset-failures", "--apply"])
    supervisor, thread, stop_event, result, holder = _start_supervisor(env, job_fail=True)
    thread.join(timeout=5)
    assert result["code"] == 1
    state = read_service_state(env.root)
    assert state["failure_class"] == "reported_error" and state["failure_category"] == "job_object_failed"
    assert holder["p"].killed or holder["p"].poll() is not None


def test_supervisor_heartbeat_alerts_and_recovery(env):
    _setup_service(env)
    old = (datetime.now(timezone.utc) - timedelta(seconds=300)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    make_health_snapshot(env.root, heartbeat=old, poll_outcome="ok")
    supervisor, thread, stop_event, result, holder = _start_supervisor(env)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        records = read_log_records(env.root / "logs" / "worker.log", max_lines=100)
        if any(r.get("event") == "heartbeat_critical" for r in records):
            break
        time.sleep(0.05)
    assert any(r.get("event") == "heartbeat_critical" for r in read_log_records(env.root / "logs" / "worker.log", max_lines=200))
    fresh = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    make_health_snapshot(env.root, heartbeat=fresh, poll_outcome="ok")
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        records = read_log_records(env.root / "logs" / "worker.log", max_lines=200)
        if any(r.get("event") == "heartbeat_recovered" for r in records):
            break
        time.sleep(0.05)
    assert any(r.get("event") == "heartbeat_recovered" for r in read_log_records(env.root / "logs" / "worker.log", max_lines=200))
    stop_event.set()
    thread.join(timeout=5)
