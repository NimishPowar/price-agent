# Price Agent: Buy vs. Wait

[![Tests](https://github.com/NimishPowar/price-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/NimishPowar/price-agent/actions/workflows/tests.yml)

A zero-cost Python purchasing decision & price-tracking agent for Indian e-commerce (**Amazon India, Flipkart, and Blinkit**). It tracks local price history in SQLite, computes deterministic statistics and a recommended buying price, asks Gemini whether to **BUY NOW** or **WAIT**, optionally discovers cheaper `>3.5★` alternatives, and sends alerts via Telegram (or WhatsApp via CallMeBot). It runs from Windows Task Scheduler and uses no CPU or RAM between runs.

```
products.json ─► collect prices ─► SQLite history ─► stats (low/median/percentile)
                 (URLs + DDG search)                          │
        sale/launch web search ───────────────────────────────┤
                                                              ▼
                                          Gemini → BUY NOW / WAIT (rules fallback)
                                                              ▼
                                       price ≤ target or BUY NOW → Telegram / WhatsApp
```

## Setup (Windows, PowerShell)

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env      # then fill in the keys
```

1. **Gemini key:** create one free at <https://aistudio.google.com/> and set `GEMINI_API_KEY`.
2. **WhatsApp:** follow the activation steps at <https://www.callmebot.com/blog/free-api-whatsapp-messages/>, then set `CALLMEBOT_PHONE` (with country code) and `CALLMEBOT_APIKEY`.
3. **Products:** edit `products.json`. Each product has `name`, `target_price` (INR), an optional search `query`, and optional direct `urls` (the most reliable source of prices).

## Tell the agent what to track (Telegram chat)

1. In Telegram, open **@BotFather**, send `/newbot`, follow the prompts, and copy the token into `TELEGRAM_BOT_TOKEN` in `.env`.
2. Open your new bot, press **Start**, and send `hi`.
3. Run `python price_agent.py --telegram-setup`. It prints your chat id. Put it in `TELEGRAM_CHAT_ID`.
4. Run `python price_agent.py --test-telegram` to confirm.

Then just message the bot:

| You send | What happens |
|---|---|
| `Sony WH-1000XM5` | Tracks it (no user target), calculates a recommended buying price, and checks right away |
| `Sony WH-1000XM5, 22000` (or `under 22000`) | Tracks it and evaluates your ₹22,000 budget separately from market timing |
| `Sony WH-1000XM5, similar` | Runs the check and discovers cheaper `>3.5★` alternatives by category specs |
| `Sony WH-1000XM5, 22000, similar` | Complete workflow: price check, budget evaluation, and alternative discovery |
| several lines in one message | Tracks each one (up to 8 per message) |
| `/list`, `/target 2 20000`, `/url 2 <link>` | Show items, change a target, attach a direct product URL |
| `/history 2`, `/chart 2`, `/digest`, `/ok 2` | Recent prices, PNG chart, weekly summary & store health, confirm unverified price |
| `/pause 2`, `/resume 2`, `/remove 2`, `/check` | Pause/resume tracking, stop tracking, check all prices now |

Only the chat id in `TELEGRAM_CHAT_ID` is obeyed. Messages from anyone else are ignored.

Messages are picked up by a short job every 1 minute (`setup_tasks.ps1` creates it), so replies arrive within ~1 minute. For instant replies while your PC is on, run `python price_agent.py --listen` in a terminal.

Products are stored in `products.json`, which the chat and the command line both edit. You can also use `--add`, `--import-file`, `--list` and `--remove` (see `python price_agent.py --help`).

## Run

```powershell
python price_agent.py --test-whatsapp        # verify alerts work
python price_agent.py --dry-run              # full run, no WhatsApp message sent
python price_agent.py --no-llm               # skip Gemini, rule-based verdict
python price_agent.py --history "Sony WH-1000XM5"
python price_agent.py                        # real run
```

Logs go to `price_agent.log`. Data is in `price_tracker.db` (tables: `prices`, `verdicts`).

## Schedule it

```powershell
.\setup_tasks.ps1        # 09:00 and 19:00 price checks + a Telegram inbox check every 1 minute
Start-ScheduledTask -TaskName PriceAgent-Morning   # test, then read price_agent.log
```

The tasks run if a trigger was missed (laptop asleep) and are allowed on battery.

## Tests

```powershell
pip install pytest
pytest
```

The **53 offline tests** use fake search/fetch functions and cover price/rating extraction, input validation, stats, anomaly detection, verdict parsing, alert cooldown, similar-product filtering, database migrations, and Telegram chat flows.

## Design decisions

- **Statistics come from Python, reasoning comes from the LLM.** Lows, medians, percentiles, and recommended buying prices are computed deterministically. Gemini only gets those numbers plus web evidence about sales and launches.
- **LLM failure never breaks a run.** On quota errors or bad JSON the agent tries the next model, then falls back to a deterministic rule-based verdict.
- **Page prices beat snippet prices; anomaly guard protects deals.** Only `page`-verified prices from supported retailers (with mandatory storage/size token matching) may trigger `BUY NOW` alerts. Downward anomalies (per-store MAD + 40% drop guard + cross-store check) are marked `suspect` until confirmed by a second store, a stable repeat (for 25–40% drops), or `/ok`.
- **Alert cooldown.** The same deal won't message you twice in 24 hours unless the price drops at least 2% more (with a separate cooldown for unverified notices).
- **Config via `.env`, no secrets in code.**

## Known limitations

- **Scraping is brittle.** Amazon and Flipkart block bots, change their HTML and may return captcha pages. Direct `urls` work best. When a page fails, the agent logs it and falls back to search snippets, which are less reliable. Expect to fix selectors occasionally.
- **History quality depends on consistent sources.** Prices from different stores or sources can mix, so early statistics are noisy. They become meaningful after a few weeks of runs.
- **Check the retailers' terms of service.** This is a personal, low-volume tool (a few requests twice a day). Don't scale it up.
- **Free tiers change.** Gemini model names and quotas change often, so set `GEMINI_MODELS` to whatever your AI Studio key lists. CallMeBot is an unofficial free service and may rate-limit or change.
- It only recommends. It never logs in, adds to cart or buys anything.

## Documentation

| File | What it covers |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | How it works: data flow, code map, database, price extraction, decision engine, Telegram interface, configuration |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | Dev setup, testing approach, how to extend it, SQL queries, debugging checklist, gotchas |
| [docs/DECISIONS.md](docs/DECISIONS.md) | Why it is built this way, project status, what is and is not verified |
| [docs/ROADMAP.md](docs/ROADMAP.md) | Next steps in order: first real run, scraping hardening, cleanup, features, resume packaging |
| [docs/MEASUREMENT_AND_AI_PLAN.md](docs/MEASUREMENT_AND_AI_PLAN.md) | Evaluation plan: labelled extraction set, shadow logging, MAD anomaly eval, backtest |
