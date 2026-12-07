# Roadmap

What to do next, in order. Tick items off and move finished work into `DECISIONS.md`.
Priority is: make it run for real, then make scraping failures safe, then clean up, then add features.

## Phase 0: First real run (do this before anything else)

- [x] Create the Gemini key and set `GEMINI_API_KEY`; check which model names the key can use and set `GEMINI_MODELS`
- [x] Create the Telegram bot, set the token, run `--telegram-setup`, set `TELEGRAM_CHAT_ID`, run `--test-telegram`
- [x] Add 2-3 products through the bot; paste direct product URLs for the stubborn ones
- [x] `python price_agent.py --dry-run` and read `price_agent.log`
- [x] Run `setup_tasks.ps1`, start each task once with `Start-ScheduledTask`, confirm the log and a real alert
- [ ] Let it run 1-2 weeks; then look at the SQL queries in `DEVELOPMENT.md` section 5 to see which stores actually work

Write down what breaks. Real failures decide the order of Phase 1.

## Phase 1: Make scraping failures safe

Scraping cannot be made fully reliable, so the goal is: failures are visible, wrong prices do not cause wrong alerts, and fixes are quick.

**Visibility**
- [x] Tell the user via Telegram when a product fails N runs in a row (suggest: 3), naming the store
- [x] Weekly one-line health summary: which stores gave usable prices, which did not
- [x] Save the HTML of failed pages (limited count, e.g. last 10) to a `debug/` folder so parser fixes take minutes

**Protection from wrong alerts**
- [x] Sudden-drop guard: a price 40% or more below the last reading is "unverified"; confirm from a second source or label the alert clearly
- [x] Only page-verified prices may trigger a `BUY NOW` alert (snippet prices can still be recorded)
- [ ] Cross-store sanity check: one store far below all others is probably a parse error (planned in `docs/MEASUREMENT_AND_AI_PLAN.md` B1)

**Fast fixes**
- [ ] Store a few real saved pages per store in `tests/fixtures/` with tests that assert the expected price
- [ ] Per-store success-rate tracking (query already exists in `DEVELOPMENT.md`); show it in the weekly summary

**Longer term**
- [ ] Check the retailers' affiliate / product-feed programs for a stable, allowed data source (terms not verified)
- [ ] Revisit a headless browser only if direct fetching fails on every store that matters
- Not planned: proxy rotation, captcha solving, fingerprint spoofing (see D11 in `DECISIONS.md`)

## Phase 2: Code quality and portfolio polish

- [x] **Split `price_agent.py` into modules**, and update test imports at the same time (`price_agent/` package with `price_agent.py` entrypoint shim)
- [x] GitHub Actions workflow running `pytest` on every push, plus a README badge
- [ ] README screenshots: a real BUY NOW alert and a chat conversation with the bot
- [ ] Short architecture diagram image in the README (the ASCII one in `ARCHITECTURE.md` is the source)
- [ ] A `requirements-dev.txt` with `pytest`
- [ ] Structured log lines or a run summary at the end of each run

## Phase 3: Features (only after Phases 0-1 are done)

Ordered by value for effort:
- [x] `/history <n>` in Telegram: last prices and the recorded low
- [x] `/url <n> <link>`: attach a direct product link to a tracked item from chat (the most reliable fix for missing prices)
- [x] Weekly digest: tracked items, best prices seen, any near-target items
- [x] Price-drop percentage alerts (for example "10% below the 30-day median") independent of the target price
- [ ] Gemini-assisted parsing for messages the regex parser cannot read, with the parsed target always echoed back
- [ ] Multi-turn chat: ask for the target when it is ambiguous, instead of auto-setting it
- [x] Price chart image sent in Telegram
- [ ] Export history to CSV
- [x] Per-product settings (`paused` via `/pause` & `/resume`) — kept in `products.json` for now (see D4)
- [ ] An integer product id so renaming does not split history (see D5)

## Phase 4: Resume packaging

- [ ] Phase 0 done: it has really run, with real alerts
- [ ] At least 1-2 weeks of real price history in the database
- [ ] README has screenshots and an honest "known limitations" section
- [ ] CI badge, `.env` verified absent from git history
- [ ] Resume bullet (adjust to what is true by then):
  > Built an agent (Python, SQLite, Gemini API, Telegram Bot API) that tracks product prices from Indian e-commerce sites, computes historical statistics, and combines them with web-sourced sale and launch evidence to issue buy-or-wait alerts; products are managed by chatting with a Telegram bot, jobs run on Windows Task Scheduler, and logic is covered by offline pytest tests.
- Describe it as a scheduled pipeline with an LLM decision step. Avoid inflated terms like "autonomous AI agent"; interviewers will probe.

## Risks to keep in mind

- Retailers block or change pages without notice (Phase 1 mitigates but cannot remove this).
- Scraping may conflict with retailer terms; keep volume low and personal.
- Free tiers change: Gemini models and quotas, CallMeBot availability.
- Telegram retains unread messages only about 24 hours.
- History from mixed sources is noisy for the first few weeks.
