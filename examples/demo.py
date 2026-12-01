"""Demo script for the execution engine.

Run: uv run sandbox-poc-exec examples/demo.py --input examples/values.csv --out artifacts
"""

import csv
import json
import sys
from pathlib import Path

rows = list(csv.DictReader(Path("values.csv").open(newline="")))
values = [float(row["value"]) for row in rows]
mean = sum(values) / len(values)

print(f"rows: {len(values)}")
print(f"mean: {mean:.3f}")
print("demo script finished", file=sys.stderr)

output = Path("/vercel/output")
output.mkdir(exist_ok=True)
(output / "summary.json").write_text(json.dumps({"rows": len(values), "mean": mean}, indent=2))
print("wrote /vercel/output/summary.json")
