#!/usr/bin/env python3
"""Read-only evaluation of detect_anomaly on real per-store histories + injected errors."""
from __future__ import annotations

import argparse
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from price_agent.config import DB_PATH  # noqa: E402
from price_agent.decision import detect_anomaly  # noqa: E402


def run_eval(db_path: Path, out_dir: Path) -> Path:
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    pairs = conn.execute(
        "SELECT DISTINCT product, store FROM prices WHERE source='page' ORDER BY product, store"
    ).fetchall()

    inject_counts = {"/10": [0, 0], "x1.3": [0, 0], "0": [0, 0], "cross_store": [0, 0]}
    real_total = 0
    genuine_drops_ge_25 = 0
    genuine_drops_flagged = 0
    real_flagged = []

    for pair in pairs:
        product, store = pair["product"], pair["store"]
        rows = conn.execute(
            "SELECT run_ts, price FROM prices WHERE product=? AND store=? AND source='page' "
            "ORDER BY run_ts, id",
            (product, store),
        ).fetchall()
        hist: list[float] = []
        for r in rows:
            price = float(r["price"])
            others = [
                float(x["price"])
                for x in conn.execute(
                    "SELECT price FROM prices WHERE product=? AND run_ts=? AND store!=? AND source='page'",
                    (product, r["run_ts"], store),
                ).fetchall()
            ]
            if hist:
                real_total += 1
                if price <= hist[-1] * 0.75:
                    genuine_drops_ge_25 += 1
                res = detect_anomaly(price, hist, others)
                if res["flag"]:
                    real_flagged.append((product, store, r["run_ts"], price, res["direction"], res["reason"]))
                    if price <= hist[-1] * 0.75:
                        genuine_drops_flagged += 1

                # Inject 4 synthetic errors at EVERY reading
                cases = {
                    "/10": (price / 10.0, hist, others),
                    "x1.3": (price * 1.3, hist, others),
                    "0": (0.0, hist, others),
                    "cross_store": (price, hist, [price * 2.0]),
                }
                for kind, (c, h, o) in cases.items():
                    inject_counts[kind][1] += 1
                    if detect_anomaly(c, h, o)["flag"]:
                        inject_counts[kind][0] += 1
            hist.append(price)

    conn.close()
    today = datetime.now().strftime("%Y-%m-%d")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"anomaly_{today}.md"

    lines = [
        f"# Anomaly Detection Evaluation ({today})",
        "",
        f"Database: `{db_path.name}` (read-only), per-store `page` histories.",
        "",
        "## Synthetic Error Recall (injected at every reading)",
        "",
        "| Injection | Caught | Total | Recall |",
        "|---|---|---|---|",
    ]
    for kind, (caught, total) in inject_counts.items():
        pct = f"{caught / total * 100:.1f}%" if total else "n/a"
        lines.append(f"| `{kind}` | {caught} | {total} | {pct} |")

    lines.extend([
        "",
        "## Real Data Check",
        "",
        f"- Real per-store readings evaluated: **{real_total}**",
        f"- Total real readings flagged: **{len(real_flagged)}** "
        f"({len(real_flagged) / max(1, real_total) * 100:.1f}%)",
        f"- Genuine drops >= 25% in real data: **{genuine_drops_ge_25}** (flagged: **{genuine_drops_flagged}**)",
        "",
    ])
    if real_flagged:
        lines.append("### Flagged Real Readings")
        for prod, st, ts, pr, direction, reason in real_flagged:
            lines.append(f"- `{prod}` ({st}, {ts}): ₹{pr:,.0f} [{direction}] — {reason}")

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(out_path.read_text(encoding="utf-8"))
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate detect_anomaly on real DB + injected errors")
    parser.add_argument("--db", type=Path, default=DB_PATH)
    parser.add_argument("--out", type=Path, default=Path("eval/results"))
    args = parser.parse_args()
    run_eval(args.db, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
