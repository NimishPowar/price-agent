# Development guide

Practical notes for working on the project later. For how it works, see `ARCHITECTURE.md`.

## 1. Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip install pytest
copy .env.example .env      # fill in the keys
```

macOS / Linux: `source .venv/bin/activate` and `export VAR=value` instead of the PowerShell lines. The script itself is cross-platform; only `setup_tasks.ps1` is Windows-specific (on macOS/Linux use `cron` with `--inbox` and a normal run).

## 2. Everyday commands

```powershell
pytest                                   # all offline tests (~1 s)
python price_agent.py --dry-run --no-llm # full run, no alerts, no Gemini
python price_agent.py --dry-run          # full run including Gemini, no alerts
python price_agent.py --history "Sony WH-1000XM5"
python price_agent.py --listen           # answer Telegram instantly while developing
```

Always read `price_agent.log` after a run. It is the first place to look.

## 3. Testing approach

- Tests are **fully offline**. They never touch the network, Gemini, Telegram or the real database.
- External calls are injected, not patched: `collect_observations`, `process_product`, `handle_text`, `poll_inbox` and `run_all` accept `search_fn` and `fetch_fn` (and `get_updates` / `send` for the inbox). Tests pass small fake functions.
- Time is injected too (`now=`), and every database test uses pytest's `tmp_path`.
- `tests/test_core.py` covers parsing, stats, verdicts, alert rules, the database and the end-to-end flow. `tests/test_telegram.py` covers chat parsing, command flows, authorization and offsets.
- Use `monkeypatch.setenv` for environment variables (see the inbox tests).

When you add behavior, add a test in the same style first. A function that is hard to test offline usually needs an injectable dependency.

## 4. How to extend it

### Fix or add a retailer parser
1. Save the real product page HTML (see `ROADMAP.md`, "saved-page fixtures").
2. Add or adjust a selector inside `extract_price_from_html`. Keep the order: structured data first, site-specific selectors after.
3. Add the domain to `RETAILERS` if it is new.
4. Add a test with a small HTML snippet or saved page that must return the expected price.

### Change what Gemini sees or decides
Edit `build_prompt`. Keep the "JSON only" instruction and the field names in sync with `parse_llm_json`. Add a case to `test_parse_llm_json_variants` if you change the schema. Statistics should stay computed in Python.

### Add a Telegram command
1. Recognize it in `parse_command` (return `{"cmd": "...", ...}`).
2. Handle it in `handle_text` and reply through the `reply` callable.
3. Add the line to `HELP_TEXT`.
4. Add a flow test in `tests/test_telegram.py` using the `env` fixture.

### Add a command-line flag
Add it in `main`'s `argparse` block and handle it before the "normal run" section. Keep it out of the scheduled path unless it should run unattended.

### Change a threshold
Constants live at the top of `price_agent.py` (see `ARCHITECTURE.md` section 10). If a threshold affects behavior, update the matching test.

## 5. Inspecting the database

```powershell
sqlite3 price_tracker.db
```
```sql
-- price history for one product (best price per run)
SELECT run_ts, store, price, source FROM prices
WHERE product = 'Sony WH-1000XM5' AND is_best = 1 ORDER BY run_ts DESC LIMIT 20;

-- recent verdicts and which engine produced them
SELECT run_ts, product, verdict, confidence, current_price, engine, alerted
FROM verdicts ORDER BY id DESC LIMIT 20;

-- how often each store gives a usable price
SELECT store, source, COUNT(*) FROM prices GROUP BY store, source ORDER BY 3 DESC;

-- products that failed to get a price
SELECT run_ts, product FROM verdicts WHERE engine = 'none' ORDER BY id DESC LIMIT 20;
```

## 6. Debugging checklist

| Symptom | Check |
|---|---|
| "No usable price found" | Add a direct product `url`. Check the log for `HTTP 4xx/5xx` or "bot-check page". Try the URL in a browser. |
| Prices look wrong | Look at `source` in `prices` (`snippet` is less reliable). Check the plausibility range against your target. |
| Always `rules` as engine | `GEMINI_API_KEY` missing, `google-genai` not installed, or every model in `GEMINI_MODELS` failed. The log says which. |
| No Telegram replies | `TELEGRAM_CHAT_ID` unset or wrong (run `--telegram-setup`), the inbox task is not registered, or the PC was off for more than 24 h. |
| Bot ignores you | The message came from a different chat id than `TELEGRAM_CHAT_ID`. The log says "Ignored a message from an unauthorized chat". |
| Duplicate or missing alerts | Cooldown (24 h, 2% drop). Look at `alerted` in `verdicts`. |
| Task Scheduler job does nothing | Run `Start-ScheduledTask -TaskName PriceAgent-Morning` and read the log. Check the `.venv` path and that `pythonw.exe` exists. |

## 7. Known gotchas

- **Gemini model names change often.** If calls fail, set `GEMINI_MODELS` to models your AI Studio key lists.
- **`duckduckgo-search` was renamed `ddgs`.** The code imports `ddgs` first and falls back to the old name.
- **Product name is the key.** Renaming a product in `products.json` creates a fresh history.
- **Bare numbers in chat:** numbers below 1000 without a keyword are treated as part of the name; `4k` is read as ₹4,000 even in names like "55 inch 4k TV". The bot echoes the target it set; fix it with `/target`.
- **Never log exception text from Telegram calls.** `requests` puts the full URL, including the bot token, in its messages.
- **PowerShell quoting in `setup_tasks.ps1`:** inside a double-quoted string, a literal quote is written `` `" ``. An extra backslash breaks the task. It has been wrong once already.
- **`pythonw.exe` has no console.** Anything that prints must be guarded; `setup_logging` already is.
- **CallMeBot is unofficial and Telegram retains unread updates for ~24 h.** Don't rely on either for anything critical.
- **i3 / 2 cores:** keep jobs short. Scheduled tasks are limited to 10 minutes, and chat batches are capped at 8 products for that reason.

## 8. Repository hygiene

- `.gitignore` excludes `.env`, `.venv/`, the database, logs and caches. Check `git status` before the first push.
- If a real key was ever committed, treat it as leaked: revoke it and create a new one (Gemini key, Telegram token via BotFather `/revoke`, CallMeBot re-activation).
- Never put keys in `products.json` or in code.
- Keep the README's screenshots and "known limitations" current. They are what a recruiter reads first.

## 9. Conventions

- External effects (network, time, files, notifications) go through parameters so tests can fake them.
- A failure in one product, search, or API call must be logged and survived, never raised to the top of a scheduled run.
- Statistics and thresholds in Python; the LLM only reasons over supplied evidence.
- Keep user-facing chat replies short and plain text.
