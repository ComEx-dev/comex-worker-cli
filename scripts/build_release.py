#!/usr/bin/env python3
"""Build and verify a production wheel using only the standard library.

The production build rejects test targets/fakes/devtools and proves which
worker source and hashed dependency lock shipped in the wheel.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
PACKAGE = "comex_worker_cli"
DIST_NAME = "comex-worker-cli"
VERSION = "0.1.0"
FIXED_FORBIDDEN = ("tests/", "tests\\", "/tests", "fakes.py", "devtools/", "staging_queue_acceptance", "conftest.py", "__pycache__", ".pyc", ".pem", ".key", ".env")
REQUIRED_PINS = ("conductor-python", "pyodbc", "httpx", "pywin32")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _record_hash(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    return "sha256=" + base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def source_revision(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    env = os.environ.get("COMEX_SOURCE_REVISION")
    if env:
        return env
    try:
        out = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(ROOT), capture_output=True, text=True, timeout=10, check=True)
        return out.stdout.strip()
    except Exception:
        return "unknown"


def verify_production_allowlist() -> None:
    sys.path.insert(0, str(SRC))
    from comex_worker_cli import limits  # type: ignore

    expected = ("https://worker.hecvncomex.com/api", "comex_sql_probe", "ODBC Driver 18 for SQL Server", "ComEx worker")
    if tuple(limits.PRODUCTION_ALLOWLIST) != expected:
        raise RuntimeError("Production allowlist changed; update the approved design before building.")


def _collect_package_files() -> dict[str, bytes]:
    files: dict[str, bytes] = {}
    for path in sorted((SRC / PACKAGE).rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(SRC).as_posix()
        if "__pycache__" in rel or rel.endswith((".pyc", ".pyo")):
            continue
        files[rel] = path.read_bytes()
    return files


def build_manifest(source_rev: str) -> dict:
    worker_bytes = (SRC / PACKAGE / "runtime_assets" / "worker.py").read_bytes()
    worker_lock = (SRC / PACKAGE / "runtime_assets" / "requirements-worker.lock").read_bytes()
    cli_lock = (ROOT / "requirements-cli.lock").read_bytes()
    return {
        "schema": 1,
        "distribution": DIST_NAME,
        "version": VERSION,
        "source_revision": source_rev,
        "worker_asset_sha256": _sha256(worker_bytes),
        "worker_lock_sha256": _sha256(worker_lock),
        "cli_lock_sha256": _sha256(cli_lock),
        "production_allowlist": ["https://worker.hecvncomex.com/api", "comex_sql_probe", "ODBC Driver 18 for SQL Server", "ComEx worker"],
        "test_targets_excluded": True,
        "built_utc": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }


def _dist_info_files(manifest: dict) -> dict[str, bytes]:
    metadata = (
        "Metadata-Version: 2.1\n"
        f"Name: {DIST_NAME}\n"
        f"Version: {VERSION}\n"
        "Summary: ComEx Conductor OSS worker CLI (Windows service host; portable read-only commands)\n"
        "Requires-Python: >=3.12,<3.13\n"
        "Requires-Dist: httpx==0.29.0\n"
        "Requires-Dist: pywin32==312; sys_platform == 'win32'\n"
        "Provides-Extra: worker\n"
        "Requires-Dist: conductor-python==2.1.0; extra == 'worker'\n"
        "Requires-Dist: pyodbc==5.5.0; extra == 'worker'\n"
        "Requires-Dist: httpx==0.29.0; extra == 'worker'\n"
        "Requires-Dist: pywin32==312; extra == 'worker' and sys_platform == 'win32'\n"
    ).encode("utf-8")
    wheel = (
        "Wheel-Version: 1.0\n"
        "Generator: comex-worker-cli-build-release\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode("utf-8")
    entry_points = (
        "[console_scripts]\n"
        "worker = comex_worker_cli.cli:main\n"
        "comex-worker = comex_worker_cli.cli:main\n"
    ).encode("utf-8")
    top_level = b"comex_worker_cli\n"
    return {
        "METADATA": metadata,
        "WHEEL": wheel,
        "entry_points.txt": entry_points,
        "top_level.txt": top_level,
    }


def build_wheel(out_dir: Path, *, source_rev: str | None = None) -> tuple[Path, dict]:
    verify_production_allowlist()
    revision = source_revision(source_rev)
    manifest = build_manifest(revision)
    package_files = _collect_package_files()
    # Inject the CLI dependency lock and the build manifest into the wheel.
    package_files[f"{PACKAGE}/runtime_assets/requirements-cli.lock"] = (ROOT / "requirements-cli.lock").read_bytes()
    package_files[f"{PACKAGE}/release_manifest.json"] = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    dist_info = f"{PACKAGE}-{VERSION}.dist-info"
    extra = {f"{dist_info}/{name}": data for name, data in _dist_info_files(manifest).items()}
    entries: dict[str, bytes] = {}
    entries.update(package_files)
    entries.update(extra)
    record_lines: list[str] = []
    for name, data in sorted(entries.items()):
        record_lines.append(f"{name},{_record_hash(data)},{len(data)}")
    record_name = f"{dist_info}/RECORD"
    record_lines.append(f"{record_name},,")
    entries[record_name] = ("\n".join(record_lines) + "\n").encode("utf-8")
    out_dir.mkdir(parents=True, exist_ok=True)
    wheel_path = out_dir / f"{PACKAGE}-{VERSION}-py3-none-any.whl"
    if wheel_path.exists():
        wheel_path.unlink()
    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data in sorted(entries.items()):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)
    verify_wheel(wheel_path)
    return wheel_path, manifest


def verify_wheel(wheel_path: Path) -> None:
    with zipfile.ZipFile(wheel_path) as archive:
        names = archive.namelist()
        if not names:
            raise RuntimeError("Wheel is empty.")
        for name in names:
            normalized = name.replace("\\", "/")
            if any(token in normalized for token in FIXED_FORBIDDEN):
                raise RuntimeError(f"Production wheel contains forbidden test/secret target: {name}")
            if re.search(r"(^|/)test_[^/]*\.py$", normalized):
                raise RuntimeError(f"Production wheel contains a test module: {name}")
            if normalized.startswith("tests/"):
                raise RuntimeError(f"Production wheel contains tests/: {name}")
        required = [
            f"{PACKAGE}/cli.py",
            f"{PACKAGE}/runtime_assets/worker.py",
            f"{PACKAGE}/runtime_assets/requirements-worker.lock",
            f"{PACKAGE}/runtime_assets/requirements-cli.lock",
            f"{PACKAGE}/schemas/probe-input.schema.json",
            f"{PACKAGE}/schemas/probe-output.schema.json",
            f"{PACKAGE}/release_manifest.json",
            f"{PACKAGE}-{VERSION}.dist-info/METADATA",
            f"{PACKAGE}-{VERSION}.dist-info/WHEEL",
            f"{PACKAGE}-{VERSION}.dist-info/RECORD",
        ]
        for name in required:
            if name not in names:
                raise RuntimeError(f"Production wheel is missing required file: {name}")
        manifest = json.loads(archive.read(f"{PACKAGE}/release_manifest.json"))
        if not manifest.get("source_revision") or manifest.get("test_targets_excluded") is not True:
            raise RuntimeError("Release manifest is missing source revision or exclusion proof.")
        if _sha256(archive.read(f"{PACKAGE}/runtime_assets/worker.py")) != manifest["worker_asset_sha256"]:
            raise RuntimeError("Shipped worker asset hash does not match the release manifest.")
        worker_lock = archive.read(f"{PACKAGE}/runtime_assets/requirements-worker.lock").decode("utf-8")
        if _sha256(archive.read(f"{PACKAGE}/runtime_assets/requirements-worker.lock")) != manifest["worker_lock_sha256"]:
            raise RuntimeError("Shipped worker lock hash does not match the release manifest.")
        if _sha256(archive.read(f"{PACKAGE}/runtime_assets/requirements-cli.lock")) != manifest["cli_lock_sha256"]:
            raise RuntimeError("Shipped CLI lock hash does not match the release manifest.")
        for pin in REQUIRED_PINS:
            if not re.search(rf"(?mi)^{re.escape(pin)}==[^\s;]+(?:[ \t]*;[^\r\n\\]*)?[ \t]+\\\r?\n", worker_lock):
                raise RuntimeError(f"Worker lock is missing required pinned dependency: {pin}")
        if "--hash=sha256:" not in worker_lock:
            raise RuntimeError("Worker lock has no hashes.")
        # Verify RECORD entries for every non-RECORD file.
        record_name = f"{PACKAGE}-{VERSION}.dist-info/RECORD"
        record = archive.read(record_name).decode("utf-8").splitlines()
        listed = {}
        for line in record:
            if not line:
                continue
            parts = line.split(",")
            if len(parts) < 3:
                raise RuntimeError("Malformed RECORD line.")
            listed[parts[0]] = (parts[1], parts[2])
        for name in names:
            if name == record_name:
                continue
            if name not in listed:
                raise RuntimeError(f"RECORD does not list {name}")
            digest, size = listed[name]
            data = archive.read(name)
            if digest != _record_hash(data) or str(len(data)) != size:
                raise RuntimeError(f"RECORD mismatch for {name}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and verify the production comex-worker-cli wheel.")
    parser.add_argument("--out-dir", default=str(ROOT / "dist"))
    parser.add_argument("--source-revision", default=None)
    parser.add_argument("--verify-only", default=None, help="Verify an existing wheel path")
    args = parser.parse_args(argv)
    if args.verify_only:
        verify_wheel(Path(args.verify_only))
        print(json.dumps({"verified": args.verify_only, "ok": True}))
        return 0
    wheel, manifest = build_wheel(Path(args.out_dir), source_rev=args.source_revision)
    print(json.dumps({"wheel": str(wheel), "manifest": manifest, "sha256": _sha256(wheel.read_bytes())}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
