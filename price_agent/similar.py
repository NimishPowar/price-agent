"""Similar-product discovery, verification (price + rating), and comparison."""
from __future__ import annotations

import json

from .collectors import collect_observations, ddg_text, fetch_page_details, pick_best
from .config import Product
from .decision import ask_gemini_json

MIN_RATING = 3.5


def _propose_specs_and_candidates(product_name: str, verified_price: float,
                                  search_fn=ddg_text, llm_fn=ask_gemini_json) -> dict:
    """Use DDG snippets + Gemini to identify category/specs and propose cheaper alternatives."""
    snippets = []
    for q in (f"{product_name} specifications India", f"best alternatives to {product_name} under {int(verified_price)} India"):
        for r in search_fn(q, max_results=4)[:4]:
            title = (r.get("title") or "").strip()
            body = (r.get("body") or "").strip().replace("\n", " ")[:180]
            if title:
                snippets.append(f"- {title}: {body}")

    prompt = (
        f"Product: {product_name}\n"
        f"Current verified price in India: ₹{verified_price:,.0f}\n"
        f"Web context:\n" + ("\n".join(snippets) or "none") + "\n\n"
        "Identify the product category, 3-5 important specifications for comparing this category, "
        "and propose up to 5 specific comparable alternative product names typically priced below "
        f"₹{verified_price:,.0f} in India.\n"
        'Reply with JSON only: {"category": "...", "specs": ["..."], "candidates": ["Model 1", "..."]}'
    )
    raw, _ = llm_fn(prompt)
    if not isinstance(raw, dict):
        return {"category": "General", "specs": [], "candidates": []}
    return {
        "category": str(raw.get("category") or "General")[:60],
        "specs": [str(s)[:80] for s in (raw.get("specs") or [])[:5]],
        "candidates": [str(c).strip() for c in (raw.get("candidates") or []) if str(c).strip()][:5],
    }


def _verify_candidates(candidates: list[str], max_price: float,
                       search_fn=ddg_text, fetch_details_fn=fetch_page_details) -> list[dict]:
    """Deterministically verify candidate price (< max_price, page-verified) and rating (> 3.5)."""
    verified = []
    for name in candidates:
        obs = collect_observations(
            Product(name, max_price, f"{name} price India buy"),
            search_fn=search_fn,
            fetch_fn=fetch_details_fn,
        )
        best = pick_best(obs)
        if not best or best.source != "page":
            continue
        if best.price >= max_price:
            continue
        if best.rating is None or best.rating <= MIN_RATING:
            continue
        verified.append({
            "name": name,
            "price": best.price,
            "store": best.store,
            "url": best.url,
            "rating": best.rating,
            "savings_pct": round((max_price - best.price) / max_price * 100, 1),
        })
    return verified


def _rank_candidates(product_name: str, verified_price: float, category: str, specs: list[str],
                     candidates: list[dict], llm_fn=ask_gemini_json) -> list[dict]:
    """Rank verified alternatives by similarity + value for money using Gemini, with deterministic fallback."""
    if not candidates:
        return []
    fallback = sorted(candidates, key=lambda c: (-c["savings_pct"], -c["rating"]))
    prompt = (
        f"Original product: {product_name} (₹{verified_price:,.0f}, category: {category})\n"
        f"Key specs to compare: {', '.join(specs) or 'overall features and quality'}\n"
        f"Verified cheaper alternatives (all rating > {MIN_RATING}/5):\n"
        f"{json.dumps(candidates, ensure_ascii=False)}\n\n"
        "Rank these alternatives by similarity to the original and value for money. "
        "Keep ONLY the candidate names from the list above.\n"
        'Reply with JSON only: {"ranked": [{"name": "...", "comparison": "1-sentence spec/value note"}]}'
    )
    raw, _ = llm_fn(prompt)
    if not isinstance(raw, dict) or not isinstance(raw.get("ranked"), list):
        for c in fallback:
            c["comparison"] = f"{c['savings_pct']:.0f}% cheaper at ₹{c['price']:,.0f} ({c['rating']:.1f}★)."
        return fallback

    by_name = {c["name"].lower(): c for c in candidates}
    ordered = []
    seen = set()
    for item in raw["ranked"]:
        if not isinstance(item, dict):
            continue
        key = str(item.get("name", "")).strip().lower()
        if key in by_name and key not in seen:
            entry = dict(by_name[key])
            entry["comparison"] = str(item.get("comparison", ""))[:180]
            ordered.append(entry)
            seen.add(key)
    return ordered or fallback


def find_similar_alternatives(product_name: str, verified_price: float, *,
                              search_fn=ddg_text, fetch_details_fn=fetch_page_details,
                              llm_fn=ask_gemini_json) -> dict:
    """Discover, verify, and rank cheaper (>3.5★) alternatives to `product_name`."""
    info = _propose_specs_and_candidates(product_name, verified_price, search_fn=search_fn, llm_fn=llm_fn)
    verified = _verify_candidates(info["candidates"], verified_price, search_fn=search_fn,
                                  fetch_details_fn=fetch_details_fn)
    ranked = _rank_candidates(product_name, verified_price, info["category"], info["specs"],
                              verified, llm_fn=llm_fn)
    return {
        "category": info["category"],
        "specs": info["specs"],
        "alternatives": ranked,
        "fallback_to_original": len(ranked) == 0,
    }


def format_similar_section(result: dict, original_name: str) -> str:
    lines = [f"Category: {result['category']}"]
    if result["specs"]:
        lines.append("Specs compared: " + ", ".join(result["specs"]))
    if not result["alternatives"]:
        lines.append(f"No verified alternatives (< original price, > {MIN_RATING}★) qualified. "
                     f"Retaining {original_name} recommendation.")
        return "\n".join(lines)
    lines.append("Cheaper verified alternatives:")
    for i, alt in enumerate(result["alternatives"], start=1):
        lines.append(
            f"{i}. {alt['name']} — ₹{alt['price']:,.0f} ({alt['store']}, {alt['rating']:.1f}★, "
            f"-{alt['savings_pct']:.0f}%)\n   {alt.get('comparison', '')}\n   {alt['url']}"
        )
    return "\n".join(lines)
