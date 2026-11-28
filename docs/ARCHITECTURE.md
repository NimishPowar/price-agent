# Architecture

How the price agent works today. Read this first when you come back to the project.
Function names are given instead of line numbers because line numbers go stale.

## 1. Overview

```
                    ┌────────────── Windows Task Scheduler ──────────────┐
                    │  09:00 / 19:00: price_agent.py                     │
                    │  every 10 min:  price_agent.py --inbox             │
                    └───────────────┬──────────────────────┬─────────────┘
                                    │                      │
                         full price check          Telegram inbox poll
                                    │                      │
                                    │        parse_command / handle_text
                                    │                      │
                products.json  ◄────┼──────────────────────┘  (add / target / remove)
                                    ▼
   collect_observations ─► pick_best ─► history (SQLite) ─► compute_stats
   (URLs + DDG search)                                          │
   get_event_context (sales / launches) ────────────────────────┤
                                                                ▼
                                    Gemini JSON verdict  (fallback: rule_based_verdict)
                                                                ▼
                       should_alert + cooldown ─► notify() ─► Telegram (else WhatsApp)
```

Nothing runs between scheduled jobs. Each job starts, does its work in seconds, and exits.

## 2. Entry points

| Command | Purpose |
|---|---|
| `python price_agent.py` | Check every tracked product (what the 09:00 / 19:00 jobs run) |
| `--inbox` | Read new Telegram messages once, reply, exit (the 10-minute job) |
| `--listen` | Long-poll Telegram and answer instantly (run manually in a terminal) |
| `--dry-run` | Do everything except send alerts |
| `--no-llm` | Skip Gemini; use the rule-based verdict |
| `--add NAME TARGET [--url URL]`, `--import-file FILE`, `--list`, `--remove NAME` | Manage `products.json` from the command line |
| `--history NAME` | Print the last 15 best prices for a product |
| `--telegram-setup`, `--test-telegram`, `--test-whatsapp` | One-off setup and checks |

Scheduling is created by `setup_tasks.ps1` (three tasks: `PriceAgent-Morning`, `PriceAgent-Evening`, `PriceAgent-Inbox`). They use `pythonw.exe` so no console window appears, run only 10 minutes at most, and catch up if a run was missed.

## 3. Code map (`price_agent.py`, single file)

Sections in file order:

| Section | Key functions | Responsibility |
|---|---|---|
| setup helpers | `setup_logging`, `load_env`, `Product`, `load_products`, `add_product`, `remove_product`, `import_products`, `list_products`, `_write_config` | Logging, `.env` loading, the product config file (JSON) |
| price parsing | `extract_prices`, `extract_price_from_html`, `fetch_page_price`, `plausible`, `name_matches`, `store_name`, `is_retailer` | Turning text and HTML into prices; sanity filters |
| search + collection | `ddg_text`, `Observation`, `collect_observations`, `pick_best`, `get_event_context` | Gathering price observations and sale/launch context |
| database | `connect`, `SCHEMA`, `save_observations`, `history_prices`, `recent_verdicts`, `save_verdict`, `last_alert_price` | SQLite access |
| stats + decision | `compute_stats`, `rule_based_verdict`, `build_prompt`, `parse_llm_json`, `ask_gemini` | Statistics and the BUY NOW / WAIT decision |
| alerting | `send_whatsapp`, `format_alert`, `should_alert`, `cooldown_allows` | Alert text and rules |
| Telegram chat interface | `split_name_and_price`, `parse_command`, `handle_text`, `_track_one`, `estimate_market_price`, `find_in_config`, `product_list_text`, `run_all`, `tg_call`, `tg_send`, `tg_get_updates`, `notify`, `meta_get/meta_set`, `poll_inbox`, `telegram_setup`, `listen_forever` | Chatting with the bot; notification routing |
| orchestration | `process_product`, `show_history`, `main` | Ties everything together; CLI |

## 4. One product check (`process_product`)

1. `collect_observations`: fetch every URL in the product's `urls`; then search DuckDuckGo (`query`) and look at results on known retailer domains.
2. `pick_best`: the lowest price among page-verified observations; if there are none, the lowest snippet price. Returns nothing if no usable price.
3. If no price: save a `WAIT` verdict with engine `none` and stop.
4. Read history (`history_prices`) **before** saving this run, then `compute_stats`, then `save_observations`.
5. Verdict: if the LLM is enabled, build the prompt (stats + past verdicts + web events) and call `ask_gemini`. On any failure use `rule_based_verdict`.
6. Alert if `price <= target` **or** verdict is `BUY NOW`, unless the cooldown blocks it. Send with `notify()` (or just log in `--dry-run`).
7. `save_verdict` records the verdict, engine used, and whether an alert was sent.

## 5. Data model

### `products.json` (source of truth for what is tracked)
```json
{ "products": [ { "name": "Sony WH-1000XM5", "target_price": 22000,
                  "query": "optional search text", "urls": ["optional direct product URLs"] } ] }
```
The chat bot and the CLI both edit this file. Writes are atomic (temp file + `os.replace`) because a scheduled run may read it while the inbox job edits it. Product **name** is the key everywhere (matched case-insensitively in the file, exactly in the database). Renaming a product splits its history.

### SQLite `price_tracker.db` (created automatically)

| Table | Columns | Notes |
|---|---|---|
| `prices` | `id, run_ts, product, store, price, url, source, is_best` | All observations from a run; `is_best=1` marks the one used for history. `source` is `page` or `snippet`. Index on `(product, run_ts)`. |
| `verdicts` | `id, run_ts, product, verdict, confidence, reason, current_price, store, target_price, engine, alerted` | One row per product per run. `engine` is the model name, `rules`, or `none`. |
| `meta` | `key, value` | Holds `tg_offset`, the last Telegram update id + 1. |

Timestamps are local-time ISO strings with seconds precision and no timezone.

## 6. Price extraction

Order of attempts for a retailer page (`extract_price_from_html`):
1. JSON-LD `price` / `lowPrice` (recursive search)
2. `<meta property="product:price:amount">` or `og:price:amount`
3. Amazon selector `span.a-price span.a-offscreen`
4. `itemprop="price"`

Search-result text uses `extract_prices` (regex for ₹ / Rs / INR amounts). It ignores EMI and per-month figures.

Filters applied to every candidate:
- **Plausibility:** price must be between 0.25x and 4x of the target. With an unknown target (market lookup) only prices >= 100 pass.
- **Name match:** at least 60% of the product-name tokens must appear in the result text or page title. URLs you supplied yourself are trusted and skip this.
- **Retailer only:** only domains in `RETAILERS` are used from search results.
- Up to `MAX_PAGE_FETCHES` (3) retailer pages are fetched per product per run; the rest fall back to snippet prices.
- Pages that look like captcha or bot checks are discarded.

## 7. Decision engine

**Statistics (plain Python, never the LLM):** `n`, `low`, `high`, `median`, `vs_low_pct`, `vs_median_pct`, `pricier_share_pct` (share of past readings that were more expensive than today's). History window is 180 days of `is_best` rows.

**Gemini:** one call per product per run, `response_mime_type=application/json`, temperature 0.2. The prompt supplies today's date, target, current price and store, the statistics, the last five verdicts, and up to eight web results about sales and successor launches. It must reply with `{"verdict", "confidence", "reason", "next_sale"}`. `parse_llm_json` tolerates code fences and normalizes `BUY` to `BUY NOW`. Models in `GEMINI_MODELS` are tried in order, two attempts each.

**Fallback:** `rule_based_verdict` returns `BUY NOW` if price <= target, otherwise `WAIT`.

**Alert rule:** `price <= target` or verdict `BUY NOW`. **Cooldown:** no repeat alert for the same product within 24 hours unless the price dropped by at least 2% since the last alert.

## 8. Telegram interface

Pipeline for an incoming message: `poll_inbox` → authorization check → `handle_text` → `parse_command` → action → replies via `tg_send`.

- **Authorization:** only messages from `TELEGRAM_CHAT_ID` are handled. Everyone else is logged as ignored and skipped.
- **Offsets:** the update offset is saved *before* a message is processed, so a crash can never replay a command (at-most-once delivery).
- **Parsing:** `split_name_and_price` reads a trailing price (`under 22000`, `₹8,500`, `60k`, `1.2 lakh`). A bare number below 1000 is treated as part of the name (`iPhone 15`). `TRACK_PREFIX` strips phrases like "I'm looking for". Messages can have several lines, one product per line, up to `MAX_ITEMS_PER_MESSAGE` (8).
- **No price given:** `_track_one` collects prices without a target, takes `estimate_market_price` (median of page prices, ignoring outliers), and sets the target 10% lower, rounded to ₹100.
- **Commands:** `/list`, `/target <n|name> <price>`, `/remove <n|name>`, `/check`, `/help`.
- **Token safety:** `tg_call` never logs exception text, because `requests` includes the URL and the URL contains the bot token.
- Telegram keeps unread messages for about 24 hours, so a long outage loses messages.

## 9. Notifications

`notify(text)` sends through Telegram when both `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are set; otherwise (or if that fails) it falls back to CallMeBot WhatsApp (`send_whatsapp`).

## 10. Configuration

### Environment (`.env`, real environment variables win)
| Variable | Purpose |
|---|---|
| `GEMINI_API_KEY` | Google AI Studio key |
| `GEMINI_MODELS` | Comma-separated model names, tried in order (default in `DEFAULT_MODELS`) |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | Telegram bot and your chat |
| `CALLMEBOT_PHONE`, `CALLMEBOT_APIKEY` | WhatsApp fallback |

### Constants in code
`RETAILERS`, `PLAUSIBLE_LOW/HIGH` (0.25 / 4.0), `MAX_PAGE_FETCHES` (3), `ALERT_COOLDOWN_HOURS` (24), `HISTORY_DAYS` (180), `MAX_ITEMS_PER_MESSAGE` (8), 4 s pause between products in scheduled runs, 2 s in chat.

## 11. Files created at runtime
`price_tracker.db`, `price_agent.log` (rotating, 512 KB x 2), `products.json.tmp` (momentary). All are git-ignored except `products.json`.

## 12. Robustness behaviors
- One failing product never stops the others (`run_all` catches and logs).
- Search, fetch, Gemini and Telegram errors are logged and degrade gracefully; none crash a run.
- SQLite connections wait up to 30 s, since the inbox job and a full run can overlap.
- Logging skips the console handler when there is no console (`pythonw.exe`).
