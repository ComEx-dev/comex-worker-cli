#!/usr/bin/env python3
"""Guided staging acceptance harness for shared-queue semantics (W23).

Uses the control gateway (8083) to start comex_sql_check workflows and inspect
the completing worker IDs. Never uses production credentials; requires an
isolated staging queue or approved window.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from datetime import datetime, timezone
from typing import Any

import httpx


def _utc() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _client(base: str, user: str, password: str, ca: str | None, timeout: float = 15.0) -> httpx.Client:
    return httpx.Client(
        base_url=base.rstrip("/"),
        auth=(user, password),
        verify=ca if ca else True,
        timeout=httpx.Timeout(timeout, connect=5.0),
        trust_env=False,
        follow_redirects=False,
    )


def start_workflow(client: httpx.Client, request_id: str) -> str:
    reply = client.post(
        "/api/workflow/comex_sql_check",
        params={"version": 1, "correlationId": request_id},
        json={"request_id": request_id},
    )
    reply.raise_for_status()
    workflow_id = str(uuid.UUID(reply.text.strip()))
    return workflow_id


def summarize_workflow(payload: dict[str, Any], request_id: str) -> dict[str, Any]:
    tasks = payload.get("tasks") or []
    worker_ids: list[str] = []
    request_ids: list[str] = []
    for task in tasks:
        if not isinstance(task, dict):
            continue
        worker = task.get("workerId") or task.get("worker_id")
        if isinstance(worker, str) and worker and worker not in worker_ids:
            worker_ids.append(worker)
        data = task.get("inputData") or task.get("input_data") or {}
        if isinstance(data, dict) and data.get("request_id"):
            request_ids.append(str(data["request_id"]))
    output = payload.get("output") or {}
    return {
        "status": payload.get("status"),
        "worker_ids": worker_ids,
        "task_request_ids": request_ids,
        "output": output,
        "completed_worker": worker_ids[-1] if worker_ids else None,
    }


def wait_workflow(client: httpx.Client, workflow_id: str, request_id: str, deadline_seconds: float) -> dict[str, Any]:
    deadline = time.monotonic() + deadline_seconds
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        reply = client.get(f"/api/workflow/{workflow_id}", params={"includeTasks": "true"})
        if reply.status_code in (429, 502, 503, 504):
            time.sleep(5)
            continue
        reply.raise_for_status()
        payload = reply.json()
        last = summarize_workflow(payload, request_id)
        if last["status"] == "COMPLETED":
            return last
        if last["status"] not in {"RUNNING", "PAUSED"}:
            raise SystemExit(f"workflow {workflow_id} ended with {last['status']}")
        time.sleep(2)
    raise SystemExit(f"workflow {workflow_id} did not finish before deadline")


def run_once(client: httpx.Client, deadline_seconds: float) -> tuple[dict[str, Any], dict[str, Any]]:
    request_id = str(uuid.uuid4())
    started = time.monotonic()
    workflow_id = start_workflow(client, request_id)
    result = wait_workflow(client, workflow_id, request_id, deadline_seconds)
    elapsed = round(time.monotonic() - started, 3)
    output = result.get("output") or {}
    if output.get("request_id") != request_id or output.get("sql_ok") is not True:
        raise SystemExit("workflow completed without valid request_id/sql_ok output")
    evidence = {
        "request_id": request_id,
        "workflow_id": workflow_id,
        "started_utc": _utc(),
        "elapsed_seconds": elapsed,
        "completed_worker": result.get("completed_worker"),
        "worker_ids": result.get("worker_ids", []),
        "request_ids": result.get("task_request_ids", []),
    }
    return evidence, result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Guided staging acceptance test for shared-queue worker takeover.")
    parser.add_argument("--control-url", default=os.environ.get("COMEX_STAGING_CONTROL_URL", ""))
    parser.add_argument("--user", default=os.environ.get("COMEX_STAGING_DAGSTER_USER", "dagster"))
    parser.add_argument("--password", default=os.environ.get("COMEX_STAGING_DAGSTER_PASSWORD", ""))
    parser.add_argument("--ca", default=os.environ.get("COMEX_STAGING_CA") or None)
    parser.add_argument("--mode", choices=["run", "batch", "guided-takeover"], default="run")
    parser.add_argument("--expect-worker", default="")
    parser.add_argument("--forbid-worker", default="")
    parser.add_argument("--count", type=int, default=2)
    parser.add_argument("--deadline", type=float, default=360.0)
    args = parser.parse_args(argv)
    if not args.control_url or not args.password:
        print("COMEX_STAGING_CONTROL_URL and COMEX_STAGING_DAGSTER_PASSWORD are required", file=sys.stderr)
        return 2
    records: list[dict[str, Any]] = []
    with _client(args.control_url, args.user, args.password, args.ca) as client:
        if args.mode == "run":
            evidence, _ = run_once(client, args.deadline)
            if args.expect_worker and args.expect_worker not in evidence["worker_ids"]:
                raise SystemExit(f"expected worker {args.expect_worker} did not complete; observed {evidence['worker_ids']}")
            if args.forbid_worker and args.forbid_worker in evidence["worker_ids"]:
                raise SystemExit(f"forbidden worker {args.forbid_worker} completed a task")
            records.append(evidence)
        elif args.mode == "batch":
            for _ in range(max(1, args.count)):
                evidence, _ = run_once(client, args.deadline)
                records.append(evidence)
        else:
            if not args.forbid_worker:
                raise SystemExit("guided-takeover requires --forbid-worker (the worker to disable)")
            input(f"Disable/stop worker {args.forbid_worker} now, confirm the queue is isolated, then press Enter...")
            evidence, _ = run_once(client, args.deadline)
            if args.forbid_worker in evidence["worker_ids"]:
                raise SystemExit("disabled worker still completed a task")
            records.append(evidence)
            if args.expect_worker:
                input(f"Re-enable worker {args.expect_worker}, start it, then press Enter...")
                evidence2, _ = run_once(client, args.deadline)
                if args.expect_worker not in evidence2["worker_ids"]:
                    raise SystemExit(f"peer completion does not certify {args.expect_worker}; observed {evidence2['worker_ids']}")
                records.append(evidence2)
    print(json.dumps({"schema": 1, "mode": args.mode, "utc": _utc(), "records": records}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
