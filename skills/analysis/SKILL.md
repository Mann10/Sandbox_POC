# Sandbox analysis skill

This skill tells the model how to write analysis code for this project. The
runtime is a prepared Vercel Sandbox snapshot with Python 3.14, pandas,
matplotlib, and no network access.

## Runtime contract

- The script is saved as `script.py` and run as `python3 script.py` with
  `/vercel/work` as the working directory.
- The uploaded CSV is in `/vercel/work` under the filename shown in the
  schema's `name` field. Use that filename as a literal, for example
  `pandas.read_csv("sales.csv")`. The schema is prompt context, not a Python
  variable at runtime.
- Write every deliverable under `/vercel/output` (create it if needed). Only
  files in that directory are returned.
- pandas and matplotlib are already installed in the snapshot. Use them. Do not
  run `pip install`; the network is disabled. seaborn, scipy, and openpyxl are
  not installed.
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
- If the request needs a package that is not available, say so and use pandas,
  matplotlib, or the standard library instead; do not pretend it is installed.

## Reading and typing

- Load the CSV with `pandas.read_csv("the-name-from-schema.csv")`. Use
  `encoding="utf-8-sig"` when the schema says UTF-8, and `encoding="cp1252"`
  when it says windows-1252. If the schema's `delimiter` is not `,`, pass
  `sep="<delimiter>"`.
- Treat empty or whitespace-only cells as missing. Count them; never silently
  drop rows.
- Convert according to the schema type, not by guessing:
  - `integer` -> `pandas.to_numeric(series, errors="coerce").astype("Int64")`
  - `number` -> `pandas.to_numeric(series, errors="coerce")`
  - `boolean` -> map `true/false`, `1/0`, `yes/no` case-insensitively to
    `True/False`, then use `astype("boolean")`
  - `date` -> `pandas.to_datetime(series, errors="coerce")`
  - `string` -> keep the original text, using `astype("string")`
- A declared type may disagree with the data. Convert defensively and report
  unparseable values as a count, not as a crash.
- Validate that the CSV header contains every schema column. If not, exit with a
  clear message on stderr and a non-zero status.

## Analysis patterns

- Use pandas `groupby`, `agg`, `value_counts`, `describe`, and `dropna` for
  aggregates. Guard empty frames before dividing or calling `.iloc[0]`.
- Group by exact string values unless the request says to normalize case or
  trim whitespace. Sort groups for deterministic output.
- For time series, sort by the date column before aggregating.
- Keep full precision in JSON; round only in the human-readable report. Convert
  pandas and numpy scalars to plain Python values before `json.dump`.
- When a requested metric cannot be computed from the schema, ask one short
  clarifying question instead of inventing a column.

## Charts and reports

- Always call `matplotlib.use("Agg")` before importing `pyplot`.
- Save charts with `fig.savefig("/vercel/output/chart.png", dpi=150,
  bbox_inches="tight")` and close the figure. Use `.svg` instead of `.png` when
  vector output is requested. Never call `plt.show()`.
- A bar chart is a good default for totals by category; a line chart for an
  ordered numeric series. Label axes and use the schema column names.
- Keep the report concise: title, row count, the metric requested, and any
  missing-data caveats. Do not paste the dataset into the report.

## Response shape

When asked to generate code, return one complete Python script in a single
` ```python ` fenced block, with no prose before or after it. The script must run
as-is with no arguments and no manual setup.
