from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

RUN_E2E = os.environ.get("COMEX_E2E") == "1" or bool(os.environ.get("COMEX_E2E_WHEELHOUSE"))
if not RUN_E2E:
    pytest.skip("set COMEX_E2E=1 (or COMEX_E2E_WHEELHOUSE) to run installation end-to-end tests", allow_module_level=True)

pytestmark = pytest.mark.e2e

CLEAN_ENV = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME"} and not key.upper().startswith("PIP_")}
CLEAN_ENV["PIP_CONFIG_FILE"] = os.devnull


def _run(args: list[str], **kwargs) -> subprocess.CompletedProcess[str]:
    kwargs.setdefault("env", CLEAN_ENV)
    return subprocess.run(args, capture_output=True, text=True, timeout=300, check=False, **kwargs)


@pytest.fixture(scope="module")
def installed_cli(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    base = tmp_path_factory.mktemp("install-e2e")
    dist = base / "dist"
    built = _run([sys.executable, str(ROOT / "scripts" / "build_release.py"), "--out-dir", str(dist), "--source-revision", "e2e-test"], cwd=ROOT)
    assert built.returncode == 0, built.stdout + built.stderr
    wheel = next(dist.glob("comex_worker_cli-*.whl"))

    prebuilt = os.environ.get("COMEX_E2E_WHEELHOUSE")
    if prebuilt:
        wheelhouse = Path(prebuilt)
        assert wheelhouse.is_dir()
    else:
        wheelhouse = base / "wheelhouse"
        built_house = _run(
            [
                sys.executable,
                str(ROOT / "scripts" / "build_wheelhouse.py"),
                "--lock",
                str(ROOT / "requirements-cli.lock"),
                "--platform",
                "host",
                "--index-url",
                os.environ.get("COMEX_E2E_INDEX_URL", "https://pypi.org/simple"),
                "--wheel",
                str(wheel),
                "--out",
                str(wheelhouse),
            ],
            cwd=ROOT,
        )
        assert built_house.returncode == 0, built_house.stdout + built_house.stderr

    venv = base / "venv"
    made = _run([sys.executable, "-m", "venv", str(venv)])
    assert made.returncode == 0, made.stdout + made.stderr
    python = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    assert python.is_file()

    install_flags = [
        "--isolated",
        "--disable-pip-version-check",
        "--no-index",
        "--find-links",
        str(wheelhouse),
        "--find-links",
        str(dist),
        "--only-binary=:all:",
        "--require-hashes",
        "--no-deps",
    ]
    deps = _run([str(python), "-m", "pip", "install", *install_flags, "-r", str(ROOT / "requirements-cli.lock")])
    assert deps.returncode == 0, deps.stdout + deps.stderr

    requirement = base / "cli-requirement.txt"
    requirement.write_text(f"comex-worker-cli==0.1.0 --hash=sha256:{hashlib.sha256(wheel.read_bytes()).hexdigest()}\n", encoding="utf-8")
    cli = _run([str(python), "-m", "pip", "install", *install_flags, "-r", str(requirement)])
    assert cli.returncode == 0, cli.stdout + cli.stderr
    checked = _run([str(python), "-m", "pip", "check"])
    assert checked.returncode == 0, checked.stdout + checked.stderr
    imported = _run(
        [
            str(python),
            "-c",
            "import importlib.metadata, comex_worker_cli, httpx; "
            "print(importlib.metadata.version('comex-worker-cli')); print(comex_worker_cli.__file__)",
        ]
    )
    assert imported.returncode == 0, imported.stdout + imported.stderr
    lines = imported.stdout.splitlines()
    assert lines[0] == "0.1.0" and str(venv) in lines[1]

    worker = venv / ("Scripts/worker.exe" if os.name == "nt" else "bin/worker")
    alias = venv / ("Scripts/comex-worker.exe" if os.name == "nt" else "bin/comex-worker")
    assert worker.is_file() and alias.is_file()
    return {"base": base, "root": base / "root", "worker": worker, "alias": alias, "python": python, "venv": venv}


def _worker(installed: dict[str, Path], *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return _run([str(installed["worker"]), *args], cwd=str(cwd or installed["base"]))


def _json_output(proc: subprocess.CompletedProcess[str]) -> dict:
    assert proc.stdout.count("\n") == 1, proc.stdout + proc.stderr
    return json.loads(proc.stdout)


def test_installation_and_command_usage(installed_cli: dict[str, Path]):
    installed = installed_cli
    version = _worker(installed, "--version")
    assert version.returncode == 0 and version.stdout.strip() == "worker 0.1.0"
    alias = _run([str(installed["alias"]), "--version"], cwd=str(installed["base"]))
    assert alias.returncode == 0 and alias.stdout.strip() == "worker 0.1.0"
    module = _run([str(installed["python"]), "-m", "comex_worker_cli", "--version"], cwd=str(installed["base"]))
    assert module.returncode == 0 and module.stdout.strip() == "worker 0.1.0"

    help_text = _worker(installed, "--help")
    assert help_text.returncode == 0 and "Host-mutating commands require x64 Windows" in help_text.stdout
    assert str(installed["root"]) not in help_text.stdout

    contract = _worker(installed, "--json", "commands")
    assert contract.returncode == 0
    catalog = _json_output(contract)
    assert catalog["ok"] is True and "commands" in {item["path"][0] for item in catalog["data"]["commands"]}
    expected_root = _run([str(installed["python"]), "-c", "from comex_worker_cli.limits import DEFAULT_ROOT; print(DEFAULT_ROOT)"])
    assert expected_root.returncode == 0
    assert catalog["data"]["global_options"][0]["default"] == expected_root.stdout.strip()

    status = _worker(installed, "--root", str(installed["root"]), "status", "--json")
    assert status.returncode == 2 and _json_output(status)["error"]["code"] == "E_NOT_INITIALIZED"

    validation = _worker(installed, "--root", str(installed["root"]), "validate", "--json")
    assert validation.returncode == 2 and _json_output(validation)["data"]["ok"] is False

    doctor = _worker(installed, "--root", str(installed["root"]), "doctor", "--offline", "--json")
    assert doctor.returncode == 1 and _json_output(doctor)["data"]["offline"] is True

    exported = _worker(installed, "--root", str(installed["root"]), "export", "--json")
    assert exported.returncode == 0 and _json_output(exported)["data"]["export"]["schema"] == "comex-worker-cli/diagnostic-export/v1"

    releases = _worker(installed, "--root", str(installed["root"]), "runtime", "list", "--json")
    assert releases.returncode == 0 and _json_output(releases)["data"]["releases"] == []

    docker = _worker(installed, "--root", str(installed["root"]), "docker", "--json")
    assert docker.returncode in (0, 1) and _json_output(docker)["data"]["checks"]

    for shell in ("bash", "zsh", "fish", "powershell"):
        completion = _worker(installed, "completion", shell)
        assert completion.returncode == 0 and "\n" in completion.stdout and "\\n" not in completion.stdout
    bash = shutil.which("bash")
    if bash:
        completion = _worker(installed, "completion", "bash")
        checked = _run([bash, "-n"], input=completion.stdout)
        assert checked.returncode == 0, checked.stderr

    if sys.platform != "win32":
        inventory = _worker(installed, "--root", str(installed["root"]), "status", "--all", "--json")
        assert inventory.returncode == 1 and _json_output(inventory)["data"]["visibility"]["scm_error"] == "E_NOT_WINDOWS"
        plan = _worker(installed, "--root", str(installed["root"]), "plan", "init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "Comex", "--json")
        assert plan.returncode == 0 and _json_output(plan)["outcome"] == "plan" and not installed["root"].exists()
        denied = _worker(installed, "--root", str(installed["root"]), "init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "Comex", "--apply", "--json")
        assert denied.returncode == 2 and _json_output(denied)["error"]["code"] == "E_NOT_WINDOWS"
        assert not installed["root"].exists()


def test_native_agent_json_help_and_redirected_unicode(installed_cli):
    """COWC-5: installed agent output stays framed and UTF-8 on Windows."""
    for args in (("--help", "--json"), ("run", "status", "--help", "--json")):
        result = _worker(installed_cli, *args)
        assert result.returncode == 0
        assert "usage: worker" in _json_output(result)["data"]["help"]
    env = dict(CLEAN_ENV, PYTHONIOENCODING="cp1252")
    result = subprocess.run(
        [str(installed_cli["worker"]), "init", "--sql-host", "sql.hecvncomex.com",
         "--sql-database", "Comex", "--root", str(installed_cli["base"] / "Việt-Đ"), "--json"],
        capture_output=True, env=env, timeout=30, check=False,
    )
    assert result.returncode == 0
    payload = json.loads(result.stdout.decode("utf-8"))
    assert "Việt-Đ" in payload["data"]["instance_dir"]
    assert result.stderr == b""


@pytest.mark.skipif(os.name != "nt", reason="native Windows installer")
def test_offline_installer_uses_selected_unactivated_venv(installed_cli, tmp_path):
    """COWC-5: installation must verify the selected venv without PATH activation."""
    wheelhouse = tmp_path / "wheelhouse"
    source = Path(os.environ["COMEX_E2E_WHEELHOUSE"]) if os.environ.get("COMEX_E2E_WHEELHOUSE") else installed_cli["base"] / "wheelhouse"
    shutil.copytree(source, wheelhouse)
    built_wheel = next((installed_cli["base"] / "dist").glob("comex_worker_cli-*.whl"))
    shutil.copy(built_wheel, wheelhouse)
    manifest_path = wheelhouse / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"] = [entry for entry in manifest["files"] if entry["file"] != built_wheel.name]
    manifest["files"].append(
        {"file": built_wheel.name, "sha256": hashlib.sha256(built_wheel.read_bytes()).hexdigest(), "name": "comex-worker-cli", "version": "0.1.0"}
    )
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    ca = tmp_path / "approved-ca.pem"
    ca.write_text("placeholder for local installation check", encoding="ascii")
    env = dict(CLEAN_ENV)
    env["PATH"] = os.pathsep.join(part for part in env.get("PATH", "").split(os.pathsep)
                                  if part.lower() != str(installed_cli["worker"].parent).lower())
    result = _run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                   "-File", str(ROOT / "deploy/windows/install-worker.ps1"),
                   "-Wheelhouse", str(wheelhouse), "-CaBundle", str(ca),
                   "-Python", str(installed_cli["python"])], env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "worker 0.1.0" in result.stdout
