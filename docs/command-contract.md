# Machine-readable command contract

Version: schema_version = 1, command_schema_version = 1. Source of truth: src/comex_worker_cli/contract.py, errors.py, command_catalog.py. Tested by tests/test_contract_config_sql.py and tests/test_cli_contract_agent.py.

## Global options

HTTP-free commands accept these anywhere in argv (pre-scanned before argparse): --root DIR, --json, --jsonl, --no-input, --version, --help. --json and --jsonl are mutually exclusive. --json output is exactly one UTF-8 JSON object followed by one newline, including errors; stderr is not used for machine errors. --jsonl emits one independently parseable JSON record per line; logs streaming uses it, and run logs --follow requires --jsonl (not --json).

`--root` defaults to `C:\ComEx\ConductorWorker` on Windows and `~/.comex/ConductorWorker` on Linux/macOS. Read-only discovery, validation, diagnostics, Docker checks, logs, exports and plans run on non-Windows hosts; host-mutating commands require x64 Windows and return `E_NOT_WINDOWS`.

## Envelope

    {
      "schema_version": 1,
      "cli_version": "0.1.0",
      "command": "run status",
      "ok": true,
      "outcome": "success",
      "exit_code": 0,
      "data": {},
      "error": null,
      "warnings": [],
      "meta": {"utc": "...Z", "started_utc": "...Z"}
    }

Outcomes: success, no_change, plan, failed, denied, invalid, partial, timeout, cancelled. ok is true only when there is no error and exit code is 0. Non-error readiness failures (for example run status when stopped, or validate failures) are still one JSON object with error: null and a non-zero exit code. plan commands always make no writes, network requests, installs or service changes.

Errors use {code, message, owner, retryable, next_step, details}. Codes are stable E_* values in errors.py with fixed exit class, owner, retryability and guidance; unexpected internals map to E_INTERNAL without raw exception text. Error text never echoes raw argv values, secrets, HTTP headers/bodies or SQL/driver text.

## Exit codes

- 0: success or no-op (including plan, no_change, streaming stream_end).
- 1: operation/readiness check failed (preflight/network classes, service start/stop/readiness timeout, doctor failures, internal).
- 2: usage or local precondition (invalid syntax/options, not Windows x64, unsupported Python, not elevated for apply, missing ODBC 18/CA, uninitialized instance, config/schema/drift errors, missing credential, service not installed/disabled).

## PowerShell exit-code example

    worker run status --json | Out-Host
    $code = $LASTEXITCODE
    if ($code -ne 0) { exit $code }

## Streaming (JSON Lines)

worker run logs --follow --jsonl emits one sanitized JSON object per log record, then on cancellation/SIGINT emits {"schema_version":1,"type":"stream_end","reason":"cancelled","records_emitted":N} and exits 0. Finite run logs --jsonl emits one record per line without an envelope. Every line is UTF-8 and independently parseable.

## Discovery

worker commands --json returns global options, command paths, mutating/apply/elevation flags, option metadata, examples, exit codes, result schema, error fields, security defaults and fixture commands. worker completion bash|zsh|powershell|fish emits completions. worker --version and --version --json are stable; python -m comex_worker_cli is the module entry point; console scripts are worker and unique alias comex-worker.

Machine-readable help uses the normal result envelope: `worker --help --json` and nested help return their text in `data.help`. JSON and JSONL output use UTF-8 even when redirected on Windows.
