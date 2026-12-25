from __future__ import annotations

import hashlib
import http.server
import os
import shutil
import threading
import zipfile
from pathlib import Path

import pytest

from comex_worker_cli import runtime_releases
from comex_worker_cli.errors import ErrorCode, WorkerError
from comex_worker_cli.runtime_releases import VenvRuntimeBuilder


def _build_wheel(directory: Path, name: str, version: str, module: str) -> Path:
    dist = name.replace("-", "_")
    path = directory / f"{dist}-{version}-py3-none-any.whl"
    dist_info = f"{dist}-{version}.dist-info"
    files = {
        f"{module}/__init__.py": "",
        f"{dist_info}/METADATA": f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        f"{dist_info}/WHEEL": "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
    }
    files[f"{dist_info}/RECORD"] = "".join(f"{item},,\n" for item in files)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for item, content in files.items():
            archive.writestr(item, content)
    return path


def _write_lock(path: Path, pins: list[tuple[str, str, Path]]) -> None:
    path.write_text(
        "".join(
            f"{name}=={version} \\\n    --hash=sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}\n"
            for name, version, wheel in pins
        ),
        encoding="utf-8",
    )


def _runtime_fixture(tmp_path: Path) -> tuple[list[tuple[str, str, Path]], Path, Path]:
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir(exist_ok=True)
    pins = [
        ("conductor-python", "2.1.0", _build_wheel(wheelhouse, "conductor-python", "2.1.0", "conductor")),
        ("pyodbc", "5.5.0", _build_wheel(wheelhouse, "pyodbc", "5.5.0", "pyodbc")),
        ("httpx", "0.29.0", _build_wheel(wheelhouse, "httpx", "0.29.0", "httpx")),
    ]
    lock = tmp_path / "requirements-worker.lock"
    _write_lock(lock, pins)
    return pins, lock, wheelhouse


def test_runtime_builder_source_validation(tmp_path: Path):
    with pytest.raises(WorkerError) as exc:
        VenvRuntimeBuilder(env={})._source_args()
    assert exc.value.code is ErrorCode.RUNTIME_BUILD_FAILED
    missing = tmp_path / "missing"
    with pytest.raises(WorkerError):
        VenvRuntimeBuilder(env={"COMEX_WORKER_WHEELHOUSE": str(missing)})._source_args()
    wheelhouse = tmp_path / "wheelhouse"
    wheelhouse.mkdir()
    assert VenvRuntimeBuilder(env={"COMEX_WORKER_WHEELHOUSE": str(wheelhouse)})._source_args() == ["--no-index", "--find-links", str(wheelhouse)]
    assert VenvRuntimeBuilder(env={"COMEX_WORKER_WHEELHOUSE": str(wheelhouse), "COMEX_WORKER_INDEX_URL": "https://pypi.org/simple"})._source_args() == ["--no-index", "--find-links", str(wheelhouse)]
    for index_url in ("http://mirror.internal/simple", "https://pypi.org/simple", "https://www.pypi.org/simple", "https://files.pythonhosted.org", "https://user:pass@mirror.internal/simple"):
        with pytest.raises(WorkerError):
            VenvRuntimeBuilder(env={"COMEX_WORKER_INDEX_URL": index_url})._source_args()
    assert VenvRuntimeBuilder(env={"COMEX_WORKER_INDEX_URL": "https://mirror.internal/simple"})._source_args() == ["--index-url", "https://mirror.internal/simple"]


def test_runtime_builder_sanitizes_ambient_pip_environment():
    env = {
        "PATH": "x",
        "pip_find_links": "https://unapproved.example/simple",
        "PIP_CONFIG_FILE": "/tmp/ambient-pip.conf",
        "PIP_CERT": "/tmp/ambient.pem",
        "COMEX_WORKER_INDEX_URL": "https://mirror.internal/simple",
    }
    assert VenvRuntimeBuilder._pip_env(env) == {
        "PATH": "x",
        "COMEX_WORKER_INDEX_URL": "https://mirror.internal/simple",
        "PIP_CONFIG_FILE": os.devnull,
    }


def test_venv_runtime_builder_installs_only_from_approved_wheelhouse(tmp_path: Path):
    _pins, lock, wheelhouse = _runtime_fixture(tmp_path)
    stage = tmp_path / "stage"
    stage.mkdir()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "COMEX_WORKER_WHEELHOUSE": str(wheelhouse),
        "PIP_FIND_LINKS": "https://unapproved.example/simple",
        "PIP_INDEX_URL": "https://unapproved.example/simple",
        "PIP_CONFIG_FILE": str(tmp_path / "ambient-pip.conf"),
    }
    VenvRuntimeBuilder(env=env).build(stage, lock)
    assert next((stage / ".venv").rglob("site-packages")).joinpath("conductor", "__init__.py").is_file()


def test_venv_runtime_builder_rejects_missing_wheel(tmp_path: Path):
    pins, lock, wheelhouse = _runtime_fixture(tmp_path)
    pins[0][2].unlink()
    stage = tmp_path / "stage"
    stage.mkdir()
    with pytest.raises(WorkerError) as exc:
        VenvRuntimeBuilder(env={"PATH": os.environ.get("PATH", ""), "COMEX_WORKER_WHEELHOUSE": str(wheelhouse)}).build(stage, lock)
    assert exc.value.code is ErrorCode.RUNTIME_BUILD_FAILED


def test_venv_runtime_builder_rejects_tampered_wheel(tmp_path: Path):
    pins, lock, wheelhouse = _runtime_fixture(tmp_path)
    target = pins[0][2]
    target.write_bytes(target.read_bytes() + b"x")
    stage = tmp_path / "stage"
    stage.mkdir()
    with pytest.raises(WorkerError) as exc:
        VenvRuntimeBuilder(env={"PATH": os.environ.get("PATH", ""), "COMEX_WORKER_WHEELHOUSE": str(wheelhouse)}).build(stage, lock)
    assert exc.value.code is ErrorCode.RUNTIME_BUILD_FAILED


def test_venv_runtime_builder_ignores_ambient_pip_find_links_and_config(tmp_path: Path):
    pins, lock, wheelhouse = _runtime_fixture(tmp_path)
    served = pins[0][2]
    remote_dir = tmp_path / "remote"
    remote_dir.mkdir()
    shutil.copy2(served, remote_dir / served.name)
    served.unlink()
    hits: list[str] = []

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(remote_dir), **kwargs)

        def do_GET(self):
            hits.append(self.path)
            super().do_GET()

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}/"
        config = tmp_path / "pip.conf"
        config.write_text(f"[global]\nfind-links = {url}\n", encoding="utf-8")
        env = {
            "PATH": os.environ.get("PATH", ""),
            "COMEX_WORKER_WHEELHOUSE": str(wheelhouse),
            "PIP_FIND_LINKS": url,
            "PIP_CONFIG_FILE": str(config),
        }
        stage = tmp_path / "stage"
        stage.mkdir()
        with pytest.raises(WorkerError) as exc:
            VenvRuntimeBuilder(env=env).build(stage, lock)
        assert exc.value.code is ErrorCode.RUNTIME_BUILD_FAILED
        assert hits == []
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_init_missing_wheelhouse_fails_before_config_or_service(env):
    builder = VenvRuntimeBuilder(env={"PATH": os.environ.get("PATH", "")})
    code, parsed, _out, _err = env.run(
        ["init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca), "--apply"],
        release_builder=builder,
    )
    assert code == 1 and parsed["error"]["code"] == "E_RUNTIME_BUILD_FAILED"
    assert env.system.scm.records == {}
    assert not (env.root / "state").exists()
    assert not (env.root / "worker.py").exists()
    assert not list((env.root / "releases").glob("*/manifest.json"))


def test_init_tampered_wheel_fails_before_config_or_service(env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pins, lock, wheelhouse = _runtime_fixture(tmp_path)
    target = pins[0][2]
    target.write_bytes(target.read_bytes() + b"x")
    monkeypatch.setattr(runtime_releases, "LOCK_ASSET", lock)
    builder = VenvRuntimeBuilder(env={"PATH": os.environ.get("PATH", ""), "COMEX_WORKER_WHEELHOUSE": str(wheelhouse)})
    code, parsed, _out, _err = env.run(
        ["init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(env.ca), "--apply"],
        release_builder=builder,
    )
    assert code == 1 and parsed["error"]["code"] == "E_RUNTIME_BUILD_FAILED"
    assert env.system.scm.records == {}
    assert not (env.root / "state").exists()
    assert not (env.root / "worker.py").exists()
    assert not list((env.root / "releases").glob("*/manifest.json"))
