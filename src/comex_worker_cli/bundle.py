"""Bundled/generated worker files and hashes."""

from __future__ import annotations

import json
from pathlib import Path

from .config import InstanceConfig
from .fs import sha256_bytes

ASSET_DIR = Path(__file__).parent / "runtime_assets"


def worker_script_bytes() -> bytes:
    return (ASSET_DIR / "worker.py").read_bytes()


def worker_asset_hashes() -> dict[str, str]:
    worker = worker_script_bytes()
    return {"worker.py": sha256_bytes(worker)}


def render_service_wrapper(config: InstanceConfig) -> bytes:
    site_dir = ""
    if config.runtime_release:
        site_dir = str(Path(config.root) / "releases" / config.runtime_release / "site")
    prefix = ""
    if site_dir:
        prefix = (
            "import sys\n"
            f"_SITE = {json.dumps(site_dir)}\n"
            "if _SITE not in sys.path:\n"
            "    sys.path.insert(0, _SITE)\n\n"
        )
    text = (
        '"""Generated Windows SCM host wrapper; do not edit by hand.\n'
        'Regenerate with worker init --force --apply.\n"""\n\n'
        + prefix
        + "from comex_worker_cli.service_host import ServiceHost\n\n\n"
        "class WorkerService(ServiceHost):\n"
        f"    _svc_name_ = {json.dumps(config.service.name)}\n"
        f"    _svc_display_name_ = {json.dumps(config.service.display_name)}\n"
        f"    _svc_description_ = {json.dumps(config.service.description)}\n"
        f"    INSTANCE_DIR = {json.dumps(config.instance_dir)}\n"
        f"    INSTANCE_NAME = {json.dumps(config.instance)}\n\n\n"
        'if __name__ == "__main__":\n'
        "    import win32serviceutil\n"
        "    win32serviceutil.HandleCommandLine(WorkerService)\n"
    )
    return text.encode("utf-8")


def generated_file_hashes(config: InstanceConfig) -> dict[str, str]:
    return {
        "worker.py": sha256_bytes(worker_script_bytes()),
        "worker_service.py": sha256_bytes(render_service_wrapper(config)),
    }


def instance_service_class_string(config: InstanceConfig) -> str:
    return str(Path(config.instance_dir) / "worker_service.WorkerService")
