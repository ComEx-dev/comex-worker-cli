from __future__ import annotations

import io
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest

from comex_worker_cli.cli import run_cli
from fakes import FakeRuntimeBuilder, FakeSystem


def success_handler(request: httpx.Request) -> httpx.Response:
    return httpx.Response(401, headers={"WWW-Authenticate": 'Basic realm="ComEx worker"'}, content=b"")


@dataclass
class Harness:
    tmp: Path
    root: Path
    ca: Path
    system: FakeSystem
    builder: FakeRuntimeBuilder
    requests: list[httpx.Request] = field(default_factory=list)
    handler: Callable[[httpx.Request], httpx.Response] = field(default=success_handler)

    def transport(self) -> httpx.MockTransport:
        def _handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return self.handler(request)

        return httpx.MockTransport(_handler)

    def run(
        self,
        argv: list[str],
        *,
        root: str | Path | None = None,
        json_mode: bool = True,
        stdin: list[str] | None = None,
        prompts: list[str] | None = None,
        transport: Any = None,
        release_builder: Any = None,
        sql_adapter: Any = None,
        system: FakeSystem | None = None,
        stop_event=None,
        monotonic=None,
    ) -> tuple[int, Any, str, str]:
        system = system or self.system
        if stdin:
            system.stdin_values.extend(stdin)
        if prompts:
            system.prompt_values.extend(prompts)
        out = io.StringIO()
        err = io.StringIO()
        full = list(argv)
        if root is not None or not any(t == "--root" or t.startswith("--root=") for t in full):
            full += ["--root", str(root if root is not None else self.root)]
        if json_mode:
            full.append("--json")
        kwargs: dict[str, Any] = {
            "system": system,
            "stdout": out,
            "stderr": err,
            "transport": transport if transport is not None else self.transport(),
            "release_builder": release_builder if release_builder is not None else self.builder,
        }
        if sql_adapter is not None:
            kwargs["sql_adapter"] = sql_adapter
        if stop_event is not None:
            kwargs["stop_event"] = stop_event
        if monotonic is not None:
            kwargs["monotonic"] = monotonic
        code = run_cli(full, **kwargs)
        stdout = out.getvalue()
        stderr = err.getvalue()
        parsed: Any = None
        if json_mode and stdout.strip():
            try:
                parsed = json.loads(stdout)
            except Exception:
                parsed = None
        return code, parsed, stdout, stderr

    def ok(self, argv: list[str], **kwargs: Any) -> dict[str, Any]:
        code, parsed, stdout, stderr = self.run(argv, **kwargs)
        assert code == 0, (code, parsed, stdout, stderr)
        assert isinstance(parsed, dict) and parsed["ok"] is True and parsed["exit_code"] == 0, (parsed, stdout, stderr)
        return parsed

    def fail(self, argv: list[str], expected_code: str | None = None, **kwargs: Any) -> tuple[int, dict[str, Any]]:
        code, parsed, stdout, stderr = self.run(argv, **kwargs)
        assert code != 0, (parsed, stdout, stderr)
        assert isinstance(parsed, dict), (stdout, stderr)
        assert parsed["ok"] is False
        if expected_code is not None:
            assert parsed["error"] is not None and parsed["error"]["code"] == expected_code, (parsed, stdout, stderr)
        return code, parsed

    def init(self, *extra: str, instance: str | None = None, **kwargs: Any) -> dict[str, Any]:
        argv = ["init", "--sql-host", "sql.hecvncomex.com", "--sql-database", "ComexDB", "--ca-bundle", str(self.ca)]
        if instance:
            argv += ["--instance", instance]
        argv += list(extra)
        return self.ok(argv, **kwargs)

    def auth(self, worker_id: str = "win-sql-03", password: str = "secret123", *extra: str, instance: str | None = None, **kwargs: Any) -> dict[str, Any]:
        pw_name = f"pw-{worker_id}-{instance or 'default'}-{abs(hash(password)) % 100000}.txt"
        secret_path = self.tmp / pw_name
        secret_path.write_text(password + "\n", encoding="utf-8")
        secret_path.chmod(0o600)
        argv = ["auth", "--worker-id", worker_id, "--password-file", str(secret_path), "--apply"]
        if instance:
            argv += ["--instance", instance]
        argv += list(extra)
        return self.ok(argv, **kwargs)

    def install(self, instance: str | None = None, account: str = "CORP" + chr(92) + "svc-conductor-worker", password: str = "accountpass", *extra: str, **kwargs: Any) -> dict[str, Any]:
        secret_path = self.tmp / f"svc-{abs(hash(account)) % 100000}.txt"
        secret_path.write_text(password + "\n", encoding="utf-8")
        secret_path.chmod(0o600)
        argv = ["run", "install", "--account", account, "--password-file", str(secret_path), "--apply"]
        if instance:
            argv += ["--instance", instance]
        argv += list(extra)
        return self.ok(argv, **kwargs)


@pytest.fixture
def env(tmp_path: Path) -> Harness:
    base = tmp_path
    root = base / "root"
    ca = base / "approved-ca.pem"
    import certifi

    ca.write_bytes(Path(certifi.where()).read_bytes())
    system = FakeSystem()
    system.host_file(base / "host")
    builder = FakeRuntimeBuilder()
    return Harness(tmp=base, root=root, ca=ca, system=system, builder=builder)
