"""Price extraction, retailer page fetching, DuckDuckGo search, and event context."""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from .config import (
    DEBUG_DIR,
    MAX_DEBUG_FILES,
    MAX_PAGE_FETCHES,
    PLAUSIBLE_HIGH,
    PLAUSIBLE_LOW,
    REQUEST_HEADERS,
    RETAILERS,
    Product,
    _to_float,
    log,
)

PRICE_RE = re.compile(
    r"(?:₹|Rs\.?|INR)\s*([0-9]{1,3}(?:,[0-9]{2,3})+(?:\.[0-9]{1,2})?|[0-9]+(?:\.[0-9]{1,2})?)",
    re.IGNORECASE,
)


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

    for sel in (
        "span.a-price span.a-offscreen",
        "span.priceToPay span.a-offscreen",
        "#corePriceDisplay_desktop_feature_div span.a-offscreen",
        "span.a-price-whole",
    ):
        amazon = soup.select_one(sel)
        if amazon:
            txt = amazon.get_text()
            prices = extract_prices(txt) or [_to_float(txt)]
            if prices and prices[0]:
                return prices[0], title

    node = soup.find(attrs={"itemprop": "price"})
    if node:
        price = _to_float(node.get("content") or node.get_text())
        if price:
            return price, title
    return None, title


def store_name(url: str) -> str:
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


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


def _rating_from_jsonld(node) -> float | None:
    if isinstance(node, list):
        for item in node:
            found = _rating_from_jsonld(item)
            if found:
                return found
    elif isinstance(node, dict):
        agg = node.get("aggregateRating")
        if isinstance(agg, dict) and "ratingValue" in agg:
            try:
                val = float(str(agg["ratingValue"]).strip())
                if 0 < val <= 5:
                    return round(val, 2)
            except (TypeError, ValueError):
                pass
        for value in node.values():
            if isinstance(value, (dict, list)):
                found = _rating_from_jsonld(value)
                if found:
                    return found
    return None


def extract_rating_from_html(html: str) -> float | None:
    """Extract customer rating (0-5) from JSON-LD or Amazon/Flipkart HTML selectors."""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except (json.JSONDecodeError, TypeError):
            continue
        rating = _rating_from_jsonld(data)
        if rating:
            return rating

    for sel in ("#acrPopover span.a-icon-alt", "span.a-icon-alt", "div.XQDdHH", "span[id^='productRating']"):
        node = soup.select_one(sel)
        if node:
            m = re.search(r"(\d(?:\.\d)?)", node.get_text(" ", strip=True))
            if m:
                val = float(m.group(1))
                if 0 < val <= 5:
                    return round(val, 2)
    return None


def fetch_page_details(url: str, metrics: dict | None = None) -> tuple[float | None, str, float | None]:
    """Fetch a retailer page with bounded timeout/retry and return (price, title, rating)."""
    resp = None
    last_err = ""
    for attempt in range(2):
        try:
            resp = requests.get(url, headers=REQUEST_HEADERS, timeout=12)
            break
        except requests.RequestException as exc:
            last_err = type(exc).__name__
            if attempt == 0:
                if metrics is not None:
                    metrics["retries"] += 1
                time.sleep(1)
            else:
                log.warning("fetch failed %s: %s", url, exc)
                if metrics is not None:
                    metrics["errors"] += 1
                    metrics["attempts"].append({"retailer": store_name(url), "url": url,
                                               "price": "", "status": "error", "reason": last_err})
                return None, "", None
    if resp is None or resp.status_code != 200:
        code = resp.status_code if resp is not None else "none"
        log.warning("fetch %s -> HTTP %s", url, code)
        if metrics is not None:
            metrics["errors"] += 1
            metrics["attempts"].append({"retailer": store_name(url), "url": url,
                                       "price": "", "status": f"http_{code}", "reason": f"HTTP {code}"})
        return None, "", None
    head = resp.text[:6000].lower()
    if "captcha" in head or "robot check" in head or "automated access" in head:
        log.warning("bot-check page for %s", url)
        _save_debug_html(url, resp.text, "botcheck")
        if metrics is not None:
            metrics["errors"] += 1
            metrics["attempts"].append({"retailer": store_name(url), "url": url,
                                       "price": "", "status": "botcheck", "reason": "bot-check/captcha"})
        return None, "", None
    price, title = extract_price_from_html(resp.text)
    if price is None:
        log.warning("no price selector matched for %s", url)
        _save_debug_html(url, resp.text, "noprice")
        if metrics is not None:
            metrics["attempts"].append({"retailer": store_name(url), "url": url,
                                       "price": "", "status": "noprice", "reason": "no price selector matched"})
    return price, title, extract_rating_from_html(resp.text)


def fetch_page_price(url: str) -> tuple[float | None, str]:
    price, title, _ = fetch_page_details(url)
    return price, title


def is_retailer(url: str) -> bool:
    host = store_name(url)
    return any(host == d or host.endswith("." + d) for d in RETAILERS)


def plausible(price: float, target: float | None = None) -> bool:
    if not target:  # market discovery is independent of user target; allow low-priced items like Tata Salt (₹28)
        return price >= 10
    return target * PLAUSIBLE_LOW <= price <= target * PLAUSIBLE_HIGH


_SIZE_TOKEN_RE = re.compile(r"\b(\d+(?:\.\d+)?)\s*(gb|tb|inch|inches)\b", re.IGNORECASE)


def _size_tokens(text: str) -> set[tuple[str, str]]:
    tokens = set()
    for num, unit in _SIZE_TOKEN_RE.findall(text or ""):
        u = "inch" if unit.lower().startswith("inch") else unit.lower()
        tokens.add((num, u))
    return tokens


def name_matches(product_name: str, text: str, threshold: float = 0.6) -> bool:
    required_sizes = _size_tokens(product_name)
    if required_sizes and not required_sizes.issubset(_size_tokens(text)):
        return False
    tokens = [t for t in re.findall(r"[a-z0-9]+", product_name.lower()) if len(t) > 1 or t.isdigit()]
    if not tokens:
        return True
    haystack = re.sub(r"[^a-z0-9]+", " ", (text or "").lower())
    hits = sum(1 for t in tokens if re.search(rf"\b{re.escape(t)}\b", haystack))
    return hits / len(tokens) >= threshold


def ddg_text(query: str, max_results: int = 8, region: str = "in-en", metrics: dict | None = None) -> list[dict]:
    for attempt in range(2):
        if metrics is not None:
            metrics["search_requests"] += 1
        try:
            try:
                from ddgs import DDGS  # current package name
            except ImportError:
                from duckduckgo_search import DDGS  # legacy name
            try:
                ddgs_ctx = DDGS(timeout=10)
            except TypeError:
                ddgs_ctx = DDGS()
            with ddgs_ctx as ddgs:
                results = list(ddgs.text(query, region=region, max_results=max_results))
            if results or attempt == 1:
                return results
            if metrics is not None:
                metrics["retries"] += 1
        except Exception as exc:  # search is best-effort; never crash the run
            if attempt == 0:
                if metrics is not None:
                    metrics["retries"] += 1
            else:
                if metrics is not None:
                    metrics["errors"] += 1
                log.warning("search failed for %r: %s", query, exc)
                return []
        time.sleep(1.5)
    return []


@dataclass
class Observation:
    store: str
    price: float
    url: str
    source: str  # "page" (parsed from retailer page) or "snippet" (from search result text)
    rating: float | None = None


_LISTING_PATH_RE = re.compile(r"/(?:q|s|search|sale|collection|collections|sections|b)(?:/|\?|$)", re.IGNORECASE)


def _is_listing_page(url: str) -> bool:
    """True for retailer search/category/collection pages that rarely hold a single product price."""
    p = urlparse(url)
    return bool(_LISTING_PATH_RE.search(p.path or ""))


def _unpack_fetch(res) -> tuple[float | None, str, float | None]:
    if len(res) == 3:
        return res[0], res[1], res[2]
    return res[0], res[1], None


def _call_with_metrics(fn, *args, metrics: dict | None = None):
    if metrics is not None:
        try:
            return fn(*args, metrics=metrics)
        except TypeError:
            pass
    return fn(*args)


def collect_observations(product: Product, search_fn=ddg_text, fetch_fn=fetch_page_price,
                         metrics: dict | None = None) -> list[Observation]:
    """Discover market prices independently of user's target_price."""
    observations: list[Observation] = []

    for url in product.urls:  # URLs you supplied are trusted: no name matching
        price, _, rating = _unpack_fetch(_call_with_metrics(fetch_fn, url, metrics=metrics))
        if price and plausible(price, None):
            observations.append(Observation(store_name(url), price, url, "page", rating))

    if observations:  # direct URL(s) already gave a page-verified price; skip DDG to avoid rate limits
        return observations

    page_fetches = 0
    for result in _call_with_metrics(search_fn, product.query, metrics=metrics):
        url = result.get("href", "")
        if not url or url in product.urls or not is_retailer(url):
            continue
        text = f"{result.get('title', '')} {result.get('body', '')}"
        if not name_matches(product.name, text):
            continue
        if not _is_listing_page(url) and page_fetches < MAX_PAGE_FETCHES:
            page_fetches += 1
            price, title, rating = _unpack_fetch(_call_with_metrics(fetch_fn, url, metrics=metrics))
            if price and plausible(price, None) and name_matches(product.name, title or text):
                observations.append(Observation(store_name(url), price, url, "page", rating))
                continue
        snippet_prices = [p for p in extract_prices(text) if plausible(p, None)]
        if snippet_prices:
            observations.append(Observation(store_name(url), min(snippet_prices), url, "snippet"))
    return observations


def pick_best(observations: list[Observation]) -> Observation | None:
    pages = [o for o in observations if o.source == "page"]
    pool = pages or observations
    return min(pool, key=lambda o: o.price) if pool else None


def get_event_context(product: Product, now: datetime, search_fn=ddg_text,
                      sale_cache: dict[str, list[str]] | None = None) -> str:
    """Upcoming sales + successor/launch chatter, trimmed to keep the prompt small."""
    sale_key = now.strftime("%Y-%m")
    sale_q = f"upcoming sale India {now.strftime('%B %Y')} Amazon Great Indian Festival Flipkart Big Billion Days"
    launch_q = f"{product.name} successor new model launch India"

    def _fmt(results: list[dict]) -> list[str]:
        out = []
        for r in results[:4]:
            title = (r.get("title") or "").strip()
            body = (r.get("body") or "").strip().replace("\n", " ")[:180]
            if title:
                out.append(f"- {title}: {body}")
        return out

    if sale_cache is not None and sale_key in sale_cache:
        sale_lines = sale_cache[sale_key]
    else:
        sale_lines = _fmt(search_fn(sale_q, max_results=4))
        if sale_cache is not None:
            sale_cache[sale_key] = sale_lines

    lines = [*sale_lines, *_fmt(search_fn(launch_q, max_results=4))]
    return "\n".join(lines) if lines else "No event information found."
