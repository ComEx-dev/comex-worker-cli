from __future__ import annotations

import multiprocessing
import os
import pickle
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.windows,
    pytest.mark.skipif(sys.platform != "win32", reason="requires a real Windows host"),
]


def _picklable_probe(task) -> dict:
    return {"request_id": "00000000-0000-0000-0000-000000000000", "sql_ok": True}


class PicklableListener:
    def on_poll_completed(self, event):
        pass


def _spawn_child(queue) -> None:
    """Top-level target: must survive Windows spawn import safety checks."""
    from conductor.client.automator.task_handler import TaskHandler
    from conductor.client.configuration.configuration import Configuration
    from conductor.client.worker.worker import Worker

    import comex_worker_cli.runtime_worker as rw
    import comex_worker_cli.service_host as sh

    worker = Worker(
        task_definition_name="comex_sql_probe",
        execute_function=_picklable_probe,
        worker_id="win-test",
        thread_count=1,
        poll_interval=5000,
        register_task_def=False,
        register_schema=False,
    )
    configuration = Configuration(server_api_url="https://worker.hecvncomex.com/api", log_level="CRITICAL")
    listener = PicklableListener()
    payload = pickle.dumps((worker, configuration, [listener]))
    handler = TaskHandler(
        workers=[worker],
        configuration=configuration,
        event_listeners=[listener],
        scan_for_annotated_workers=False,
    )
    try:
        listener_count = len(handler.event_listeners)
    finally:
        handler.stop_processes()
    queue.put({
        "task_handler": TaskHandler.__name__,
        "runtime": rw.__name__,
        "service_host": sh.__name__,
        "pickle_bytes": len(payload),
        "listener_count": listener_count,
    })


def test_dpapi_machine_scope_roundtrip_and_tamper_rejection():
    from comex_worker_cli.errors import ErrorCode, WorkerError
    from comex_worker_cli.windows.dpapi import DpapiProtector

    protector = DpapiProtector()
    secret = b"super-secret-value"
    blob = protector.protect(secret, "comex-worker")
    assert secret not in blob
    assert protector.unprotect(blob) == secret
    with pytest.raises(WorkerError) as exc:
        protector.unprotect(blob[:-1] + b"x")
    assert exc.value.code is ErrorCode.CREDENTIAL_ERROR


def test_windows_acl_restricts_and_grants_and_file_has_no_users_access(tmp_path: Path):
    import win32security

    from comex_worker_cli.windows import acl

    target = tmp_path / "credentials.bin"
    target.write_bytes(b"x")
    acl.restrict(target, "file")
    acl.grant(target, "*S-1-5-32-545", "read", "file")
    sd = win32security.GetNamedSecurityInfo(str(target), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION)
    dacl = sd.GetSecurityDescriptorDacl()
    sids = []
    for index in range(dacl.GetAceCount()):
        ace = dacl.GetAce(index)
        sid = ace[2]
        sids.append(win32security.ConvertSidToStringSid(sid))
    assert "S-1-5-18" in sids and "S-1-5-32-544" in sids and "S-1-5-32-545" in sids
    acl.revoke(target, "*S-1-5-32-545", "file")
    sd2 = win32security.GetNamedSecurityInfo(str(target), win32security.SE_FILE_OBJECT, win32security.DACL_SECURITY_INFORMATION)
    dacl2 = sd2.GetSecurityDescriptorDacl()
    sids2 = [win32security.ConvertSidToStringSid(dacl2.GetAce(i)[2]) for i in range(dacl2.GetAceCount())]
    assert "S-1-5-32-545" not in sids2


def _wait_for_process_exit(pid: int, timeout: float = 10.0) -> bool:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    handle = kernel32.OpenProcess(0x00100000, False, int(pid))
    if not handle:
        return True
    try:
        return kernel32.WaitForSingleObject(handle, int(timeout * 1000)) == 0
    finally:
        kernel32.CloseHandle(handle)


def test_job_object_contains_and_terminates_child_tree(tmp_path: Path):
    from comex_worker_cli.windows.job import WindowsJobObject

    pid_file = tmp_path / "grandchild.pid"
    child_script = "import time; time.sleep(60)"
    parent_script = (
        "import subprocess, sys, time\n"
        "sys.stdin.readline()\n"
        f"child = subprocess.Popen([sys.executable, '-c', {child_script!r}])\n"
        f"open({str(pid_file)!r}, 'w', encoding='utf-8').write(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    outside = subprocess.Popen([sys.executable, "-c", child_script])
    parent = subprocess.Popen([sys.executable, "-c", parent_script], stdin=subprocess.PIPE, text=True)
    try:
        with WindowsJobObject() as job:
            job.assign(parent.pid)
            parent.stdin.write("go\n")
            parent.stdin.flush()
            deadline = time.monotonic() + 10
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert pid_file.exists()
            grandchild_pid = int(pid_file.read_text(encoding="utf-8"))
            job.terminate(7)
            assert parent.wait(timeout=10) == 7
            assert _wait_for_process_exit(grandchild_pid, 10)
            assert outside.poll() is None
        assert outside.poll() is None
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(timeout=10)
        if outside.poll() is None:
            outside.kill()
            outside.wait(timeout=10)


def test_windows_scm_read_only_queries_work():
    from comex_worker_cli.windows.scm import WindowsSCM

    scm = WindowsSCM()
    names = scm.list_names("ComexConductorWorker")
    assert isinstance(names, list)
    assert scm.query("ComexConductorWorkerNonexistentTestName") is None


def test_taskhandler_spawn_import_safety_and_listener_serialization():
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    process = ctx.Process(target=_spawn_child, args=(queue,))
    process.start()
    process.join(timeout=60)
    assert process.exitcode == 0, "spawn import failed"
    payload = queue.get(timeout=10)
    assert payload["task_handler"] == "TaskHandler"
    assert payload["runtime"] == "comex_worker_cli.runtime_worker"
    assert payload["pickle_bytes"] > 0
    assert payload["listener_count"] == 1


def test_windows_service_host_is_importable_and_subclasses_serviceframework():
    from comex_worker_cli.service_host import ServiceHost

    import win32serviceutil

    assert issubclass(ServiceHost, win32serviceutil.ServiceFramework)


def test_windows_installer_scripts_parse_with_powershell_parser():
    root = Path(__file__).resolve().parents[1]
    for relative in ("deploy/windows/install-public.ps1", "deploy/windows/install-worker.ps1"):
        path = str(root / relative).replace("'", "''")
        script = (
            "$tokens = $null; $errors = $null; "
            f"[System.Management.Automation.Language.Parser]::ParseFile('{path}', [ref]$tokens, [ref]$errors) | Out-Null; "
            "if ($errors.Count -gt 0) { $errors | ForEach-Object { Write-Error $_.Message }; exit 1 }"
        )
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=60, check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
