# Measurement and AI additions: action plan

Purpose: turn "it works" into numbers you can defend, then add AI features that are each proven to help.
Read `ARCHITECTURE.md` first. Do the prompts in `WEEK1_PROMPTS.md` (README, CI, secrets audit, labelled-set scaffolding) before this plan.

**Rule for the whole plan:** a feature only goes on your resume with a number next to it. No number, no claim.

---

## 0. Words you need

| Term | Meaning (price-agent example) |
|---|---|
| **Labelled set** | Listings where *you* wrote down the true price and variant by reading the live page |
| **Accuracy** | Correct readings / all listings. 44 correct of 50 = 88% |
| **Coverage** | Listings where the agent gave an answer / all listings (an agent that says "no price" is not wrong, it just did not answer) |
| **Precision** | Correct answers / answers given. This is what protects you from false alerts |
| **Recall** (for anomaly detection) | Bad readings caught / all bad readings that existed |
| **Baseline** | The plain version you compare against (rules only, or the fixed pipeline). A feature has to beat it |
| **Backtest** | Replaying past verdicts against what the price did afterwards |
| **MAD** | Median absolute deviation: the typical distance of prices from their median. Robust to outliers, unlike the mean |
| **Sample size** | Always report it. "44/50" is honest; "88%" alone hides how small the test is |

Small samples are shaky. 44 of 50 correct has a 95% confidence range of about 76% to 94% (Wilson interval). Report the count and say "small sample". Helper:

```python
from math import sqrt
def wilson(k, n, z=1.96):
    p = k / n; d = 1 + z*z/n
    c = (p + z*z/(2*n)) / d
    m = z * sqrt(p*(1-p)/n + z*z/(4*n*n)) / d
    return round(c - m, 3), round(c + m, 3)
```

---

## 1. Order of work (and why)

| Step | What | Why this order | Effort (2-hour sessions) |
|---|---|---|---|
| 1 | **A1** Label 40-50 listings (start now, in parallel with everything) | Everything else needs it. Tedious, so spread it out | 2-3 |
| 2 | **S** Start shadow logging (rules verdict beside every LLM verdict) | Data accumulates while you build. Cannot be added retroactively | 1 |
| 3 | **B1** Anomaly detection | Cheapest, prevents false alerts, easy to test | 2 |
| 4 | **A2** Extraction evaluation script (baseline numbers) | Gives your first headline number | 2 |
| 5 | **A3** Verdict backtest | Needs verdicts at least 14 days old, so do it later | 2 |
| 6 | **B2** LLM fallback extraction + comparison | Only worth it if A2 shows rule failures to fix | 3 |
| 7 | **B3** Tool-using agent loop + replay evaluation | Hardest. Only if time remains | 6+ |

**Minimum worthwhile path:** A1, S, B1, A2, A3. That alone gives you three real results and a defensible resume line.
**Stretch:** B2, then B3.
Starting B3 before A2 and A3 exist means you cannot say whether it helped.

---

## 2. Part A: Measurement

### A1. Labelled set (you do this by hand)
File: `eval/labelled_listings.csv`. Columns: `id,product,url,store,observed_on,true_price,true_variant,in_stock,notes`.

Rules:
- 40-50 listings: about 10 products across 4-5 stores.
- Include hard cases on purpose: storage/colour variants, out of stock, sale price vs MRP, EMI text, bundles, renewed sellers.
- Read the live page yourself and record the **price a buyer would pay now** and the variant, **before** looking at what the agent says.
- Save each page with `python scripts/save_page.py <url>` so the evaluation runs offline on the same snapshot. Prices change, but the snapshot and the label were taken the same day, so the test stays valid.
- Never edit a label after seeing the output.

Done when: 40+ rows, all with a saved page in `eval/pages/`.

### S. Shadow logging (do early)
For every product check, also compute the rule-based verdict and store it next to the LLM verdict, so later you can compare both on exactly the same cases.

Change: add a nullable column `rules_verdict` to `verdicts` (migration with `ALTER TABLE ... ADD COLUMN` guarded for existing databases), filled by `rule_based_verdict` on every run.

### A2. Extraction evaluation
Script: `eval/run_eval.py`. For every labelled row it loads the saved HTML, runs the current extraction (`extract_price_from_html` and the plausibility/name checks), and compares with the label.

Outcome per row: `correct`, `wrong_price`, `wrong_variant`, or `no_answer`. For wrong prices, record the likely cause (EMI, MRP, other variant, other element).

Report (written to `eval/results/<date>.md`):
- Overall accuracy, coverage and precision, with the counts
- The same table per store
- A list of every failure with its cause

Results template:

| Configuration | Answered | Correct | Coverage | Precision | Accuracy |
|---|---|---|---|---|---|
| Baseline: current rules |  |  |  |  |  |
| + anomaly check (B1) |  |  |  |  |  |
| + LLM fallback (B2) |  |  |  |  |  |

Done when: you can run one command and get this table, and you understand every failure.

### A3. Verdict backtest
Script: `eval/backtest.py`, reading `price_tracker.db`. Only verdicts at least 14 days old count.

Definitions (state them in the README):
- **Good BUY NOW:** the price did not fall by more than 3% in the next 14 days.
- **Regret:** how much cheaper it later got, as a percent of the price at the verdict (0 if it never got cheaper).
- Compare against a simple baseline: "alert whenever price is at or below target" (the rules verdict from step S).

Report: number of verdicts, hit rate, average regret, LLM vs rules on the same cases. Say "preliminary" until you have a few dozen verdicts spread over weeks. Be honest that sale seasons dominate short windows.

---

## 3. Part B: AI additions

### B1. Anomaly detection (first)
Goal: stop a wrong reading (an EMI amount, a different variant, a parse error) from becoming a false BUY NOW.

Design, a pure function `detect_anomaly(current, history, other_store_prices) -> {flag, reason, score}`:
1. **History check** (needs at least 5 points): modified z-score = `0.6745 * (current - median) / MAD`. Flag if its absolute value is above 3.5. If MAD is 0 (all prices equal), flag if the price differs from the median by more than 25%.
2. **Sudden-drop guard:** flag a price 40% or more below the last reading.
3. **Cross-store check:** flag a price below 60% of the median of the other stores' current prices.
4. Fewer than 5 history points: use only checks 2 and 3 plus the existing plausibility range.

Behaviour:
- A flagged reading is stored but marked `suspect`, excluded from statistics, and cannot trigger BUY NOW.
- You get an "unverified price, rechecking" note on Telegram instead of a deal alert.

Evaluation:
- Inject synthetic errors into clean histories (price divided by 10, multiplied by 1.3, set to 0, a different store's price) and report **recall**.
- Run on clean histories and report the **false-positive rate**.
- Run on the real wrong readings found in A2.

Done when: unit tests pass offline and you have recall and false-positive numbers.

### B2. LLM fallback extraction (second)
Goal: read the page when the rules fail or the variant is unclear.

Design:
- Trigger only when rules return nothing, or the anomaly check flags the reading, or the variant is ambiguous.
- Input: cleaned page text (strip scripts and styles, keep the JSON-LD and the main product block, truncate to about 6-8k characters).
- Ask Gemini for strict JSON: `{"price": number|null, "variant": string|null, "seller": string|null, "in_stock": bool|null, "condition": "new"|"renewed"|"unknown"}`.
- **Validate in plain code:** price must be a number and plausible against the target, the variant must be consistent with the tracked name (for example the same storage size), and the condition must not be "renewed".
- Cache by URL plus a hash of the page text, and enforce a daily cap (`LLM_EXTRACT_DAILY_CAP`, default 20).
- Any failure returns "no answer", never a guess.

Evaluation: add the row "+ LLM fallback" to the A2 table. Report accuracy, coverage, precision and the number of Gemini calls used. If it does not beat the baseline, say so and leave it off.

### B3. Tool-using agent loop (only if time remains)
Goal: the model chooses what to investigate next, within strict limits.

Tools:
- Read-only: `get_price_history`, `check_store`, `compare_stores`, `search_web`
- Limited actions: `send_alert` (still goes through target, cooldown and anomaly rules), `schedule_recheck`, `finish`

Guardrails:
- Maximum 6 steps per product and a daily call budget
- Tools cannot edit targets or products
- Bad tool names or arguments are rejected and logged
- Every step is written to an `agent_trace` table
- Any failure falls back to the existing fixed pipeline
- Numbers stay in Python

Testing: a fake LLM that returns scripted tool calls, so tests are deterministic and offline.

Evaluation: write 20 or more replay scenarios in `eval/scenarios/*.json` (sudden drop with a disagreeing store, upcoming sale, parse error, normal day). Run both the fixed pipeline and the agent on each and compare false alerts, missed deals, steps and calls used. Report it as a small sample.

---

## 4. Paste-ready prompts for Antigravity

Start every session with the **shared preamble** from `docs/WEEK1_PROMPTS.md`. After each prompt: run `pytest -q`, read the diff, commit.

### E1. Shadow logging
```text
Task: record the rule-based verdict beside every verdict, for later comparison.
1. In the SCHEMA/connect code, add a nullable column rules_verdict TEXT to the verdicts table.
   Existing databases must be upgraded safely: on connect, check PRAGMA table_info(verdicts) and
   run ALTER TABLE only if the column is missing.
2. In process_product, always compute rule_based_verdict(...) and store its verdict string in
   rules_verdict, even when Gemini produced the final verdict. Do not change alert behaviour.
3. Tests: new database has the column; an old database (create one with the old schema in
   tmp_path) is upgraded without data loss; rules_verdict is saved for LLM and non-LLM runs.
Acceptance: pytest passes; running against an existing price_tracker.db copy does not fail.
```

### E2. Anomaly detection
```text
Task: add anomaly detection that prevents suspicious prices from causing BUY NOW alerts.
Read the "B1" section of docs/MEASUREMENT_AND_AI_PLAN.md and implement it exactly.
1. Add pure function detect_anomaly(current, history, other_store_prices) returning a dict with
   keys flag (bool), reason (str), score (float or None). Use modified z-score with MAD and the
   thresholds in the plan; handle MAD == 0, empty history, and fewer than 5 points.
2. Add a nullable column suspect INTEGER DEFAULT 0 to prices (safe upgrade like the verdicts
   migration). A flagged best price is stored with suspect=1 and excluded from history_prices
   and statistics.
3. In process_product: when flagged, the verdict may not be BUY NOW and no deal alert is sent;
   send a short "price looks unverified, rechecking" notification instead (respect the cooldown).
4. Tests (offline): normal price not flagged; price/10 flagged; price*1.3 behaviour is defined
   and tested; zero-MAD history; short history; cross-store disagreement; a flagged reading is
   excluded from later stats; a flagged reading never produces BUY NOW.
Acceptance: pytest passes and existing tests still pass unchanged.
```

### E3. Extraction evaluation script
```text
Task: build eval/run_eval.py as described in section A2 of docs/MEASUREMENT_AND_AI_PLAN.md.
- Read eval/labelled_listings.csv and the saved HTML in eval/pages/ (no network).
- Run the current extraction path and classify each row as correct, wrong_price, wrong_variant
  or no_answer, with a cause for wrong prices.
- Write eval/results/<YYYY-MM-DD>.md with: counts, accuracy, coverage, precision (overall and
  per store), a Wilson 95% interval for precision, and a list of all failures.
- Accept a --config flag (baseline, anomaly, llm) so later configurations can be added.
Tests: use a tiny fixture CSV and two small HTML files in tests/fixtures/ to check the
classification logic and the report numbers. Acceptance: pytest passes; running the script on
the fixture produces the expected report.
```

### E4. Verdict backtest
```text
Task: build eval/backtest.py as described in section A3 of docs/MEASUREMENT_AND_AI_PLAN.md.
- Read price_tracker.db (path via argument, default the project database).
- For each BUY NOW verdict at least 14 days old, find the lowest later best price within 14 days
  using the prices table (is_best=1, suspect=0 if the column exists).
- Compute hit rate (no further drop above 3%) and average regret, and compare the stored
  verdict engine (LLM) against rules_verdict where available, and against the baseline
  "price <= target".
- Print a Markdown table and write eval/results/backtest_<date>.md. State the sample size.
Tests: build a small temporary database with known prices and verdicts and assert the numbers.
Acceptance: pytest passes; the script handles an empty database without crashing.
```

### E5. LLM fallback extraction
```text
Task: implement B2 from docs/MEASUREMENT_AND_AI_PLAN.md.
- New function extract_with_llm(page_html, product, llm_fn) that cleans the page text (remove
  scripts/styles, keep JSON-LD and the main product block, truncate to 8000 characters), asks
  Gemini for the JSON schema in the plan, and returns a validated result or None.
- llm_fn is injected so tests use a fake. Validate price (number, plausible vs target), variant
  consistency with the tracked name, and reject renewed/refurbished condition.
- Cache by URL + content hash in a new table llm_cache; enforce LLM_EXTRACT_DAILY_CAP from .env
  (default 20). Never raise on failure; return None.
- Wire it into the collection path ONLY when rules return no price or the anomaly check flags
  the reading. Log every use.
- Add a "llm" configuration to eval/run_eval.py so results can be compared.
Tests (offline): valid JSON accepted; wrong variant rejected; implausible price rejected;
renewed rejected; invalid JSON returns None; cache hit avoids a second call; daily cap stops
calls. Acceptance: pytest passes.
```

### E6. Agent loop (stretch)
```text
Task: implement B3 from docs/MEASUREMENT_AND_AI_PLAN.md as an OPTIONAL mode behind a flag
(--agent). The fixed pipeline remains the default and the fallback.
- Define the tool set and JSON tool-call format from the plan. Max 6 steps, daily call budget
  from .env, tools cannot edit products or targets, unknown tools or bad arguments are rejected
  and logged, every step is saved in an agent_trace table.
- send_alert must still pass the target, cooldown and anomaly rules.
- The LLM client is injected; tests use a fake that returns scripted tool calls.
- Build eval/scenarios/*.json (at least 20) and eval/run_agent_eval.py comparing the agent with
  the fixed pipeline on false alerts, missed deals, steps and calls.
Acceptance: pytest passes; with the flag off, behaviour is identical to before.
```

---

## 5. Reporting and resume

Put an **Evaluation** section in the README with the real tables, the sample sizes, the definitions, and the limitations. Fill in only what you actually measured:

- Extraction: "Hand-labelled N listings across K stores: rules alone P% precision at C% coverage (k/n correct)."
- Anomaly: "Detected X% of injected price errors with Y% false positives on clean histories."
- LLM fallback: "Raised coverage from A% to B% at precision P%, using N Gemini calls." (or "did not improve; left disabled")
- Backtest: "Over N verdicts (preliminary), H% of BUY NOW alerts were followed by no further drop above 3% within 14 days."
- Agent: "Compared with the fixed pipeline on 20 replay scenarios: ..."

Rules: use your real numbers, state the sample size, and write "preliminary" when it is small. A negative result you can explain is better than a claim you cannot defend.

## 6. Questions to be ready for

- Why median and MAD instead of mean and standard deviation? (Outliers distort the mean and standard deviation; median and MAD resist them.)
- What is the difference between coverage and precision, and why does precision matter more for alerts?
- How did you avoid labelling bias? (Labels written before running the code, never edited afterwards.)
- How do you know the LLM fallback helps? (The baseline comparison table.)
- What happens when Gemini fails or the daily cap is reached?
- What are the limits of a 14-day backtest during sale seasons?
- What stops the agent from looping or spending your quota?

## 7. Definition of done

- [ ] 40+ labelled listings with saved pages (A1)
- [ ] Shadow logging running (S)
- [ ] Anomaly detection with recall and false-positive numbers (B1)
- [ ] Extraction evaluation table in the README (A2)
- [ ] Preliminary backtest in the README (A3)
- [ ] Optional: LLM fallback comparison (B2), agent comparison (B3)
- [ ] `DECISIONS.md` and `ROADMAP.md` updated with what you decided and why
