from __future__ import annotations

import importlib.util
import hashlib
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
    assert 'pywin32==312 ; sys_platform == "win32"' in worker_lock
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
    worker_lock = ROOT / "src/comex_worker_cli/runtime_assets/requirements-worker.lock"
    worker_pins = {name: (version, hashes, marker) for name, version, hashes, marker in module.parse_lock(worker_lock)}
    assert module.marker_allows(worker_pins["pywin32"][2], "win_amd64") is True
    assert module.marker_allows(worker_pins["pywin32"][2], "linux") is False


class _FakeResponse:
    def __init__(self, data: bytes) -> None:
        self._data = data

    def read(self) -> bytes:
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _load_wheelhouse_module():
    spec = importlib.util.spec_from_file_location("build_wheelhouse", ROOT / "scripts" / "build_wheelhouse.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_wheelhouse_builder_requires_an_explicit_approved_index(tmp_path: Path):
    module = _load_wheelhouse_module()
    with pytest.raises(SystemExit):
        module.main(["--out", str(tmp_path / "out")])


def test_wheelhouse_builder_uses_only_approved_index_and_pins_local_wheel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    module = _load_wheelhouse_module()
    payload = b"demo-wheel-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    lock = tmp_path / "requirements.lock"
    lock.write_text(f'demo==1.0 \\\n    --hash=sha256:{digest}\n', encoding="utf-8")
    page = f'<a href="../../files/demo-1.0-py3-none-any.whl#sha256={digest}">demo-1.0-py3-none-any.whl</a>'
    requested: list[str] = []

    def fake_urlopen(url, timeout=30):
        requested.append(url)
        if url == "https://approved.example/simple/demo/":
            return _FakeResponse(page.encode())
        if url == "https://approved.example/files/demo-1.0-py3-none-any.whl":
            return _FakeResponse(payload)
        raise AssertionError(url)

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    cli_wheel = tmp_path / "comex_worker_cli-0.1.0-py3-none-any.whl"
    cli_wheel.write_bytes(b"cli-wheel-bytes")
    out = tmp_path / "out"
    assert module.main(["--lock", str(lock), "--index-url", "https://approved.example/simple", "--wheel", str(cli_wheel), "--out", str(out)]) == 0
    manifest = json.loads((out / "manifest.json").read_text())
    entries = {item["file"]: item for item in manifest["files"]}
    assert entries["demo-1.0-py3-none-any.whl"]["sha256"] == digest
    assert entries["comex_worker_cli-0.1.0-py3-none-any.whl"]["name"] == "comex-worker-cli"
    assert entries["comex_worker_cli-0.1.0-py3-none-any.whl"]["version"] == "0.1.0"
    assert (out / "comex_worker_cli-0.1.0-py3-none-any.whl").read_bytes() == b"cli-wheel-bytes"
    assert requested == ["https://approved.example/simple/demo/", "https://approved.example/files/demo-1.0-py3-none-any.whl"]


def test_wheelhouse_builder_rejects_tampered_download(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    module = _load_wheelhouse_module()
    expected = hashlib.sha256(b"expected-wheel-bytes").hexdigest()
    lock = tmp_path / "requirements.lock"
    lock.write_text(f'demo==1.0 \\\n    --hash=sha256:{expected}\n', encoding="utf-8")
    page = f'<a href="../../files/demo-1.0-py3-none-any.whl#sha256={expected}">demo-1.0-py3-none-any.whl</a>'

    def fake_urlopen(url, timeout=30):
        if url.endswith("/simple/demo/"):
            return _FakeResponse(page.encode())
        return _FakeResponse(b"tampered-wheel-bytes")

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    out = tmp_path / "out"
    with pytest.raises(SystemExit) as exc:
        module.main(["--lock", str(lock), "--index-url", "https://approved.example/simple", "--out", str(out)])
    assert "hash mismatch" in str(exc.value)
    assert not (out / "demo-1.0-py3-none-any.whl").exists()


def test_wheelhouse_builder_rejects_unlisted_hash_and_downloads_only_from_index(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    module = _load_wheelhouse_module()
    expected = hashlib.sha256(b"expected-wheel-bytes").hexdigest()
    other = "0" * 64
    lock = tmp_path / "requirements.lock"
    lock.write_text(f'demo==1.0 \\\n    --hash=sha256:{expected}\n', encoding="utf-8")
    page = f'<a href="../../files/demo-1.0-py3-none-any.whl#sha256={other}">demo-1.0-py3-none-any.whl</a>'
    requested: list[str] = []

    def fake_urlopen(url, timeout=30):
        requested.append(url)
        return _FakeResponse(page.encode())

    monkeypatch.setattr(module.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(SystemExit) as exc:
        module.main(["--lock", str(lock), "--index-url", "https://approved.example/simple", "--out", str(tmp_path / "out")])
    assert "no matching wheel+hash" in str(exc.value)
    assert requested == ["https://approved.example/simple/demo/"]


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
