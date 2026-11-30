#!/usr/bin/env python3
"""Autonomous price-tracking & "Buy vs. Wait" decision agent (zero-cost stack).

Pipeline per product:
  1. Collect prices   -> direct product URLs + DuckDuckGo search (retailer pages / snippets)
  2. Store history    -> SQLite (price_tracker.db)
  3. Compute stats    -> historical low / median / percentile (plain Python, deterministic)
  4. Check events     -> upcoming sales + successor launches via web search
  5. Decide           -> Gemini returns BUY NOW / WAIT as JSON (rule-based fallback if it fails)
  6. Alert            -> Telegram (or WhatsApp via CallMeBot) when price <= target or verdict == BUY NOW

Usage:
  python price_agent.py                 # check all products (what Task Scheduler calls)
  python price_agent.py --inbox         # read new Telegram messages once, reply, exit
  python price_agent.py --listen        # stay running and answer Telegram instantly
  python price_agent.py --telegram-setup / --test-telegram
  python price_agent.py --dry-run       # no alerts sent
  python price_agent.py --no-llm        # skip Gemini, use rule-based verdict
  python price_agent.py --history "Sony WH-1000XM5"
  python price_agent.py --test-whatsapp

Managing products without editing JSON:
  python price_agent.py --add "Sony WH-1000XM5" 22000 --url https://www.amazon.in/dp/XXXX
  python price_agent.py --import-file my_products.txt     # lines: name | target | optional url
  python price_agent.py --list
  python price_agent.py --remove "Sony WH-1000XM5"
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sqlite3
import statistics
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "price_tracker.db"
CONFIG_PATH = BASE_DIR / "products.json"
LOG_PATH = BASE_DIR / "price_agent.log"

# Model names change often: override with GEMINI_MODELS in .env (comma separated, tried in order).
DEFAULT_MODELS = "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-2.5-flash"

RETAILERS = (
    "amazon.in", "flipkart.com", "croma.com", "reliancedigital.in", "vijaysales.com",
    "tatacliq.com", "myntra.com", "ajio.com", "nykaa.com", "jiomart.com",
    "blinkit.com", "zeptonow.com", "bigbasket.com", "swiggy.com",
)
PLAUSIBLE_LOW, PLAUSIBLE_HIGH = 0.25, 4.0   # accepted price range as a multiple of target price
MAX_PAGE_FETCHES = 3                        # retailer pages fetched per product per run
DEBUG_DIR = BASE_DIR / "debug"
MAX_DEBUG_FILES = 10
SUDDEN_DROP_RATIO = 0.6                     # >=40% drop vs last best price requires 2-store confirmation
FAILURE_NOTIFY_STREAK = 3
ALERT_COOLDOWN_HOURS = 24
HISTORY_DAYS = 180
REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-IN,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml",
}

log = logging.getLogger("price_agent")


# --------------------------------------------------------------------------- setup helpers
def setup_logging() -> None:
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(LOG_PATH, maxBytes=512_000, backupCount=2, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stdout is not None:  # pythonw.exe (Task Scheduler) has no console
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(sh)


def load_env(path: Path = BASE_DIR / ".env") -> None:
    """Tiny .env loader (avoids an extra dependency). Real env vars win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass
class Product:
    name: str
    target_price: float
    query: str = ""
    urls: tuple = ()


def load_products(path: Path = CONFIG_PATH) -> list[Product]:
    data = json.loads(path.read_text(encoding="utf-8"))
    products = []
    for item in data.get("products", []):
        target = float(item["target_price"])
        if target <= 0:
            raise ValueError(f"target_price must be positive for {item.get('name')}")
        name = item["name"].strip()
        products.append(Product(
            name=name,
            target_price=target,
            query=item.get("query") or f"{name} price India buy",
            urls=tuple(item.get("urls", [])),
        ))
    return products


def _read_config(path: Path) -> dict:
    if not path.exists():
        return {"products": []}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_config(path: Path, data: dict) -> None:
    """Atomic write: the scheduled run may read the file while the Telegram inbox edits it."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def parse_target(text: str) -> float:
    value = _to_float(re.sub(r"[₹\s]|rs\.?|inr", "", str(text), flags=re.IGNORECASE))
    if value is None:
        raise ValueError(f"invalid target price: {text!r}")
    return value


def parse_product_line(line: str) -> dict | None:
    """'Sony WH-1000XM5 | 22000 | https://url1 https://url2' -> dict. Blank/# lines -> None."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    parts = [p.strip() for p in line.split("|")]
    if len(parts) < 2 or not parts[0]:
        raise ValueError(f"expected 'name | target | optional url', got: {line!r}")
    urls = parts[2].split() if len(parts) > 2 else []
    return {"name": parts[0], "target_price": parse_target(parts[1]), "urls": urls}


def add_product(path: Path, name: str, target: float, urls=()) -> str:
    """Add or update (matched by name, case-insensitive). Returns 'added' or 'updated'."""
    data = _read_config(path)
    products = data.setdefault("products", [])
    for item in products:
        if item["name"].strip().lower() == name.strip().lower():
            item["target_price"] = target
            item["urls"] = list(dict.fromkeys([*item.get("urls", []), *urls]))
            _write_config(path, data)
            return "updated"
    products.append({"name": name.strip(), "target_price": target, "urls": list(urls)})
    _write_config(path, data)
    return "added"


def remove_product(path: Path, name: str) -> bool:
    data = _read_config(path)
    before = len(data.get("products", []))
    data["products"] = [p for p in data.get("products", []) if p["name"].strip().lower() != name.strip().lower()]
    _write_config(path, data)
    return len(data["products"]) < before


def import_products(path: Path, text_file: Path) -> tuple[int, list[str]]:
    """Bulk import from a text file. Returns (count_imported, error_messages)."""
    count, errors = 0, []
    for number, line in enumerate(text_file.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            item = parse_product_line(line)
        except ValueError as exc:
            errors.append(f"line {number}: {exc}")
            continue
        if item:
            add_product(path, item["name"], item["target_price"], item["urls"])
            count += 1
    return count, errors


def list_products(conn, path: Path) -> None:
    products = _read_config(path).get("products", [])
    if not products:
        print("No products tracked yet. Add one with: python price_agent.py --add \"Name\" 22000")
        return
    print(f"{'#':>2}  {'Product':<38} {'Target':>10}  {'Last price':>10}")
    for i, item in enumerate(products, start=1):
        row = conn.execute(
            "SELECT price FROM prices WHERE product=? AND is_best=1 ORDER BY run_ts DESC LIMIT 1",
            (item["name"],),
        ).fetchone()
        last = f"₹{row['price']:,.0f}" if row else "-"
        print(f"{i:>2}  {item['name'][:38]:<38} ₹{item['target_price']:>8,.0f}  {last:>10}")


# --------------------------------------------------------------------------- price parsing
PRICE_RE = re.compile(
    r"(?:₹|Rs\.?|INR)\s*([0-9]{1,3}(?:,[0-9]{2,3})+(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)


def _to_float(value) -> float | None:
    try:
        cleaned = re.sub(r"[₹,\s]|rs\.?|inr", "", str(value), flags=re.IGNORECASE)
        number = float(cleaned)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def extract_prices(text: str) -> list[float]:
    """All rupee amounts in free text, ignoring EMI / per-month figures."""
    prices = []
    for match in PRICE_RE.finditer(text or ""):
        tail = text[match.end(): match.end() + 18].lower()
        if "emi" in tail or "/m" in tail or "per month" in tail or "month" in tail:
            continue
        value = _to_float(match.group(1))
        if value:
            prices.append(value)
    return prices


def _price_from_jsonld(node) -> float | None:
    """Extract price from JSON-LD, preferring Product/Offer nodes over arbitrary nested dicts."""
    if isinstance(node, list):
        for item in node:
            found = _price_from_jsonld(item)
            if found:
                return found
        return None
    if not isinstance(node, dict):
        return None

    node_type = str(node.get("@type", "")).lower()
    if any(t in node_type for t in ("product", "offer")) or not node_type:
        for key in ("price", "lowPrice"):
            if key in node:
                found = _to_float(node[key])
                if found:
                    return found
        if "offers" in node:
            found = _price_from_jsonld(node["offers"])
            if found:
                return found

    for key, value in node.items():
        if key == "offers":
            continue
        if isinstance(value, (dict, list)):
            found = _price_from_jsonld(value)
            if found:
                return found
    return None


def extract_price_from_html(html: str) -> tuple[float | None, str]:
    """Return (price, page_title). Tries JSON-LD, meta tags, Amazon selector, itemprop."""
    soup = BeautifulSoup(html, "html.parser")
    title = (soup.title.string or "").strip() if soup.title and soup.title.string else ""

    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except (json.JSONDecodeError, TypeError):
            continue
        price = _price_from_jsonld(data)
        if price:
            return price, title

    for prop in ("product:price:amount", "og:price:amount"):
        meta = soup.find("meta", attrs={"property": prop}) or soup.find("meta", attrs={"name": prop})
        if meta and meta.get("content"):
            price = _to_float(meta["content"])
            if price:
                return price, title

    amazon = soup.select_one("span.a-price span.a-offscreen")
    if amazon:
        prices = extract_prices(amazon.get_text()) or [_to_float(amazon.get_text().replace("₹", ""))]
        if prices and prices[0]:
            return prices[0], title

    node = soup.find(attrs={"itemprop": "price"})
    if node:
        price = _to_float(node.get("content") or node.get_text())
        if price:
            return price, title
    return None, title


def _save_debug_html(url: str, html: str, reason: str) -> None:
    """Save failed HTML (bounded to MAX_DEBUG_FILES) so parser fixes are fast."""
    try:
        DEBUG_DIR.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        host = re.sub(r"[^a-z0-9._-]+", "_", store_name(url) or "page")
        path = DEBUG_DIR / f"{stamp}_{host}_{reason}.html"
        path.write_text(html[:200_000], encoding="utf-8", errors="replace")
        files = sorted(DEBUG_DIR.glob("*.html"), key=lambda p: p.stat().st_mtime)
        for old in files[:-MAX_DEBUG_FILES]:
            old.unlink(missing_ok=True)
    except OSError:
        pass


def fetch_page_price(url: str) -> tuple[float | None, str]:
    try:
        resp = requests.get(url, headers=REQUEST_HEADERS, timeout=15)
    except requests.RequestException as exc:
        log.warning("fetch failed %s: %s", url, exc)
        return None, ""
    if resp.status_code != 200:
        log.warning("fetch %s -> HTTP %s", url, resp.status_code)
        return None, ""
    head = resp.text[:6000].lower()
    if "captcha" in head or "robot check" in head or "automated access" in head:
        log.warning("bot-check page for %s", url)
        _save_debug_html(url, resp.text, "botcheck")
        return None, ""
    price, title = extract_price_from_html(resp.text)
    if price is None:
        log.warning("no price selector matched for %s", url)
        _save_debug_html(url, resp.text, "noprice")
    return price, title


def store_name(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def is_retailer(url: str) -> bool:
    host = store_name(url)
    return any(host == d or host.endswith("." + d) for d in RETAILERS)


def plausible(price: float, target: float | None) -> bool:
    if not target:  # unknown target (market lookup for a chat-added product)
        return price >= 100
    return target * PLAUSIBLE_LOW <= price <= target * PLAUSIBLE_HIGH


def name_matches(product_name: str, text: str, threshold: float = 0.6) -> bool:
    tokens = [t for t in re.findall(r"[a-z0-9]+", product_name.lower()) if len(t) > 1 or t.isdigit()]
    if not tokens:
        return True
    haystack = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    hits = sum(1 for t in tokens if re.search(rf"\b{re.escape(t)}\b", haystack))
    return hits / len(tokens) >= threshold


# --------------------------------------------------------------------------- search + collection
def ddg_text(query: str, max_results: int = 8, region: str = "in-en") -> list[dict]:
    try:
        try:
            from ddgs import DDGS  # current package name
        except ImportError:
            from duckduckgo_search import DDGS  # legacy name
        with DDGS() as ddgs:
            return list(ddgs.text(query, region=region, max_results=max_results))
    except Exception as exc:  # search is best-effort; never crash the run
        log.warning("search failed for %r: %s", query, exc)
        return []


@dataclass
class Observation:
    store: str
    price: float
    url: str
    source: str  # "page" (parsed from retailer page) or "snippet" (from search result text)


def collect_observations(product: Product, search_fn=ddg_text, fetch_fn=fetch_page_price) -> list[Observation]:
    observations: list[Observation] = []

    for url in product.urls:  # URLs you supplied are trusted: no name matching
        price, _ = fetch_fn(url)
        if price and plausible(price, product.target_price):
            observations.append(Observation(store_name(url), price, url, "page"))

    page_fetches = 0
    for result in search_fn(product.query):
        url = result.get("href", "")
        if not url or url in product.urls or not is_retailer(url):
            continue
        text = f"{result.get('title', '')} {result.get('body', '')}"
        if not name_matches(product.name, text):
            continue
        if page_fetches < MAX_PAGE_FETCHES:
            page_fetches += 1
            price, title = fetch_fn(url)
            if price and plausible(price, product.target_price) and name_matches(product.name, title or text):
                observations.append(Observation(store_name(url), price, url, "page"))
                continue
        snippet_prices = [p for p in extract_prices(text) if plausible(p, product.target_price)]
        if snippet_prices:
            observations.append(Observation(store_name(url), min(snippet_prices), url, "snippet"))
    return observations


def pick_best(observations: list[Observation]) -> Observation | None:
    pages = [o for o in observations if o.source == "page"]
    pool = pages or observations
    return min(pool, key=lambda o: o.price) if pool else None


def get_event_context(product: Product, now: datetime, search_fn=ddg_text) -> str:
    """Upcoming sales + successor/launch chatter, trimmed to keep the prompt small."""
    queries = [
        f"upcoming sale India {now.strftime('%B %Y')} Amazon Great Indian Festival Flipkart Big Billion Days",
        f"{product.name} successor new model launch India",
    ]
    lines = []
    for q in queries:
        for r in search_fn(q, max_results=4)[:4]:
            title = (r.get("title") or "").strip()
            body = (r.get("body") or "").strip().replace("\n", " ")[:180]
            if title:
                lines.append(f"- {title}: {body}")
    return "\n".join(lines) if lines else "No event information found."


# --------------------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_ts TEXT NOT NULL,
    product TEXT NOT NULL,
    store TEXT,
    price REAL NOT NULL,
    url TEXT,
    source TEXT,
    is_best INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_prices_product_ts ON prices(product, run_ts);
CREATE TABLE IF NOT EXISTS verdicts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_ts TEXT NOT NULL,
    product TEXT NOT NULL,
    verdict TEXT NOT NULL,
    confidence INTEGER,
    reason TEXT,
    current_price REAL,
    store TEXT,
    target_price REAL,
    engine TEXT,
    alerted INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_verdicts_product_ts ON verdicts(product, run_ts);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def connect(db_path: Path = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30)  # scheduled runs can overlap
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    return conn


def save_observations(conn, run_ts: str, product: str, observations: list[Observation], best: Observation) -> None:
    conn.executemany(
        "INSERT INTO prices(run_ts, product, store, price, url, source, is_best) VALUES (?,?,?,?,?,?,?)",
        [(run_ts, product, o.store, o.price, o.url, o.source, 1 if o is best else 0) for o in observations],
    )
    conn.commit()


def history_prices(conn, product: str, days: int = HISTORY_DAYS, now: datetime | None = None) -> list[float]:
    since = ((now or datetime.now()) - timedelta(days=days)).isoformat(timespec="seconds")
    rows = conn.execute(
        "SELECT price FROM prices WHERE product=? AND is_best=1 AND run_ts>=? ORDER BY run_ts",
        (product, since),
    ).fetchall()
    return [r["price"] for r in rows]


def recent_verdicts(conn, product: str, limit: int = 5) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT run_ts, verdict, current_price, reason FROM verdicts WHERE product=? ORDER BY id DESC LIMIT ?",
        (product, limit),
    ).fetchall()


def save_verdict(conn, run_ts, product: Product, price, store, verdict: dict, engine: str, alerted: bool) -> None:
    conn.execute(
        "INSERT INTO verdicts(run_ts, product, verdict, confidence, reason, current_price, store,"
        " target_price, engine, alerted) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (run_ts, product.name, verdict["verdict"], verdict.get("confidence"), verdict.get("reason"),
         price, store, product.target_price, engine, 1 if alerted else 0),
    )
    conn.commit()


def last_alert_price(conn, product: str, hours: int = ALERT_COOLDOWN_HOURS, now: datetime | None = None):
    since = ((now or datetime.now()) - timedelta(hours=hours)).isoformat(timespec="seconds")
    row = conn.execute(
        "SELECT current_price FROM verdicts WHERE product=? AND alerted=1 AND run_ts>=? ORDER BY id DESC LIMIT 1",
        (product, since),
    ).fetchone()
    return row["current_price"] if row else None


def last_best_price(conn, product: str) -> float | None:
    row = conn.execute(
        "SELECT price FROM prices WHERE product=? AND is_best=1 ORDER BY run_ts DESC, id DESC LIMIT 1",
        (product,),
    ).fetchone()
    return row["price"] if row else None


def consecutive_failures(conn, product: str, limit: int = 10) -> int:
    rows = conn.execute(
        "SELECT engine FROM verdicts WHERE product=? ORDER BY id DESC LIMIT ?",
        (product, limit),
    ).fetchall()
    streak = 0
    for r in rows:
        if r["engine"] == "none":
            streak += 1
        else:
            break
    return streak


# --------------------------------------------------------------------------- stats + decision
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


def rule_based_verdict(price: float, target: float, stats: dict) -> dict:
    if price <= target:
        reason = f"Price is at or below your target of ₹{target:,.0f}."
        if stats.get("n", 0) >= 5 and price <= stats["low"] * 1.05:
            reason += " It is also within 5% of the recorded low."
        return {"verdict": "BUY NOW", "confidence": 60, "reason": reason, "next_sale": "unknown"}
    gap = (price - target) / target * 100
    return {"verdict": "WAIT", "confidence": 60,
            "reason": f"Price is {gap:.0f}% above your target of ₹{target:,.0f}.", "next_sale": "unknown"}


def build_prompt(product: Product, best: Observation, stats: dict, past: list, events: str, now: datetime) -> str:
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
    return f"""You are a careful Indian-market shopping advisor. Decide BUY NOW or WAIT.
Use ONLY the evidence below. Do not invent sale dates or prices. If evidence is thin, say so and lean WAIT.

Today: {now.strftime('%d %B %Y')}
Product: {product.name}
User target price: ₹{product.target_price:,.0f}
Current best price: ₹{best.price:,.0f} at {best.store} (source: {best.source})
Price statistics: {stat_text}
Previous verdicts:
{past_text}
Web results about upcoming sales / successor launches:
{events}

Rules:
- BUY NOW if price is at/below target and no clearly better deal is likely within ~14 days.
- WAIT if price is above target, or a major sale/successor launch within ~14 days is likely to cut the price.
- Keep "reason" under 40 words.

Reply with JSON only:
{{"verdict": "BUY NOW" or "WAIT", "confidence": 0-100, "reason": "...", "next_sale": "name/date or unknown"}}"""


def parse_llm_json(text: str) -> dict | None:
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
    if not isinstance(data, dict):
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


def ask_gemini(prompt: str) -> tuple[dict | None, str]:
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        log.info("GEMINI_API_KEY not set; using rule-based verdict")
        return None, "rules"
    try:
        from google import genai
        from google.genai import types
    except ImportError:
        log.warning("google-genai not installed; using rule-based verdict")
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
                parsed = parse_llm_json(resp.text)
                if parsed:
                    return parsed, model
                log.warning("unparseable reply from %s", model)
                break
            except Exception as exc:
                log.warning("Gemini %s attempt %d failed: %s", model, attempt + 1, exc)
                time.sleep(3 * (attempt + 1))
    return None, "rules"


# --------------------------------------------------------------------------- alerting
def send_whatsapp(text: str) -> bool:
    phone, apikey = os.environ.get("CALLMEBOT_PHONE"), os.environ.get("CALLMEBOT_APIKEY")
    if not phone or not apikey:
        log.warning("CALLMEBOT_PHONE / CALLMEBOT_APIKEY missing; cannot send WhatsApp message")
        return False
    try:
        resp = requests.get(
            "https://api.callmebot.com/whatsapp.php",
            params={"phone": phone, "text": text, "apikey": apikey},
            timeout=20,
        )
    except requests.RequestException as exc:
        log.warning("WhatsApp send failed: %s", exc)
        return False
    ok = resp.status_code == 200
    if not ok:
        log.warning("CallMeBot HTTP %s: %s", resp.status_code, resp.text[:200])
    return ok


def format_alert(product: Product, best: Observation, stats: dict, verdict: dict) -> str:
    lines = [
        f"{verdict['verdict']}: {product.name}",
        f"Price: ₹{best.price:,.0f} at {best.store} (target ₹{product.target_price:,.0f})",
    ]
    if stats.get("n"):
        lines.append(f"Recorded low: ₹{stats['low']:,.0f} | median: ₹{stats['median']:,.0f}")
    lines.append(f"Why: {verdict['reason']}")
    if verdict.get("next_sale") and verdict["next_sale"].lower() != "unknown":
        lines.append(f"Upcoming: {verdict['next_sale']}")
    lines.append(best.url)
    return "\n".join(lines)


def should_alert(price: float, target: float, verdict: str, source: str = "page") -> bool:
    """Only page-verified prices may trigger a BUY NOW / target alert."""
    if source != "page":
        return False
    return price <= target or verdict == "BUY NOW"


def is_sudden_drop(last_price: float | None, current_price: float) -> bool:
    """True when price drops >=40% from the last recorded best price."""
    return last_price is not None and current_price <= last_price * SUDDEN_DROP_RATIO


def cooldown_allows(last_price: float | None, price: float) -> bool:
    """Alert if nothing was sent recently, or the price dropped >=2% since the last alert."""
    return last_price is None or price < last_price * 0.98


# --------------------------------------------------------------------------- Telegram chat interface
HELP_TEXT = (
    "Tell me what to track:\n"
    "• Sony WH-1000XM5 under 22000\n"
    "• I'm looking for iPhone 15 below 60k\n"
    "• Just a name (e.g. Boat Airdopes 141) and I'll set the target 10% below the market price\n"
    "• Several products: send one per line\n\n"
    "/list - what I'm tracking\n"
    "/target 2 20000 - change the target of item 2\n"
    "/url 2 https://... - attach a direct product link\n"
    "/history 2 - recent prices and recorded low\n"
    "/remove 2 - stop tracking item 2\n"
    "/check - check all prices now"
)
MAX_ITEMS_PER_MESSAGE = 8
UNIT_MULTIPLIER = {"k": 1_000, "thousand": 1_000, "lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000}

PRICE_TAIL = re.compile(
    r"(?P<kw>\b(?:under|below|within|upto|up\s+to|less\s+than|max|maximum|around|budget|at|for)\b|<=?)?"
    r"\s*(?P<cur>₹|rs\.?|inr)?\s*"
    r"(?P<num>\d[\d,]*(?:\.\d+)?)\s*(?P<unit>k|thousand|lakhs?|lacs?)?\s*$",
    re.IGNORECASE,
)
TRACK_PREFIX = re.compile(
    r"^\s*(?:[-*•]\s+|\d+[.)]\s+)?"
    r"(?:/track(?:@\w+)?\b\s*|(?:please\s+)?(?:track|watch|add|find|buy)\s+|"
    r"(?:i(?:'|’)?m|i\s+am)\s+looking\s+(?:for|to\s+buy)\s+|looking\s+for\s+|i\s+want\s+(?:to\s+buy\s+)?|)",
    re.IGNORECASE,
)


def split_name_and_price(text: str, strict: bool = True) -> tuple[str, float | None]:
    """'Sony WH-1000XM5 under 22k' -> ('Sony WH-1000XM5', 22000.0).

    In strict mode a bare number only counts as a price when it is >= 1000, so model names
    such as 'iPhone 15' are not mistaken for a price. Keywords (under/below/₹/k) always count.
    """
    s = text.strip().rstrip(" .!?,")
    clean = lambda v: v.strip(" ,-–—:")
    match = PRICE_TAIL.search(s)
    if not match:
        return clean(s), None
    number = _to_float(match.group("num"))
    unit = (match.group("unit") or "").lower()
    if number is None:
        return clean(s), None
    value = number * UNIT_MULTIPLIER.get(unit, 1)
    explicit = bool(match.group("kw") or match.group("cur") or unit)
    if value < 100 or (strict and not explicit and value < 1000):
        return clean(s), None
    return clean(s[: match.start()]), value


def parse_command(text: str) -> dict:
    s = (text or "").strip()
    if not s:
        return {"cmd": "empty"}
    first, _, rest = s.partition(" ")
    word = re.sub(r"@\w+$", "", first.lower())
    rest = rest.strip()
    if word in ("/start", "/help", "help"):
        return {"cmd": "help"}
    if word in ("/list", "/products") or (word == "list" and not rest):
        return {"cmd": "list"}
    if word == "/check" or (word == "check" and not rest):
        return {"cmd": "check"}
    if word in ("/remove", "/untrack", "remove", "untrack"):
        return {"cmd": "remove", "arg": rest}
    if word == "/target":
        return {"cmd": "target", "arg": rest}
    if word == "/url":
        return {"cmd": "url", "arg": rest}
    if word == "/history":
        return {"cmd": "history", "arg": rest}
    items = []
    for line in s.splitlines():
        line = TRACK_PREFIX.sub("", line, count=1).strip()
        if not line:
            continue
        urls = re.findall(r"https?://\S+", line)
        cleaned = re.sub(r"https?://\S+", "", line).strip()
        name, price = split_name_and_price(cleaned)
        if len(name) >= 3 or urls:
            entry = {"name": name, "target": price}
            if urls:
                entry["urls"] = urls
            items.append(entry)
    return {"cmd": "track", "items": items}


def estimate_market_price(observations: list[Observation]) -> float | None:
    pool = [o.price for o in observations if o.source == "page"] or [o.price for o in observations]
    if not pool:
        return None
    median = statistics.median(pool)
    kept = [p for p in pool if 0.5 * median <= p <= 2 * median]
    return statistics.median(kept) if kept else median


def find_in_config(path: Path, ident: str) -> tuple[str | None, str | None]:
    """Resolve '2' (list position) or part of a name to a tracked product name."""
    names = [p["name"] for p in _read_config(path).get("products", [])]
    ident = ident.strip()
    if not ident:
        return None, "Tell me which one: a number from /list or part of the name."
    if ident.isdigit():
        index = int(ident) - 1
        if 0 <= index < len(names):
            return names[index], None
        return None, f"There is no item number {ident}. Send /list to see them."
    matches = [n for n in names if ident.lower() in n.lower()]
    if len(matches) == 1:
        return matches[0], None
    if not matches:
        return None, f"I'm not tracking anything matching '{ident}'."
    return None, "That matches several items: " + ", ".join(matches)


def add_url_to_product(path: Path, name: str, url: str) -> bool:
    """Attach a direct product URL to an existing tracked product."""
    data = _read_config(path)
    for item in data.get("products", []):
        if item["name"].strip().lower() == name.strip().lower():
            item["urls"] = list(dict.fromkeys([*item.get("urls", []), url]))
            _write_config(path, data)
            return True
    return False


def product_history_text(conn, name: str, limit: int = 8) -> str:
    rows = conn.execute(
        "SELECT run_ts, store, price, source FROM prices WHERE product=? AND is_best=1 ORDER BY run_ts DESC, id DESC LIMIT ?",
        (name, limit),
    ).fetchall()
    if not rows:
        return f"No price history yet for {name}."
    prices = [r["price"] for r in rows]
    lines = [
        f"{name} (last {len(rows)}):",
        f"Low: ₹{min(prices):,.0f} | Median: ₹{statistics.median(prices):,.0f}",
    ]
    for r in rows:
        lines.append(f"• {r['run_ts'][:10]}: ₹{r['price']:,.0f} ({r['store']}, {r['source']})")
    return "\n".join(lines)


def product_list_text(conn, path: Path) -> str:
    products = _read_config(path).get("products", [])
    if not products:
        return "I'm not tracking anything yet. Send me a product name, e.g. 'Sony WH-1000XM5 under 22000'."
    lines = []
    for i, item in enumerate(products, start=1):
        row = conn.execute(
            "SELECT price, store FROM prices WHERE product=? AND is_best=1 ORDER BY run_ts DESC LIMIT 1",
            (item["name"],),
        ).fetchone()
        last = f", now ₹{row['price']:,.0f} ({row['store']})" if row else ", no price yet"
        lines.append(f"{i}. {item['name']} - target ₹{item['target_price']:,.0f}{last}")
    return "\n".join(lines)


def run_all(conn, products: list[Product], *, dry_run=False, use_llm=True, pause: float = 4,
            search_fn=ddg_text, fetch_fn=fetch_page_price) -> list[dict]:
    results = []
    for index, product in enumerate(products):
        try:
            results.append(process_product(conn, product, dry_run=dry_run, use_llm=use_llm,
                                           search_fn=search_fn, fetch_fn=fetch_fn))
        except Exception:  # one bad product must not stop the rest
            log.exception("Unhandled error while processing %s", product.name)
            results.append({"product": product.name, "price": None, "verdict": "WAIT", "alerted": False})
        if pause and index < len(products) - 1:
            time.sleep(pause)  # stay polite to search + under Gemini free-tier RPM
    return results


def _clean_page_title(title: str, fallback: str) -> str:
    cleaned = re.sub(
        r"\s*(?:Price\s*[-|:].*|[-|:]\s*(?:Amazon\.in|Flipkart\.com|Blinkit|Buy Online.*|Price in India.*))$",
        "", title or "", flags=re.IGNORECASE,
    ).strip()
    if len(cleaned) > 60:
        cleaned = cleaned[:60].rsplit(" ", 1)[0].strip()
    return cleaned if len(cleaned) >= 3 else fallback


def _track_one(conn, path, item, reply, kw) -> None:
    name, target, urls = item["name"], item["target"], item.get("urls", ())
    if not name and urls:
        _, page_title = kw["fetch_fn"](urls[0])
        name = _clean_page_title(page_title, store_name(urls[0]) or "Tracked product")
    if target is None:
        reply(f"Looking up the market price for {name}...")
        probe = collect_observations(Product(name, 0, f"{name} price India buy", tuple(urls)),
                                     kw["search_fn"], kw["fetch_fn"])
        market = estimate_market_price(probe)
        if market is None:
            reply(f"I couldn't find prices for '{name}'. Send it with a target, e.g. '{name} under 20000'.")
            return
        target = float(round(market * 0.9 / 100) * 100)
        reply(f"Market price is about ₹{market:,.0f}, so I set your target 10% lower at ₹{target:,.0f}. "
              "Change it any time with /target.")
    result = add_product(path, name, target, urls)
    reply(f"{result.capitalize()}: {name} (target ₹{target:,.0f}). Checking now...")
    product = next((p for p in load_products(path) if p.name.lower() == name.lower()), None)
    if product is None:
        return
    outcome = process_product(conn, product, dry_run=kw["dry_run"], use_llm=kw["use_llm"],
                              search_fn=kw["search_fn"], fetch_fn=kw["fetch_fn"])
    if outcome["price"] is None:
        reply("I couldn't read a price yet. I'll keep trying on the scheduled runs. "
              "Adding a direct product link usually fixes this.")
    elif not outcome["alerted"]:
        reply(f"First check: ₹{outcome['price']:,.0f} -> {outcome['verdict']}.")


def handle_text(conn, config_path: Path, text: str, reply, *, search_fn=ddg_text, fetch_fn=fetch_page_price,
                use_llm=True, dry_run=False, pause: float = 2) -> None:
    kw = {"search_fn": search_fn, "fetch_fn": fetch_fn, "use_llm": use_llm, "dry_run": dry_run}
    cmd = parse_command(text)
    kind = cmd["cmd"]
    if kind in ("help", "empty"):
        reply(HELP_TEXT)
    elif kind == "list":
        reply(product_list_text(conn, config_path))
    elif kind == "remove":
        name, error = find_in_config(config_path, cmd["arg"])
        if error:
            reply(error)
        else:
            remove_product(config_path, name)
            reply(f"Stopped tracking {name}. Its price history is kept.")
    elif kind == "target":
        ident, price = split_name_and_price(cmd["arg"], strict=False)
        if price is None:
            reply("Use: /target 2 20000 (item number or name, then the price).")
            return
        name, error = find_in_config(config_path, ident)
        if error:
            reply(error)
        else:
            add_product(config_path, name, price)
            reply(f"Target for {name} is now ₹{price:,.0f}.")
    elif kind == "url":
        parts = cmd["arg"].rsplit(None, 1)
        if len(parts) != 2 or not parts[1].startswith(("http://", "https://")):
            reply("Use: /url 2 https://www.amazon.in/dp/... (item number or name, then the link).")
            return
        name, error = find_in_config(config_path, parts[0])
        if error:
            reply(error)
        else:
            add_url_to_product(config_path, name, parts[1])
            reply(f"Added link for {name}.")
    elif kind == "history":
        name, error = find_in_config(config_path, cmd["arg"])
        reply(error if error else product_history_text(conn, name))
    elif kind == "check":
        products = load_products(config_path) if config_path.exists() else []
        if not products:
            reply("Nothing to check yet. Send me a product name first.")
            return
        reply(f"Checking {len(products)} product(s). This can take a few minutes...")
        results = run_all(conn, products, dry_run=dry_run, use_llm=use_llm, pause=pause,
                          search_fn=search_fn, fetch_fn=fetch_fn)
        reply("\n".join(
            f"{i}. {r['product']}: " + (f"₹{r['price']:,.0f} -> {r['verdict']}" if r["price"] else "no price found")
            for i, r in enumerate(results, start=1)))
    else:
        items = cmd["items"]
        if not items:
            reply("I didn't catch a product name.\n\n" + HELP_TEXT)
            return
        if len(items) > MAX_ITEMS_PER_MESSAGE:
            reply(f"I'll handle the first {MAX_ITEMS_PER_MESSAGE} now. Send the rest in another message.")
        for item in items[:MAX_ITEMS_PER_MESSAGE]:
            try:
                _track_one(conn, config_path, item, reply, kw)
            except Exception:
                log.exception("Failed to track %s", item["name"])
                reply(f"Something went wrong while adding '{item['name']}'. Details are in price_agent.log.")


def tg_call(method: str, params: dict | None = None, timeout: int = 30):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        return None
    try:
        resp = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=params or {}, timeout=timeout)
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        # never log the exception text: requests includes the URL, which contains the bot token
        log.warning("Telegram %s failed (%s)", method, type(exc).__name__)
        return None
    if not data.get("ok"):
        log.warning("Telegram %s error: %s", method, data.get("description"))
        return None
    return data.get("result")


def sync_telegram_commands() -> bool:
    """Register bot commands in Telegram's '/' menu."""
    commands = [
        {"command": "list", "description": "Show tracked products"},
        {"command": "check", "description": "Check all prices now"},
        {"command": "target", "description": "Change target price (/target 2 20000)"},
        {"command": "url", "description": "Attach a product link (/url 2 https://...)"},
        {"command": "history", "description": "Recent prices and low (/history 2)"},
        {"command": "remove", "description": "Stop tracking (/remove 2)"},
        {"command": "help", "description": "Show usage examples"},
    ]
    return tg_call("setMyCommands", {"commands": commands}) is not None


def tg_send(text: str, chat_id: str | None = None) -> bool:
    chat = chat_id or os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not chat or not os.environ.get("TELEGRAM_BOT_TOKEN"):
        return False
    ok = True
    for start in range(0, len(text) or 1, 4000):
        ok = tg_call("sendMessage", {"chat_id": chat, "text": text[start:start + 4000],
                                     "disable_web_page_preview": True}) is not None and ok
    return ok


def tg_get_updates(offset: int, timeout: int = 0):
    return tg_call("getUpdates", {"offset": offset, "timeout": timeout, "allowed_updates": ["message"]},
                   timeout=timeout + 15)


def notify(text: str) -> bool:
    """Telegram if configured, else WhatsApp (CallMeBot)."""
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        if tg_send(text):
            return True
    return send_whatsapp(text)


def meta_get(conn, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def meta_set(conn, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))
    conn.commit()


def poll_inbox(conn, config_path: Path, *, timeout: int = 0, get_updates=None, send=None, **kw) -> int:
    """Read pending Telegram messages once. Only the chat in TELEGRAM_CHAT_ID is obeyed."""
    allowed = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not allowed:
        log.warning("TELEGRAM_CHAT_ID is not set; run --telegram-setup first")
        return 0
    get_updates = get_updates or tg_get_updates
    send = send or tg_send
    offset = int(meta_get(conn, "tg_offset", "0") or 0)
    handled = 0
    for update in get_updates(offset, timeout) or []:
        offset = update["update_id"] + 1
        meta_set(conn, "tg_offset", str(offset))  # advance first so a crash never replays a command
        message = update.get("message") or {}
        text = message.get("text")
        if str(message.get("chat", {}).get("id", "")) != allowed:
            log.warning("Ignored a message from an unauthorized chat")
            continue
        if not text:
            continue
        log.info("Telegram command: %s", text[:80].replace("\n", " | "))
        handle_text(conn, config_path, text, send, **kw)
        handled += 1
    return handled


def telegram_setup() -> int:
    if not os.environ.get("TELEGRAM_BOT_TOKEN"):
        print("Set TELEGRAM_BOT_TOKEN in .env first (create a bot with @BotFather).")
        return 1
    sync_telegram_commands()
    updates = tg_call("getUpdates", {}) or []
    chats = {}
    for update in updates:
        chat = (update.get("message") or {}).get("chat")
        if chat:
            chats[chat["id"]] = chat.get("first_name") or chat.get("title") or "?"
    if not chats:
        print("No messages found. Open your bot in Telegram, press Start, send 'hi', then run this again.")
        return 1
    for chat_id, name in chats.items():
        print(f"Chat id {chat_id}  ({name})")
    print("Put your id in .env as TELEGRAM_CHAT_ID=<id>")
    return 0


def listen_forever(conn, config_path: Path, **kw) -> None:
    sync_telegram_commands()
    log.info("Listening for Telegram messages (Ctrl+C to stop)")
    while True:
        try:
            poll_inbox(conn, config_path, timeout=50, **kw)
        except KeyboardInterrupt:
            raise
        except Exception:
            log.exception("Inbox error")
            time.sleep(5)


# --------------------------------------------------------------------------- orchestration
def process_product(conn, product: Product, *, dry_run=False, use_llm=True,
                    search_fn=ddg_text, fetch_fn=fetch_page_price, now: datetime | None = None) -> dict:
    now = now or datetime.now()
    run_ts = now.isoformat(timespec="seconds")
    log.info("Checking %s (target ₹%s)", product.name, f"{product.target_price:,.0f}")

    observations = collect_observations(product, search_fn, fetch_fn)
    best = pick_best(observations)
    if best is None:
        log.warning("No usable price found for %s", product.name)
        verdict = {"verdict": "WAIT", "confidence": 0, "reason": "No price could be retrieved this run.",
                   "next_sale": "unknown"}
        save_verdict(conn, run_ts, product, None, None, verdict, "none", False)
        streak = consecutive_failures(conn, product.name)
        if streak >= FAILURE_NOTIFY_STREAK and streak % FAILURE_NOTIFY_STREAK == 0 and not dry_run:
            notify(f"Price Agent: '{product.name}' failed to get a usable price {streak} runs in a row. "
                   "Send /url <item> <link> in Telegram to add a direct link.")
        return {"product": product.name, "price": None, "verdict": "WAIT", "alerted": False}

    prev_price = last_best_price(conn, product.name)       # read BEFORE saving this run
    history = history_prices(conn, product.name, now=now)  # read BEFORE saving this run
    stats = compute_stats(best.price, history)
    save_observations(conn, run_ts, product.name, observations, best)

    verdict, engine = None, "rules"
    if use_llm:
        events = get_event_context(product, now, search_fn)
        prompt = build_prompt(product, best, stats, recent_verdicts(conn, product.name), events, now)
        verdict, engine = ask_gemini(prompt)
    if verdict is None:
        verdict, engine = rule_based_verdict(best.price, product.target_price, stats), "rules"

    alerted = False
    confirmed_stores = len({o.store for o in observations if o.source == "page" and o.price <= best.price * 1.15})
    if not should_alert(best.price, product.target_price, verdict["verdict"], best.source):
        if best.source != "page" and should_alert(best.price, product.target_price, verdict["verdict"], "page"):
            log.info("Alert suppressed for %s: snippet-only price ₹%s", product.name, f"{best.price:,.0f}")
    elif is_sudden_drop(prev_price, best.price) and confirmed_stores < 2:
        log.warning("Sudden drop suppressed for %s: ₹%s -> ₹%s (single unverified source)",
                    product.name, f"{prev_price:,.0f}", f"{best.price:,.0f}")
    elif cooldown_allows(last_alert_price(conn, product.name, now=now), best.price):
        if dry_run:
            log.info("[dry-run] would send:\n%s", format_alert(product, best, stats, verdict))
        else:
            alerted = notify(format_alert(product, best, stats, verdict))
    else:
        log.info("Alert suppressed by cooldown for %s", product.name)

    save_verdict(conn, run_ts, product, best.price, best.store, verdict, engine, alerted)
    log.info("%s -> %s @ ₹%s (%s, %s) | %s", product.name, verdict["verdict"], f"{best.price:,.0f}",
             best.store, engine, verdict["reason"])
    return {"product": product.name, "price": best.price, "verdict": verdict["verdict"], "alerted": alerted}


def show_history(conn, name: str) -> None:
    rows = conn.execute(
        "SELECT run_ts, store, price, source FROM prices WHERE product=? AND is_best=1 ORDER BY run_ts DESC LIMIT 15",
        (name,),
    ).fetchall()
    if not rows:
        print(f"No history for {name!r}.")
        return
    for r in rows:
        print(f"{r['run_ts']}  ₹{r['price']:>10,.0f}  {r['store']} ({r['source']})")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Price-tracking Buy-vs-Wait agent")
    parser.add_argument("--config", type=Path, default=CONFIG_PATH)
    parser.add_argument("--dry-run", action="store_true", help="do not send alerts")
    parser.add_argument("--no-llm", action="store_true", help="skip Gemini, use rule-based verdict")
    parser.add_argument("--history", metavar="PRODUCT", help="print recent best prices for a product and exit")
    parser.add_argument("--test-whatsapp", action="store_true", help="send a test WhatsApp message and exit")
    parser.add_argument("--add", nargs=2, metavar=("NAME", "TARGET"), help="track a product (or update its target)")
    parser.add_argument("--url", action="append", default=[], help="product page URL for --add (repeatable)")
    parser.add_argument("--import-file", type=Path, metavar="FILE", help="bulk add: lines of 'name | target | url'")
    parser.add_argument("--list", action="store_true", help="show tracked products and last prices")
    parser.add_argument("--remove", metavar="NAME", help="stop tracking a product")
    parser.add_argument("--inbox", action="store_true", help="process new Telegram messages once and exit")
    parser.add_argument("--listen", action="store_true", help="keep running and answer Telegram messages instantly")
    parser.add_argument("--telegram-setup", action="store_true", help="find your Telegram chat id")
    parser.add_argument("--test-telegram", action="store_true", help="send a test Telegram message and exit")
    args = parser.parse_args(argv)

    setup_logging()
    load_env()

    if args.test_whatsapp:
        ok = send_whatsapp("Price agent test message: WhatsApp alerts are working.")
        print("Sent." if ok else "Failed - check .env and price_agent.log")
        return 0 if ok else 1

    if args.telegram_setup:
        return telegram_setup()
    if args.test_telegram:
        ok = tg_send("Price agent test message: Telegram alerts are working.")
        print("Sent." if ok else "Failed - check TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID and price_agent.log")
        return 0 if ok else 1

    if args.add:
        try:
            result = add_product(args.config, args.add[0], parse_target(args.add[1]), args.url)
        except ValueError as exc:
            print(f"Error: {exc}")
            return 2
        print(f"{result.capitalize()}: {args.add[0]} (target ₹{parse_target(args.add[1]):,.0f})")
        return 0
    if args.import_file:
        try:
            count, errors = import_products(args.config, args.import_file)
        except OSError as exc:
            print(f"Error: {exc}")
            return 2
        print(f"Imported {count} product(s).")
        for message in errors:
            print("  skipped", message)
        return 0 if not errors else 1
    if args.remove:
        removed = remove_product(args.config, args.remove)
        print("Removed." if removed else "No product with that name.")
        return 0 if removed else 1

    conn = connect()
    if args.inbox or args.listen:
        chat_kwargs = {"use_llm": not args.no_llm, "dry_run": args.dry_run}
        if args.listen:
            try:
                listen_forever(conn, args.config, **chat_kwargs)
            except KeyboardInterrupt:
                print("Stopped.")
            return 0
        poll_inbox(conn, args.config, **chat_kwargs)
        return 0
    if args.list:
        list_products(conn, args.config)
        return 0
    if args.history:
        show_history(conn, args.history)
        return 0

    try:
        products = load_products(args.config)
    except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
        log.error("Could not load %s: %s", args.config, exc)
        return 2

    if not products:
        log.warning("No products tracked yet. Message your Telegram bot a product name, or use --add.")
        return 0
    run_all(conn, products, dry_run=args.dry_run, use_llm=not args.no_llm)
    return 0


if __name__ == "__main__":
    sys.exit(main())
