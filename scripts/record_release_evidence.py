#!/usr/bin/env python3
"""Run an acceptance suite and write redacted release evidence."""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

SECRET_RE = re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key|authorization)\s*[:=]\s*\S+")


def utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def redact(text: str) -> str:
    text = SECRET_RE.sub(lambda m: m.group(1) + "=[redacted]", text)
    for key, value in os.environ.items():
        if value and any(word in key.upper() for word in ("PASSWORD", "SECRET", "TOKEN", "API_KEY")) and len(value) >= 4:
            text = text.replace(value, "[redacted]")
    return text


def _identity_class() -> str:
    if sys.platform == "win32":
        try:
            import ctypes

            return "elevated" if ctypes.windll.shell32.IsUserAnAdmin() else "standard_user"
        except Exception:
            return "unknown"
    try:
        return "elevated" if getattr(os, "geteuid")() == 0 else "standard_user"
    except Exception:
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["offline", "windows", "staging"], default="offline")
    parser.add_argument("--out", default="release-evidence.json")
    args = parser.parse_args(argv)
    marker = {"offline": "not windows and not staging", "windows": "windows", "staging": "staging"}[args.mode]
    command = [sys.executable, "-m", "pytest", "-v", "-m", marker]
    started = utc()
    result = subprocess.run(command, capture_output=True, text=True, timeout=1800, check=False)
    ended = utc()
    scenarios = []
    for line in result.stdout.splitlines():
        match = re.match(r"^(\S+::\S+)\s+(PASSED|FAILED|SKIPPED|XFAIL|XPASS|ERROR)", line.strip())
        if match:
            scenarios.append({"test": match.group(1), "outcome": match.group(2).lower()})
    rollback_proof = any("rollback" in item["test"] for item in scenarios if item["outcome"] == "passed")
    import importlib.metadata as md

    versions = {}
    for name in ("conductor-python", "pyodbc", "httpx", "pywin32", "comex-worker-cli"):
        try:
            versions[name] = md.version(name)
        except md.PackageNotFoundError:
            versions[name] = "not-installed"
    evidence = {
        "schema": 1,
        "mode": args.mode,
        "os": platform.platform(),
        "machine": platform.machine(),
        "python": platform.python_version(),
        "identity_class": _identity_class(),
        "started_utc": started,
        "ended_utc": ended,
        "command": command,
        "returncode": result.returncode,
        "passed": result.returncode == 0,
        "versions": versions,
        "scenarios": scenarios,
        "rollback_proof": rollback_proof,
        "stdout_tail": redact("\n".join(result.stdout.splitlines()[-40:])),
        "stderr_tail": redact("\n".join(result.stderr.splitlines()[-20:])),
        "redacted": True,
        "notes": "Staging/Windows evidence requires the corresponding real host; no production queue credentials are stored.",
    }
    Path(args.out).write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"out": args.out, "passed": evidence["passed"], "returncode": result.returncode}))
    return 0 if result.returncode == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
