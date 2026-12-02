# Sandbox analysis skill

This skill tells the model how to write analysis code for this project. The
runtime is intentionally small: a fresh Vercel Sandbox with Python 3.12, no
third-party packages, and no network access.

## Runtime contract

- The script is saved as `script.py` and run as `python3 script.py` with
  `/vercel/work` as the working directory.
- The uploaded CSV is in `/vercel/work` under the filename in the schema
  (`schema["name"]`). Read it with `csv.DictReader`; do not assume column order.
- Write every deliverable under `/vercel/output` (create it if needed). Only
  files in that directory are returned.
- Use the standard library only. `pandas`, `numpy`, `matplotlib`, `seaborn`,
  `scipy`, and `openpyxl` are **not installed**, and `pip install` will fail
  because the network is disabled.
- Print a short human-readable summary to stdout. Put structured results in
  `/vercel/output/summary.json` and, when useful, a readable
  `/vercel/output/report.md`.

## Safe code rules

- Never use `subprocess`, `os.system`, `eval`, `exec`, `__import__`, or dynamic
  imports to load code.
- Never open the network, read environment variables, or access files outside
  `/vercel/work` and `/vercel/output`.
- Never write raw rows into stdout, filenames, chart labels, or error messages
  unless the user explicitly asked for that output. Prefer aggregates.
- Do not hardcode values from the data. Every number must be computed from the
  input file.
- If the request needs a package that is not available, say so and implement a
  standard-library version, or explain the limitation instead of pretending.

## Reading and typing

- Open the CSV with `encoding=schema["encoding"]` (use `utf-8-sig` when the
  schema says UTF-8) and `newline=""`.
- Treat empty or whitespace-only cells as missing. Count them; never silently
  drop rows.
- Convert according to the schema type, not by guessing:
  - `integer` -> `int(value)`
  - `number` -> `float(value)`
  - `boolean` -> accept `true/false`, `1/0`, `yes/no`, case-insensitively
  - `date` -> `datetime.date.fromisoformat(value)`
  - `string` -> keep the original text
- A declared type may disagree with the data. Convert defensively and report
  unparseable values as a count, not as a crash.
- Validate that the CSV header contains every schema column. If not, exit with a
  clear message on stderr and a non-zero status.

## Analysis patterns

- Use `statistics.fmean`, `median`, `stdev`, and `Counter` for aggregates.
  Guard empty sequences before calling functions that require data.
- Group by exact string values unless the request says to normalize case or
  trim whitespace. Sort groups for deterministic output.
- For time series, sort by the date column before aggregating.
- Keep full precision in JSON; round only in the human-readable report.
- When a requested metric cannot be computed from the schema, ask one short
  clarifying question instead of inventing a column.

## Charts and reports

- For a chart, write a self-contained SVG to `/vercel/output/chart.svg`. Do not
  use matplotlib. Escape all text with `html.escape` and set explicit `width`,
  `height`, and `viewBox` attributes.
- A bar chart is a good default for totals by category; a line chart for an
  ordered numeric series.
- Keep the report concise: title, row count, the metric requested, and any
  missing-data caveats. Do not paste the dataset into the report.

## Response shape

When asked to generate code, return one complete Python script in a single
` ```python ` fenced block, with no prose before or after it. The script must run
as-is with no arguments and no manual setup.
