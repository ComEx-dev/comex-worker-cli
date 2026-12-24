"""Bundled hardened worker entry point (copied into each instance)."""

import os
import sys
from pathlib import Path

_site = os.environ.get("COMEX_WORKER_SITE_DIR")
if _site and Path(_site).is_dir():
    sys.path.insert(0, _site)

from comex_worker_cli.runtime_worker import main

if __name__ == "__main__":
    raise SystemExit(main())
