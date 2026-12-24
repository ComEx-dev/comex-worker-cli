# comex-worker-cli-design

Design record for `comex-worker-cli`, the proposed `worker` CLI that manages ComEx Conductor OSS workers on approved corporate Windows machines.

**Status:** design only — there is no implementation code in this repository. The inspected sources contained no `comex-worker-cli` implementation, so the design document separates verified runtime/platform behavior from proposed CLI behavior.

*Layout assumption: private `ComEx-dev/comex-worker-cli-design` repository on `main` with `README.md`, `AGENTS.md`, and one design document under `docs/`, following the ComEx-dev private-repo and `README.md` + `docs/` layout.*

## Read

- [Design document](docs/design.md) — architecture, components, interfaces, CLI commands, flows, evidence and assumptions.

## Inspection basis

Checked on 2026-12-24:

- Runtime worker, gateway, task definitions and deployment records in `ComEx-dev/comex-infrastructure` at commit `cd7e8db883fd8a5d3deab063d27e80a629ad253f`:
  - [stacks/conductor/worker.py](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/stacks/conductor/worker.py)
  - [stacks/conductor/edge.conf](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/stacks/conductor/edge.conf)
  - [stacks/conductor/taskdefs.json](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/stacks/conductor/taskdefs.json)
  - [stacks/conductor/workflow.json](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/stacks/conductor/workflow.json)
  - [docs/guildes/conductor-deployment.md](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/docs/guildes/conductor-deployment.md)
  - [docs/guildes/conductor-worker-connectivity.md](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/docs/guildes/conductor-worker-connectivity.md)
  - [docs/guildes/conductor-confirm-workers.md](https://github.com/ComEx-dev/comex-infrastructure/blob/cd7e8db883fd8a5d3deab063d27e80a629ad253f/docs/guildes/conductor-confirm-workers.md)
- Existing working-tree design proposal `docs/design/worker-cli.md` in the `comex-infrastructure` working copy (untracked at the inspected commit).
- No `comex-worker-cli` code or repository was found in the workspace, checked GitHub repositories, or reachable hosts.

## Files

- [`README.md`](README.md) — this file
- [`AGENTS.md`](AGENTS.md) — repository rules and docs-only pre-commit checks
- [`docs/design.md`](docs/design.md) — design document
