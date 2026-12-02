"""Example analysis that runs against the prepared snapshot.

    uv run sandbox-poc-exec examples/pandas_chart.py --input examples/sales.csv
"""

import json

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

frame = pd.read_csv("sales.csv")
revenue = (
    frame.groupby("region", dropna=False)["revenue"]
    .sum()
    .sort_index()
    .round(2)
)

revenue.to_json("/vercel/output/revenue.json", orient="index")

figure, axes = plt.subplots(figsize=(6, 3))
revenue.plot(kind="bar", ax=axes, color="#4c78a8")
axes.set_title("Revenue by region")
axes.set_ylabel("Revenue")
figure.tight_layout()
figure.savefig("/vercel/output/revenue.png", dpi=150)
plt.close(figure)

print(json.dumps({str(key): float(value) for key, value in revenue.items()}, indent=2))
