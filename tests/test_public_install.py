from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RELEASE_URL = "https://github.com/ComEx-dev/comex-worker-cli/releases/latest/download"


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
    assert "MIT License" in (ROOT / "LICENSE").read_text()
    assert 'license = {text = "MIT"}' in (ROOT / "pyproject.toml").read_text()
