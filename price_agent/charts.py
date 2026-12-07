"""Price-history PNG chart rendering for Telegram /chart."""
from __future__ import annotations

import statistics
from datetime import datetime
from pathlib import Path


def render_price_chart(name: str, rows: list, target: float | None, out_path: Path) -> Path | None:
    """Render a chronological price-history chart PNG and return out_path, or None if no data."""
    if not rows:
        return None
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.dates as mdates
    import matplotlib.pyplot as plt

    ordered = list(reversed(rows))
    dates = [datetime.fromisoformat(r["run_ts"]) for r in ordered]
    prices = [float(r["price"]) for r in ordered]

    fig, ax = plt.subplots(figsize=(8, 4.2), dpi=140)
    ax.plot(dates, prices, marker="o", linewidth=2, markersize=4, color="#2563eb", label="Best price")
    if target:
        ax.axhline(target, color="#16a34a", linestyle="--", linewidth=1.4, label=f"Target ₹{target:,.0f}")
    if len(prices) >= 3:
        med = statistics.median(prices)
        ax.axhline(med, color="#f59e0b", linestyle=":", linewidth=1.2, label=f"Median ₹{med:,.0f}")

    ax.set_title(f"{name} — Price History", fontsize=11, fontweight="bold")
    ax.set_ylabel("Price (₹)")
    ax.grid(True, linestyle="--", alpha=0.3)
    ax.legend(loc="best", fontsize=8)
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    fig.autofmt_xdate(rotation=25)
    fig.tight_layout()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path)
    plt.close(fig)
    return out_path
