# Decisions and project status

Why the project is built the way it is, and what has and has not been verified.
Update this file when a decision changes.

## Project status (as of 2026-12-07)

**Built:** modular `price_agent/` package, Telegram chat interface (`/list`, `/target`, `/url`, `/history`, `/chart`, `/digest`, `/pause`, `/resume`, `/remove`, `/check`, direct link pasting), CLI product management, Windows Task Scheduler jobs, GitHub Actions CI, 39 offline tests, and documentation (including `docs/MEASUREMENT_AND_AI_PLAN.md`).

**History, in order:**
1. Initial build: collection, SQLite history, statistics, Gemini verdicts with a rule-based fallback, WhatsApp alerts, scheduling script, 15 tests.
2. Product management from the command line (`--add`, `--import-file`, `--list`, `--remove`) so products are not edited in JSON by hand.
3. Telegram chat interface, alert routing through Telegram with WhatsApp fallback, inbox scheduler job, 24 tests.
4. Phase 0 live verification (Gemini `gemini-3.5-flash-lite`, Telegram bot, Amazon/Flipkart/Blinkit scraping, Windows Task Scheduler) + Phase 1 safety guards (page-only alerts, sudden-drop guard, debug HTML capture, 3-run failure notices).
5. Modular split into `price_agent/`, `/url`, `/history`, `/chart`, `/digest`, `/pause`/`/resume`, relative-low/median alerts, GitHub Actions CI, and `rules_verdict` shadow logging.

| Verified | Not yet verified |
|---|---|
| All 39 tests pass offline | 40+ labelled extraction eval (`eval/run_eval.py`) |
| Live price retrieval on `flipkart.com`, `blinkit.com`, `amazon.in` | 14-day verdict backtest (`eval/backtest.py`, matures Dec 12+) |
| Live Gemini (`gemini-3.5-flash-lite`) & Telegram delivery | CallMeBot WhatsApp fallback |
| Windows Task Scheduler running (`PriceAgent-Morning`, `Evening`, `Inbox`) | |

Do not describe the project as "running in production" until the right-hand column is checked off. See `ROADMAP.md`.

## Decision log

### D1. Statistics in Python, reasoning in the LLM
Lows, medians and percentiles are computed deterministically and passed to Gemini. Language models are unreliable at arithmetic, and keeping the numbers out of the model makes verdicts explainable and testable. The LLM only judges context such as upcoming sales and successor launches.

### D2. The LLM can never break a run
If Gemini is missing, over quota, or returns bad JSON, the agent tries the next configured model, then falls back to `rule_based_verdict` (`BUY NOW` if price <= target). Model names are configurable (`GEMINI_MODELS`) because they change often; the original spec's `gemini-2.5-flash` appeared to be outdated (Google's current docs list newer 3.x Flash models), so the default list tries newer names first and keeps 2.5 as a last resort. Verify against your own key.

### D3. Page prices beat snippet prices; filter hard
Prices read from a retailer page are preferred over prices scraped from search-result text. Every candidate must be plausible against the target (0.25x to 4x), match the product name (>= 60% of tokens), and come from a known retailer. EMI and per-month figures are ignored. This trades coverage for fewer wrong prices, because a wrong price causes a wrong alert.

### D4. `products.json` is the source of truth for tracked products
The Telegram bot and the CLI both edit the same JSON file, written atomically. Alternative considered: a `products` table in SQLite, which would make chat edits transactional. It was not chosen because the file already existed with the CLI commands, is easy to read and edit by hand, and the concurrency risk (one inbox job writing while a full run reads) is handled by atomic replacement. Revisit if more fields (per-product settings, deactivation) are needed.

### D5. Product name is the join key
History and verdicts are keyed by the product name string. It is simple and readable. The cost is that renaming a product splits its history. An integer product id would fix this but was not worth the migration for now.

### D6. Telegram for chat and alerts; WhatsApp (CallMeBot) as fallback
The original spec used CallMeBot for alerts. Telegram's bot API is official, free, stable, and supports two-way chat, which the WhatsApp bridge does not. CallMeBot stays as an optional fallback because it is unofficial and the operator's servers see message content (alerts only contain prices and links).

### D7. Inbox polling through the scheduler instead of an always-on process
A 10-minute scheduled job (`--inbox`) reads pending Telegram messages and exits. This keeps the "zero idle CPU/RAM" goal of the original spec. The cost is up to ~10 minutes of reply latency. `--listen` exists for instant replies when the PC is on.

### D8. Chat is locked to one chat id; offsets advance before handling
Only `TELEGRAM_CHAT_ID` is obeyed. Telegram bots are public by username, so this is the only protection and must not be skipped. The update offset is saved before a message is processed, giving at-most-once handling: a crash drops a command instead of replaying it (replaying could duplicate products or alerts). The bot token is never logged, since `requests` exception text contains it.

### D9. Alert cooldown
The same deal is not re-sent for 24 hours unless the price drops at least 2% more than the last alerted price. Avoids twice-daily repeats of an unchanged price.

### D10. Auto-target for products added without a price
The bot looks up the market price (median of page prices, outliers removed) and sets the target 10% lower, rounded to ₹100, then tells the user and shows how to change it. This makes "just a name" usable without a second conversation turn. A multi-turn "what's your target?" flow was rejected for now because it needs conversation state.

### D11. No anti-bot evasion and no headless browser
No proxies, captcha solving, fingerprint spoofing or Playwright. The agent makes a handful of polite requests a few times a day. Evasion is an arms race, breaks site terms, and does not fit an i3 laptop on a zero budget. Instead the plan is to make failures visible and wrong prices harmless (see `ROADMAP.md`).

### D12. Single-file layout for now
All logic is in `price_agent.py` (about 1,100 lines), matching the original "single script" deliverable and keeping setup trivial. It now reads long. Splitting into modules is planned (see `ROADMAP.md`) and should be done together with updating the test imports.

### D13. Tests are offline and use dependency injection
Search, page fetch, update retrieval, sending and the clock are passed in as parameters. Tests use small fakes, so the suite runs in about a second with no network and no real database.

## Open questions

- Which retailers matter most to the user, and which of them actually serve parseable prices?
- Is an affiliate/product-feed API available for the key retailers? (Terms not yet checked.)
- Is a 10-minute chat delay acceptable, or should the bot run as a startup program?
- Gemini free-tier limits and model availability for this key.
