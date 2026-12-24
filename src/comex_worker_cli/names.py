"""Windows slot, name and path validation."""

from __future__ import annotations

import re
from pathlib import Path
from typing import TYPE_CHECKING

from .errors import ErrorCode, WorkerError
from .limits import INSTANCE_NAME_RE, WORKER_ID_RE, SERVICE_PREFIX

if TYPE_CHECKING:
    from .system import System

_RESERVED_DEVICE_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}
_INSTANCE_RE = re.compile(INSTANCE_NAME_RE)
_WORKER_ID_RE = re.compile(WORKER_ID_RE)


def _reserved_device(name: str) -> bool:
    # Windows treats CON, PRN, CON.txt etc. as reserved devices.
    head = name.split(".", 1)[0].upper()
    return head in _RESERVED_DEVICE_NAMES


def validate_instance_name(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise WorkerError(ErrorCode.INVALID_INSTANCE_NAME, "Instance name is missing or not a string.")
    if value != value.strip() or value.endswith((".", " ")):
        raise WorkerError(ErrorCode.INVALID_INSTANCE_NAME, "Instance name must not have leading/trailing spaces or a trailing dot.")
    if value.lower() == "default":
        raise WorkerError(ErrorCode.INVALID_INSTANCE_NAME, "The name 'default' is reserved for the default slot.")
    if not _INSTANCE_RE.fullmatch(value):
        raise WorkerError(ErrorCode.INVALID_INSTANCE_NAME, "Instance name must match ^[a-z0-9][a-z0-9._-]{1,31}$.")
    if _reserved_device(value) or ".." in value:
        raise WorkerError(ErrorCode.INVALID_INSTANCE_NAME, "Instance name is a reserved or unsafe Windows name.")
    if len(f"{SERVICE_PREFIX}-{value}") > 256:
        raise WorkerError(ErrorCode.INVALID_INSTANCE_NAME, "Instance service name exceeds the Windows limit.")
    return value


def validate_worker_id(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise WorkerError(ErrorCode.INVALID_INPUT, "Worker id is missing or not a string.")
    if not _WORKER_ID_RE.fullmatch(value):
        raise WorkerError(ErrorCode.INVALID_INPUT, "Worker id must match ^[a-z0-9][a-z0-9._-]{1,31}$.")
    if _reserved_device(value):
        raise WorkerError(ErrorCode.INVALID_INPUT, "Worker id is a reserved Windows device name.")
    if ":" in value:
        raise WorkerError(ErrorCode.INVALID_INPUT, "Worker id must not contain a colon.")
    return value


def service_name_for(instance: str | None) -> str:
    if instance is None:
        return SERVICE_PREFIX
    name = validate_instance_name(instance)
    return f"{SERVICE_PREFIX}-{name}"


def display_name_for(instance: str | None) -> str:
    if instance is None:
        return "ComEx Conductor OSS Worker"
    return f"ComEx Conductor OSS Worker ({instance})"


def instance_dir_for(root: Path, instance: str | None) -> Path:
    if instance is None:
        return root
    return root / "instances" / validate_instance_name(instance)


def canonical_root(root: str | Path, system: "System") -> Path:
    if root is None:
        raise WorkerError(ErrorCode.INVALID_INPUT, "Root path is required.")
    text = str(root)
    if not text.strip() or "\x00" in text:
        raise WorkerError(ErrorCode.INVALID_INPUT, "Root path is empty or contains invalid characters.")
    return system.canonicalize_root(text)
