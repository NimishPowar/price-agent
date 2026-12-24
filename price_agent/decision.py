"""Deterministic price statistics and Gemini Buy-vs-Wait decision engine."""
from __future__ import annotations

import json
import os
import re
import statistics
import time
from datetime import datetime

from .config import DEFAULT_MODELS, SUDDEN_DROP_RATIO, Product, log


def detect_anomaly(current: float, history: list[float], other_store_prices: list[float] | None = None) -> dict:
    """Flag suspicious prices using MAD modified z-score, 40% sudden-drop guard, and cross-store check."""
    if len(history) >= 5:
        med = statistics.median(history)
        mad = statistics.median(abs(h - med) for h in history)
        direction = "down" if current < med else "up"
        if mad == 0:
            if med > 0 and abs(current - med) / med > 0.25:
                return {"flag": True, "direction": direction,
                        "reason": f"differs >25% from flat median ₹{med:,.0f}", "score": None}
        else:
            z = 0.6745 * (current - med) / mad
            if abs(z) > 3.5 and (med == 0 or abs(current - med) / med > 0.10):
                return {"flag": True, "direction": direction,
                        "reason": f"modified z-score {z:.2f} vs median ₹{med:,.0f}", "score": round(z, 2)}

    if history and current <= history[-1] * SUDDEN_DROP_RATIO:
        return {"flag": True, "direction": "down",
                "reason": f"dropped >=40% from last ₹{history[-1]:,.0f}", "score": None}

    if other_store_prices:
        other_med = statistics.median(other_store_prices)
        if other_med > 0 and current < other_med * 0.6:
            return {"flag": True, "direction": "down",
                    "reason": f"<60% of other stores' median ₹{other_med:,.0f}", "score": None}

    return {"flag": False, "direction": None, "reason": "", "score": None}


def compute_stats(current: float, history: list[float]) -> dict:
    n = len(history)
    if n == 0:
        return {"n": 0, "current": current}
    low, high, median = min(history), max(history), statistics.median(history)
    return {
        "n": n,
        "current": current,
        "low": low,
        "high": high,
        "median": median,
        "vs_low_pct": round((current - low) / low * 100, 1),
        "vs_median_pct": round((current - median) / median * 100, 1),
        "pricier_share_pct": round(sum(1 for h in history if h > current) / n * 100),
    }


def evaluate_budget(price: float, target: float | None) -> str | None:
    if target is None or target <= 0:
        return None
    diff = abs(target - price)
    if price <= target:
        return f"Within your budget of ₹{target:,.0f} (₹{diff:,.0f} under)"
    return f"Above your budget of ₹{target:,.0f} (₹{diff:,.0f} over)"


def recommend_buying_price(current: float, stats: dict) -> float:
    """Deterministically compute a recommended buying price in Python."""
    if stats.get("n", 0) >= 3:
        raw = min(stats["low"] * 1.03, stats["median"] * 0.90, current)
    else:
        raw = current * 0.90
    step = 100 if raw >= 1000 else (10 if raw >= 100 else 1)
    return float(max(step, round(raw / step) * step))


def rule_based_verdict(price: float, target: float | None, stats: dict,
                       recommended_price: float | None = None) -> dict:
    ref = recommended_price if (not target or target <= 0) else target
    label = "recommended buying price" if (not target or target <= 0) else "your target"
    if ref and price <= ref:
        reason = f"Price is at or below {label} of ₹{ref:,.0f}."
        if stats.get("n", 0) >= 5 and price <= stats["low"] * 1.05:
            reason += " It is also within 5% of the recorded low."
        return {"verdict": "BUY NOW", "confidence": 60, "reason": reason, "next_sale": "unknown"}
    gap = ((price - ref) / ref * 100) if ref else 0
    return {
        "verdict": "WAIT",
        "confidence": 60,
        "reason": f"Price is {gap:.0f}% above {label} of ₹{ref:,.0f}.",
        "next_sale": "unknown",
    }


def build_prompt(product: Product, best, stats: dict, past: list, events: str, now: datetime,
                 recommended_price: float | None = None, has_user_target: bool = True) -> str:
    if stats["n"]:
        stat_text = (
            f"history points: {stats['n']}; lowest ₹{stats['low']:,.0f}; highest ₹{stats['high']:,.0f}; "
            f"median ₹{stats['median']:,.0f}; current is {stats['vs_low_pct']}% vs low, "
            f"{stats['vs_median_pct']}% vs median; cheaper than {stats['pricier_share_pct']}% of past readings"
        )
    else:
        stat_text = "no price history yet (first run)"
    past_text = "\n".join(
        f"- {r['run_ts'][:10]}: {r['verdict']} at "
        + (f"₹{r['current_price']:,.0f}" if r["current_price"] is not None else "no price")
        for r in past
    ) or "none"
    rec = recommended_price or recommend_buying_price(best.price, stats)
    budget_note = evaluate_budget(best.price, product.target_price if has_user_target else None)
    return f"""You are a careful Indian-market shopping advisor. Decide BUY NOW or WAIT based on market value and timing.
Use ONLY the evidence below. Do not invent sale dates or prices. If evidence is thin, say so and lean WAIT.

Today: {now.strftime('%d %B %Y')}
Product: {product.name}
Current best price: ₹{best.price:,.0f} at {best.store} (source: {best.source})
Agent recommended buying price: ₹{rec:,.0f}
User budget check (separate from market timing): {budget_note or 'no user budget set'}
Price statistics: {stat_text}
Previous verdicts:
{past_text}
Web results about upcoming sales / successor launches:
{events}

Rules:
- BUY NOW if price is at/below the recommended buying price (or a strong historical deal) and no clearly better deal is likely within ~14 days.
- WAIT if price is above the recommended buying price without strong deal evidence, or a major sale/successor launch within ~14 days is likely to cut the price.
- Keep "reason" under 40 words.

Reply with JSON only:
{{"verdict": "BUY NOW" or "WAIT", "confidence": 0-100, "reason": "...", "next_sale": "name/date or unknown"}}"""


def _extract_json_dict(text: str) -> dict | None:
    if not text:
        return None
    cleaned = re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.MULTILINE).strip()
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if not match:
            return None
        try:
            data = json.loads(match.group(0))
        except json.JSONDecodeError:
            return None
    return data if isinstance(data, dict) else None


def parse_llm_json(text: str) -> dict | None:
    data = _extract_json_dict(text)
    if not data:
        return None
    verdict = str(data.get("verdict", "")).strip().upper()
    if verdict in ("BUY", "BUY NOW"):
        verdict = "BUY NOW"
    elif verdict == "WAIT":
        verdict = "WAIT"
    else:
        return None
    try:
        confidence = max(0, min(100, int(float(data.get("confidence", 50)))))
    except (TypeError, ValueError):
        confidence = 50
    return {
        "verdict": verdict,
        "confidence": confidence,
        "reason": str(data.get("reason", ""))[:300],
        "next_sale": str(data.get("next_sale", "unknown"))[:120],
    }


def ask_gemini_json(prompt: str) -> tuple[dict | None, str]:
    """Call Gemini with JSON response mode and return (parsed_dict, model_name)."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        log.info("GEMINI_API_KEY not set; skipping Gemini call")
        return None, "rules"
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        log.warning("google-genai not installed; skipping Gemini call")
        return None, "rules"

    client = genai.Client(api_key=api_key)
    models = [m.strip() for m in os.environ.get("GEMINI_MODELS", DEFAULT_MODELS).split(",") if m.strip()]
    for model in models:
        for attempt in range(2):
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json", temperature=0.2, max_output_tokens=2048),
                )
                parsed = _extract_json_dict(resp.text)
                if parsed:
                    return parsed, model
                log.warning("unparseable reply from %s", model)
                break
            except Exception as exc:
                log.warning("Gemini %s attempt %d failed: %s", model, attempt + 1, exc)
                time.sleep(3 * (attempt + 1))
    return None, "rules"


def ask_gemini(prompt: str) -> tuple[dict | None, str]:
    raw, model = ask_gemini_json(prompt)
    if not raw:
        return None, "rules"
    parsed = parse_llm_json(json.dumps(raw))
    return (parsed, model) if parsed else (None, "rules")
