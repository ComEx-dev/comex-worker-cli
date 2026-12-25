import pytest

from comex_worker_cli.runtime_worker import build_worker_environment


@pytest.mark.parametrize("root_key", ["SYSTEMROOT", "SystemRoot"])
def test_child_preserves_system_root_inside_strict_allowlist(tmp_path, root_key):
    """Windows startup regression: CPython uppercases os.environ keys on Windows."""
    root = r"D:\Windows"
    child_env = build_worker_environment(
        instance="default",
        instance_dir=tmp_path,
        boot_id="boot-test",
        config_revision=1,
        pair_generation=1,
        credential_generation=1,
        worker_id="win-sql-03",
        password="unused-test-password",
        connection_string="",
        ca_bundle=str(tmp_path / "ca.pem"),
        base_env={
            root_key: root,
            "WINDIR": r"C:\Windows",
            "PATH": r"D:\Tools",
            "PYTHONPATH": r"D:\Tools\python",
        },
    )

    assert {key: value for key, value in child_env.items() if key.upper() == "SYSTEMROOT"} == {"SystemRoot": root}
    assert child_env["PATH"] == f"{root}\\System32;{root}"
    assert "PYTHONPATH" not in child_env
