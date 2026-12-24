from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = [
    pytest.mark.staging,
    pytest.mark.skipif(
        not os.environ.get("COMEX_STAGING_CONTROL_URL") or not os.environ.get("COMEX_STAGING_DAGSTER_PASSWORD"),
        reason="requires real staging control endpoint credentials (isolated staging queue only)",
    ),
]


def test_shared_queue_single_worker_completion():
    script = Path(__file__).resolve().parents[2] / "scripts" / "staging_queue_acceptance.py"
    worker = os.environ.get("COMEX_STAGING_WORKER_ID", "")
    args = [sys.executable, str(script), "--mode", "run"]
    if worker:
        args += ["--expect-worker", worker]
    result = subprocess.run(args, capture_output=True, text=True, timeout=600, check=False)
    assert result.returncode == 0, result.stderr[-1000:]
    assert '"completed_worker"' in result.stdout
    assert '"request_id"' in result.stdout
    assert "COMEX_STAGING_DAGSTER_PASSWORD" not in result.stdout
