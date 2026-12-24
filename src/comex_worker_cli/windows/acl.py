"""Real Windows ACL management through icacls with SIDs."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from ..errors import ErrorCode, WorkerError
from ..platform_types import AccessKind, AclKind

SYSTEM_SID = "*S-1-5-18"
ADMINS_SID = "*S-1-5-32-544"
_ACCESS = {"read": "R", "read_execute": "RX", "modify": "M"}
_MESSAGE = "Failed to apply or change the protected Windows ACL."


def _is_windows() -> bool:
    return sys.platform == "win32"


def resolve_account_sid(account: str) -> str:
    if account.startswith("*S-1-"):
        return account
    if account.startswith("S-1-"):
        return "*" + account
    if not _is_windows():
        raise WorkerError(ErrorCode.NOT_WINDOWS, "Windows ACLs require a Windows host.")
    try:
        import win32security  # type: ignore

        sid, _domain, _type = win32security.LookupAccountName(None, account)
        sid_text = win32security.ConvertSidToStringSid(sid)
        return sid_text if sid_text.startswith("*") else "*" + sid_text
    except Exception:
        raise WorkerError(ErrorCode.CREDENTIAL_ERROR, f"Could not resolve the Windows service account SID.") from None


def _icacls(args: list[str]) -> None:
    try:
        result = subprocess.run(
            ["icacls", *args],
            capture_output=True,
            text=True,
            timeout=15,
            shell=False,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, _MESSAGE) from None
    if result.returncode != 0:
        raise WorkerError(ErrorCode.SERVICE_OPERATION_FAILED, _MESSAGE)


def _inheritance(kind: AclKind) -> str:
    return "(OI)(CI)" if kind == "directory" else ""


def restrict(path: Path, kind: AclKind) -> None:
    target = str(Path(path))
    inh = _inheritance(kind)
    _icacls([target, "/inheritance:r", "/grant:r", f"{SYSTEM_SID}:{inh}F", f"{ADMINS_SID}:{inh}F"])


def grant(path: Path, account: str, access: AccessKind, kind: AclKind) -> None:
    sid = resolve_account_sid(account)
    inh = _inheritance(kind)
    _icacls([str(Path(path)), "/grant:r", f"{sid}:{inh}{_ACCESS[access]}"])


def revoke(path: Path, account: str, kind: AclKind) -> None:
    sid = resolve_account_sid(account)
    _icacls([str(Path(path)), "/remove:g", sid])


def describe_acl(path: Path) -> dict[str, object]:
    """Readable evidence summary for status/doctor (never includes secrets)."""
    if not _is_windows():
        return {"available": False, "reason": "not_windows"}
    try:
        result = subprocess.run(
            ["icacls", str(Path(path))],
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
            check=False,
        )
    except Exception:
        return {"available": False, "reason": "probe_failed"}
    return {"available": result.returncode == 0, "line_count": len(result.stdout.splitlines())}
