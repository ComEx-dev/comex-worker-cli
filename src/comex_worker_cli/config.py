"""Typed instance configuration, setup phases and drift-safe serialization."""

from __future__ import annotations

import json
import os
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ErrorCode, WorkerError
from .limits import (
    CONFIG_SCHEMA_VERSION,
    DEFAULT_DESCRIPTION,
    FIXED_SERVER_URL,
    FIXED_TASK_TYPE,
    SERVICE_PREFIX,
    WORKER_ID_RE,
)
from .names import display_name_for, service_name_for, validate_instance_name, validate_worker_id
from .sql import SqlTarget, parse_sql_target_json, sql_target_to_json, validate_sql_target

SETUP_PHASES = ("new", "initialized", "authenticated", "installed", "enabled", "disabled")
NETWORK_MODES = ("system", "explicit", "none")
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_RELEASE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,127}$")


@dataclass(frozen=True)
class NetworkConfig:
    mode: str = "system"
    proxy_url: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "proxy_url": self.proxy_url}


@dataclass(frozen=True)
class ServiceConfig:
    name: str
    display_name: str
    description: str
    account: str | None
    install_id: str
    image_path: str | None = None
    python_class: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "description": self.description,
            "account": self.account,
            "install_id": self.install_id,
            "image_path": self.image_path,
            "python_class": self.python_class,
        }


@dataclass(frozen=True)
class InstanceConfig:
    schema: int
    instance: str
    root: str
    instance_dir: str
    server_url: str
    task_type: str
    worker_id: str | None
    http2_enabled: bool
    ca_bundle: str
    sql: SqlTarget | None
    network: NetworkConfig
    runtime_release: str | None
    runtime_lock_sha256: str | None
    config_revision: int
    setup_phase: str
    service: ServiceConfig
    installed_hashes: dict[str, str] = field(default_factory=dict)
    active_pair_generation: int = 0
    created_utc: str = ""
    updated_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "instance": self.instance,
            "root": self.root,
            "instance_dir": self.instance_dir,
            "server_url": self.server_url,
            "task_type": self.task_type,
            "worker_id": self.worker_id,
            "http2_enabled": self.http2_enabled,
            "ca_bundle": self.ca_bundle,
            "sql": sql_target_to_json(self.sql) if self.sql else None,
            "network": self.network.to_dict(),
            "runtime_release": self.runtime_release,
            "runtime_lock_sha256": self.runtime_lock_sha256,
            "config_revision": self.config_revision,
            "setup_phase": self.setup_phase,
            "service": self.service.to_dict(),
            "installed_hashes": dict(self.installed_hashes),
            "active_pair_generation": self.active_pair_generation,
            "created_utc": self.created_utc,
            "updated_utc": self.updated_utc,
        }

    def with_changes(self, **changes: Any) -> "InstanceConfig":
        data = {**self.to_dict(), **changes}
        if "sql" in changes and isinstance(changes["sql"], SqlTarget):
            data["sql"] = sql_target_to_json(changes["sql"])
        if "network" in changes and isinstance(changes["network"], NetworkConfig):
            data["network"] = changes["network"].to_dict()
        if "service" in changes and isinstance(changes["service"], ServiceConfig):
            data["service"] = changes["service"].to_dict()
        return config_from_dict(data)


ALLOWED_TOP_KEYS = {
    "schema", "instance", "root", "instance_dir", "server_url", "task_type",
    "worker_id", "http2_enabled", "ca_bundle", "sql", "network",
    "runtime_release", "runtime_lock_sha256", "config_revision", "setup_phase",
    "service", "installed_hashes", "active_pair_generation", "created_utc", "updated_utc",
}


def _bad(message: str, code: ErrorCode = ErrorCode.CONFIG_INVALID) -> WorkerError:
    return WorkerError(code, message)


def default_service_config(instance: str | None) -> ServiceConfig:
    return ServiceConfig(
        name=service_name_for(instance),
        display_name=display_name_for(instance),
        description=DEFAULT_DESCRIPTION,
        account=None,
        install_id=str(uuid.uuid4()),
    )


def new_config(
    *,
    root: Path,
    instance_dir: Path,
    instance: str | None,
    ca_bundle: str,
    sql: SqlTarget | None,
    network: NetworkConfig | None = None,
    now_utc: str,
) -> InstanceConfig:
    inst_key = "default" if instance is None else validate_instance_name(instance)
    return InstanceConfig(
        schema=CONFIG_SCHEMA_VERSION,
        instance=inst_key,
        root=str(root),
        instance_dir=str(instance_dir),
        server_url=FIXED_SERVER_URL,
        task_type=FIXED_TASK_TYPE,
        worker_id=None,
        http2_enabled=False,
        ca_bundle=str(ca_bundle),
        sql=validate_sql_target(sql) if sql else None,
        network=network or NetworkConfig(),
        runtime_release=None,
        runtime_lock_sha256=None,
        config_revision=1,
        setup_phase="new",
        service=default_service_config(instance),
        installed_hashes={},
        active_pair_generation=1,
        created_utc=now_utc,
        updated_utc=now_utc,
    )


def validate_network(network: NetworkConfig) -> NetworkConfig:
    if network.mode not in NETWORK_MODES:
        raise _bad("Network mode must be system, explicit or none.")
    proxy = network.proxy_url
    if network.mode == "explicit":
        if not isinstance(proxy, str) or not re.match(r"^https?://[^\s/@]+(?::\d{1,5})?/?$", proxy):
            raise _bad("Explicit proxy mode requires a http(s) proxy URL without credentials.")
    elif proxy is not None:
        raise _bad("proxy_url is only valid with network mode explicit.")
    return network


def config_from_dict(data: dict[str, Any]) -> InstanceConfig:
    if not isinstance(data, dict):
        raise _bad("Configuration must be a JSON object.")
    if set(data) - ALLOWED_TOP_KEYS:
        raise _bad("Configuration contains unknown fields.")
    schema = data.get("schema")
    if not isinstance(schema, int) or isinstance(schema, bool):
        raise _bad("Configuration schema must be an integer.")
    if schema != CONFIG_SCHEMA_VERSION:
        raise _bad("Unsupported configuration schema version.", ErrorCode.CONFIG_SCHEMA_UNSUPPORTED)
    missing = [k for k in ALLOWED_TOP_KEYS if k not in data and k not in {"installed_hashes"}]
    if missing:
        raise _bad("Configuration is missing required fields: " + ", ".join(sorted(missing)))
    instance = data["instance"]
    if instance != "default":
        validate_instance_name(instance)
    if not isinstance(data["root"], str) or not Path(data["root"]).is_absolute():
        raise _bad("Configuration root must be an absolute path.")
    if not isinstance(data["instance_dir"], str) or not Path(data["instance_dir"]).is_absolute():
        raise _bad("Configuration instance_dir must be an absolute path.")
    if data["server_url"] != FIXED_SERVER_URL:
        raise _bad("Configuration server_url must equal the fixed worker gateway URL.")
    if data["task_type"] != FIXED_TASK_TYPE:
        raise _bad("Configuration task_type must equal the fixed task type.")
    if data["http2_enabled"] is not False:
        raise _bad("Configuration http2_enabled must be false.")
    worker_id = data["worker_id"]
    if worker_id is not None:
        validate_worker_id(worker_id)
    if not isinstance(data["ca_bundle"], str) or not data["ca_bundle"].strip():
        raise _bad("Configuration ca_bundle must be a non-empty path.")
    sql_raw = data["sql"]
    target = parse_sql_target_json(sql_raw) if sql_raw is not None else None
    net_raw = data["network"]
    if not isinstance(net_raw, dict) or set(net_raw) != {"mode", "proxy_url"}:
        raise _bad("Configuration network section is invalid.")
    network = validate_network(NetworkConfig(net_raw["mode"], net_raw["proxy_url"]))
    rel = data["runtime_release"]
    if rel is not None and (not isinstance(rel, str) or not _RELEASE_RE.fullmatch(rel)):
        raise _bad("Configuration runtime_release is invalid.")
    lock = data["runtime_lock_sha256"]
    if lock is not None and (not isinstance(lock, str) or not _HASH_RE.fullmatch(lock)):
        raise _bad("Configuration runtime_lock_sha256 must be a sha256 digest.")
    revision = data["config_revision"]
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise _bad("Configuration config_revision must be a positive integer.")
    phase = data["setup_phase"]
    if phase not in SETUP_PHASES:
        raise _bad("Configuration setup_phase is not recognized.")
    svc_raw = data["service"]
    if not isinstance(svc_raw, dict) or set(svc_raw) != {
        "name", "display_name", "description", "account", "install_id", "image_path", "python_class"
    }:
        raise _bad("Configuration service section is invalid.")
    expected_name = SERVICE_PREFIX if instance == "default" else f"{SERVICE_PREFIX}-{instance}"
    if svc_raw["name"] != expected_name:
        raise _bad("Configuration service name does not match the instance.")
    if not isinstance(svc_raw["install_id"], str):
        raise _bad("Configuration install_id is invalid.")
    try:
        uuid.UUID(svc_raw["install_id"])
    except Exception:
        raise _bad("Configuration install_id must be a UUID.") from None
    account = svc_raw["account"]
    if account is not None and (not isinstance(account, str) or not account.strip()):
        raise _bad("Configuration service account is invalid.")
    for key in ("display_name", "description"):
        if not isinstance(svc_raw[key], str) or not svc_raw[key].strip():
            raise _bad(f"Configuration service {key} is invalid.")
    for key in ("image_path", "python_class"):
        if svc_raw[key] is not None and (not isinstance(svc_raw[key], str) or not svc_raw[key].strip()):
            raise _bad(f"Configuration service {key} is invalid.")
    service = ServiceConfig(
        name=svc_raw["name"],
        display_name=svc_raw["display_name"],
        description=svc_raw["description"],
        account=account,
        install_id=svc_raw["install_id"],
        image_path=svc_raw["image_path"],
        python_class=svc_raw["python_class"],
    )
    hashes_raw = data.get("installed_hashes", {})
    if not isinstance(hashes_raw, dict):
        raise _bad("Configuration installed_hashes must be an object.")
    hashes: dict[str, str] = {}
    for name, digest in hashes_raw.items():
        if not isinstance(name, str) or not isinstance(digest, str) or not _HASH_RE.fullmatch(digest):
            raise _bad("Configuration installed_hashes contains an invalid entry.")
        hashes[name] = digest
    pair_gen = data["active_pair_generation"]
    if not isinstance(pair_gen, int) or isinstance(pair_gen, bool) or pair_gen < 0:
        raise _bad("Configuration active_pair_generation is invalid.")
    for key in ("created_utc", "updated_utc"):
        if not isinstance(data[key], str):
            raise _bad(f"Configuration {key} is invalid.")
    return InstanceConfig(
        schema=schema,
        instance=instance,
        root=data["root"],
        instance_dir=data["instance_dir"],
        server_url=data["server_url"],
        task_type=data["task_type"],
        worker_id=worker_id,
        http2_enabled=False,
        ca_bundle=data["ca_bundle"],
        sql=target,
        network=network,
        runtime_release=rel,
        runtime_lock_sha256=lock,
        config_revision=revision,
        setup_phase=phase,
        service=service,
        installed_hashes=hashes,
        active_pair_generation=pair_gen,
        created_utc=data["created_utc"],
        updated_utc=data["updated_utc"],
    )


def config_to_json(config: InstanceConfig) -> str:
    return json.dumps(config.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def load_config_file(path: Path) -> InstanceConfig:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise WorkerError(ErrorCode.NOT_INITIALIZED, "Instance configuration is missing.") from None
    except (OSError, ValueError):
        raise WorkerError(ErrorCode.CONFIG_INVALID, "Instance configuration is unreadable or invalid JSON.") from None
    return config_from_dict(raw)


def require_sql_target(config: InstanceConfig) -> SqlTarget:
    if config.sql is None:
        raise WorkerError(ErrorCode.CONFIG_INVALID, "SQL target is not configured.")
    return validate_sql_target(config.sql)
