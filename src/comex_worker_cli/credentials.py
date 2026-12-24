"""Versioned protected credential/config pair with atomic activation pointer."""

from __future__ import annotations

import json
import os
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import InstanceConfig, config_from_dict, config_to_json, validate_network
from .contract import utc_now_iso
from .errors import ErrorCode, WorkerError
from .fs import atomic_write_bytes, sha256_bytes
from .limits import PAIR_SCHEMA_VERSION
from .names import validate_worker_id
from .system import CredentialProtector, System

_USERS_SID = "*S-1-5-32-545"


@dataclass
class SecretCredential:
    worker_id: str
    password: str
    credential_generation: int
    created_utc: str

    def __repr__(self) -> str:  # never expose password via repr/logging
        return f"SecretCredential(worker_id={self.worker_id!r}, credential_generation={self.credential_generation!r})"

    __str__ = __repr__


@dataclass
class ActivePair:
    generation: int
    config: InstanceConfig
    credential: SecretCredential | None
    pointer: dict[str, Any]


class CredentialStore:
    def __init__(
        self,
        instance_dir: Path,
        protector: CredentialProtector | None,
        *,
        system: System | None = None,
        clock=utc_now_iso,
    ) -> None:
        self.instance_dir = Path(instance_dir)
        self.protector = protector
        self.system = system
        self.clock = clock

    # -- paths -----------------------------------------------------------
    @property
    def state_dir(self) -> Path:
        return self.instance_dir / "state"

    @property
    def generations_dir(self) -> Path:
        return self.state_dir / "generations"

    @property
    def pointer_path(self) -> Path:
        return self.state_dir / "active.json"

    @property
    def root_config_path(self) -> Path:
        return self.instance_dir / "config.json"

    @property
    def root_credentials_path(self) -> Path:
        return self.instance_dir / "credentials.bin"

    # -- secure io -------------------------------------------------------
    def _secure_file(self, path: Path, account: str | None = None) -> None:
        if self.system is None:
            return
        self.system.restrict_acl(path, "file")
        if account:
            self.system.grant_acl(path, account, "read", "file")

    def _secure_dir(self, path: Path, account: str | None = None) -> None:
        if self.system is None:
            return
        self.system.restrict_acl(path, "directory")
        if account:
            self.system.grant_acl(path, account, "read_execute", "directory")

    def _write_secure(self, path: Path, data: bytes, account: str | None = None, mode: int = 0o600) -> None:
        atomic_write_bytes(path, data, mode=mode, secure=lambda p: self._secure_file(p, account))

    def _write_pointer(self, payload: dict[str, Any], account: str | None) -> None:
        raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        self._write_secure(self.pointer_path, raw, account)

    # -- pointer ---------------------------------------------------------
    def read_pointer(self) -> dict[str, Any] | None:
        try:
            raw = json.loads(self.pointer_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active pair pointer is unreadable or malformed.") from None
        return self._validate_pointer(raw)

    def _validate_pointer(self, raw: object) -> dict[str, Any]:
        if not isinstance(raw, dict) or set(raw) != {
            "schema", "generation", "config_sha256", "credential_sha256",
            "config_file", "credentials_file", "config_revision", "updated_utc",
        }:
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active pair pointer shape is invalid.")
        if raw["schema"] != PAIR_SCHEMA_VERSION:
            raise WorkerError(ErrorCode.CONFIG_SCHEMA_UNSUPPORTED, "Unsupported active pair schema version.")
        if not isinstance(raw["generation"], int) or isinstance(raw["generation"], bool) or raw["generation"] < 1:
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active pair generation is invalid.")
        if not isinstance(raw["config_sha256"], str) or len(raw["config_sha256"]) != 64:
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active pair config digest is invalid.")
        if raw["credential_sha256"] is not None and (not isinstance(raw["credential_sha256"], str) or len(raw["credential_sha256"]) != 64):
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active pair credential digest is invalid.")
        for key in ("config_file", "credentials_file", "updated_utc"):
            if not isinstance(raw[key], str):
                raise WorkerError(ErrorCode.CONFIG_INVALID, "Active pair pointer field is invalid.")
        if raw["config_file"] != f"state/generations/{raw['generation']}/config.json":
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active pair config path is invalid.")
        if raw["credentials_file"] != f"state/generations/{raw['generation']}/credentials.bin":
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active pair credential path is invalid.")
        if not isinstance(raw["config_revision"], int) or isinstance(raw["config_revision"], bool):
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active pair config revision is invalid.")
        return raw

    def _load_credential_blob(self, blob_path: Path, expected_sha: str | None) -> bytes:
        try:
            data = blob_path.read_bytes()
        except FileNotFoundError:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Active credential file is missing.") from None
        except OSError:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Active credential file is unreadable.") from None
        if expected_sha is not None and sha256_bytes(data) != expected_sha:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Active credential digest does not match the pointer.")
        return data

    def _decrypt(self, blob: bytes) -> SecretCredential:
        if self.protector is None:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Credential protection is unavailable.")
        try:
            plaintext = self.protector.unprotect(blob)
            payload = json.loads(plaintext.decode("utf-8"))
        except WorkerError:
            raise
        except Exception:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Credential record is unreadable.") from None
        if not isinstance(payload, dict) or set(payload) != {
            "schema", "worker_id", "password", "credential_generation", "created_utc"
        }:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Credential record schema is invalid.")
        if payload["schema"] != 1:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Unsupported credential record schema.")
        try:
            worker_id = validate_worker_id(payload["worker_id"])
        except WorkerError:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Credential worker id is invalid.") from None
        password = payload["password"]
        if not isinstance(password, str) or not password or not password.isascii():
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Credential record is invalid.")
        gen = payload["credential_generation"]
        if not isinstance(gen, int) or isinstance(gen, bool) or gen < 1:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Credential generation is invalid.")
        created = payload["created_utc"]
        if not isinstance(created, str):
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Credential metadata is invalid.")
        return SecretCredential(worker_id, password, gen, created)

    def _encrypt(self, credential: SecretCredential) -> bytes:
        if self.protector is None:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Credential protection is unavailable.")
        payload = {
            "schema": 1,
            "worker_id": credential.worker_id,
            "password": credential.password,
            "credential_generation": credential.credential_generation,
            "created_utc": credential.created_utc,
        }
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return self.protector.protect(raw, "comex-worker")

    # -- active reads ----------------------------------------------------
    def read_config_only(self) -> InstanceConfig:
        pointer = self.read_pointer()
        if pointer is None:
            if self.root_config_path.is_file():
                try:
                    return config_from_dict(json.loads(self.root_config_path.read_text(encoding="utf-8")))
                except WorkerError:
                    raise
                except Exception:
                    raise WorkerError(ErrorCode.CONFIG_INVALID, "Instance configuration is unreadable.") from None
            raise WorkerError(ErrorCode.NOT_INITIALIZED, "The selected instance is not initialized.")
        cfg_path = self.instance_dir / pointer["config_file"]
        try:
            data = cfg_path.read_bytes()
        except FileNotFoundError:
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active configuration generation is missing.") from None
        except OSError:
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active configuration generation is unreadable.") from None
        if sha256_bytes(data) != pointer["config_sha256"]:
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active configuration digest does not match the pointer.")
        try:
            config = config_from_dict(json.loads(data.decode("utf-8")))
        except WorkerError:
            raise
        except Exception:
            raise WorkerError(ErrorCode.CONFIG_INVALID, "Active configuration generation is malformed.") from None
        return config

    def inspect_credential(self) -> dict[str, Any]:
        pointer = self.read_pointer()
        if pointer is None:
            present = self.root_credentials_path.is_file()
            return {"present": present, "valid_digest": present, "generation": None, "path": str(self.root_credentials_path)}
        cred_path = self.instance_dir / pointer["credentials_file"]
        present = cred_path.is_file()
        valid = False
        if present and pointer["credential_sha256"] is not None:
            try:
                valid = sha256_bytes(cred_path.read_bytes()) == pointer["credential_sha256"]
            except OSError:
                valid = False
        return {
            "present": present and pointer["credential_sha256"] is not None,
            "valid_digest": valid,
            "generation": pointer["generation"] if pointer["credential_sha256"] else None,
            "path": str(cred_path),
        }

    def read_active_pair(self, *, require_credential: bool = False, decrypt: bool = True) -> ActivePair:
        pointer = self.read_pointer()
        if pointer is not None:
            config = self.read_config_only()
            credential = None
            if pointer["credential_sha256"] is not None:
                blob = self._load_credential_blob(self.instance_dir / pointer["credentials_file"], pointer["credential_sha256"])
                if decrypt:
                    credential = self._decrypt(blob)
                    if config.worker_id is None or credential.worker_id != config.worker_id:
                        raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Active config and credential worker ids do not match.")
            if require_credential and pointer["credential_sha256"] is None:
                raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "No credential is stored for the selected instance.")
            return ActivePair(pointer["generation"], config, credential, pointer)
        # Legacy single-file layout (migration fallback).
        config = self.read_config_only()
        credential = None
        if self.root_credentials_path.is_file():
            blob = self._load_credential_blob(self.root_credentials_path, None)
            if decrypt:
                credential = self._decrypt(blob)
                if config.worker_id is None or credential.worker_id != config.worker_id:
                    raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Config and credential worker ids do not match.")
        if require_credential and credential is None and decrypt:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "No credential is stored for the selected instance.")
        return ActivePair(config.active_pair_generation or 1, config, credential, {"legacy": True})

    def latest_credential_blob(self) -> bytes | None:
        pointer = self.read_pointer()
        if pointer is None:
            if self.root_credentials_path.is_file():
                return self.root_credentials_path.read_bytes()
            return None
        if pointer["credential_sha256"] is None:
            return None
        return self._load_credential_blob(self.instance_dir / pointer["credentials_file"], pointer["credential_sha256"])

    # -- generation writes ----------------------------------------------
    def _next_generation(self) -> int:
        highest = 0
        pointer = self.read_pointer()
        if pointer is not None:
            highest = max(highest, pointer["generation"])
        if self.generations_dir.is_dir():
            for item in self.generations_dir.iterdir():
                if item.is_dir() and item.name.isdigit():
                    highest = max(highest, int(item.name))
        return highest + 1

    def write_generation(
        self,
        config: InstanceConfig,
        *,
        credential: SecretCredential | None = None,
        credential_blob: bytes | None = None,
        increment_config_revision: bool = False,
    ) -> ActivePair:
        if credential is not None and credential_blob is not None:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Provide a credential or its blob, not both.")
        if credential_blob is not None:
            if config.worker_id is None:
                raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "A credential cannot be paired with a missing worker id.")
        if credential is not None:
            if config.worker_id != credential.worker_id:
                raise WorkerError(ErrorCode.CREDENTIAL_ERROR, "Credential worker id does not match the configuration.")
            credential_blob = self._encrypt(credential)
        gen = self._next_generation()
        revision = config.config_revision + (1 if increment_config_revision else 0)
        now = self.clock()
        new_config = config.with_changes(
            active_pair_generation=gen,
            config_revision=revision,
            updated_utc=now,
        )
        account = new_config.service.account
        self.generations_dir.mkdir(parents=True, exist_ok=True)
        tmp = self.generations_dir / f".tmp-{gen}-{uuid.uuid4().hex[:8]}"
        final = self.generations_dir / str(gen)
        tmp.mkdir(mode=0o700)
        try:
            self._secure_dir(tmp, account)
            cfg_bytes = config_to_json(new_config).encode("utf-8")
            cfg_path = tmp / "config.json"
            self._write_secure(cfg_path, cfg_bytes, account)
            cred_sha: str | None = None
            if credential_blob is not None:
                cred_path = tmp / "credentials.bin"
                self._write_secure(cred_path, credential_blob, account)
                cred_sha = sha256_bytes(credential_blob)
            # Snapshot generated files so rollback restores launch artifacts too.
            files_dir = tmp / "files"
            for file_name in ("worker.py", "worker_service.py"):
                candidate = self.instance_dir / file_name
                if candidate.is_file():
                    files_dir.mkdir(exist_ok=True)
                    if self.system is not None:
                        self.system.restrict_acl(files_dir, "directory")
                    self._write_secure(files_dir / file_name, candidate.read_bytes(), account)
            os.replace(tmp, final)
        except Exception:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        pointer = {
            "schema": PAIR_SCHEMA_VERSION,
            "generation": gen,
            "config_sha256": sha256_bytes(cfg_bytes),
            "credential_sha256": cred_sha,
            "config_file": f"state/generations/{gen}/config.json",
            "credentials_file": f"state/generations/{gen}/credentials.bin",
            "config_revision": revision,
            "updated_utc": now,
        }
        self._write_pointer(pointer, account)
        # Compatibility views at the instance root (authoritative state is the pointer).
        self._write_secure(self.root_config_path, cfg_bytes, account)
        if credential_blob is not None:
            self._write_secure(self.root_credentials_path, credential_blob, account)
        elif self.root_credentials_path.exists():
            try:
                self.root_credentials_path.unlink()
            except OSError:
                pass
        self.write_public_view(new_config, credential_present=credential_blob is not None)
        # Keep the activated pair cached for callers that want the credential object.
        cred = credential if credential is not None else None
        return ActivePair(gen, new_config, cred, pointer)

    def write_public_view(self, config: InstanceConfig, *, credential_present: bool) -> Path:
        payload = {
            "schema": 1,
            "instance": config.instance,
            "worker_id": config.worker_id,
            "config_revision": config.config_revision,
            "pair_generation": config.active_pair_generation,
            "runtime_release": config.runtime_release,
            "setup_phase": config.setup_phase,
            "credential_present": bool(credential_present),
            "service_name": config.service.name,
            "install_id": config.service.install_id,
            "image_path": config.service.image_path,
            "python_class": config.service.python_class,
            "service_account": config.service.account,
            "updated_utc": config.updated_utc,
        }
        path = self.state_dir / "public.json"
        raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
        atomic_write_bytes(path, raw, mode=0o644, secure=lambda p: self._secure_public_file(p))
        return path

    def _secure_public_file(self, path: Path) -> None:
        if self.system is None:
            return
        # Public status contains no secrets; readable by authenticated Users.
        self.system.restrict_acl(path, "file")
        self.system.grant_acl(path, _USERS_SID, "read", "file")

    # -- rollback / cleanup ---------------------------------------------
    def _complete_generation_configs(self) -> list[int]:
        result: list[int] = []
        pointer = self.read_pointer()
        active = pointer["generation"] if pointer else 0
        if self.generations_dir.is_dir():
            for item in self.generations_dir.iterdir():
                if not item.is_dir() or not item.name.isdigit():
                    continue
                gen = int(item.name)
                if gen == active:
                    continue
                if (item / "config.json").is_file():
                    result.append(gen)
        return sorted(result, reverse=True)

    def _restore_snapshot_files(self, gen_dir: Path, config: InstanceConfig) -> list[str]:
        account = config.service.account
        restored: list[str] = []
        for file_name in ("worker.py", "worker_service.py"):
            snapshot = gen_dir / "files" / file_name
            if snapshot.is_file():
                target = self.instance_dir / file_name
                try:
                    current = target.read_bytes() if target.is_file() else b""
                except OSError:
                    current = b""
                data = snapshot.read_bytes()
                if current != data:
                    self._write_secure(target, data, account)
                    restored.append(file_name)
        return restored

    def rollback_to_previous(self) -> dict[str, Any]:
        pointer = self.read_pointer()
        if pointer is None:
            raise WorkerError(ErrorCode.CONFIG_INVALID, "No active pair is available to roll back.")
        active_gen = pointer["generation"]
        # Repair any interrupted previous restore before selecting an older generation.
        try:
            active_gen_dir = self.generations_dir / str(active_gen)
            active_cfg = self.read_config_only()
            self._restore_snapshot_files(active_gen_dir, active_cfg)
        except Exception:
            pass
        for gen in self._complete_generation_configs():
            gen_dir = self.generations_dir / str(gen)
            try:
                prev_cfg = config_from_dict(json.loads((gen_dir / "config.json").read_text(encoding="utf-8")))
            except Exception:
                continue
            cred_blob = None
            cred_path = gen_dir / "credentials.bin"
            if cred_path.is_file():
                cred_blob = cred_path.read_bytes()
                if prev_cfg.worker_id is None or self.protector is None:
                    continue
                try:
                    cred = self._decrypt(cred_blob)
                except WorkerError:
                    continue
                if cred.worker_id != prev_cfg.worker_id:
                    continue
            elif prev_cfg.worker_id is not None:
                continue  # unusable previous generation
            current = self.read_config_only()
            restored_files = self._restore_snapshot_files(gen_dir, prev_cfg)
            restored = prev_cfg.with_changes(config_revision=max(current.config_revision, prev_cfg.config_revision))
            new_pair = self.write_generation(
                restored,
                credential_blob=cred_blob,
                increment_config_revision=True,
            )
            return {
                "rolled_back_from": active_gen,
                "restored_generation": new_pair.generation,
                "source_generation": gen,
                "config_revision": new_pair.config.config_revision,
                "runtime_release": new_pair.config.runtime_release,
                "restored_files": restored_files,
            }
        raise WorkerError(ErrorCode.CONFIG_INVALID, "No complete previous generation is available for rollback.")

    def purge_credentials(self) -> dict[str, Any]:
        """Targeted secret cleanup for one instance; leaves config intact.

        Activate the credential-free generation first (atomic pointer), then
        delete older credential blobs so an interruption never breaks the active
        pair.
        """
        config = self.read_config_only()
        new_pair = self.write_generation(config, credential_blob=None, increment_config_revision=True)
        removed = 0
        if self.generations_dir.is_dir():
            for gen_dir in self.generations_dir.iterdir():
                if not gen_dir.is_dir() or gen_dir.name == str(new_pair.generation):
                    continue
                cred = gen_dir / "credentials.bin"
                if cred.is_file():
                    try:
                        cred.unlink()
                        removed += 1
                    except OSError:
                        pass
        if self.root_credentials_path.exists():
            try:
                self.root_credentials_path.unlink()
                removed += 1
            except OSError:
                pass
        return {"removed_files": removed, "generation": new_pair.generation, "config_revision": new_pair.config.config_revision}

    def prune_generations(self, keep: int = 2) -> dict[str, Any]:
        pointer = self.read_pointer()
        if pointer is None:
            return {"removed": []}
        ordered = sorted(
            [int(p.name) for p in self.generations_dir.iterdir() if p.is_dir() and p.name.isdigit()],
            reverse=True,
        )
        keep_set = set(ordered[:max(1, keep)])
        keep_set.add(pointer["generation"])
        removed: list[int] = []
        for gen in ordered:
            if gen in keep_set:
                continue
            try:
                shutil.rmtree(self.generations_dir / str(gen))
                removed.append(gen)
            except OSError:
                pass
        return {"removed": removed, "kept": sorted(keep_set)}

    def write_public_view_from_current(self) -> None:
        try:
            config = self.read_config_only()
        except WorkerError:
            return
        present = self.inspect_credential()["present"]
        self.write_public_view(config, credential_present=present)
