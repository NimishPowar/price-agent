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

    inject_counts = {
        "/10": [0, 0],
        "x1.3": [0, 0],
        "0": [0, 0],
        "-15%": [0, 0],
        "-25%": [0, 0],
        "-35%": [0, 0],
        "cross_store": [0, 0],
    }
    real_total = 0
    real_flagged = []
    genuine_drops = []

    for pair in pairs:
        product, store = pair["product"], pair["store"]
        rows = conn.execute(
            "SELECT run_ts, price FROM prices WHERE product=? AND store=? AND source='page' "
            "ORDER BY run_ts, id",
            (product, store),
        ).fetchall()
        hist: list[float] = []
        prev_ts = ""
        prev_was_up_suspect = False

        for r in rows:
            price = float(r["price"])
            ts = r["run_ts"]
            others = [
                float(x["price"])
                for x in conn.execute(
                    "SELECT price FROM prices WHERE product=? AND run_ts=? AND store!=? AND source='page'",
                    (product, ts, store),
                ).fetchall()
            ]
            is_up_suspect = False
            if hist:
                real_total += 1
                res = detect_anomaly(price, hist, others)
                if res["flag"]:
                    real_flagged.append((product, store, ts, price, res["direction"], res["reason"]))
                    is_up_suspect = res["direction"] == "up"

                if not prev_was_up_suspect and price <= hist[-1] * 0.75:
                    genuine_drops.append((product, store, hist[-1], prev_ts, price, ts, bool(res["flag"])))

                cases = {
                    "/10": (price / 10.0, hist, others),
                    "x1.3": (price * 1.3, hist, others),
                    "0": (0.0, hist, others),
                    "-15%": (price * 0.85, hist, others),
                    "-25%": (price * 0.75, hist, others),
                    "-35%": (price * 0.65, hist, others),
                    "cross_store": (price, hist, [price * 2.0]),
                }
                for kind, (c, h, o) in cases.items():
                    inject_counts[kind][1] += 1
                    if detect_anomaly(c, h, o)["flag"]:
                        inject_counts[kind][0] += 1

            hist.append(price)
            prev_ts = ts
            prev_was_up_suspect = is_up_suspect

    conn.close()
    today = datetime.now().strftime("%Y-%m-%d")
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"anomaly_{today}.md"

    fp_rate = len(real_flagged) / max(1, real_total) * 100
    drops_flagged = sum(1 for d in genuine_drops if d[6])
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
        f"- Real readings flagged (false-positive rate assuming clean baseline): "
        f"**{len(real_flagged)}/{real_total} ({fp_rate:.1f}%)**",
        f"- Genuine drops >= 25% (excluding drops after suspect spikes): "
        f"**{len(genuine_drops)}** (flagged: **{drops_flagged}**)",
        "",
    ])
    if genuine_drops:
        lines.append("### Genuine Drops >= 25%")
        lines.append("| Product | Store | Before | Date | After | Date | Flagged |")
        lines.append("|---|---|---|---|---|---|---|")
        for prod, st, b_p, b_ts, a_p, a_ts, flg in genuine_drops:
            lines.append(f"| {prod} | {st} | ₹{b_p:,.0f} | {b_ts} | ₹{a_p:,.0f} | {a_ts} | {flg} |")
        lines.append("")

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
