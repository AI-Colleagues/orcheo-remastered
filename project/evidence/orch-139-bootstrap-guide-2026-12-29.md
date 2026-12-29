# ORCH-139 bootstrap provisioning guide

The operator guide now provisions the root-owned bootstrap at
`/opt/orcheo-bootstrap` from an independently reviewed full commit SHA.
It describes dedicated read-only GitHub SSH authentication for root,
ownership checks, and a separate unprivileged deployment checkout.
The application release follows `origin/main`, which is fetched again by
the helper during installation and upgrades.

## Verification

- Both new Bash blocks passed `bash -n` after extraction from the guide.
- A static check confirmed the documented bootstrap path matches
  `BOOTSTRAP` in `src/orcheo/deploy.py`.
- `PYTHONPATH="$PWD/src" python -m pytest -q tests/test_deploy.py` using
  the existing Python 3.12 project environment passed 41 tests.
- `git diff --check` passed.

An offline `uv run --locked --offline` attempt could not populate a new
worktree environment because the Playwright wheel was absent from the
cache. The targeted tests used the existing project environment instead.
The guide's commands were syntax-checked only. No Ubuntu host, private
GitHub credential, production service, or deployment was accessed.
