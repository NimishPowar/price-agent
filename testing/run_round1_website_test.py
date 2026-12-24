#!/usr/bin/env python3
"""Round 1 evaluation of existing Price Agent search & extraction across 10 Indian websites."""
from __future__ import annotations

import csv
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from price_agent.collectors import (  # noqa: E402
    _is_listing_page,
    ddg_text,
    extract_price_from_html,
    extract_prices,
    name_matches,
    store_name,
)
from price_agent.config import REQUEST_HEADERS  # noqa: E402

WEBSITES = [
    ("Amazon India", "amazon.in", "Traditional E-commerce"),
    ("Flipkart", "flipkart.com", "Traditional E-commerce"),
    ("Myntra", "myntra.com", "Traditional E-commerce"),
    ("Nykaa", "nykaa.com", "Traditional E-commerce"),
    ("AJIO", "ajio.com", "Traditional E-commerce"),
    ("Croma", "croma.com", "Traditional E-commerce"),
    ("Reliance Digital", "reliancedigital.in", "Traditional E-commerce"),
    ("Blinkit", "blinkit.com", "Quick Commerce"),
    ("Zepto", "zeptonow.com", "Quick Commerce"),
    ("Swiggy Instamart", "swiggy.com", "Quick Commerce"),
]

PRODUCTS = [
    "Sony WH-1000XM5",
    "Apple iPhone 16 128GB",
    "Nivea Men Deodorant",
    "Dove Shampoo 650ml",
    "Nike Running Shoes",
]


def _probe_url(url: str) -> tuple[float | None, str, str]:
    """Mirror fetch_page_price while returning a status reason (ok/http_XXX/botcheck/noprice/req_err)."""
    try:
        resp = requests.get(url, headers=REQUEST_HEADERS, timeout=15)
    except requests.RequestException as exc:
        return None, "", f"request_error:{type(exc).__name__}"
    if resp.status_code != 200:
        return None, "", f"http_{resp.status_code}"
    head = resp.text[:6000].lower()
    if "captcha" in head or "robot check" in head or "automated access" in head:
        return None, "", "botcheck"
    price, title = extract_price_from_html(resp.text)
    if price is None:
        return None, title, "noprice"
    return price, title, "ok"


def run_one(website: str, domain: str, category: str, product: str) -> dict:
    tested_at = datetime.now().isoformat(timespec="seconds")
    query = f"{product} site:{domain}"
    results = ddg_text(query, max_results=6)
    domain_results = [
        r for r in results
        if (host := store_name(r.get("href", ""))) == domain or host.endswith("." + domain)
    ]

    if not domain_results:
        return {
            "website": website,
            "category": category,
            "product_searched": product,
            "matched_product": "",
            "extracted_price": "",
            "mrp": "",
            "product_url": "",
            "extraction_source": "none",
            "test_status": "product_not_found",
            "remarks": f"No DDG results for {query!r}",
            "tested_at": tested_at,
        }

    # Prefer non-listing product pages, matching existing collector priority
    candidates = [r for r in domain_results if not _is_listing_page(r.get("href", ""))] or domain_results
    chosen = candidates[0]
    url = chosen.get("href", "")
    snippet_text = f"{chosen.get('title', '')} {chosen.get('body', '')}".strip()

    # Check if any candidate matches product name; if first doesn't, look for one that does
    matching = [r for r in candidates if name_matches(product, f"{r.get('title', '')} {r.get('body', '')}")]
    if matching:
        chosen = matching[0]
        url = chosen.get("href", "")
        snippet_text = f"{chosen.get('title', '')} {chosen.get('body', '')}".strip()

    if _is_listing_page(url):
        snip_prices = [p for p in extract_prices(snippet_text) if p >= 100]
        if snip_prices and name_matches(product, snippet_text):
            return {
                "website": website,
                "category": category,
                "product_searched": product,
                "matched_product": chosen.get("title", "")[:120],
                "extracted_price": snip_prices[0],
                "mrp": "",
                "product_url": url,
                "extraction_source": "snippet",
                "test_status": "success",
                "remarks": "Listing page skipped for page fetch; extracted from DDG snippet",
                "tested_at": tested_at,
            }
        return {
            "website": website,
            "category": category,
            "product_searched": product,
            "matched_product": chosen.get("title", "")[:120],
            "extracted_price": "",
            "mrp": "",
            "product_url": url,
            "extraction_source": "none",
            "test_status": "extraction_failure",
            "remarks": "Only search/listing URL found in DDG; no snippet price",
            "tested_at": tested_at,
        }

    price, page_title, probe_status = _probe_url(url)
    title_or_snip = page_title or chosen.get("title", "")
    matched = name_matches(product, title_or_snip or snippet_text)

    if probe_status in ("http_403", "http_429", "botcheck"):
        snip_prices = [p for p in extract_prices(snippet_text) if p >= 100]
        if snip_prices and name_matches(product, snippet_text):
            return {
                "website": website,
                "category": category,
                "product_searched": product,
                "matched_product": chosen.get("title", "")[:120],
                "extracted_price": snip_prices[0],
                "mrp": "",
                "product_url": url,
                "extraction_source": "snippet",
                "test_status": "access_restricted",
                "remarks": f"Page {probe_status}; fallback DDG snippet price={snip_prices[0]}",
                "tested_at": tested_at,
            }
        return {
            "website": website,
            "category": category,
            "product_searched": product,
            "matched_product": chosen.get("title", "")[:120],
            "extracted_price": "",
            "mrp": "",
            "product_url": url,
            "extraction_source": "none",
            "test_status": "access_restricted",
            "remarks": f"Page fetch blocked ({probe_status})",
            "tested_at": tested_at,
        }

    if probe_status.startswith("request_error"):
        return {
            "website": website,
            "category": category,
            "product_searched": product,
            "matched_product": chosen.get("title", "")[:120],
            "extracted_price": "",
            "mrp": "",
            "product_url": url,
            "extraction_source": "none",
            "test_status": "extraction_failure",
            "remarks": probe_status,
            "tested_at": tested_at,
        }

    if not matched:
        return {
            "website": website,
            "category": category,
            "product_searched": product,
            "matched_product": title_or_snip[:120],
            "extracted_price": price if price is not None else "",
            "mrp": "",
            "product_url": url,
            "extraction_source": "page" if price is not None else "none",
            "test_status": "variant_mismatch",
            "remarks": "Page/snippet did not pass name_matches (variant or wrong product)",
            "tested_at": tested_at,
        }

    if price is not None:
        return {
            "website": website,
            "category": category,
            "product_searched": product,
            "matched_product": title_or_snip[:120],
            "extracted_price": price,
            "mrp": "",
            "product_url": url,
            "extraction_source": "page",
            "test_status": "success",
            "remarks": "Page-verified extraction",
            "tested_at": tested_at,
        }

    snip_prices = [p for p in extract_prices(snippet_text) if p >= 100]
    if snip_prices:
        return {
            "website": website,
            "category": category,
            "product_searched": product,
            "matched_product": title_or_snip[:120],
            "extracted_price": snip_prices[0],
            "mrp": "",
            "product_url": url,
            "extraction_source": "snippet",
            "test_status": "success",
            "remarks": f"Page {probe_status}; extracted from DDG snippet",
            "tested_at": tested_at,
        }

    return {
        "website": website,
        "category": category,
        "product_searched": product,
        "matched_product": title_or_snip[:120],
        "extracted_price": "",
        "mrp": "",
        "product_url": url,
        "extraction_source": "none",
        "test_status": "extraction_failure",
        "remarks": f"Page HTTP 200 ({probe_status}) and no snippet price",
        "tested_at": tested_at,
    }


def main() -> int:
    out_dir = ROOT / "testing" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    out_csv = out_dir / "round1_website_test_results.csv"

    fields = [
        "website", "category", "product_searched", "matched_product",
        "extracted_price", "mrp", "product_url", "extraction_source",
        "test_status", "remarks", "tested_at",
    ]
    rows = []
    for website, domain, category in WEBSITES:
        for product in PRODUCTS:
            row = run_one(website, domain, category, product)
            rows.append(row)
            print(f"[{website:16}] {product:22} -> {row['test_status']:18} | src={row['extraction_source']:7} | price={row['extracted_price']}")
            time.sleep(1.5)

    with out_csv.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)

    print(f"\nWrote {len(rows)} rows to {out_csv}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
