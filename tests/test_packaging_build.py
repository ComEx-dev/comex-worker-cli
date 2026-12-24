from __future__ import annotations

import importlib.util
import json
import re
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_build_module():
    spec = importlib.util.spec_from_file_location("build_release", ROOT / "scripts" / "build_release.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_locks_are_hashed_and_pinned():
    worker_lock = (ROOT / "src/comex_worker_cli/runtime_assets/requirements-worker.lock").read_text()
    for pin in ("conductor-python==2.1.0", "pyodbc==5.5.0", "httpx==0.29.0", "pywin32==312"):
        assert pin in worker_lock
    assert worker_lock.count("--hash=sha256:") >= 26
    cli_lock = (ROOT / "requirements-cli.lock").read_text()
    for pin in ("httpx==0.29.0", "pywin32==312"):
        assert pin in cli_lock
    assert 'pywin32==312 ; sys_platform == "win32"' in cli_lock
    assert cli_lock.count("--hash=sha256:") >= 8

def test_wheelhouse_platform_and_markers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    spec = importlib.util.spec_from_file_location("build_wheelhouse", ROOT / "scripts" / "build_wheelhouse.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    pins = {name: (version, hashes, marker) for name, version, hashes, marker in module.parse_lock(ROOT / "requirements-cli.lock")}
    marker = pins["pywin32"][2]
    assert "sys_platform" in marker
    assert module.marker_allows(marker, "win_amd64") is True
    assert module.marker_allows(marker, "linux") is False
    assert module.suitable("httpx-0.29.0-py3-none-any.whl", "linux") is True
    assert module.suitable("pywin32-312-cp312-cp312-win_amd64.whl", "win_amd64") is True
    assert module.suitable("pywin32-312-cp312-cp312-win_amd64.whl", "linux") is False
    monkeypatch.setattr(module.platform, "machine", lambda: "x86_64")
    assert module.suitable("pyodbc-5.5.0-cp312-cp312-linux_x86_64.whl", "linux") is True


def test_production_wheel_builds_verifies_and_rejects_test_targets(tmp_path: Path):
    build = _load_build_module()
    out = tmp_path / "dist"
    wheel, manifest = build.build_wheel(out, source_rev="abc123revision")
    assert wheel.is_file() and wheel.name == "comex_worker_cli-0.1.0-py3-none-any.whl"
    assert manifest["source_revision"] == "abc123revision"
    assert manifest["test_targets_excluded"] is True
    assert manifest["production_allowlist"][0] == "https://worker.hecvncomex.com/api"
    build.verify_wheel(wheel)
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert not any(name.startswith("tests/") for name in names)
        assert not any("fakes" in name or "devtools" in name or "conftest" in name for name in names)
        assert "comex_worker_cli/runtime_assets/worker.py" in names
        assert "comex_worker_cli/runtime_assets/requirements-worker.lock" in names
        assert "comex_worker_cli/release_manifest.json" in names
        record = archive.read("comex_worker_cli-0.1.0.dist-info/RECORD").decode()
        assert "comex_worker_cli/cli.py,sha256=" in record
        entry_points = archive.read("comex_worker_cli-0.1.0.dist-info/entry_points.txt").decode()
        assert "worker = comex_worker_cli.cli:main" in entry_points
        assert "comex-worker = comex_worker_cli.cli:main" in entry_points
    # Injecting a test module must fail production verification.
    bad = tmp_path / "bad.whl"
    with zipfile.ZipFile(wheel) as src, zipfile.ZipFile(bad, "w") as dst:
        for item in src.infolist():
            dst.writestr(item, src.read(item.filename))
        dst.writestr("tests/test_injected.py", "def test_x(): pass\n")
    with pytest.raises(RuntimeError):
        build.verify_wheel(bad)


def test_pyproject_entry_points_aliases_and_python_constraint():
    text = (ROOT / "pyproject.toml").read_text()
    assert 'requires-python = ">=3.12,<3.13"' in text
    assert 'worker = "comex_worker_cli.cli:main"' in text
    assert 'comex-worker = "comex_worker_cli.cli:main"' in text
    assert "conductor-python==2.1.0" in text and "pyodbc==5.5.0" in text and "httpx==0.29.0" in text
