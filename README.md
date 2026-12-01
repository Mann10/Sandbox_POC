# Vercel Sandbox POC — Stage 1: foundation

Minimal, working base for the [Vercel Sandbox](https://vercel.com/docs/sandbox) Python SDK.
Everything here is local except the final API calls; no application code yet.

## What is set up

| Item | Status |
| --- | --- |
| Git repository (`main` branch) | ✅ `.gitignore` keeps `.venv/`, `.env*`, `.vercel/` out of git |
| Python env (`uv`, 3.12) | ✅ `.venv/` with `vercel-sandbox 1.2.0`, `python-dotenv`, `pytest` |
| Auth scaffolding | ✅ `sandbox_poc.settings` loads `.env.local`, validates credentials |
| SDK verification | ✅ `sandbox-poc-verify` (offline) / `--online` (live API call) |
| Sandbox create + terminate test | ✅ `sandbox-poc-smoke` |
| Python execution engine | ✅ `sandbox-poc-exec` — uploads, runs, captures streams, enforces limits, returns artifacts |

```
sandbox_poc/settings.py   .env.local loading, OIDC vs access-token detection
sandbox_poc/verify.py     installation + credential checks
sandbox_poc/smoke.py      create → run commands → read/write files → destroy
sandbox_poc/execution.py  execution engine + sandbox-poc-exec CLI
examples/                 demo script and CSV for the engine
tests/                    offline unit tests
```

## 1. One-time Vercel authentication (the only interactive part)

The Sandbox SDK needs a token that belongs to a Vercel **project**. A project just
has to exist — it does not need any deployments.

```powershell
npx vercel@latest login      # opens the browser, saves CLI credentials
npx vercel@latest link       # choose "Create a new project" → accept the name
npx vercel@latest env pull   # writes .env.local with VERCEL_OIDC_TOKEN
```

`vercel env pull` creates a **development OIDC token that expires after ~12 hours**.
If auth suddenly fails, run `npx vercel@latest env pull` again. Nothing secret is
committed: `.env.local`, `.env.*` and `.vercel/` are gitignored.

> Alternative for CI / non-Vercel hosts: create an access token at
> <https://vercel.com/account/tokens> and set `VERCEL_TOKEN`, `VERCEL_TEAM_ID`,
> `VERCEL_PROJECT_ID` (see `.env.example`).

## 2. Install / refresh the environment

```powershell
uv sync
```

`uv` creates `.venv` and installs the project in editable mode. You do not need
to activate the venv; prefix commands with `uv run`.

## 3. Verify the SDK installation (no network)

```powershell
uv run sandbox-poc-verify
```

Expected:

```
Vercel Sandbox POC - installation check

[ok]   Python >= 3.11: 3.12.6
[ok]   SDK import: vercel-sandbox 1.2.0
[ok]   Support libraries: python-dotenv 1.2.4, anyio 4.16.0, pydantic 2.14.4
[ok]   Environment file: .env.local
[ok]   Auth mode: oidc: project prj_..., team team_...
[ok]   Credential resolution: team team_..., project prj_..., token <redacted>

All checks passed.
```

Then the live check — this proves the token, team and project actually work:

```powershell
uv run sandbox-poc-verify --online
```

## 4. Create and terminate a test sandbox

```powershell
uv run sandbox-poc-smoke
```

What it does:

1. Creates a **non-persistent** sandbox named `poc-<random>` (5-minute runtime cap).
2. Runs `uname`, `/etc/os-release`, `python3 --version`, `id -un`, `pwd`.
3. Writes `hello-from-poc.txt` over the file API, then `cat`s it from inside.
4. **Destroys** the sandbox and its orphan snapshots in a `finally` block.

Expected tail:

```
--- cleanup ---
destroyed sandbox poc-1a2b3c
elapsed: 12.3s
```

### Optional: inspect before deleting

```powershell
uv run sandbox-poc-smoke --keep --name poc-manual
npx sandbox@latest connect poc-manual     # interactive shell inside the VM
npx sandbox@latest exec poc-manual -- uname -a
npx sandbox@latest remove poc-manual      # then delete it
```

### Confirm nothing is left running

```powershell
npx sandbox@latest list --all --name-prefix poc-
```

An empty list (or only sandboxes you intentionally kept) means cleanup worked.

## 5. Execute a Python script (stage 2: execution engine)

```powershell
uv run sandbox-poc-exec examples/demo.py --input examples/values.csv --out artifacts
```

```
rows: 5
mean: 14.000
wrote /vercel/output/summary.json
sandbox : exec-221298
exit    : 0
duration: 0.36s
artifacts: 1 file(s) -> artifacts
```

The contract later stages build on:

| Item | Value |
| --- | --- |
| working dir | `/vercel/work` |
| script | uploaded as `script.py`, run with `python3 script.py` |
| inputs | `--input FILE` → uploaded by basename into the work dir |
| artifacts | files under `/vercel/output`, returned as bytes and written to `--out` |
| network | denied by default; `--allow-network` opts in |
| resources | `--vcpus` × 2048 MB, non-persistent, destroyed after every run |
| timeouts | `--timeout` seconds enforced server-side (`kill_after`) plus a client backstop |

Library use:

```python
from sandbox_poc.execution import ExecutionLimits, run_python

result = await run_python(
    "print('hi')",
    inputs={"data.csv": b"a,b\n1,2\n"},
    limits=ExecutionLimits(timeout_seconds=30),
)
if result.ok:
    print(result.stdout, list(result.artifacts))
```

Failure behaviour: a failing script returns `exit_code != 0` with its stderr; a
timeout sets `timed_out=True` and `exit_code=124` and skips artifacts;
infrastructure problems (auth, transfer, API) raise `ExecutionError`.

## Tests and lint-ish checks

```powershell
uv run pytest
uv run python -m compileall -q sandbox_poc
```

## Troubleshooting

| Symptom | Fix |
| --- | --- |
| `Could not resolve Vercel credentials` | Run the three commands in section 1. |
| `401` / `403` / `Unauthorized` | Token expired (12 h) → `npx vercel@latest env pull`. |
| Sandbox created in the wrong project | `vercel link` again, then `env pull`; an OIDC token is bound to the linked project. |
| `vercel` not found | Use `npx vercel@latest ...`; no global install needed. |
| `sandbox` not found | Use `npx sandbox@latest ...`. |
| Node missing/too old | The CLI needs Node 22+; the Python SDK itself does not. |
| Sandbox stops after ~5 min | Default session limit; `smoke.py` sets `execution_time_limit=5m`, raise it if needed. |
| Wrong region | Defaults to the project's sandbox region or `iad1`; pass `region=` to `create_sandbox`. |

## Cost / safety notes

- Each sandbox is an isolated Linux microVM billed by runtime (default 2 vCPU / 4 GB).
  The smoke test runs for seconds and is non-persistent, so it leaves no snapshot storage.
- `--keep` sandboxes keep running until their timeout or `sandbox remove`.
- Avoid printing `VERCEL_TOKEN` / `VERCEL_OIDC_TOKEN`; the helpers redact it on purpose.

## Ready for the next stage

Everything after this is additive: add a module under `sandbox_poc/`, a
`sandbox-poc-*` script in `pyproject.toml`, and reuse `load_env()` +
`resolve_credentials()` for auth.
