"""Immutable versioned runtime releases shared by instances."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.parse
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .bundle import worker_script_bytes
from .contract import utc_now_iso
from .errors import ErrorCode, WorkerError
from .fs import atomic_write_json, sha256_bytes, sha256_file
from .limits import CLI_VERSION
from .system import System

MANIFEST_SCHEMA = 1
SHARED_MANIFEST_SCHEMA = 1
ASSET_DIR = Path(__file__).parent / "runtime_assets"
LOCK_ASSET = ASSET_DIR / "requirements-worker.lock"


class RuntimeBuilder:
    def build(self, stage_dir: Path, lock_file: Path) -> None:  # pragma: no cover - interface
        raise NotImplementedError


class VenvRuntimeBuilder(RuntimeBuilder):
    """Create a release venv from an approved wheelhouse/index with hash checks."""

    PUBLIC_INDEX_HOSTS = frozenset({"pypi.org", "pypi.python.org", "files.pythonhosted.org", "test.pypi.org"})

    def __init__(self, python_executable: str | None = None, env: dict[str, str] | None = None) -> None:
        self.python_executable = python_executable or sys.executable
        self.env = env if env is not None else dict(os.environ)

    @staticmethod
    def _pip_env(env: dict[str, str]) -> dict[str, str]:
        clean = {key: value for key, value in env.items() if not key.upper().startswith("PIP_")}
        clean["PIP_CONFIG_FILE"] = os.devnull
        return clean

    def _run(self, args: list[str], *, timeout: float = 600.0) -> None:
        import subprocess

        try:
            result = subprocess.run(
                args,
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                env=self._pip_env(self.env),
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "Runtime build command failed to start.") from None
        if result.returncode != 0:
            raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "Runtime dependency installation or verification failed.")

    def _source_args(self) -> list[str]:
        wheelhouse = self.env.get("COMEX_WORKER_WHEELHOUSE", "").strip()
        index_url = self.env.get("COMEX_WORKER_INDEX_URL", "").strip()
        if wheelhouse:
            if not Path(wheelhouse).is_dir():
                raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "Approved worker wheelhouse directory is missing.")
            return ["--no-index", "--find-links", wheelhouse]
        if index_url:
            parsed = urllib.parse.urlsplit(index_url)
            if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
                raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "COMEX_WORKER_INDEX_URL must be an approved HTTPS internal index without embedded credentials.")
            host = parsed.hostname.lower().rstrip(".")
            if host in self.PUBLIC_INDEX_HOSTS or host.endswith((".pypi.org", ".pythonhosted.org")):
                raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "COMEX_WORKER_INDEX_URL must not point at a public package index.")
            return ["--index-url", index_url]
        raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "No approved wheelhouse or index configured; refusing a public package fallback.")

    def build(self, stage_dir: Path, lock_file: Path) -> None:
        source_args = self._source_args()
        venv_dir = stage_dir / ".venv"
        self._run([self.python_executable, "-m", "venv", str(venv_dir)])
        if os.name == "nt":
            pip = venv_dir / "Scripts" / "pip.exe"
            python = venv_dir / "Scripts" / "python.exe"
        else:
            pip = venv_dir / "bin" / "pip"
            python = venv_dir / "bin" / "python"
        if not pip.is_file() or not python.is_file():
            raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "Runtime virtual environment is incomplete.")
        self._run(
            [
                str(pip), "install", "--isolated", "--disable-pip-version-check", "--require-hashes",
                "--only-binary=:all:", *source_args, "-r", str(lock_file),
            ]
        )
        self._run([str(pip), "check", "--isolated"])
        self._run([str(python), "-c", "import conductor, pyodbc, httpx"])


@dataclass(frozen=True)
class ReleaseInfo:
    release_id: str
    path: Path
    manifest: dict[str, Any]
    reused: bool = False


def source_revision() -> str:
    env = os.environ.get("COMEX_SOURCE_REVISION", "").strip()
    if env:
        return env
    manifest_path = Path(__file__).parent / "release_manifest.json"
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        value = raw.get("source_revision")
        if isinstance(value, str) and value.strip():
            return value.strip()
    except Exception:
        pass
    try:
        out = subprocess.run(
            ["git", "-C", str(Path(__file__).resolve().parents[2]), "rev-parse", "HEAD"],
            capture_output=True, text=True, timeout=5, check=True,
        )
        if out.stdout.strip():
            return out.stdout.strip()
    except Exception:
        pass
    return "source-unpinned"


def _package_files() -> dict[str, bytes]:
    root = Path(__file__).parent
    files: dict[str, bytes] = {}
    for item in sorted(root.rglob("*")):
        if not item.is_file():
            continue
        rel = item.relative_to(root).as_posix()
        if "__pycache__" in rel or rel.endswith((".pyc", ".pyo")):
            continue
        # Release site/ is a sys.path entry, so the importable package directory
        # must keep its name: site/comex_worker_cli/module.py.
        files[f"comex_worker_cli/{rel}"] = item.read_bytes()
    return files


def _load_manifest(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("schema") != MANIFEST_SCHEMA:
        return None
    return raw


def verify_release_dir(release_dir: Path, *, expected_worker_sha: str | None = None) -> tuple[bool, str]:
    manifest = _load_manifest(release_dir / "manifest.json")
    if manifest is None:
        return False, "runtime_manifest_missing_or_invalid"
    if expected_worker_sha is not None and manifest.get("worker_asset_sha256") != expected_worker_sha:
        return False, "runtime_worker_hash_mismatch"
    files = manifest.get("files")
    if not isinstance(files, dict):
        return False, "runtime_manifest_invalid"
    for rel, digest in files.items():
        if not isinstance(rel, str) or not isinstance(digest, str) or rel.startswith("/") or ".." in rel.split("/"):
            return False, "runtime_manifest_invalid"
        target = release_dir / rel
        try:
            if not target.is_file() or sha256_file(target) != digest:
                return False, "runtime_file_drift"
        except OSError:
            return False, "runtime_file_unreadable"
    lock = release_dir / "requirements.lock"
    try:
        if sha256_file(lock) != manifest.get("lock_sha256"):
            return False, "runtime_lock_mismatch"
    except OSError:
        return False, "runtime_lock_missing"
    return True, "ok"


class RuntimeReleaseManager:
    def __init__(
        self,
        root: Path,
        system: System,
        *,
        builder: RuntimeBuilder | None = None,
        clock: Callable[[], str] = utc_now_iso,
        lock_bytes: bytes | None = None,
        site_files: dict[str, bytes] | None = None,
    ) -> None:
        self.root = Path(root)
        self.system = system
        self.builder = builder or VenvRuntimeBuilder()
        self.clock = clock
        self._lock_bytes = lock_bytes
        self._site_files = site_files

    @property
    def releases_dir(self) -> Path:
        return self.root / "releases"

    @property
    def shared_manifest_path(self) -> Path:
        return self.root / "runtime" / "manifest.json"

    @property
    def lock_path(self) -> Path:
        return self.root / "locks" / "runtime.lock"

    def lock_bytes(self) -> bytes:
        if self._lock_bytes is not None:
            return self._lock_bytes
        if not LOCK_ASSET.is_file():
            raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "Bundled worker lock file is missing.")
        return LOCK_ASSET.read_bytes()

    def site_files(self) -> dict[str, bytes]:
        return self._site_files if self._site_files is not None else _package_files()

    def compute_release_id(self) -> str:
        digest = hashlib.sha256()
        digest.update(self.lock_bytes())
        digest.update(worker_script_bytes())
        digest.update(source_revision().encode("utf-8"))
        for name, data in sorted(self.site_files().items()):
            digest.update(name.encode("utf-8"))
            digest.update(sha256_bytes(data).encode("ascii"))
        return f"{CLI_VERSION}-{digest.hexdigest()[:16]}"

    def _shared_manifest(self) -> dict[str, Any]:
        try:
            raw = json.loads(self.shared_manifest_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("schema") == SHARED_MANIFEST_SCHEMA and isinstance(raw.get("releases"), dict):
                return raw
        except (OSError, ValueError):
            pass
        return {"schema": SHARED_MANIFEST_SCHEMA, "releases": {}}

    def _write_shared_manifest(self, manifest: dict[str, Any]) -> None:
        manifest["updated_utc"] = self.clock()
        atomic_write_json(self.shared_manifest_path, manifest, mode=0o644)

    def _write_manifest_for_stage(
        self,
        stage: Path,
        release_id: str,
        lock_bytes: bytes,
        site_files: dict[str, bytes],
    ) -> dict[str, Any]:
        files: dict[str, str] = {}
        for rel, data in sorted(site_files.items()):
            target = stage / "site" / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            files[f"site/{rel}"] = sha256_bytes(data)
        lock_file = stage / "requirements.lock"
        lock_file.write_bytes(lock_bytes)
        manifest = {
            "schema": MANIFEST_SCHEMA,
            "release_id": release_id,
            "cli_version": CLI_VERSION,
            "lock_sha256": sha256_bytes(lock_bytes),
            "worker_asset_sha256": sha256_bytes(worker_script_bytes()),
            "source_revision": source_revision(),
            "files": files,
            "created_utc": self.clock(),
        }
        atomic_write_json(stage / "manifest.json", manifest, mode=0o644)
        return manifest

    def ensure_release(self, *, acquire_lock: bool = True, builder: RuntimeBuilder | None = None) -> ReleaseInfo:
        lock_bytes = self.lock_bytes()
        site_files = self.site_files()
        release_id = self.compute_release_id()
        target = self.releases_dir / release_id

        def _work() -> ReleaseInfo:
            if target.is_dir():
                ok, _reason = verify_release_dir(target)
                if ok:
                    manifest = _load_manifest(target / "manifest.json") or {}
                    self._record_shared(release_id, manifest)
                    return ReleaseInfo(release_id, target, manifest, reused=True)
                try:
                    os.replace(target, self.releases_dir / f".corrupt-{release_id}-{uuid.uuid4().hex[:6]}")
                except OSError:
                    raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "Existing runtime release is corrupted and cannot be replaced.") from None
            self.releases_dir.mkdir(parents=True, exist_ok=True)
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            stage = self.releases_dir / f".staging-{release_id}-{uuid.uuid4().hex[:8]}"
            manifest: dict[str, Any] | None = None
            try:
                stage.mkdir(mode=0o700)
                if self.system is not None:
                    self.system.restrict_acl(stage, "directory")
                lock_file = stage / "requirements.lock"
                lock_file.write_bytes(lock_bytes)
                active_builder = builder or self.builder
                active_builder.build(stage, lock_file)
                manifest = self._write_manifest_for_stage(stage, release_id, lock_bytes, site_files)
                ok, reason = verify_release_dir(stage)
                if not ok:
                    raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, f"Staged runtime verification failed: {reason}.")
                os.replace(stage, target)
            except Exception as exc:
                shutil.rmtree(stage, ignore_errors=True)
                if isinstance(exc, WorkerError):
                    raise
                raise WorkerError(ErrorCode.RUNTIME_BUILD_FAILED, "Runtime release build failed.") from None
            assert manifest is not None
            self._record_shared(release_id, manifest)
            return ReleaseInfo(release_id, target, manifest, reused=False)

        if acquire_lock:
            with self.system.lock(self.lock_path, timeout=120.0):
                return _work()
        return _work()

    def _record_shared(self, release_id: str, manifest: dict[str, Any]) -> None:
        shared = self._shared_manifest()
        entry = {
            "lock_sha256": manifest.get("lock_sha256"),
            "worker_asset_sha256": manifest.get("worker_asset_sha256"),
            "cli_version": manifest.get("cli_version"),
            "source_revision": manifest.get("source_revision"),
            "created_utc": manifest.get("created_utc"),
        }
        if shared["releases"].get(release_id) != entry:
            shared["releases"][release_id] = entry
            self._write_shared_manifest(shared)

    def list_releases(self) -> list[dict[str, Any]]:
        shared = self._shared_manifest()
        result = []
        for release_id, info in sorted(shared["releases"].items()):
            if isinstance(info, dict):
                result.append({"release_id": release_id, **info})
        return result

    def prune_unreferenced(self, referenced: set[str], *, acquire_lock: bool = True) -> dict[str, Any]:
        def _work() -> dict[str, Any]:
            removed: list[str] = []
            kept: list[str] = []
            if self.releases_dir.is_dir():
                for item in sorted(self.releases_dir.iterdir()):
                    if not item.is_dir():
                        continue
                    if item.name.startswith("."):
                        shutil.rmtree(item, ignore_errors=True)
                        continue
                    if item.name in referenced:
                        kept.append(item.name)
                        continue
                    shutil.rmtree(item, ignore_errors=True)
                    removed.append(item.name)
            shared = self._shared_manifest()
            shared["releases"] = {k: v for k, v in shared["releases"].items() if k in referenced}
            self._write_shared_manifest(shared)
            return {"removed": removed, "kept": kept, "referenced": sorted(referenced)}

        if acquire_lock:
            with self.system.lock(self.lock_path, timeout=120.0):
                return _work()
        return _work()
