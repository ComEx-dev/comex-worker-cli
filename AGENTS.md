# AGENTS.md

Documentation-only repository. The product is the design record for `comex-worker-cli`.

## Rules

- Do not add implementation code, tests, packages, lockfiles or deployment configuration here.
- Do not edit source repositories from this repository.
- Treat CLI behavior as design unless it is marked `(V)` from an inspected source or `(V-d)` from a recorded dependency check. Preserve the `(A#)` assumption markers in `docs/design.md`.
- Never write secrets, passwords, tokens, connection strings or host credentials into docs, links or commit messages.
- Keep the repository private; the design names internal hosts and operational details.
- Do not link to files that are untracked or unpublished in other repositories; use the pinned commit links in `docs/design.md`.

## Pre-commit assessment

This repo has no language runtime, package manager, tests or CI. Candidate checks from the project init checklist:

| Candidate | Decision | Reason |
|---|---|---|
| `gitleaks git -v` | Adopt | Docs can leak credentials, connection strings or tokens; require zero findings and never paste raw findings. |
| Knip | Skip | No JavaScript/TypeScript source. |
| `npx jscpd .` | Skip | No source code; repeated prose in a design record may be intentional. |
| `osv-scanner scan source -r .` | Skip | No dependency manifests or lockfiles. |
| Lefthook / hooks | Skip for now | No tools or hooks are installed; ask for explicit confirmation before installing any. |
| Project test suite | Adapt | No test suite exists; verify Markdown links and repository metadata before commit. |

## Pre-commit rules

1. Run `git diff --check`; no whitespace errors.
2. Verify every relative Markdown link resolves to a file in this repository.
3. Run `gitleaks git -v` when available; zero findings; never paste raw findings into chat or docs.
4. Check that every `(V)` claim cites an inspected source and every unverified CLI claim remains marked with its `(A#)` assumption.
5. Do not install tools, hooks or CI without explicit approval.
