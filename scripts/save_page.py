#!/usr/bin/env python3
"""Save a live product page HTML snapshot into eval/pages/ for offline extraction evaluation."""
from __future__ import annotations

import argparse
import re
import sys
from datetime import datetime
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from price_agent.collectors import extract_price_from_html, store_name  # noqa: E402
from price_agent.config import REQUEST_HEADERS  # noqa: E402


def save_page(url: str, out_dir: Path) -> Path:
    resp = requests.get(url, headers=REQUEST_HEADERS, timeout=20)
    resp.raise_for_status()
    out_dir.mkdir(parents=True, exist_ok=True)
    host = re.sub(r"[^a-z0-9._-]+", "_", store_name(url) or "page")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = out_dir / f"{stamp}_{host}.html"
    out_path.write_text(resp.text, encoding="utf-8", errors="replace")
    price, title = extract_price_from_html(resp.text)
    print(f"Saved: {out_path}")
    print(f"Title: {title[:80]}")
    print(f"Current extractor: {price}")
    return out_path


def main() -> int:
    parser = argparse.ArgumentParser(description="Save a product page HTML snapshot for eval")
    parser.add_argument("url", help="Product page URL")
    parser.add_argument("--out", type=Path, default=Path("eval/pages"), help="Output directory")
    args = parser.parse_args()
    save_page(args.url, args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
