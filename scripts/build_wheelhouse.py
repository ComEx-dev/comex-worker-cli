#!/usr/bin/env python3
"""Download approved CPython 3.12 wheels matching lock pins and verify hashes."""

from __future__ import annotations

import argparse
import json
import platform
import re
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HASH_RE = re.compile(r"--hash=sha256:([0-9a-f]{64})")
PIN_RE = re.compile(r"(?m)^([A-Za-z0-9_.-]+)==([^\s;\\]+)(?:\s*;\s*([^\\\n]+))?")


def parse_lock(path: Path) -> list[tuple[str, str, set[str], str]]:
    text = path.read_text(encoding="utf-8")
    chunks = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", text)
    pins = []
    for chunk in chunks:
        match = PIN_RE.search(chunk)
        if not match:
            continue
        hashes = set(HASH_RE.findall(chunk))
        pins.append((match.group(1), match.group(2), hashes, (match.group(3) or "").strip()))
    return pins


def host_platform() -> str:
    if sys.platform == "win32":
        return "win_amd64"
    if sys.platform == "darwin":
        return "macosx"
    return "linux"


def marker_allows(marker: str, target: str) -> bool:
    if not marker:
        return True
    match = re.search(r"""sys_platform\s*(==|!=)\s*["']([^"']+)["']""", marker)
    if not match:
        return True
    target_sys = {"win_amd64": "win32", "linux": "linux", "macosx": "darwin"}[target]
    matches = target_sys == match.group(2)
    return matches if match.group(1) == "==" else not matches


def suitable(filename: str, target: str = "win_amd64") -> bool:
    if filename.endswith("-py3-none-any.whl") or "-py2.py3-none-any.whl" in filename:
        return True
    if not ("cp312" in filename or "abi3" in filename):
        return False
    if target == "win_amd64":
        return "win_amd64" in filename
    if target == "linux":
        machine = platform.machine().lower().replace("amd64", "x86_64")
        return "linux" in filename and machine in filename
    if target == "macosx":
        machine = platform.machine().lower()
        return "macosx" in filename and machine in filename
    return False


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lock", action="append", default=[])
    parser.add_argument("--out", default=str(REPO / "dist" / "wheelhouse"))
    parser.add_argument("--platform", choices=["win_amd64", "linux", "macosx", "host"], default="win_amd64")
    args = parser.parse_args()
    target_platform = host_platform() if args.platform == "host" else args.platform
    locks = [Path(p) for p in args.lock] or [REPO / "requirements-cli.lock", REPO / "src/comex_worker_cli/runtime_assets/requirements-worker.lock"]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    manifest = []
    seen = set()
    for lock in locks:
        for name, version, allowed, marker in parse_lock(lock):
            if not marker_allows(marker, target_platform):
                continue
            data = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=30))
            picked = [item for item in data["urls"] if suitable(item["filename"], target_platform) and item["digests"]["sha256"] in allowed]
            if not picked:
                raise SystemExit(f"no matching wheel+hash for {name}=={version}")
            for item in picked:
                target = out / item["filename"]
                if target.name not in seen:
                    urllib.request.urlretrieve(item["url"], target)
                    seen.add(target.name)
                manifest.append({"file": target.name, "sha256": item["digests"]["sha256"], "name": name, "version": version})
    (out / "manifest.json").write_text(json.dumps({"schema": 1, "platform": target_platform, "files": manifest}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wheelhouse ready: {len(seen)} files in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
