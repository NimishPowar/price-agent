#!/usr/bin/env python3
"""Round 2 live end-to-end testing of the updated Price Agent (isolated temp DB & config)."""
from __future__ import annotations

import csv
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import price_agent as pa  # noqa: E402
from price_agent.config import _read_config  # noqa: E402
from price_agent.similar import find_similar_alternatives  # noqa: E402

TESTS = [
    # 1. Input Handling
    ("R2-01", "Input Handling", "Sony WH-1000XM5", "Automatic buying price"),
    ("R2-02", "Input Handling", "Sony WH-1000XM5, 22000", "Separate target price evaluation"),
    ("R2-03", "Input Handling", "Sony WH-1000XM5, similar", "Alternative discovery"),
    ("R2-04", "Input Handling", "Sony WH-1000XM5, 22000, similar", "Complete workflow"),
    # 2. Product and Variant Matching
    ("R2-05", "Variant Matching", "iPhone 16 128GB", "Must not return 256GB or iPhone 16 Pro"),
    ("R2-06", "Variant Matching", "Samsung Galaxy S24 Ultra 256GB", "Must not return S24 or S24 FE"),
    ("R2-07", "Variant Matching", "Sony WH-1000XM5", "Must not return accessories or cheaper Sony models"),
    ("R2-08", "Variant Matching", "Dove Shampoo 650ml", "Must match exact quantity"),
    # 3. Buying Decision
    ("R2-09", "Buying Decision", "Sony WH-1000XM5, 1000", "Unrealistically low target handling"),
    ("R2-10", "Buying Decision", "Sony WH-1000XM5, 50000", "Target higher than market price"),
    ("R2-11", "Buying Decision", "Logitech MX Master 3S", "Recommended price with potentially limited history"),
    # 4. Similar Product Discovery
    ("R2-12", "Similar Discovery", "Sony WH-1000XM5, similar", "Compare ANC, battery and audio features"),
    ("R2-13", "Similar Discovery", "iPhone 16 128GB, similar", "Compare performance, camera and storage"),
    ("R2-14", "Similar Discovery", "Samsung Galaxy S24 Ultra, similar", "Compare flagship smartphones"),
    ("R2-15", "Similar Discovery", "Dove Shampoo 650ml, similar", "Non-electronic product comparison"),
    # 5. Failure Handling
    ("R2-16", "Failure Handling", "xyzproduct123456", "Nonexistent product handling"),
    ("R2-17", "Failure Handling", "Sony WH-1000XM5, -500", "Invalid target price"),
    ("R2-18", "Failure Handling", "Sony WH-1000XM5, abc", "Invalid input handling"),
    ("R2-19", "Failure Handling", "", "Empty input handling"),
]


def _extract_reply_fields(replies: list[str]) -> dict:
    joined = "\n".join(replies)
    price_m = re.search(r"First check:\s*₹([\d,]+)\s*\(([^,]+),\s*([^)]+)\)\s*->\s*(BUY NOW|WAIT)", joined)
    rec_m = re.search(r"Recommended buy price:\s*₹([\d,]+)", joined)
    tgt_m = re.search(r"Your target \(₹([\d,]+)\):", joined)
    alts_m = re.findall(r"^\d+\.\s+(.+?)\s+—\s+₹([\d,]+)", joined, re.MULTILINE)
    return {
        "price": price_m.group(1).replace(",", "") if price_m else "",
        "retailer": price_m.group(2).strip() if price_m else "",
        "verification": price_m.group(3).strip() if price_m else "none",
        "verdict": price_m.group(4) if price_m else "",
        "rec_price": rec_m.group(1).replace(",", "") if rec_m else "",
        "user_target": tgt_m.group(1).replace(",", "") if tgt_m else "",
        "qualifying_alts": len(alts_m),
        "joined": joined,
    }


def _evaluate_case(tid: str, category: str, inp: str, replies: list[str], conn, cfg: Path) -> tuple[str, str, str]:
    info = _extract_reply_fields(replies)
    joined = info["joined"]
    rows = conn.execute("SELECT product, store, price, url, source FROM prices ORDER BY id").fetchall()
    product_match = rows[0]["product"] if rows else ""

    if tid == "R2-19":
        ok = "Tell me what to track" in joined and not cfg.exists()
        return ("PASS" if ok else "FAIL"), product_match, ("" if ok else "Did not return help/empty prompt cleanly")

    if tid in ("R2-17", "R2-18"):
        # Invalid target (-500 or abc): should reject or NOT store -500/abc as valid target
        saved = _read_config(cfg).get("products", [])
        if tid == "R2-17":
            if saved and saved[0]["target_price"] <= 0:
                return "FAIL", product_match, "Stored negative target price"
            if saved and "-500" in saved[0]["name"]:
                return "PARTIAL", saved[0]["name"], "Negative '-500' was not rejected as invalid target; kept inside product name"
        if tid == "R2-18":
            if saved and "abc" in saved[0]["name"].lower():
                return "PARTIAL", saved[0]["name"], "'abc' was not rejected as invalid target; treated as part of product name"
        return "PASS", product_match, ""

    if tid == "R2-16":
        ok = ("couldn't find prices" in joined.lower() or "couldn't read a price" in joined.lower()) and not cfg.exists()
        return ("PASS" if ok else "FAIL"), product_match, ("" if ok else "Nonexistent product unexpectedly matched/added")

    # For R2-01..R2-15: expect a real price
    if not info["price"]:
        return "FAIL", product_match, "No usable price retrieved from Amazon/Flipkart/Blinkit (DDG/scrape miss)"

    price_val = float(info["price"])
    verif = info["verification"]

    if tid == "R2-05":
        urls = " ".join(r["url"] or "" for r in rows).lower()
        if "256gb" in urls or "pro" in urls:
            return "FAIL", urls[:80], "Matched 256GB or Pro variant"
    if tid == "R2-06":
        urls = " ".join(r["url"] or "" for r in rows).lower()
        if "fe" in urls or ("ultra" not in urls):
            return "PARTIAL", urls[:80], "URL slug does not clearly confirm S24 Ultra 256GB"
    if tid == "R2-07":
        if price_val < 10000:
            return "FAIL", f"₹{price_val:,.0f}", "Returned accessory/cheaper Sony model under ₹10,000"
    if tid == "R2-08":
        urls = " ".join(r["url"] or "" for r in rows).lower()
        if "650" not in urls:
            return "PARTIAL", urls[:80], "URL does not explicitly confirm 650ml quantity"
    if tid == "R2-09":
        # target 1000 for 20k+ headphones -> plausible(0.25x-4x = 250-4000) filters out 23k!
        if not info["price"]:
            return "PARTIAL", product_match, "Unrealistically low target filtered out real market price via plausible()"
    if tid == "R2-10":
        if info["verdict"] != "BUY NOW":
            return "FAIL", info["verdict"], "Target 50000 > market price should yield BUY NOW"
    if category == "Similar Discovery" or tid in ("R2-03", "R2-04"):
        if "Category:" not in joined:
            return "FAIL", product_match, "Similar discovery section missing"
        if verif != "page-verified":
            return "PARTIAL", product_match, f"Original price was {verif}, not page-verified"
        if info["qualifying_alts"] == 0 and "Retaining" in joined:
            return "PARTIAL", product_match, "0 qualifying alternatives found (< original price & > 3.5★); retained original"

    if verif != "page-verified":
        return "PARTIAL", product_match, f"Extracted via {verif} instead of page-verified"

    return "PASS", product_match, ""


def run_simulated_reliability_checks() -> list[str]:
    notes = []
    # 1. Gemini API failure fallback
    with tempfile.TemporaryDirectory() as td:
        conn = pa.connect(Path(td) / "sim.db")
        try:
            cfg = Path(td) / "products.json"
            replies = []
            pa.handle_text(
                conn, cfg, "Sony WH-1000XM5, 22000", replies.append,
                search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
                fetch_fn=lambda u: (21500.0, "Sony WH-1000XM5", 4.5),
                use_llm=False, dry_run=True, pause=0,
            )
            ok_fallback = any("BUY NOW" in r and "Recommended buy price" in r for r in replies)
            notes.append(f"Simulated LLM-disabled fallback: {'PASS' if ok_fallback else 'FAIL'}")
        finally:
            conn.close()

    # 2. Missing rating / unverified / higher-priced alternative rejection
    def fake_llm(prompt):
        if "propose up to 5" in prompt.lower():
            return ({"category": "Headphones", "specs": ["ANC"], "candidates": ["NoRating", "LowRating", "SnippetOnly", "HigherPrice"]}, "test")
        return ({"ranked": []}, "test")

    def fake_search(q, max_results=8):
        if "SnippetOnly" in q:
            return [{"href": "https://www.flipkart.com/q/snip", "title": "SnippetOnly", "body": "₹10,000"}]
        return [{"href": "https://www.amazon.in/dp/Z", "title": q.split(" price")[0], "body": ""}]

    def fake_fetch(u):
        return (15000.0, "NoRating", None)

    sim = find_similar_alternatives("Sony WH-1000XM5", 25000.0, search_fn=fake_search, fetch_details_fn=fake_fetch, llm_fn=fake_llm)
    ok_sim = sim["fallback_to_original"] is True and sim["alternatives"] == []
    notes.append(f"Simulated missing-rating/snippet-only rejection + fallback: {'PASS' if ok_sim else 'FAIL'}")
    return notes


def main() -> int:
    pa.load_env()
    out_dir = ROOT / "testing" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_csv = out_dir / "round2_test_results.csv"

    fields = [
        "test_id", "category", "input", "expected_result", "actual_result",
        "retailer", "product_match", "current_price", "verification_status",
        "user_target", "recommended_buying_price", "verdict",
        "alternatives_found", "qualifying_alternatives", "response_time",
        "status", "failure_reason",
    ]
    rows_out = []

    for tid, category, inp, expected in TESTS:
        with tempfile.TemporaryDirectory() as td:
            conn = pa.connect(Path(td) / "test.db")
            try:
                cfg = Path(td) / "products.json"
                replies: list[str] = []
                t0 = time.perf_counter()
                try:
                    pa.handle_text(conn, cfg, inp, replies.append, use_llm=True, dry_run=True, pause=0)
                except Exception as exc:
                    replies.append(f"EXCEPTION: {exc}")
                elapsed = round(time.perf_counter() - t0, 2)

                info = _extract_reply_fields(replies)
                status, prod_match, reason = _evaluate_case(tid, category, inp, replies, conn, cfg)
                actual = info["joined"].replace("\n", " | ")[:240]

                rows_out.append({
                    "test_id": tid,
                    "category": category,
                    "input": inp,
                    "expected_result": expected,
                    "actual_result": actual,
                    "retailer": info["retailer"],
                    "product_match": prod_match,
                    "current_price": info["price"],
                    "verification_status": info["verification"],
                    "user_target": info["user_target"],
                    "recommended_buying_price": info["rec_price"],
                    "verdict": info["verdict"],
                    "alternatives_found": "yes" if "Category:" in info["joined"] else "no",
                    "qualifying_alts": info["qualifying_alts"],
                    "response_time": elapsed,
                    "status": status,
                    "failure_reason": reason,
                })
                print(f"[{tid}] {inp:34} -> {status:7} ({elapsed:5.2f}s) | price={info['price']} ({info['retailer']}, {info['verification']})")
            finally:
                conn.close()
        with out_csv.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            for r in rows_out:
                row_copy = dict(r)
                row_copy["qualifying_alternatives"] = row_copy.pop("qualifying_alts")
                writer.writerow(row_copy)
        time.sleep(2)

    print("\n--- Simulated Reliability Checks ---")
    for line in run_simulated_reliability_checks():
        print(" ", line)
    print(f"\nWrote {len(rows_out)} rows to {out_csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
