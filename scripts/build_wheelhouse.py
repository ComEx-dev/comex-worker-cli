#!/usr/bin/env python3
"""Download approved cp312/win_amd64 wheels matching lock pins and verify hashes."""

from __future__ import annotations

import argparse
import json
import re
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
HASH_RE = re.compile(r"--hash=sha256:([0-9a-f]{64})")
PIN_RE = re.compile(r"(?m)^([A-Za-z0-9_.-]+)==([^\s\\]+)")


def parse_lock(path: Path) -> list[tuple[str, str, set[str]]]:
    text = path.read_text(encoding="utf-8")
    chunks = re.split(r"\n(?=[A-Za-z0-9_.-]+==)", text)
    pins = []
    for chunk in chunks:
        match = PIN_RE.search(chunk)
        if not match:
            continue
        hashes = set(HASH_RE.findall(chunk))
        pins.append((match.group(1), match.group(2), hashes))
    return pins


def suitable(filename: str) -> bool:
    if filename.endswith("-py3-none-any.whl") or "-py2.py3-none-any.whl" in filename:
        return True
    return "win_amd64" in filename and "cp312" in filename


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--lock", action="append", default=[])
    parser.add_argument("--out", default=str(REPO / "dist" / "wheelhouse"))
    args = parser.parse_args()
    locks = [Path(p) for p in args.lock] or [REPO / "requirements-cli.lock", REPO / "src/comex_worker_cli/runtime_assets/requirements-worker.lock"]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    manifest = []
    seen = set()
    for lock in locks:
        for name, version, allowed in parse_lock(lock):
            data = json.load(urllib.request.urlopen(f"https://pypi.org/pypi/{name}/{version}/json", timeout=30))
            picked = [item for item in data["urls"] if suitable(item["filename"]) and item["digests"]["sha256"] in allowed]
            if not picked:
                raise SystemExit(f"no matching wheel+hash for {name}=={version}")
            for item in picked:
                target = out / item["filename"]
                if target.name not in seen:
                    urllib.request.urlretrieve(item["url"], target)
                    seen.add(target.name)
                manifest.append({"file": target.name, "sha256": item["digests"]["sha256"], "name": name, "version": version})
    (out / "manifest.json").write_text(json.dumps({"schema": 1, "files": manifest}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wheelhouse ready: {len(seen)} files in {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
