"""Read-only optional Docker readiness checks (W29 + earlier design)."""

from __future__ import annotations

import re
import sys
import time
from typing import Any

from .limits import DOCKER_PROBE_TIMEOUT_SECONDS
from .system import System

_STATUSES = ("PASS", "WARN", "FAIL", "INFO", "SKIPPED")
_VERSION_RE = re.compile(r"^[0-9A-Za-z._+-]{1,40}$")
_CONTEXT_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_HOST_SCHEME_RE = re.compile(r"^(npipe|unix|tcp|ssh|http|https|fd)://", re.IGNORECASE)


def _detail(value: str, fallback: str = "unknown") -> str:
    value = (value or "").strip()
    return value if _VERSION_RE.fullmatch(value) else fallback


def _parse_context_host(output: str) -> str:
    text = (output or "").strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            import json

            decoded = json.loads(text)
            if isinstance(decoded, str):
                text = decoded
        except Exception:
            pass
    if not text or any(ord(ch) < 0x20 for ch in text):
        return ""
    if len(text) > 512:
        return ""
    return text


def _remote_host(host: str) -> bool:
    lowered = host.lower()
    if lowered.startswith(("npipe://", "unix://", "fd://")):
        return False
    if lowered.startswith(("tcp://", "ssh://", "http://", "https://")):
        return True
    # Unknown formats are treated as remote/unsafe rather than contacting them.
    return True


def _command_context_show(system: System, timeout: float) -> tuple[str | None, str]:
    result = system.run_subprocess(["docker", "context", "show"], timeout=timeout)
    if result.timed_out or result.returncode != 0:
        return None, "context_unavailable"
    name = result.stdout.strip().splitlines()[0].strip() if result.stdout.strip() else ""
    if not name or not _CONTEXT_RE.fullmatch(name):
        return None, "context_invalid"
    return name, "ok"


def _command_context_host(system: System, context: str, timeout: float) -> tuple[str | None, str]:
    result = system.run_subprocess(
        ["docker", "context", "inspect", context, "--format", "{{json .Endpoints.docker.Host}}"],
        timeout=timeout,
    )
    if result.timed_out or result.returncode != 0:
        return None, "context_host_unavailable"
    host = _parse_context_host(result.stdout)
    if not host:
        return None, "context_host_invalid"
    return host, "ok"


def run_docker_checks(system: System, *, timeout: float = DOCKER_PROBE_TIMEOUT_SECONDS, monotonic=time.monotonic) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    def add(name: str, status: str, detail: str, *, remedy: str = "", started: float | None = None, evidence: str = "measured") -> None:
        duration = int((monotonic() - started) * 1000) if started is not None else 0
        item: dict[str, Any] = {
            "name": name,
            "status": status,
            "detail": detail,
            "duration_ms": duration,
            "evidence": evidence,
        }
        if remedy:
            item["remedy"] = remedy
        checks.append(item)

    started = monotonic()
    cli = system.run_subprocess(["docker", "--version"], timeout=timeout)
    if cli.timed_out or cli.returncode != 0:
        add("docker-cli", "FAIL", "docker_cli_missing_or_failed", remedy="Install Docker CLI or ignore; the worker does not require Docker.", started=started)
        for name in ("context", "docker-daemon", "docker-compose", "docker-run", "linux-containers", "wsl2-backend"):
            add(name, "SKIPPED", "docker_cli_missing", evidence="unavailable")
        return checks
    version_match = re.search(r"Docker version ([0-9A-Za-z._+-]{1,40})", cli.stdout + " " + cli.stderr)
    version = version_match.group(1) if version_match else "present"
    add("docker-cli", "PASS", f"version={_detail(version, 'present')}", started=started)

    ctx_started = monotonic()
    context, ctx_status = _command_context_show(system, timeout)
    if context is None:
        add("context", "FAIL", ctx_status, remedy="Check Docker CLI context configuration before contacting a daemon.", started=ctx_started)
        for name in ("docker-daemon", "docker-compose", "docker-run", "linux-containers", "wsl2-backend"):
            add(name, "SKIPPED", "context_unresolved", evidence="unavailable")
        return checks
    host, host_status = _command_context_host(system, context, timeout)
    if host is None:
        add("context", "FAIL", host_status, remedy="Check Docker context configuration before contacting a daemon.", started=ctx_started)
        for name in ("docker-daemon", "docker-compose", "docker-run", "linux-containers", "wsl2-backend"):
            add(name, "SKIPPED", "context_host_unresolved", evidence="unavailable")
        return checks
    remote = _remote_host(host)
    match = _HOST_SCHEME_RE.match(host)
    scheme_name = match.group(1).lower() if match else "unknown"
    add("context", "INFO", f"name={context} host={'remote' if remote else 'local'} scheme={scheme_name}", started=ctx_started)

    if remote:
        for name in ("docker-daemon", "docker-run", "linux-containers", "wsl2-backend"):
            add(name, "SKIPPED", "remote_context_not_contacted", evidence="unavailable")
        started = monotonic()
        compose = system.run_subprocess(["docker", "compose", "version", "--short"], timeout=timeout)
        if compose.timed_out or compose.returncode != 0:
            add("docker-compose", "FAIL", "compose_v2_missing", remedy="Install Docker Compose v2 or ignore; not needed by the worker.", started=started)
        else:
            add("docker-compose", "PASS", f"version={_detail(compose.stdout.strip(), 'present')}", started=started)
        return checks

    started = monotonic()
    info = system.run_subprocess(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=timeout)
    daemon_ok = not info.timed_out and info.returncode == 0
    if daemon_ok:
        add("docker-daemon", "PASS", f"server={_detail(info.stdout.strip(), 'present')}", started=started)
    else:
        add("docker-daemon", "FAIL", "daemon_unreachable", remedy="Start Docker Desktop/daemon or ignore; the worker does not require Docker.", started=started)

    started = monotonic()
    compose = system.run_subprocess(["docker", "compose", "version", "--short"], timeout=timeout)
    if compose.timed_out or compose.returncode != 0:
        add("docker-compose", "FAIL", "compose_v2_missing", remedy="Install Docker Compose v2 or ignore; not needed by the worker.", started=started)
    else:
        add("docker-compose", "PASS", f"version={_detail(compose.stdout.strip(), 'present')}", started=started)

    started = monotonic()
    ps = system.run_subprocess(["docker", "ps", "-q"], timeout=timeout)
    if ps.timed_out or ps.returncode != 0:
        add("docker-run", "FAIL", "list_access_denied_or_daemon_error", remedy="Confirm Docker list access or ignore; not needed by the worker.", started=started)
    else:
        add("docker-run", "PASS", "list_access=ok", started=started)

    started = monotonic()
    if not daemon_ok:
        add("linux-containers", "SKIPPED", "daemon_unreachable", evidence="unavailable", started=started)
    else:
        ostype = system.run_subprocess(["docker", "info", "--format", "{{.OSType}}"], timeout=timeout)
        if ostype.timed_out or ostype.returncode != 0:
            add("linux-containers", "WARN", "ostype_unavailable", remedy="Confirm containers run Linux containers; optional.", started=started)
        elif ostype.stdout.strip().lower() == "linux":
            add("linux-containers", "PASS", "ostype=linux", started=started)
        else:
            add("linux-containers", "WARN", "ostype_not_linux", remedy="Worker does not use Docker; optional check only.", started=started)

    started = monotonic()
    platform_name = ""
    try:
        platform_name = system.info().platform
    except Exception:
        platform_name = sys.platform
    if platform_name != "win32":
        add("wsl2-backend", "WARN", "not_windows_host", remedy="Optional Windows Docker Desktop check only.", started=started, evidence="unavailable")
    else:
        wsl = system.run_subprocess(["wsl", "-l", "-v"], timeout=timeout)
        if wsl.timed_out or wsl.returncode != 0:
            add("wsl2-backend", "WARN", "wsl_not_available_or_unparsed", remedy="Docker desktop backend may not be WSL2; optional check only.", started=started)
        else:
            default_version = None
            for line in wsl.stdout.splitlines():
                if "*" in line:
                    tokens = line.replace("*", " ").split()
                    if tokens and tokens[-1] in {"1", "2"}:
                        default_version = tokens[-1]
                    break
            if default_version == "2":
                add("wsl2-backend", "PASS", "wsl_default_version=2", started=started)
            else:
                add("wsl2-backend", "WARN", f"wsl_default_version={default_version or 'unknown'}", remedy="Set the default WSL version to 2 for Docker Desktop or ignore; optional.", started=started)
    return checks


def docker_summary(checks: list[dict[str, Any]]) -> dict[str, Any]:
    counts = {status: 0 for status in _STATUSES}
    for item in checks:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return {"checks": checks, "counts": counts, "ok": counts.get("FAIL", 0) == 0}
