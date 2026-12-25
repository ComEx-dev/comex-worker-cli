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

    assert "python scripts/build_wheelhouse.py --index-url https://pypi.org/simple --wheel dist/comex_worker_cli-*.whl --out dist/wheelhouse" in workflow
    assert "cp deploy/windows/install-public.ps1 dist/install.ps1" in workflow
    assert "release:\n    types: [published]" in workflow
    for asset in ("wheelhouse.zip", "install.ps1", "requirements-cli.lock", "SHA256SUMS"):
        assert f"dist/{asset}" in workflow
    assert "verify-wheelhouse:" in workflow and "needs: verify-wheelhouse" in workflow
    assert "pip install" in workflow and "pip check" in workflow
    assert "actions/attest-build-provenance@v3" in workflow

    installer.encode("ascii")
    assert RELEASE_URL in installer
    assert "Get-FileHash" in installer and "SHA256 mismatch" in installer
    assert "--no-index" in installer and "--only-binary=:all:" in installer and "--require-hashes" in installer
    assert "pip check" in installer and "expected[$wheel.Name]" in installer
    assert "--version" in installer

    assert f"{RELEASE_URL}/install.ps1" in docs
    assert IRM_COMMAND in docs
    assert IRM_COMMAND in (ROOT / "README.md").read_text()
    assert CURL_COMMAND in docs
    assert "MIT License" in (ROOT / "LICENSE").read_text()
    assert 'license = {text = "MIT"}' in (ROOT / "pyproject.toml").read_text()


def test_public_installer_neutralizes_pip_and_verifies_fresh_shell():
    installer = (ROOT / "deploy/windows/install-public.ps1").read_text()
    assert "PIP_CONFIG_FILE" in installer and '"nul"' in installer and "-like \"PIP_*\"" in installer
    assert "--isolated" in installer
    assert "Join-Path $env:ProgramFiles \"ComEx\\wheelhouse\"" in installer
    assert "COMEX_WORKER_WHEELHOUSE" in installer and "icacls.exe" in installer
    assert "PROCESSOR_ARCHITECTURE" in installer and "AMD64" in installer
    assert "foreach ($name in @(\"worker\", \"comex-worker\"))" in installer
    assert "COMEX_VERIFY_SCRIPTS_DIR" in installer and "COMEX_VERIFY_VERSION" in installer
    assert "GetEnvironmentVariable(\"Path\", \"Machine\")" in installer
    assert "$output -ne $expectedVersion" in installer


def test_worker_installer_requires_manifest_and_safe_python_parsing():
    installer = (ROOT / "deploy/windows/install-worker.ps1").read_text()
    installer.encode("ascii")
    assert "PIP_CONFIG_FILE" in installer and '"nul"' in installer and "--isolated" in installer
    assert "manifest.json" in installer and "Get-FileHash" in installer and "Unlisted wheel" in installer
    assert "COMEX_WORKER_WHEELHOUSE" in installer and "PROCESSOR_ARCHITECTURE" in installer
    assert "Test-Path -LiteralPath $Python -PathType Leaf" in installer
    assert '$Python -split " "' not in installer
    assert "foreach ($name in @(\"worker\", \"comex-worker\"))" in installer
    assert "$output -ne $expectedVersion" in installer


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


def test_installation_docs_match_install_and_trust_behavior():
    docs = (ROOT / "docs/INSTALLATION.md").read_text()
    design = (ROOT / "docs/design.md").read_text()
    assert "--index-url" in docs and "manifest.json" in docs
    assert "COMEX_WORKER_WHEELHOUSE" in docs and "COMEX_WORKER_INDEX_URL" in docs
    assert "PIP_CERT" in docs and "PIP_TRUSTED_HOST" in docs and "pip 24.2" in docs
    assert "PIP_INDEX_URL" in docs and "pip config debug" in docs
    assert "py -3.12 -m pip install comex-worker-cli" not in design
    assert "install.ps1" in design
