"""CLI entrypoint and product-checking orchestration."""
from __future__ import annotations

import argparse
import csv
import json
import time
from datetime import datetime
from pathlib import Path

from .collectors import collect_observations, ddg_text, fetch_page_details, get_event_context, pick_best
from .config import (
    BASE_DIR,
    CONFIG_PATH,
    FAILURE_NOTIFY_STREAK,
    SUDDEN_DROP_RATIO,
    Product,
    _read_config,
    add_product,
    import_products,
    load_env,
    load_products,
    log,
    parse_target,
    remove_product,
    setup_logging,
)
from .decision import (
    ask_gemini,
    build_prompt,
    compute_stats,
    detect_anomaly,
    recommend_buying_price,
    rule_based_verdict,
)
from .notify import (
    cooldown_allows,
    format_alert,
    notify,
    send_whatsapp,
    should_alert,
    tg_send,
)
from .storage import (
    connect,
    consecutive_failures,
    history_prices,
    last_alert_price,
    last_suspect_row,
    meta_get,
    meta_set,
    recent_verdicts,
    save_observations,
    save_verdict,
    store_history_prices,
)
from .telegram_bot import digest_text, listen_forever, poll_inbox, telegram_setup


def _unverified_cooldown_allows(conn, product: str, now: datetime, hours: int = 24) -> bool:
    key = f"suspect_alert:{product}"
    raw = meta_get(conn, key)
    if raw:
        try:
            if (now - datetime.fromisoformat(raw)).total_seconds() < hours * 3600:
                return False
        except ValueError:
            pass
    meta_set(conn, key, now.isoformat(timespec="seconds"))
    return True


ROUND3_CSV = BASE_DIR / "testing" / "results" / "round3_monitoring_results.csv"
ROUND3_FIELDS = [
    "timestamp", "run_id", "product", "retailer", "source_url",
    "retrieved_price", "verification_status", "search_request_count",
    "retries", "errors", "history_count", "history_low", "history_median",
    "recommended_buying_price", "verdict", "response_time", "failure_reason",
]


def _append_round3_rows(csv_path: Path, rows: list[dict]) -> None:
    if not rows:
        return
    try:
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        write_header = not csv_path.exists() or csv_path.stat().st_size == 0
        with csv_path.open("a", newline="", encoding="utf-8") as fh:
            writer = csv.DictWriter(fh, fieldnames=ROUND3_FIELDS)
            if write_header:
                writer.writeheader()
            writer.writerows(rows)
    except OSError as exc:
        log.warning("Failed to append Round 3 monitoring CSV: %s", exc)


def process_product(conn, product: Product, *, dry_run=False, use_llm=True,
                    search_fn=ddg_text, fetch_fn=fetch_page_details, now: datetime | None = None,
                    sale_cache: dict | None = None, has_user_target: bool | None = None,
                    observations: list | None = None, run_id: str = "") -> dict:
    now = now or datetime.now()
    t_start = time.perf_counter()
    run_ts = now.isoformat(timespec="seconds")
    if has_user_target is None:
        has_user_target = product.target_price is not None
    tgt_str = f"₹{product.target_price:,.0f}" if product.target_price else "none"
    log.info("Checking %s (target %s)", product.name, tgt_str)

    metrics = {"search_requests": 0, "retries": 0, "errors": 0, "attempts": []}
    if observations is None:
        observations = collect_observations(product, search_fn, fetch_fn, metrics=metrics)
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
        elapsed = round(time.perf_counter() - t_start, 2)
        hist = history_prices(conn, product.name, now=now)
        st = compute_stats(0, hist) if hist else {"n": 0}
        mon_rows = []
        for att in metrics["attempts"] or [{"retailer": "", "url": "", "price": "", "status": "no_price", "reason": "No usable price retrieved"}]:
            mon_rows.append({
                "timestamp": run_ts, "run_id": run_id, "product": product.name,
                "retailer": att["retailer"], "source_url": att["url"], "retrieved_price": att["price"],
                "verification_status": att["status"], "search_request_count": metrics["search_requests"],
                "retries": metrics["retries"], "errors": metrics["errors"],
                "history_count": st.get("n", 0), "history_low": st.get("low", ""), "history_median": st.get("median", ""),
                "recommended_buying_price": "", "verdict": "WAIT", "response_time": elapsed,
                "failure_reason": att["reason"],
            })
        return {"product": product.name, "price": None, "verdict": "WAIT", "alerted": False, "monitoring_rows": mon_rows}

    prev_suspect = last_suspect_row(conn, product.name)
    history = history_prices(conn, product.name, now=now)
    store_hist = store_history_prices(conn, product.name, best.store, now=now)
    other_store_prices = [o.price for o in observations if o.source == "page" and o.store != best.store]
    anomaly = detect_anomaly(best.price, store_hist, other_store_prices)

    suspect = False
    is_unverified = False
    if anomaly["flag"]:
        if anomaly["direction"] == "up":
            suspect = True
            log.info("Upward anomaly for %s: ₹%s (%s) marked suspect silently",
                     product.name, f"{best.price:,.0f}", anomaly["reason"])
        else:
            drop_ge_40 = bool(store_hist and best.price <= store_hist[-1] * SUDDEN_DROP_RATIO) or (
                "<60% of other stores" in anomaly["reason"]
            )
            confirmed_by_store = any(
                o.source == "page" and o.store != best.store and best.price > 0
                and abs(o.price - best.price) / best.price <= 0.10
                for o in observations
            )
            confirmed_by_next = (
                not drop_ge_40
                and prev_suspect is not None
                and best.source == "page"
                and prev_suspect["source"] == "page"
                and prev_suspect["store"] == best.store
                and prev_suspect["price"] > 0
                and abs(best.price - prev_suspect["price"]) / prev_suspect["price"] <= 0.03
            )
            if not (confirmed_by_store or confirmed_by_next):
                suspect = True
                is_unverified = True

    stats = compute_stats(best.price, history)
    rec_price = recommend_buying_price(best.price, stats)
    save_observations(conn, run_ts, product.name, observations, best, suspect=suspect)

    rules = rule_based_verdict(best.price, product.target_price if has_user_target else None, stats, rec_price)
    if is_unverified:
        log.warning("Unverified price for %s: ₹%s (%s)", product.name, f"{best.price:,.0f}", anomaly["reason"])
        verdict = {"verdict": "WAIT", "confidence": 0, "reason": f"Unverified price: {anomaly['reason']}",
                   "next_sale": "unknown"}
        if not dry_run and _unverified_cooldown_allows(conn, product.name, now):
            notify(f"Price Agent: unverified price ₹{best.price:,.0f} for {product.name} "
                   f"({anomaly['reason']}). Rechecking next run, or send /ok to confirm.")
        save_verdict(conn, run_ts, product, best.price, best.store, verdict, "anomaly", False,
                     rules_verdict=rules["verdict"])
        return {"product": product.name, "price": best.price, "verdict": "WAIT", "alerted": False,
                "source": best.source, "store": best.store, "recommended_price": rec_price,
                "reason": verdict["reason"], "stats": stats}

    verdict, engine = None, "rules"
    if use_llm:
        events = get_event_context(product, now, search_fn, sale_cache=sale_cache)
        prompt = build_prompt(product, best, stats, recent_verdicts(conn, product.name), events, now,
                              recommended_price=rec_price, has_user_target=has_user_target)
        verdict, engine = ask_gemini(prompt)
    if verdict is None:
        verdict, engine = rules, "rules"

    alerted = False
    if not should_alert(best.price, product.target_price, verdict["verdict"], best.source, stats):
        if best.source != "page" and should_alert(best.price, product.target_price, verdict["verdict"], "page", stats):
            log.info("Alert suppressed for %s: snippet-only price ₹%s", product.name, f"{best.price:,.0f}")
    elif cooldown_allows(last_alert_price(conn, product.name, now=now), best.price):
        if dry_run:
            log.info("[dry-run] would send:\n%s", format_alert(product, best, stats, verdict))
        else:
            alerted = notify(format_alert(product, best, stats, verdict))
    else:
        log.info("Alert suppressed by cooldown for %s", product.name)

    save_verdict(conn, run_ts, product, best.price, best.store, verdict, engine, alerted,
                 rules_verdict=rules["verdict"])
    log.info("%s -> %s @ ₹%s (%s, %s) | %s", product.name, verdict["verdict"], f"{best.price:,.0f}",
             best.store, engine, verdict["reason"])
    elapsed = round(time.perf_counter() - t_start, 2)
    mon_rows = []
    for o in observations:
        mon_rows.append({
            "timestamp": run_ts, "run_id": run_id, "product": product.name,
            "retailer": o.store, "source_url": o.url, "retrieved_price": o.price,
            "verification_status": "page-verified" if o.source == "page" else "snippet",
            "search_request_count": metrics["search_requests"],
            "retries": metrics["retries"], "errors": metrics["errors"],
            "history_count": stats.get("n", 0), "history_low": stats.get("low", ""),
            "history_median": stats.get("median", ""), "recommended_buying_price": rec_price,
            "verdict": verdict["verdict"], "response_time": elapsed, "failure_reason": "",
        })
    for att in metrics["attempts"]:
        mon_rows.append({
            "timestamp": run_ts, "run_id": run_id, "product": product.name,
            "retailer": att["retailer"], "source_url": att["url"], "retrieved_price": att["price"],
            "verification_status": att["status"], "search_request_count": metrics["search_requests"],
            "retries": metrics["retries"], "errors": metrics["errors"],
            "history_count": stats.get("n", 0), "history_low": stats.get("low", ""),
            "history_median": stats.get("median", ""), "recommended_buying_price": rec_price,
            "verdict": verdict["verdict"], "response_time": elapsed, "failure_reason": att["reason"],
        })
    return {"product": product.name, "price": best.price, "verdict": verdict["verdict"], "alerted": alerted,
            "source": best.source, "store": best.store, "recommended_price": rec_price,
            "reason": verdict["reason"], "stats": stats, "monitoring_rows": mon_rows}


def run_all(conn, products: list[Product], *, dry_run=False, use_llm=True, pause: float = 4,
            search_fn=ddg_text, fetch_fn=fetch_page_details, monitor_csv: Path | None = None) -> list[dict]:
    results = []
    active = [p for p in products if not p.paused]
    sale_cache: dict = {}
    run_id = datetime.now().strftime("run-%Y%m%d-%H%M%S")
    for index, product in enumerate(active):
        try:
            res = process_product(conn, product, dry_run=dry_run, use_llm=use_llm,
                                  search_fn=search_fn, fetch_fn=fetch_fn,
                                  sale_cache=sale_cache, run_id=run_id)
            results.append(res)
            if monitor_csv is not None:
                _append_round3_rows(monitor_csv, res.get("monitoring_rows", []))
        except Exception:
            log.exception("Unhandled error while processing %s", product.name)
            results.append({"product": product.name, "price": None, "verdict": "WAIT", "alerted": False})
        if pause and index < len(active) - 1:
            time.sleep(pause)
    return results


def maybe_send_weekly_digest(conn, config_path: Path, *, now: datetime | None = None, dry_run: bool = False) -> bool:
    """Send weekly summary once on Sundays (weekday == 6)."""
    now = now or datetime.now()
    if now.weekday() != 6:
        return False
    week_key = now.strftime("%Y-W%W")
    if meta_get(conn, "last_digest_week") == week_key:
        return False
    text = digest_text(conn, config_path, now=now)
    if dry_run:
        log.info("[dry-run] would send weekly digest:\n%s", text)
        return False
    if notify(text):
        meta_set(conn, "last_digest_week", week_key)
        return True
    return False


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
        tgt = f"₹{item['target_price']:>8,.0f}" if item.get("target_price") else "       -"
        suffix = " [paused]" if item.get("paused") else ""
        print(f"{i:>2}  {(item['name'] + suffix)[:38]:<38} {tgt}  {last:>10}")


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
    run_all(conn, products, dry_run=args.dry_run, use_llm=not args.no_llm,
            monitor_csv=None if args.dry_run else ROUND3_CSV)
    maybe_send_weekly_digest(conn, args.config, dry_run=args.dry_run)
    return 0
