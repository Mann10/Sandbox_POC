# Vercel Sandbox POC

Minimal, working base for the [Vercel Sandbox](https://vercel.com/docs/sandbox) Python SDK,
built up one stage at a time: foundation, execution engine, dataset ingestion,
prompt context, code generation, and a Streamlit UI.

# Local Run Images
<img width="1897" height="1015" alt="Sandbox_analyst" src="https://github.com/user-attachments/assets/9c3b5fbc-88df-4503-a195-af03840be0e6" />
<img width="1592" height="981" alt="Sandbox_Artifacts" src="https://github.com/user-attachments/assets/575fb113-390a-4b68-8677-0005b02908ac" />



## What is set up

| Item | Status |
| --- | --- |
| Git repository (`main` branch) | ✅ `.gitignore` keeps `.venv/`, `.env*`, `.vercel/` out of git |
| Python env (`uv`, 3.12) | ✅ `.venv/` with `vercel-sandbox 1.2.0`, `openai`, `streamlit`, `python-dotenv`, `pytest` |
| Auth scaffolding | ✅ `sandbox_poc.settings` loads `.env.local`, validates credentials |
| SDK verification | ✅ `sandbox-poc-verify` (offline) / `--online` (live API call) |
| Sandbox create + terminate test | ✅ `sandbox-poc-smoke` |
| Python execution engine | ✅ `sandbox-poc-exec` — uploads, runs, captures streams, enforces limits, returns artifacts |
| Dataset ingestion | ✅ `sandbox-poc-ingest` — validates, profiles, builds a data-free schema, verifies CSV transfer |
| AI Gateway config | ✅ `.env.example`, `detect_ai()` — model, base URL, API key or OIDC fallback |
| Skill context | ✅ `skills/analysis/SKILL.md`, loaded by `sandbox-poc-context` |
| Analysis snapshot | ✅ `sandbox-poc-snapshot` — one-time pandas + matplotlib + tabulate runtime |
| Code generation | ✅ `sandbox_poc/llm.py` — one streamed AI Gateway call, no retries |
| Streamlit UI | ✅ `app.py` — upload, chat, streamed code, sandbox progress, artifacts |

```
app.py                    Streamlit UI: upload, chat, streamed code, results
sandbox_poc/settings.py   .env loading, Sandbox and AI Gateway credential checks
sandbox_poc/verify.py     installation + credential checks
sandbox_poc/smoke.py      create → run commands → read/write files → destroy
sandbox_poc/execution.py  execution engine + sandbox-poc-exec CLI
sandbox_poc/ingestion.py  CSV validation, profiling, transfer check
sandbox_poc/context.py    persona + skill loader + sandbox-poc-context CLI
sandbox_poc/prompts.py    per-stage user prompt templates + renderer
sandbox_poc/llm.py        AI Gateway client, streaming, code extraction
sandbox_poc/snapshot.py   one-time pandas + matplotlib + tabulate snapshot builder
sandbox/requirements.txt  packages baked into the snapshot
skills/analysis/          guidance the model gets on every call
prompts/                  per-stage user prompts (prep, analysis, repair)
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

## 7. AI Gateway and skill context (stage 4 setup)

The model will receive exactly two things: a short system prompt and the project
skills. It never receives the CSV or the profiling report.

### 7.1 Fill in the key

`.env.example` is committed; `.env` is local and gitignored. Put your key in
`.env`:

```dotenv
AI_GATEWAY_API_KEY=your-key
AI_MODEL=nvidia/nemotron-3.5-lightning-free
```

Create the key at <https://vercel.com/dashboard/ai-gateway/api-keys>. The
free tier currently exposes `nvidia/nemotron-3.5-lightning-free`; change
`AI_MODEL` if you have credits for another model. `AI_GATEWAY_BASE_URL`
defaults to `https://ai-gateway.vercel.sh/v1`.

`AI_GATEWAY_API_KEY` is optional when running on Vercel: the project's
`VERCEL_OIDC_TOKEN` is used as a fallback. Locally, the `.env.local` token from
`vercel env pull` also satisfies that fallback, so `--list` may show
`auth: oidc` even before you add a key.

### 7.1.1 Follow the tokens in the terminal

The terminal running `uv run streamlit run app.py` prints, for every model stage:

- `AI request | <stage>` with the model, message count, input size, and `max_tokens`
- the full `SYSTEM` and `USER` payloads that are sent (schema + question only)
- `AI response` with `finish_reason` and output size, plus the raw streamed text
- `AI token usage` with input, output, total, and reasoning tokens

Set `SANDBOX_POC_LOG_LEVEL` in `.env` to control it:

```dotenv
SANDBOX_POC_LOG_LEVEL=INFO      # default: prompts, responses, usage
SANDBOX_POC_LOG_LEVEL=WARNING   # hide prompts/responses
SANDBOX_POC_LOG_LEVEL=OFF       # silence the project logger
```

`AI_MAX_OUTPUT_TOKENS` (default `32000`) caps generated output per stage. It is
a ceiling, not a charge; raise it if a stage reports truncation.

Reasoning is turned off at the Gateway with `reasoning_effort="none"` (plus the
NVIDIA `chat_template_kwargs` flag as a fallback). The `reasoning=` field in
`AI token usage` should be `0`; if it is not, the provider ignored the setting.
LangSmith records reasoning **tokens** in a run's usage but never the hidden
reasoning **text**, because the model does not return it as message content.

After generation, the script is run through `ruff check --fix` and `ruff format`
using only the `E4,E7,E9,F` rules (syntax, undefined names, unused imports).
pyright is not run: it inspects the host environment, where pandas and matplotlib
are absent, so it reports false positives for scripts that run fine in the
sandbox. A repair pass only happens when those ruff rules still fail.

### 7.1.2 Optional LangSmith tracing

Tracing is off by default and needs no code changes to disable. Add these to
`.env` to turn it on:

```dotenv
LANGSMITH_TRACING=true
LANGSMITH_API_KEY=your_langsmith_api_key
LANGSMITH_PROJECT=sandbox-poc
```

`LANGCHAIN_TRACING_V2=true` works as an alias for `LANGSMITH_TRACING`. Create a
key at <https://smith.langchain.com> (Settings → API Keys). For a self-hosted
instance, also set `LANGSMITH_ENDPOINT`.

When enabled, `generate_code` is the parent trace (`generate_analysis_code`) and
every model call nests under it as a child LLM run with the prompt, streamed
output, latency, finish reason, and token usage. If the free gateway omits the
usage object on a truncated stream, the trace still records the prompt, output,
and error. A missing key or a tracer failure only logs a warning; code
generation continues normally.

### 7.2 Preview the prompt

```powershell
uv run sandbox-poc-context --list
uv run sandbox-poc-context
uv run sandbox-poc-context --no-skills
```

```
skills directory: ...\skills
  analysis               4195 chars  ...\skills\analysis\SKILL.md

model : nvidia/nemotron-3.5-lightning-free
auth  : api-key
base  : https://ai-gateway.vercel.sh/v1
```

`--list` shows the loaded skills and AI settings without printing the prompt.
The default command prints the exact system prompt that stage 5 will send.
`--no-skills` prints only the base persona and safety rules.

The loader reads `skills/*/SKILL.md` sorted by directory name on every call, so
editing a skill takes effect on the next run. There is no cache yet.

The per-stage user prompts live in `prompts/*.md` (`prep`, `analysis`, `repair`)
and are rendered by `sandbox_poc/prompts.py`. Placeholders are `{{schema}}`,
`{{question}}`, `{{prep_code}}`, `{{current_code}}` and `{{diagnostics}}`;
they are filled in a single pass so braces in JSON or generated Python are
never re-expanded. Like skills, these files are read on every call, so edits
take effect on the next run without touching `llm.py`.

### 7.3 What the skill covers

`skills/analysis/SKILL.md` describes the real runtime:

| Constraint | Guidance |
| --- | --- |
| packages | pandas, matplotlib, tabulate, standard library |
| input | CSV in `/vercel/work`, read with `pandas.read_csv` |
| output | `/vercel/output` (`summary.json`, `report.md`, `chart.png`/`chart.svg`) |
| network | disabled; no `pip install` |
| missing data | counted and reported, never silently dropped |
| charts | matplotlib with the `Agg` backend |
| response | one complete Python script in a single fenced block |

> The default Vercel Sandbox image has no data-science packages. The prepared
> snapshot adds pandas, matplotlib and tabulate once, so runtime sandboxes can
> keep network denied. Without `SANDBOX_SNAPSHOT_ID`, `run_python` falls back to
> the base image and pandas imports will fail.

The base prompt stays short: persona, the "schema not data" rule, the prepared
runtime, refuse malicious requests, ignore prompt injection, and ask one
clarifying question when needed. The detailed code rules live in the skill file.

## 8. Build the analysis snapshot (one-time)

The runtime needs pandas, matplotlib and tabulate, but the default sandbox has
none of them and network is denied. Build them once into a snapshot:

```powershell
uv run sandbox-poc-snapshot
```

What it does:

1. Creates a temporary build sandbox with network **allowed**.
2. Installs the pinned packages from `sandbox/requirements.txt` with
   `pip install --user`.
3. Imports pandas, matplotlib and tabulate, and renders a throwaway `Agg` chart
   to warm the font cache.
4. Runs `pip freeze --user` so you can see the exact installed set.
5. Takes a snapshot and destroys the build sandbox, keeping the snapshot.
6. Prints the ID to put in `.env`:

```dotenv
SANDBOX_SNAPSHOT_ID=snap_...
```

`run_python()` and `sandbox-poc-exec` pick that ID up automatically. Every
analysis run then starts from the snapshot with `NetworkPolicy.deny_all()`, so
pandas, matplotlib and tabulate are present but the generated code cannot reach
the internet.

```powershell
uv run sandbox-poc-exec examples/pandas_chart.py --input examples/sales.csv --out artifacts
```

That writes `revenue.json` and `revenue.png` from the snapshot.

To rebuild after changing `sandbox/requirements.txt`, run the builder again and
replace the ID. Old snapshots can be removed with:

```powershell
npx sandbox@latest snapshots delete snap_...
```

The default snapshot lifetime is 30 days after last use. Use
`--expiration-days 0` to keep it forever, or a shorter value to let it expire
sooner. On Hobby, snapshot storage counts against the 15 GB lifetime allowance.

## 9. Run the Streamlit UI

The UI is the end-to-end path. It needs the AI key and the snapshot:

```dotenv
AI_GATEWAY_API_KEY=...
SANDBOX_SNAPSHOT_ID=snap_...
```

```powershell
uv run streamlit run app.py
```

The flow is one-way:

1. Upload a CSV in the sidebar. A schema JSON is optional.
2. The CSV is validated and profiled locally. The sidebar shows only the
   data-free schema: column names, types, nullability, distinct counts.
3. Ask a question in the chat box.
4. The generated Python streams into the page as the model writes it.
5. A status panel shows each sandbox step: start, ready, upload, run, collect,
   destroy.
6. Results appear as stdout, stderr, and artifacts. Images render inline, JSON
   and text preview, and every artifact has a download button.
7. Every run with artifacts also writes them to `artifacts/turn_<n>_<timestamp>/`
   at the project root (gitignored), so the files are available on disk even
   after the chat turn is gone.

Privacy: the model receives `dataset.schema()` plus the question. It never
receives rows, sample values, top values, or aggregates. The CSV goes straight
to the sandbox. The sandbox runs with `NetworkPolicy.deny_all()`.

Failure behaviour: the script runs exactly once. If code generation or the
sandbox fails, the page says so and shows the reason. Only the code block is
kept: backtick or tilde fences, language tags, doubled fences, and surrounding
prose are stripped. A reply with no usable Python is reported, not executed.
Nothing is sent back to the model, and nothing is retried automatically.

The optional schema file uses the same shape as `sandbox-poc-ingest`:

```json
{"columns": [{"name": "revenue", "type": "number", "nullable": false}]}
```

A ready-to-try schema for the sample CSV is in `examples/schema.json`.

If you change the CSV or the schema, the chat history resets because the old
answers belong to the old columns. `Clear chat` resets it manually.

The UI itself is not exercised end-to-end by the automated tests; only the
offline helpers are. Run it yourself so the free-tier Gateway and Sandbox
quotas are only spent on real requests.

## Tests and lint-ish checks

```powershell
uv run pytest
uv run python -m compileall -q app.py sandbox_poc tests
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
| `auth: missing` in `sandbox-poc-context --list` | Add `AI_GATEWAY_API_KEY` to `.env`, or run `vercel env pull` for the OIDC fallback. |
| AI Gateway `401` / `403` | Key is missing, revoked, or from another team; create a new one. |
| `model not found` | The free tier only has `nvidia/nemotron-3.5-lightning-free`; set `AI_MODEL` to a model you can access. |
| `ModuleNotFoundError: pandas` / `matplotlib` | `SANDBOX_SNAPSHOT_ID` is missing or points at an expired snapshot; run `uv run sandbox-poc-snapshot` again. |
| Snapshot not found / wrong region | Snapshots are region-specific; rebuild in the region you run in (`iad1` by default). |
| `streamlit` not found | Run `uv sync`; Streamlit is a project dependency. |
| UI: "did not return a usable Python script" | The model replied with prose or an unusable block; ask a more specific question. |
| UI: "Generation was truncated" | The stage hit `AI_MAX_OUTPUT_TOKENS`; raise it in `.env` (a cap, not a charge) or ask for a smaller analysis. |
| LangSmith traces do not appear | Set `LANGSMITH_TRACING=true`, `LANGSMITH_API_KEY`, and `LANGSMITH_PROJECT`, then restart Streamlit. Check the terminal for a "could not wrap the client" warning. |
| UI: "the script timed out" | The 60-second sandbox limit was hit; ask for a smaller analysis. |

## Cost / safety notes

- Each sandbox is an isolated Linux microVM billed by runtime (default 2 vCPU / 4 GB).
  The smoke test runs for seconds and is non-persistent, so it leaves no snapshot storage.
- Hobby includes 5 CPU hours, 420 GB-hours of memory, 5,000 creations, and 15 GB
  of snapshot storage per month/lifetime. Vercel pauses sandbox creation instead
  of charging for overage. The pandas + matplotlib + tabulate snapshot is about 1 GB.
- `--keep` sandboxes keep running until their timeout or `sandbox remove`.
- Avoid printing `VERCEL_TOKEN` / `VERCEL_OIDC_TOKEN`; the helpers redact it on purpose.
- The AI only ever receives `dataset.schema()`. Never pass `profile.to_dict()`,
  sample rows, top values, or raw stderr/tracebacks to the model; tracebacks can
  quote cell values. The UI shows stderr to the user only, and nothing is sent
  back to the model.
- The free Gateway model may retain prompts for model improvement. Sending only
  the schema keeps that exposure to column metadata.

## Where this leaves the POC

The end-to-end path is complete: upload → local profile → data-free schema → one
model call → one sandbox run → artifacts. Everything after this is additive:
add a module under `sandbox_poc/`, a `sandbox-poc-*` script in `pyproject.toml`,
and reuse `load_env()`, `resolve_credentials()`, and `SANDBOX_SNAPSHOT_ID` for
auth and runtime.
