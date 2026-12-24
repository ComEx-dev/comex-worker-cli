from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE_URL = "https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download"
IRM_COMMAND = f'powershell -c "irm {RELEASE_URL}/install.ps1 | iex"'
CURL_COMMAND = f"curl.exe -fsSL {RELEASE_URL}/install.ps1"


def test_public_release_wires_installer_wheelhouse_and_checksums():
    workflow = (ROOT / ".github/workflows/release.yml").read_text()
    installer = (ROOT / "deploy/windows/install-public.ps1").read_text()
    docs = (ROOT / "docs/INSTALLATION.md").read_text()

    assert "python scripts/build_wheelhouse.py --out dist/wheelhouse" in workflow
    assert "cp deploy/windows/install-public.ps1 dist/install.ps1" in workflow
    assert "release:\n    types: [published]" in workflow
    for asset in ("wheelhouse.zip", "install.ps1", "requirements-cli.lock", "SHA256SUMS"):
        assert f"dist/{asset}" in workflow

    installer.encode("ascii")
    assert RELEASE_URL in installer
    assert "Get-FileHash" in installer and "SHA256 mismatch" in installer
    assert "--no-index" in installer and "--only-binary=:all:" in installer and "--require-hashes" in installer
    assert "pip check" in installer and "worker --version" in installer

    assert f"{RELEASE_URL}/install.ps1" in docs
    assert IRM_COMMAND in docs
    assert IRM_COMMAND in (ROOT / "README.md").read_text()
    assert CURL_COMMAND in docs
    assert "MIT License" in (ROOT / "LICENSE").read_text()
    assert 'license = {text = "MIT"}' in (ROOT / "pyproject.toml").read_text()


def test_public_installer_runs_in_memory_without_script_path_or_arguments():
    installer = (ROOT / "deploy/windows/install-public.ps1").read_text()
    assert f'$releaseBase = "{RELEASE_URL}"' in installer
    assert "param(" not in installer
    assert "$PSScriptRoot" not in installer
    assert "$MyInvocation" not in installer
    assert "$args" not in installer
    assert "Split-Path" not in installer
    assert 'Invoke-WebRequest -UseBasicParsing -Uri "$releaseBase/SHA256SUMS"' in installer
    assert "requirements-cli.lock" in installer and "wheelhouse.zip" in installer
