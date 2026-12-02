# Vercel Sandbox POC

Minimal, working base for the [Vercel Sandbox](https://vercel.com/docs/sandbox) Python SDK,
built up one stage at a time: foundation, execution engine, dataset ingestion.

## What is set up

| Item | Status |
| --- | --- |
| Git repository (`main` branch) | ✅ `.gitignore` keeps `.venv/`, `.env*`, `.vercel/` out of git |
| Python env (`uv`, 3.12) | ✅ `.venv/` with `vercel-sandbox 1.2.0`, `python-dotenv`, `pytest` |
| Auth scaffolding | ✅ `sandbox_poc.settings` loads `.env.local`, validates credentials |
| SDK verification | ✅ `sandbox-poc-verify` (offline) / `--online` (live API call) |
| Sandbox create + terminate test | ✅ `sandbox-poc-smoke` |
| Python execution engine | ✅ `sandbox-poc-exec` — uploads, runs, captures streams, enforces limits, returns artifacts |
| Dataset ingestion | ✅ `sandbox-poc-ingest` — validates, profiles, builds a data-free schema, verifies CSV transfer |

```
sandbox_poc/settings.py   .env.local loading, OIDC vs access-token detection
sandbox_poc/verify.py     installation + credential checks
sandbox_poc/smoke.py      create → run commands → read/write files → destroy
sandbox_poc/execution.py  execution engine + sandbox-poc-exec CLI
sandbox_poc/ingestion.py  CSV validation, profiling, transfer check
examples/                 demo scripts and sample CSVs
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

## 6. Ingest a CSV (stage 3: dataset ingestion)

```powershell
uv run sandbox-poc-ingest examples/sales.csv --json artifacts/profile.json
uv run sandbox-poc-ingest examples/sales.csv --verify-transfer
```

```
dataset : sales.csv
size    : 181 bytes
sha256  : 01c7be04...
format  : utf-8, delimiter ',', 6 rows x 5 columns
columns :
  region              text      nulls=0     unique=3  top=EMEA(3), APAC(2), AMER(1)
  units               integer   nulls=1     unique=5  min=2 max=10 mean=5.600 median=5.000
  revenue             float     nulls=1     unique=5  min=41.99 max=120.5 mean=85.366 median=84.350
  reviewed            boolean   nulls=1     unique=2
sample  :
  region=EMEA, product=Widget, units=10, revenue=120.50, reviewed=true
notes   :
  - units: 1 missing value(s)
```

Validation rules (all enforced before anything reaches a sandbox):

| Rule | Default |
| --- | --- |
| size | 10 MB (`--max-mb`) |
| extension | must end in `.csv` |
| filename | flattened to a basename, unsafe characters replaced |
| encoding | UTF-8 (BOM stripped) or Windows-1252 fallback |
| delimiter | auto-detected among `, ; tab |` |
| header | required, non-empty names, no duplicates |
| rows | every row must match the header width |
| binary | NUL bytes rejected |

Profiling: per-column type (`integer`, `float`, `boolean`, `date`, `text`, `empty`),
null count, distinct count (capped at 5,000), numeric min/max/mean/median/stdev,
top values for text, plus the first 5 rows and a sha256 of the exact bytes. All
rows are counted; statistics use the first 50,000.

`--verify-transfer` uploads the dataset to a throwaway sandbox and compares size
and sha256 there, proving the bytes survive the transfer unchanged.

### Schema for the LLM (never the data)

`dataset.schema()` is the only dataset description that should reach an LLM:

```json
{
  "name": "sales.csv",
  "rows": 6,
  "columns": [
    {"name": "region", "type": "string", "nullable": false, "distinct": 3},
    {"name": "units", "type": "integer", "nullable": true, "distinct": 5}
  ],
  "delimiter": ",",
  "encoding": "utf-8"
}
```

No sample rows, no category values, no aggregates. `--schema-out` writes it, and
`--include-stats` adds numeric min/max/mean/median/stdev only when the dataset is
known to be non-sensitive.

A user-supplied schema is authoritative and is validated against the real header:

```json
{"columns": [{"name": "units", "type": "integer", "nullable": true}]}
```

```powershell
uv run sandbox-poc-ingest examples/sales.csv --schema my_schema.json --schema-out artifacts/schema.json
```

Types are `string`, `integer`, `number`, `boolean`, `date` (aliases `int`, `float`,
`bool`, `text` accepted). Missing, unknown, or duplicate columns are rejected;
type mismatches produce a warning, not a failure.

Library use:

```python
from sandbox_poc.ingestion import ingest_csv
from sandbox_poc.execution import run_python

dataset = ingest_csv("sales.csv", raw_bytes)
prompt_payload = dataset.schema()                     # safe to send to the LLM
result = await run_python(script, inputs=dataset.as_inputs())
```

Never send `dataset.profile.to_dict()` to an LLM — it contains sample rows and
categorical values.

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
