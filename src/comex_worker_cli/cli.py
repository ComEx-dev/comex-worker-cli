"""CLI argparse surface, global options, JSON/JSONL contract and dispatch."""

from __future__ import annotations

import argparse
import io
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, TextIO

from .command_catalog import COMMANDS, MUTATING_PATHS, catalog
from .contract import CommandResult, Outcome, build_envelope, encode_record
from .errors import ErrorCode, WorkerError
from .limits import CLI_VERSION, COMMAND_SCHEMA_VERSION, DEFAULT_ROOT, RESULT_SCHEMA_VERSION
from .logging_safe import SecretScrubber, follow_log_records, format_log_human
from .ops_common import OperationContext
from .ops_init_auth import op_auth, op_init
from .ops_run import op_logs, op_run, resolve_log_request
from .ops_runtime import op_runtime_list, op_runtime_prune, op_runtime_rollback, op_secrets_remove
from .ops_status import op_docker, op_doctor, op_export, op_status, op_validate
from .system import System, default_system


class CliParser(argparse.ArgumentParser):
    output_stream: TextIO | None = None

    def _print_message(self, message, file=None) -> None:  # type: ignore[override]
        if message:
            stream = CliParser.output_stream or file or sys.stdout
            try:
                stream.write(message)
            except Exception:
                pass

    def error(self, message: str) -> None:  # noqa: D401
        # Never echo raw user input (could contain secret markers).
        raise WorkerError(ErrorCode.USAGE, "Invalid command syntax or option value. Run worker --help for usage.")


@dataclass
class GlobalOptions:
    root: str = DEFAULT_ROOT
    json_mode: bool = False
    jsonl_mode: bool = False
    no_input: bool = False
    version: bool = False
    plan_only: bool = False


MUTATION_EPILOG = """Examples:
  worker init --instance win-sql-02 --sql-host sql.hecvncomex.com --sql-database Comex --apply
  worker auth --worker-id win-sql-03 --password-file <approved-secret-file> --apply
  worker run --instance win-sql-02 --account "CORP\\svc-conductor-worker" --password-stdin --apply
  worker run status --json
  worker run status --all --policy desired --json
  worker plan run disable --instance win-sql-02
  worker run logs --since 15m --json
  worker doctor --offline --json
  worker commands --json

Global options (accepted anywhere): --root DIR, --json, --jsonl, --no-input, --version, --help
Host-mutating commands require x64 Windows; read-only discovery, diagnostics, plans and logs run on any OS.
Exit codes: 0 success/no-op, 1 operation/readiness failure, 2 usage/local precondition failure.
PowerShell exit-code example: worker run status --json | Out-Host; $code = $LASTEXITCODE; if ($code -ne 0) { exit $code }
Mutating commands require --apply; without it (or with worker plan <mutation>) they return a side-effect-free plan.
"""


def _add_global_parent() -> argparse.ArgumentParser:
    parent = CliParser(add_help=False)
    parent.add_argument("--root", default=DEFAULT_ROOT, help=f"Install/config root (default {DEFAULT_ROOT}).")
    parent.add_argument("--json", action="store_true", help="Emit one JSON object on stdout.")
    parent.add_argument("--jsonl", action="store_true", help="Emit JSON Lines records.")
    parent.add_argument("--no-input", action="store_true", help="Fail closed instead of prompting.")
    parent.add_argument("--version", action="store_true", help="Print CLI version.")
    parent.add_argument("--plan", action="store_true", help="Return a side-effect-free plan for a mutation.")
    return parent


def _add_instance(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    kwargs: dict[str, Any] = {"help": "Named instance slot; omitted selects the default instance."}
    if suppress:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("--instance", **kwargs)


def _add_apply(parser: argparse.ArgumentParser, *, suppress: bool = False) -> None:
    kwargs: dict[str, Any] = {"action": "store_true", "help": "Execute the mutation (default without --apply: side-effect-free plan)."}
    if suppress:
        kwargs["default"] = argparse.SUPPRESS
    parser.add_argument("--apply", **kwargs)


def build_parser() -> CliParser:
    gp = _add_global_parent()
    parser = CliParser(
        prog="worker",
        description="ComEx Conductor OSS worker CLI (Windows service lifecycle, credentials, diagnostics and portable read-only commands).",
        epilog=MUTATION_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[gp],
        add_help=True,
    )
    sub = parser.add_subparsers(dest="command", parser_class=CliParser, metavar="<command>")

    def leaf(name: str, help_text: str, *, aliases: list[str] | None = None) -> CliParser:
        return sub.add_parser(
            name,
            aliases=aliases or [],
            help=help_text,
            description=help_text,
            parents=[_add_global_parent()],
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )

    p_init = leaf("init", "Create/repair one instance, runtime release and generated files.")
    _add_instance(p_init)
    p_init.add_argument("--sql-connection", help="Validated ODBC 18 integrated-auth connection string (no secrets).")
    p_init.add_argument("--sql-host", help="SQL Server FQDN or IPv4 host.")
    p_init.add_argument("--sql-port", type=int, default=1433, help="SQL Server TCP port (default 1433).")
    p_init.add_argument("--sql-database", help="SQL Server database name.")
    p_init.add_argument("--ca-bundle", help="Approved PEM CA bundle path.")
    p_init.add_argument("--network-mode", choices=["system", "explicit", "none"], default="system", help="Approved network forwarding mode.")
    p_init.add_argument("--network-proxy", help="Approved HTTP(S) proxy URL when --network-mode explicit.")
    p_init.add_argument("--force", action="store_true", help="Back up and replace locally modified generated files.")
    _add_apply(p_init)

    p_auth = leaf("auth", "Validate and store one worker credential generation without any authenticated poll.")
    _add_instance(p_auth)
    p_auth.add_argument("--worker-id", help="Worker id (gateway Basic-auth user and Conductor worker id).")
    p_auth.add_argument("--password-stdin", action="store_true", help="Read password from one stdin line.")
    p_auth.add_argument("--password-file", help="Approved secret file reference for the password.")
    _add_apply(p_auth)

    p_run = leaf("run", "Ensure the service is installed and running, or manage a run subcommand.")
    _add_instance(p_run)
    p_run.add_argument("--account", help="Service account DOMAIN\\user or .\\user (gMSA ends with $).")
    p_run.add_argument("--password-stdin", action="store_true", help="Read service-account password from stdin.")
    p_run.add_argument("--account-password-file", "--password-file", dest="account_password_file", help="Approved secret file reference for service-account password.")
    _add_apply(p_run)
    run_sub = p_run.add_subparsers(dest="run_command", parser_class=CliParser, metavar="{install,start,stop,restart,status,disable,enable,logs,uninstall,rotate-account,reset-failures}")

    p_install = run_sub.add_parser("install", help="Register the Windows service only.", description="Register the Windows service only.", parents=[_add_global_parent()])
    _add_instance(p_install, suppress=True)
    p_install.add_argument("--account", help="Service account DOMAIN\\user or .\\user.")
    p_install.add_argument("--password-stdin", action="store_true", help="Read service-account password from stdin.")
    p_install.add_argument("--account-password-file", "--password-file", dest="account_password_file", help="Approved secret file reference.")
    _add_apply(p_install, suppress=True)

    for name, help_text in (
        ("start", "Start the installed service and wait up to 30 s."),
        ("stop", "Stop the service and wait up to 30 s; start type unchanged."),
        ("restart", "Stop then start the installed service."),
        ("disable", "Stop the service then set only its start type to disabled."),
        ("enable", "Restore automatic start without starting."),
        ("uninstall", "Remove only the SCM registration; keep files."),
        ("reset-failures", "Clear repeated-failure block and failure counter."),
    ):
        sp = run_sub.add_parser(name, help=help_text, description=help_text, parents=[_add_global_parent()])
        _add_instance(sp, suppress=True)
        _add_apply(sp, suppress=True)

    p_run_status = run_sub.add_parser("status", help="Report installed/running state and readiness evidence.", description="Report instance/service/readiness status.", parents=[_add_global_parent()])
    _add_instance(p_run_status, suppress=True)
    p_run_status.add_argument("--all", action="store_true", help="Read-only inventory of reserved-prefix services.")
    p_run_status.add_argument("--policy", choices=["strict", "desired"], default="strict", help="Inventory policy (default strict).")
    p_run_status.add_argument("--wait-ready", action="store_true", help="Wait until readiness evidence passes.")
    p_run_status.add_argument("--timeout", type=float, default=30.0, help="Deadline seconds for --wait-ready.")

    p_run_logs = run_sub.add_parser("logs", help="Read bounded sanitized log records; follow supports JSONL streaming.", description="Read bounded sanitized log records.", parents=[_add_global_parent()])
    _add_instance(p_run_logs, suppress=True)
    p_run_logs.add_argument("--lines", type=int, default=50, help="Maximum records (default 50).")
    p_run_logs.add_argument("--since", help="ISO UTC timestamp or relative duration like 5m.")
    p_run_logs.add_argument("--follow", action="store_true", help="Follow rotating log until cancelled (Ctrl+C).")

    p_rotate = run_sub.add_parser("rotate-account", help="Rotate SCM account password or change account separately from gateway credentials.", description="Rotate the SCM service-account password or account.", parents=[_add_global_parent()])
    _add_instance(p_rotate, suppress=True)
    p_rotate.add_argument("--account", help="Service account DOMAIN\\user or .\\user (defaults to configured account).")
    p_rotate.add_argument("--password-stdin", action="store_true", help="Read service-account password from stdin.")
    p_rotate.add_argument("--account-password-file", "--password-file", dest="account_password_file", help="Approved secret file reference.")
    _add_apply(p_rotate, suppress=True)

    p_status = leaf("status", "Alias for worker run status.")
    _add_instance(p_status)
    p_status.add_argument("--all", action="store_true", help="Read-only inventory of reserved-prefix services.")
    p_status.add_argument("--policy", choices=["strict", "desired"], default="strict", help="Inventory policy (default strict).")
    p_status.add_argument("--wait-ready", action="store_true", help="Wait until readiness evidence passes.")
    p_status.add_argument("--timeout", type=float, default=30.0, help="Deadline seconds for --wait-ready.")

    p_validate = leaf("validate", "Offline local validation; makes zero network requests.")
    _add_instance(p_validate)

    p_doctor = leaf("doctor", "Local and anonymous network diagnostics with bounded deadline and sanitized causes.")
    _add_instance(p_doctor)
    p_doctor.add_argument("--offline", action="store_true", help="Local checks only; no network requests.")
    p_doctor.add_argument("--timeout", type=float, default=30.0, help="Total deadline seconds.")

    leaf("docker", "Read-only optional Docker diagnostics (never required by the worker).")

    p_runtime = leaf("runtime", "Versioned shared runtime releases.")
    runtime_sub = p_runtime.add_subparsers(dest="runtime_command", parser_class=CliParser, metavar="{list,rollback,prune}")
    runtime_sub.add_parser("list", help="List recorded runtime releases.", parents=[_add_global_parent()])
    p_rt_rollback = runtime_sub.add_parser("rollback", help="Restore the previous complete generation for one instance.", parents=[_add_global_parent()])
    _add_instance(p_rt_rollback)
    _add_apply(p_rt_rollback)
    p_rt_prune = runtime_sub.add_parser("prune", help="Remove unreferenced runtime releases.", parents=[_add_global_parent()])
    _add_apply(p_rt_prune)

    p_secrets = leaf("secrets", "Targeted secret cleanup.")
    secrets_sub = p_secrets.add_subparsers(dest="secrets_command", parser_class=CliParser, metavar="{remove}")
    p_sec_remove = secrets_sub.add_parser("remove", help="Remove stored credentials for one instance while keeping config.", parents=[_add_global_parent()])
    _add_instance(p_sec_remove)
    _add_apply(p_sec_remove)

    p_export = leaf("export", "Sanitized diagnostic export.")
    _add_instance(p_export)
    p_export.add_argument("--lines", type=int, default=100, help="Maximum sanitized log records (default 100).")
    p_export.add_argument("--output", help="Write the sanitized JSON export to this path atomically.")

    p_rollback = leaf("rollback", "Alias for worker runtime rollback.")
    _add_instance(p_rollback)
    _add_apply(p_rollback)
    leaf("commands", "Print the versioned machine-readable command contract.", aliases=["schema"])
    p_completion = leaf("completion", "Print a shell completion script.")
    p_completion.add_argument("shell", choices=["bash", "zsh", "powershell", "fish"], help="Target shell.")
    leaf("version", "Print CLI version.")
    return parser


def _extract_globals(argv: list[str]) -> tuple[GlobalOptions, list[str]]:
    options = GlobalOptions()
    rest: list[str] = []
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--root":
            if index + 1 >= len(argv):
                raise WorkerError(ErrorCode.USAGE, "--root requires a directory value.")
            options.root = argv[index + 1]
            index += 2
            continue
        if token.startswith("--root="):
            value = token.split("=", 1)[1]
            if not value:
                raise WorkerError(ErrorCode.USAGE, "--root requires a directory value.")
            options.root = value
            index += 1
            continue
        if token == "--json":
            options.json_mode = True
            index += 1
            continue
        if token == "--jsonl":
            options.jsonl_mode = True
            index += 1
            continue
        if token == "--no-input":
            options.no_input = True
            index += 1
            continue
        if token == "--version":
            options.version = True
            index += 1
            continue
        if token == "--plan":
            options.plan_only = True
            index += 1
            continue
        rest.append(token)
        index += 1
    if options.json_mode and options.jsonl_mode:
        raise WorkerError(ErrorCode.USAGE, "Use either --json or --jsonl, not both.")
    return options, rest


def _command_path(ns: argparse.Namespace) -> tuple[str, ...]:
    command = getattr(ns, "command", None)
    if command == "schema":
        command = "commands"
    if command == "run":
        sub = getattr(ns, "run_command", None)
        return ("run", sub) if sub else ("run",)
    if command == "runtime":
        sub = getattr(ns, "runtime_command", None)
        return ("runtime", sub) if sub else ("runtime",)
    if command == "secrets":
        sub = getattr(ns, "secrets_command", None)
        return ("secrets", sub) if sub else ("secrets",)
    return (command or "",)


def _label_for(path: tuple[str, ...], plan_mode: bool) -> str:
    label = " ".join(p for p in path if p)
    return ("plan " + label).strip() if plan_mode else label


def _completion_script(shell: str) -> str:
    commands = sorted({item["path"][0] for item in COMMANDS if len(item["path"]) == 1} | {part for item in COMMANDS for part in item["path"]} | {"plan"})
    cmd_list = " ".join(commands)
    if shell == "bash":
        brace = "{COMP_WORDS[COMP_CWORD]}"
        return (
            "_worker_completions() {\n"
            "  local cur=\"$" + brace + "\"\n"
            "  COMPREPLY=( $(compgen -W \"" + cmd_list + "\" -- \"$cur\") )\n"
            "}\n"
            "complete -F _worker_completions worker comex-worker\n"
        )
    if shell == "zsh":
        return "#compdef worker comex-worker\n_arguments '1:command:(" + cmd_list + ")'\n"
    if shell == "fish":
        return "complete -c worker -f -a \"" + cmd_list + "\"\ncomplete -c comex-worker -f -a \"" + cmd_list + "\"\n"
    if shell == "powershell":
        quoted = ",".join("'" + c + "'" for c in commands)
        return (
            "Register-ArgumentCompleter -Native -CommandName worker,comex-worker -ScriptBlock {\n"
            "    param($wordToComplete, $commandAst, $cursorPosition)\n"
            "    $commands = @(" + quoted + ") | Where-Object { $_ -like \"$wordToComplete*\" }\n"
            "    $commands | ForEach-Object { [System.Management.Automation.CompletionResult]::new($_, $_, 'ParameterValue', $_) }\n"
            "}\n"
        )
    raise WorkerError(ErrorCode.USAGE, "Unsupported completion shell.")


def _emit_error(error: WorkerError, command: str, gopts: GlobalOptions, stdout: TextIO, stderr: TextIO) -> int:
    if gopts.json_mode or gopts.jsonl_mode:
        envelope = build_envelope(command=command, exit_code=error.exit_code, error=error)
        stdout.write(encode_record(envelope))
    else:
        stderr.write(f"error [{error.code.value}]: {error.message}\n")
        stderr.write(f"fix: {error.next_step}\n")
    return error.exit_code


def _emit_result(result: CommandResult, command: str, gopts: GlobalOptions, stdout: TextIO) -> int:
    if gopts.json_mode or gopts.jsonl_mode:
        if gopts.jsonl_mode and command.endswith("run logs") and isinstance(result.data, dict) and isinstance(result.data.get("records"), list):
            for record in result.data["records"]:
                stdout.write(encode_record(record))
            return result.exit_code
        envelope = build_envelope(command=command, exit_code=result.exit_code, result=result)
        stdout.write(encode_record(envelope))
    else:
        if result.human is not None:
            stdout.write(result.human.rstrip() + "\n")
    return result.exit_code


def _handle_logs(
    ctx: OperationContext,
    args: dict[str, Any],
    gopts: GlobalOptions,
    label: str,
    stdout: TextIO,
    stop_event: threading.Event | None,
) -> int:
    request = resolve_log_request(ctx, args)
    if request["follow"] and gopts.json_mode and not gopts.jsonl_mode:
        raise WorkerError(ErrorCode.USAGE, "Streaming requires --jsonl (JSON Lines); --json is for finite results.")
    scrubber = SecretScrubber()
    if not request["follow"]:
        result = op_logs(ctx, args)
        return _emit_result(result, label, gopts, stdout)
    emitted = 0
    reason = "cancelled"
    generator = follow_log_records(
        request["log_path"],
        since=request["since"],
        scrubber=scrubber,
        should_stop=(lambda: stop_event.is_set()) if stop_event is not None else None,
    )
    try:
        for record in generator:
            emitted += 1
            if gopts.jsonl_mode:
                stdout.write(encode_record(record))
                stdout.flush()
            else:
                stdout.write(format_log_human(record) + "\n")
                stdout.flush()
            if stop_event is not None and stop_event.is_set():
                break
    except KeyboardInterrupt:
        reason = "cancelled"
    finally:
        try:
            generator.close()
        except Exception:
            pass
    if gopts.jsonl_mode:
        stdout.write(encode_record({"schema_version": 1, "type": "stream_end", "reason": reason, "records_emitted": emitted}))
        stdout.flush()
    return 0


def run_cli(
    argv: list[str] | None = None,
    *,
    system: System | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
    transport: Any = None,
    release_builder: Any = None,
    sql_adapter: Any = None,
    stop_event: threading.Event | None = None,
    monotonic: Callable[[], float] = time.monotonic,
) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    out = stdout if stdout is not None else sys.stdout
    err = stderr if stderr is not None else sys.stderr
    CliParser.output_stream = out
    pre_json = "--json" in argv
    pre_jsonl = "--jsonl" in argv
    try:
        gopts, rest = _extract_globals(argv)
    except WorkerError as exc:
        return _emit_error(exc, "", GlobalOptions(json_mode=pre_json and not pre_jsonl, jsonl_mode=pre_jsonl), out, err)
    if gopts.json_mode and gopts.jsonl_mode:
        return _emit_error(WorkerError(ErrorCode.USAGE, "Use either --json or --jsonl, not both."), "", gopts, out, err)
    if gopts.version:
        result = CommandResult(
            data={"version": CLI_VERSION, "cli_version": CLI_VERSION, "result_schema_version": RESULT_SCHEMA_VERSION, "command_schema_version": COMMAND_SCHEMA_VERSION},
            human=f"worker {CLI_VERSION}",
        )
        return _emit_result(result, "version", gopts, out)
    plan_mode = bool(rest and rest[0] == "plan") or gopts.plan_only
    if rest and rest[0] == "plan":
        rest = rest[1:]
        if not rest:
            return _emit_error(WorkerError(ErrorCode.USAGE, "worker plan requires a mutating command."), "plan", gopts, out, err)
    parser = build_parser()
    help_output = io.StringIO() if (gopts.json_mode or gopts.jsonl_mode) and any(t in ("--help", "-h") for t in rest) else None
    if help_output is not None:
        CliParser.output_stream = help_output
    try:
        ns = parser.parse_args(rest)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else 0
        if code == 0 and help_output is not None:
            return _emit_result(CommandResult(data={"help": help_output.getvalue()}, human=help_output.getvalue()), "help", gopts, out)
        return code
    except WorkerError as exc:
        return _emit_error(exc, _label_for(("plan",) if plan_mode else ("",), False), gopts, out, err)
    finally:
        CliParser.output_stream = out
    command = getattr(ns, "command", None)
    if not command:
        if gopts.json_mode or gopts.jsonl_mode:
            return _emit_error(WorkerError(ErrorCode.USAGE, "A command is required. Run worker --help for usage."), "", gopts, out, err)
        parser.print_help()
        return 0 if any(t in ("--help", "-h") for t in rest) else 2
    return _run_dispatch(ns, gopts, system, out, err, transport, release_builder, sql_adapter, stop_event, monotonic, plan_mode)


def _run_dispatch(
    ns: argparse.Namespace,
    gopts: GlobalOptions,
    system: System | None,
    out: TextIO,
    err: TextIO,
    transport: Any,
    release_builder: Any,
    sql_adapter: Any,
    stop_event: threading.Event | None,
    monotonic: Callable[[], float],
    plan_mode: bool,
) -> int:
    command = getattr(ns, "command", None)
    if command == "schema":
        command = "commands"
    ns.command = command
    path = _command_path(ns)
    label = _label_for(path, plan_mode)
    try:
        if plan_mode:
            if not path or path not in MUTATING_PATHS:
                raise WorkerError(ErrorCode.USAGE, "worker plan supports only named mutating commands.")
            if getattr(ns, "apply", False):
                raise WorkerError(ErrorCode.USAGE, "Use worker plan without --apply.")
        args = vars(ns).copy()
        ctx = OperationContext(
            system=system or default_system(),
            root=gopts.root,
            instance=getattr(ns, "instance", None),
            no_input=gopts.no_input,
            plan_only=plan_mode,
            apply=bool(getattr(ns, "apply", False)) and not plan_mode,
            transport=transport,
            release_builder=release_builder,
            sql_adapter=sql_adapter,
            monotonic=monotonic,
        )
        if command == "init":
            result = op_init(ctx, args)
        elif command == "auth":
            result = op_auth(ctx, args)
        elif command == "run":
            sub = getattr(ns, "run_command", None)
            if sub == "status":
                result = op_status(ctx, args)
            elif sub == "logs":
                return _handle_logs(ctx, args, gopts, label, out, stop_event)
            else:
                result = op_run(ctx, sub, args)
        elif command == "status":
            result = op_status(ctx, args)
        elif command == "validate":
            result = op_validate(ctx, args)
        elif command == "doctor":
            result = op_doctor(ctx, args)
        elif command == "docker":
            result = op_docker(ctx, args)
        elif command == "export":
            result = op_export(ctx, args)
        elif command == "rollback":
            result = op_runtime_rollback(ctx, args)
        elif command == "runtime":
            sub = getattr(ns, "runtime_command", None)
            if sub == "list":
                result = op_runtime_list(ctx, args)
            elif sub == "rollback":
                result = op_runtime_rollback(ctx, args)
            elif sub == "prune":
                result = op_runtime_prune(ctx, args)
            else:
                raise WorkerError(ErrorCode.USAGE, "runtime requires list, rollback or prune.")
        elif command == "secrets":
            sub = getattr(ns, "secrets_command", None)
            if sub == "remove":
                result = op_secrets_remove(ctx, args)
            else:
                raise WorkerError(ErrorCode.USAGE, "secrets requires remove.")
        elif command == "commands":
            contract = catalog()
            lines = [f"worker {CLI_VERSION} command contract (schema {contract['command_schema_version']})"]
            for item in contract["commands"]:
                mut = "mutates" if item.get("mutates") else "read-only"
                apply_note = " --apply required" if item.get("requires_apply") else ""
                lines.append(f"  {' '.join(item['path']):<26} {mut}{apply_note}  {item['summary']}")
            lines.append("Run: worker commands --json")
            result = CommandResult(data=contract, human="\n".join(lines))
        elif command == "completion":
            shell = getattr(ns, "shell", None)
            script = _completion_script(shell)
            result = CommandResult(data={"shell": shell, "script": script}, human=script.rstrip())
        elif command == "version":
            result = CommandResult(
                data={"version": CLI_VERSION, "cli_version": CLI_VERSION, "result_schema_version": RESULT_SCHEMA_VERSION, "command_schema_version": COMMAND_SCHEMA_VERSION},
                human=f"worker {CLI_VERSION}",
            )
        else:
            raise WorkerError(ErrorCode.USAGE, "Unknown command. Run worker --help for usage.")
        return _emit_result(result, label, gopts, out)
    except WorkerError as exc:
        return _emit_error(exc, label, gopts, out, err)
    except KeyboardInterrupt:
        return _emit_error(WorkerError(ErrorCode.INTERRUPTED, "Operation interrupted before completion."), label, gopts, out, err)
    except BrokenPipeError:
        return 1
    except Exception:
        return _emit_error(WorkerError(ErrorCode.INTERNAL, "Unexpected internal error; no raw details were exposed."), label, gopts, out, err)


def main() -> int:
    if any(arg in ("--json", "--jsonl") for arg in sys.argv[1:]):
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
    return run_cli()


if __name__ == "__main__":
    raise SystemExit(main())
