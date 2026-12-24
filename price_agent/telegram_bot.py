"""Telegram bot command parsing, chat handlers, and inbox polling."""
from __future__ import annotations

import os
import re
import statistics
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from .charts import render_price_chart
from .collectors import collect_observations, ddg_text, fetch_page_details, store_name
from .config import (
    DEBUG_DIR,
    Product,
    _read_config,
    _to_float,
    add_product,
    add_url_to_product,
    find_in_config,
    load_products,
    log,
    remove_product,
    set_product_paused,
)
from .decision import ask_gemini_json, recommend_buying_price
from .notify import sync_telegram_commands, tg_call, tg_get_updates, tg_send, tg_send_photo
from .similar import find_similar_alternatives, format_similar_section
from .storage import confirm_latest_suspect, history_prices, history_rows, meta_get, meta_set, store_health_stats

HELP_TEXT = (
    "Tell me what to track:\n"
    "• Sony WH-1000XM5\n"
    "• Sony WH-1000XM5, 22000\n"
    "• Sony WH-1000XM5, similar\n"
    "• Sony WH-1000XM5, 22000, similar\n"
    "• Several products: send one per line\n\n"
    "/list - what I'm tracking\n"
    "/target 2 20000 - change the target of item 2\n"
    "/url 2 https://... - attach a direct product link\n"
    "/history 2 - recent prices and recorded low\n"
    "/chart 2 - price history chart\n"
    "/digest - weekly summary & store health\n"
    "/ok 2 - confirm an unverified price\n"
    "/pause 2 | /resume 2 - pause or resume tracking\n"
    "/remove 2 - stop tracking item 2\n"
    "/check - check all prices now"
)
MAX_ITEMS_PER_MESSAGE = 8
UNIT_MULTIPLIER = {"k": 1_000, "thousand": 1_000, "lakh": 100_000, "lakhs": 100_000, "lac": 100_000, "lacs": 100_000}

PRICE_TAIL = re.compile(
    r"(?:^|\s+)(?P<kw>(?:under|below|within|upto|up\s+to|less\s+than|max|maximum|around|budget|at|for)\b|<=?)?"
    r"\s*(?P<cur>₹|rs\.?|inr)?\s*"
    r"(?P<num>-?\d[\d,]*(?:\.\d+)?)\s*(?P<unit>k|thousand|lakhs?|lacs?)?\s*$",
    re.IGNORECASE,
)
TRACK_PREFIX = re.compile(
    r"^\s*(?:[-*•]\s+|\d+[.)]\s+)?"
    r"(?:/track(?:@\w+)?\b\s*|(?:please\s+)?(?:track|watch|add|find|buy)\s+|"
    r"(?:i(?:'|’)?m|i\s+am)\s+looking\s+(?:for|to\s+buy)\s+|looking\s+for\s+|i\s+want\s+(?:to\s+buy\s+)?|)",
    re.IGNORECASE,
)


def split_name_and_price(text: str, strict: bool = True) -> tuple[str, float | None]:
    """'Sony WH-1000XM5 under 22k' -> ('Sony WH-1000XM5', 22000.0)."""
    s = text.strip().rstrip(" .!?,")
    clean = lambda v: v.strip(" ,-–—:")
    match = PRICE_TAIL.search(s)
    if not match:
        return clean(s), None
    raw_num = match.group("num")
    if raw_num.startswith("-"):
        raise ValueError("negative target price")
    number = _to_float(raw_num)
    unit = (match.group("unit") or "").lower()
    if number is None:
        return clean(s), None
    value = number * UNIT_MULTIPLIER.get(unit, 1)
    explicit = bool(match.group("kw") or match.group("cur") or unit)
    if value < 100 or (strict and not explicit and value < 1000):
        return clean(s), None
    return clean(s[: match.start()]), value


def _parse_track_line(line: str) -> dict | None:
    line = TRACK_PREFIX.sub("", line, count=1).strip()
    if not line:
        return None
    urls = re.findall(r"https?://\S+", line)
    cleaned = re.sub(r"https?://\S+", "", line).strip()
    similar = False
    target = None

    if "," in cleaned:
        parts = [p.strip() for p in cleaned.split(",") if p.strip()]
        if not parts:
            return None
        name = parts[0]
        for seg in parts[1:]:
            if seg.lower() == "similar":
                similar = True
                continue
            try:
                part_name, part_price = split_name_and_price(seg, strict=False)
            except ValueError as exc:
                return {"error": str(exc)}
            if part_price is not None and not part_name:
                target = part_price
            else:
                return {"error": f"invalid parameter: {seg!r}"}
        if target is None and name:
            try:
                name, target = split_name_and_price(name)
            except ValueError as exc:
                return {"error": str(exc)}
    else:
        try:
            name, target = split_name_and_price(cleaned)
        except ValueError as exc:
            return {"error": str(exc)}

    if (len(name) < 3 or not any(c.isalpha() for c in name)) and not urls:
        return {"error": f"invalid product name: {line!r}"}
    entry = {"name": name, "target": target}
    if urls:
        entry["urls"] = urls
    if similar:
        entry["similar"] = True
    return entry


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
    if word == "/digest" or (word == "digest" and not rest):
        return {"cmd": "digest"}
    if word in ("/remove", "/untrack", "remove", "untrack"):
        return {"cmd": "remove", "arg": rest}
    if word == "/target":
        return {"cmd": "target", "arg": rest}
    if word == "/url":
        return {"cmd": "url", "arg": rest}
    if word == "/history":
        return {"cmd": "history", "arg": rest}
    if word == "/chart":
        return {"cmd": "chart", "arg": rest}
    if word == "/pause":
        return {"cmd": "pause", "arg": rest}
    if word == "/resume":
        return {"cmd": "resume", "arg": rest}
    if word == "/ok":
        return {"cmd": "ok", "arg": rest}

    items = []
    for line in s.splitlines():
        entry = _parse_track_line(line)
        if entry:
            items.append(entry)
    return {"cmd": "track", "items": items}


def estimate_market_price(observations: list) -> float | None:
    pool = [o.price for o in observations if o.source == "page"] or [o.price for o in observations]
    if not pool:
        return None
    median = statistics.median(pool)
    kept = [p for p in pool if 0.5 * median <= p <= 2 * median]
    return statistics.median(kept) if kept else median


def product_history_text(conn, name: str, limit: int = 8) -> str:
    rows = history_rows(conn, name, limit=limit)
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
        tgt = f"target ₹{item['target_price']:,.0f}" if item.get("target_price") else "no target"
        paused = " [paused]" if item.get("paused") else ""
        lines.append(f"{i}. {item['name']} - {tgt}{last}{paused}")
    return "\n".join(lines)


def digest_text(conn, path: Path, days: int = 7, now: datetime | None = None) -> str:
    products = _read_config(path).get("products", [])
    lines = [f"Weekly Price Digest (last {days}d):"]
    if not products:
        lines.append("No products tracked.")
    for i, item in enumerate(products, start=1):
        prices = history_prices(conn, item["name"], days=30, now=now)
        last = f"₹{prices[-1]:,.0f}" if prices else "no price"
        low = f"30d low ₹{min(prices):,.0f}" if prices else "no history"
        tgt = f"target ₹{item['target_price']:,.0f}" if item.get("target_price") else "no target"
        paused = " [paused]" if item.get("paused") else ""
        lines.append(f"{i}. {item['name']}: {last} ({tgt}, {low}){paused}")

    stores, failed = store_health_stats(conn, days=days, now=now)
    if stores or failed:
        lines.append("")
        store_parts = [f"{s['store']} ({s['page_cnt']}p/{s['snippet_cnt']}s)" for s in stores[:5]]
        lines.append("Store health: " + (", ".join(store_parts) or "none"))
        if failed:
            lines.append(f"Runs with no price: {failed}")
    return "\n".join(lines)


def _clean_page_title(title: str, fallback: str) -> str:
    cleaned = re.sub(
        r"\s*(?:Price\s*[-|:].*|[-|:]\s*(?:Amazon\.in|Flipkart\.com|Blinkit|Buy Online.*|Price in India.*))$",
        "", title or "", flags=re.IGNORECASE,
    ).strip()
    if len(cleaned) > 60:
        cleaned = cleaned[:60].rsplit(" ", 1)[0].strip()
    return cleaned if len(cleaned) >= 3 else fallback


def _slug_from_url(url: str) -> str:
    """Extract a readable product name from a descriptive URL path, or '' for short/opaque links."""
    skip = {"d", "p", "dp", "prn", "prid", "x", "products", "product", "collections", "collection", "gp"}
    for seg in urlparse(url).path.split("/"):
        if seg.lower() in skip or "-" not in seg:
            continue
        cleaned = re.sub(r"[-_]+", " ", seg).strip()
        if len(cleaned) >= 6 and any(c.isalpha() for c in cleaned):
            return cleaned[:60].strip()
    return ""


def _format_decision_reply(name: str, outcome: dict, user_target: float | None) -> str:
    src_label = "page-verified" if outcome.get("source") == "page" else "search snippet estimate"
    lines = [
        f"First check: ₹{outcome['price']:,.0f} ({outcome.get('store')}, {src_label}) -> {outcome['verdict']}.",
        f"Recommended buy price: ₹{outcome['recommended_price']:,.0f}",
    ]
    if user_target is not None:
        status = "at/below your target" if outcome["price"] <= user_target else "above your target"
        lines.append(f"Your target (₹{user_target:,.0f}): current price is {status}.")
    if outcome.get("reason"):
        lines.append(f"Reasoning: {outcome['reason']}")
    return "\n".join(lines)


def _track_one(conn, path, item, reply, kw) -> None:
    from .cli import process_product  # local import avoids circular dependency

    name, target, urls = item["name"], item["target"], item.get("urls", ())
    has_user_target = target is not None
    if not name and urls:
        _, page_title = kw["fetch_fn"](urls[0])[:2]
        name = _clean_page_title(page_title, "") or _slug_from_url(urls[0])
        if not name:
            reply("Couldn't read the product name from that link (site blocked or short link). "
                  "Please send it with a name, e.g. 'Product Name https://amzn.in/d/... under 5000'.")
            return

    # Discover market prices ONLY ONCE and reuse observations for storage & decision
    probe = collect_observations(Product(name, None, f"{name} price India buy", tuple(urls)),
                                 kw["search_fn"], kw["fetch_fn"])
    if not probe:
        reply(f"I couldn't find prices for '{name}'. Send a direct link or try again later.")
        return

    result = add_product(path, name, target, urls)
    tgt_label = f"target ₹{target:,.0f}" if target is not None else "no user target"
    reply(f"{result.capitalize()}: {name} ({tgt_label}). Evaluating...")
    product = next((p for p in load_products(path) if p.name.lower() == name.lower()), None)
    if product is None:
        return
    outcome = process_product(conn, product, dry_run=kw["dry_run"], use_llm=kw["use_llm"],
                              search_fn=kw["search_fn"], fetch_fn=kw["fetch_fn"],
                              has_user_target=has_user_target, observations=probe)
    if outcome["price"] is None:
        reply("I couldn't read a price yet. I'll keep trying on the scheduled runs. "
              "Adding a direct product link usually fixes this.")
        return
    if not outcome["alerted"]:
        reply(_format_decision_reply(product.name, outcome, target if has_user_target else None))
    if item.get("similar"):
        reply(f"Finding comparable cheaper alternatives to {product.name}...")
        llm_fn = ask_gemini_json if kw["use_llm"] else (lambda p: (None, "rules"))
        sim = find_similar_alternatives(
            product.name, outcome["price"],
            search_fn=kw["search_fn"], fetch_details_fn=kw["fetch_fn"], llm_fn=llm_fn,
        )
        reply(format_similar_section(sim, product.name))


def handle_text(conn, config_path: Path, text: str, reply, *, search_fn=ddg_text, fetch_fn=fetch_page_details,
                use_llm=True, dry_run=False, pause: float = 2, send_photo=tg_send_photo) -> None:
    from .cli import run_all  # local import avoids circular dependency

    kw = {"search_fn": search_fn, "fetch_fn": fetch_fn, "use_llm": use_llm, "dry_run": dry_run}
    cmd = parse_command(text)
    kind = cmd["cmd"]
    if kind in ("help", "empty"):
        reply(HELP_TEXT)
    elif kind == "list":
        reply(product_list_text(conn, config_path))
    elif kind == "digest":
        reply(digest_text(conn, config_path))
    elif kind == "remove":
        name, error = find_in_config(config_path, cmd["arg"])
        if error:
            reply(error)
        else:
            remove_product(config_path, name)
            reply(f"Stopped tracking {name}. Its price history is kept.")
    elif kind in ("pause", "resume"):
        name, error = find_in_config(config_path, cmd["arg"])
        if error:
            reply(error)
        else:
            paused = kind == "pause"
            set_product_paused(config_path, name, paused)
            reply(f"{'Paused' if paused else 'Resumed'} tracking {name}.")
    elif kind == "ok":
        name, error = find_in_config(config_path, cmd["arg"])
        if error:
            reply(error)
        else:
            confirmed = confirm_latest_suspect(conn, name)
            reply(f"Confirmed ₹{confirmed:,.0f} for {name}." if confirmed is not None
                  else f"No unverified price pending for {name}.")
    elif kind == "target":
        try:
            ident, price = split_name_and_price(cmd["arg"], strict=False)
        except ValueError:
            price = None
        if price is None:
            reply("Use: /target 2 20000 (item number or name, then a positive price).")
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
    elif kind == "chart":
        name, error = find_in_config(config_path, cmd["arg"])
        if error:
            reply(error)
            return
        rows = history_rows(conn, name, limit=60)
        if not rows:
            reply(f"No price history yet for {name}.")
            return
        target = next((p["target_price"] for p in _read_config(config_path).get("products", [])
                       if p["name"] == name), None)
        chart_path = DEBUG_DIR / "chart.png"
        if render_price_chart(name, rows, target, chart_path):
            if not send_photo(chart_path, caption=f"{name} ({len(rows)} readings)"):
                reply("Generated chart, but sending photo failed. Try /history instead.")
    elif kind == "check":
        products = [p for p in (load_products(config_path) if config_path.exists() else []) if not p.paused]
        if not products:
            reply("Nothing active to check. Send me a product name or /resume an item.")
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
            if "error" in item:
                reply(f"Invalid input ({item['error']}). Use: 'Product Name' or 'Product Name, 22000'.")
                continue
            try:
                _track_one(conn, config_path, item, reply, kw)
            except Exception:
                log.exception("Failed to track %s", item["name"])
                reply(f"Something went wrong while adding '{item['name']}'. Details are in price_agent.log.")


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
