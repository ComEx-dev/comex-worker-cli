"""Secret input sources and password/account validation."""

from __future__ import annotations

import os
import re
from pathlib import Path

from .errors import ErrorCode, WorkerError
from .limits import PASSWORD_MAX_BYTES
from .system import System

_DOMAIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_USER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._$-]{0,127}$")


def validate_password(password: str) -> str:
    if not isinstance(password, str) or not password:
        raise WorkerError(ErrorCode.INVALID_INPUT, "Password must not be empty.")
    if not password.isascii():
        raise WorkerError(ErrorCode.INVALID_INPUT, "Password must contain ASCII characters only.")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in password):
        raise WorkerError(ErrorCode.INVALID_INPUT, "Password must not contain control characters.")
    if len(password.encode("ascii")) > PASSWORD_MAX_BYTES:
        raise WorkerError(ErrorCode.INVALID_INPUT, f"Password exceeds the gateway bcrypt limit of {PASSWORD_MAX_BYTES} ASCII bytes.")
    return password


def validate_account(account: str) -> str:
    if not isinstance(account, str) or not account.strip():
        raise WorkerError(ErrorCode.INVALID_INPUT, "Service account is required.")
    account = account.strip()
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in account):
        raise WorkerError(ErrorCode.INVALID_INPUT, "Service account contains control characters.")
    separator = chr(92)
    if separator not in account:
        raise WorkerError(ErrorCode.INVALID_INPUT, "Service account must be DOMAIN" + separator + "user or ." + separator + "user (gMSA names end with $).")
    domain, user = account.split(separator, 1)
    if domain != "." and not _DOMAIN_RE.fullmatch(domain):
        raise WorkerError(ErrorCode.INVALID_INPUT, "Service account domain is invalid.")
    if not _USER_RE.fullmatch(user):
        raise WorkerError(ErrorCode.INVALID_INPUT, "Service account user is invalid.")
    return account


def is_gmsa(account: str) -> bool:
    return account.endswith("$")


def _read_secret_file(path_text: str) -> str:
    try:
        path = Path(path_text)
        if path.is_symlink() or not path.is_file():
            raise WorkerError(ErrorCode.SECRET_INPUT_DENIED, "Secret reference must point to a regular file.")
        if os.name != "nt":
            try:
                mode = path.stat().st_mode & 0o777
                if mode & 0o077:
                    raise WorkerError(ErrorCode.SECRET_INPUT_DENIED, "Secret file must not be accessible to group or others.")
            except OSError:
                raise WorkerError(ErrorCode.SECRET_INPUT_DENIED, "Secret file metadata is unreadable.") from None
        if path.stat().st_size > 4096:
            raise WorkerError(ErrorCode.SECRET_INPUT_DENIED, "Secret file is too large.")
        raw = path.read_text(encoding="utf-8")
    except WorkerError:
        raise
    except Exception:
        raise WorkerError(ErrorCode.SECRET_INPUT_DENIED, "Secret reference could not be read.") from None
    lines = raw.splitlines()
    if not lines:
        raise WorkerError(ErrorCode.NO_INPUT, "Secret reference is empty.")
    return lines[0]


def read_password(
    system: System,
    *,
    purpose: str,
    stdin_flag: bool = False,
    password_file: str | None = None,
    no_input: bool = False,
    confirm: bool = False,
) -> str:
    if stdin_flag and password_file:
        raise WorkerError(ErrorCode.USAGE, "Use either --password-stdin or a secret file reference, not both.")
    if password_file:
        value = _read_secret_file(password_file)
        return validate_password(value)
    if stdin_flag:
        line = system.read_stdin_line()
        if line is None:
            raise WorkerError(ErrorCode.NO_INPUT, "Stdin closed before the password was provided.")
        return validate_password(line)
    if no_input:
        raise WorkerError(ErrorCode.NO_INPUT, "Interactive input is disabled; provide an approved secret source.")
    if not system.is_terminal():
        raise WorkerError(ErrorCode.NO_INPUT, "No interactive terminal is available for password input.")
    first = system.prompt_secret(f"{purpose}: ")
    validated = validate_password(first)
    if confirm:
        second = system.prompt_secret(f"Confirm {purpose.lower()}: ")
        if second != first:
            raise WorkerError(ErrorCode.INVALID_INPUT, "Passwords do not match.")
    return validated


def read_account_password(
    system: System,
    account: str,
    *,
    stdin_flag: bool = False,
    password_file: str | None = None,
    no_input: bool = False,
) -> str | None:
    if is_gmsa(account):
        if stdin_flag or password_file:
            raise WorkerError(ErrorCode.INVALID_INPUT, "gMSA accounts do not use a password.")
        return None
    value = read_password(
        system,
        purpose="Service account password",
        stdin_flag=stdin_flag,
        password_file=password_file,
        no_input=no_input,
        confirm=False,
    )
    if len(value) > 256 or not value.isascii():
        raise WorkerError(ErrorCode.INVALID_INPUT, "Service account password must be ASCII and at most 256 characters.")
    return value
