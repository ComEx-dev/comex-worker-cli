from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

from comex_worker_cli.logging_safe import BoundedLogWriter, EventLogger, follow_log_records

ROOT = Path(__file__).resolve().parents[1]


def test_crlf_checkout_builds_verified_wheel(tmp_path, monkeypatch):
    """COWC-5: release builds accept the normal Windows CRLF checkout."""
    spec = importlib.util.spec_from_file_location("release_crlf", ROOT / "scripts/build_release.py")
    build = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(build)
    shutil.copytree(ROOT / "src", tmp_path / "src", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copy(ROOT / "requirements-cli.lock", tmp_path / "requirements-cli.lock")
    lock = tmp_path / "src/comex_worker_cli/runtime_assets/requirements-worker.lock"
    lock.write_bytes(lock.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    monkeypatch.setattr(build, "ROOT", tmp_path)
    monkeypatch.setattr(build, "SRC", tmp_path / "src")
    wheel, _ = build.build_wheel(tmp_path / "dist", source_rev="windows-checkout")
    build.verify_wheel(wheel)


def test_follower_allows_writer_rotation(tmp_path):
    """COWC-5: a live follower must not prevent bounded log rotation."""
    path = tmp_path / "worker.log"
    writer = BoundedLogWriter(path, max_bytes=1024)
    logger = EventLogger(instance="default", writer=writer)
    logger.emit("worker_ready", instance="default", boot_id="b1", pid=1)
    def rotate(_interval):
        for _ in range(20):
            logger.emit("worker_ready", instance="default", boot_id="b1", pid=1)
    follower = follow_log_records(path, sleep=rotate)
    try:
        record = next(follower)
        assert record["event"] == "worker_ready"
        assert writer.rotations > 0
        assert path.with_name("worker.log.1").is_file()
        assert path.stat().st_size <= 1024
    finally:
        follower.close()
        writer.close()


def test_windows_follow_handle_shares_delete(tmp_path):
    """COWC-5: Windows rotation can rename a log during a follower read."""
    import os
    import pytest
    if os.name != "nt":
        pytest.skip("Windows file-sharing behavior")
    from comex_worker_cli.windows.system import WindowsSystem
    path = tmp_path / "worker.log"
    path.write_bytes(b"log\n")
    with WindowsSystem().open_log_follow(path) as handle:
        path.rename(tmp_path / "worker.log.1")
        assert handle.read() == b"log\n"
    assert (tmp_path / "worker.log.1").read_bytes() == b"log\n"
