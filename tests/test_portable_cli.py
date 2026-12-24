from __future__ import annotations

import io
import json
import sys
from pathlib import Path

import pytest

from comex_worker_cli.bundle import instance_service_class_string
from comex_worker_cli.cli import run_cli
from comex_worker_cli.config import new_config
from comex_worker_cli.errors import ErrorCode, WorkerError
from comex_worker_cli.limits import DEFAULT_ROOT, default_root
from comex_worker_cli.platform_types import SubprocessResult
from comex_worker_cli.system import UnsupportedSystem


def _run(system: UnsupportedSystem, root: Path, argv: list[str]) -> tuple[int, str, str]:
    out = io.StringIO()
    err = io.StringIO()
    code = run_cli(["--root", str(root), *argv], system=system, stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


def test_platform_defaults_and_service_class_use_host_paths(tmp_path: Path):
    assert DEFAULT_ROOT == default_root()
    if sys.platform == "win32":
        assert DEFAULT_ROOT == r"C:\ComEx\ConductorWorker"
    else:
        assert DEFAULT_ROOT == str(Path.home() / ".comex" / "ConductorWorker")

    config = new_config(
        root=tmp_path,
        instance_dir=tmp_path / "instance",
        instance=None,
        ca_bundle=str(tmp_path / "ca.pem"),
        sql=None,
        now_utc="2026-12-24T00:00:00Z",
    )
    assert instance_service_class_string(config) == str(Path(config.instance_dir) / "worker_service.WorkerService")


def test_non_windows_system_read_only_boundary(tmp_path: Path):
    system = UnsupportedSystem()
    root = tmp_path / "root"
    assert system.is_windows_x64() is False
    assert system.canonicalize_root(str(root)) == root.resolve()
    assert system.canonicalize_path(str(root / "file")) == (root / "file").resolve()
    assert system.info().platform == sys.platform
    with pytest.raises(WorkerError) as exc:
        system.canonicalize_root("relative/root")
    assert exc.value.code is ErrorCode.INVALID_INPUT
    with pytest.raises(WorkerError) as exc:
        system.canonicalize_root(str(root) + "\x00")
    assert exc.value.code is ErrorCode.INVALID_INPUT
    for call in (
        system.service_backend,
        system.credential_protector,
        lambda: system.restrict_acl(root, "directory"),
    ):
        with pytest.raises(WorkerError) as exc:
            call()
        assert exc.value.code is ErrorCode.NOT_WINDOWS

    result = system.run_subprocess([sys.executable, "-c", "print('ok')"], timeout=20)
    assert result.returncode == 0 and "ok" in result.stdout and not result.timed_out
    assert isinstance(system.get_proxies(), dict)


def test_non_windows_read_only_cli_commands_work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    system = UnsupportedSystem()
    monkeypatch.setattr(
        system,
        "run_subprocess",
        lambda args, *, timeout, env=None, cwd=None: SubprocessResult(127, "", "not found", False),
    )
    root = tmp_path / "missing-root"

    code, stdout, stderr = _run(system, root, ["commands", "--json"])
    assert code == 0 and stderr == ""
    contract = json.loads(stdout)
    assert contract["ok"] is True
    assert contract["data"]["global_options"][0]["default"] == default_root()

    code, stdout, _ = _run(system, root, ["status", "--json"])
    assert code == 2 and json.loads(stdout)["error"]["code"] == "E_NOT_INITIALIZED"

    code, stdout, _ = _run(system, root, ["status", "--all", "--json"])
    inventory = json.loads(stdout)
    assert code == 1 and inventory["data"]["visibility"]["scm_available"] is False
    assert inventory["data"]["visibility"]["scm_error"] == "E_NOT_WINDOWS"

    code, stdout, _ = _run(system, root, ["validate", "--json"])
    validation = json.loads(stdout)
    assert code == 2 and validation["error"] is None and validation["data"]["ok"] is False
    assert validation["data"]["checks"][0]["detail"] == "not_windows_x64"

    code, stdout, _ = _run(system, root, ["doctor", "--offline", "--json"])
    doctor = json.loads(stdout)
    assert code == 1 and doctor["error"] is None and doctor["data"]["offline"] is True
    assert any(check["name"] == "network_preflight" and check["detail"] == "offline_validation_no_requests" for check in doctor["data"]["checks"])

    code, stdout, _ = _run(system, root, ["docker", "--json"])
    docker = json.loads(stdout)
    assert code == 1 and docker["error"] is None and docker["data"]["checks"][0]["detail"] == "docker_cli_missing_or_failed"

    code, stdout, _ = _run(system, root, ["export", "--json"])
    exported = json.loads(stdout)
    assert code == 0 and exported["data"]["export"]["config_summary"]["available"] is False

    code, stdout, _ = _run(system, root, ["runtime", "list", "--json"])
    releases = json.loads(stdout)
    assert code == 0 and releases["data"]["releases"] == []

    code, stdout, _ = _run(system, root, ["run", "logs", "--json"])
    assert code == 2 and json.loads(stdout)["error"]["code"] == "E_NOT_INITIALIZED"

    code, stdout, _ = _run(system, root, ["plan", "init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "Comex", "--json"])
    plan = json.loads(stdout)
    assert code == 0 and plan["outcome"] == "plan" and not root.exists()

    code, stdout, _ = _run(system, root, ["init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "Comex", "--apply", "--json"])
    denied = json.loads(stdout)
    assert code == 2 and denied["error"]["code"] == "E_NOT_WINDOWS" and not root.exists()

    for shell in ("bash", "zsh", "fish", "powershell"):
        code, stdout, _ = _run(system, root, ["completion", shell, "--json"])
        script = json.loads(stdout)["data"]["script"]
        assert code == 0 and "\n" in script and "\\n" not in script

    help_out = io.StringIO()
    code = run_cli(["--help"], system=system, stdout=help_out, stderr=io.StringIO())
    assert code == 0 and "Host-mutating commands require x64 Windows" in help_out.getvalue()
