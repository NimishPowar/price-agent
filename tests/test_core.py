import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import price_agent as pa  # noqa: E402


def test_to_float_handles_currency_and_commas():
    assert pa._to_float("₹22,990") == 22990.0
    assert pa._to_float("Rs. 1,25,000.50") == 125000.5
    assert pa._to_float("0") is None
    assert pa._to_float("invalid") is None


def test_jsonld_prefers_product_offer_price():
    html = """
    <html><head><title>Sony WH-1000XM5</title>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org",
      "@type": "Product",
      "name": "Sony WH-1000XM5",
      "shippingDetails": {"price": 99},
      "offers": {"@type": "Offer", "price": "₹24,990"}
    }
    </script></head></html>
    """
    price, title = pa.extract_price_from_html(html)
    assert price == 24990.0
    assert title == "Sony WH-1000XM5"


def test_name_matches_uses_word_boundaries():
    assert pa.name_matches("iPhone 15", "Apple iPhone 15 (128 GB) - Black")
    assert not pa.name_matches("iPhone 15", "Apple iPhone Charger ₹1500")


def test_name_matches_enforces_mandatory_size_and_storage_tokens():
    assert not pa.name_matches("Samsung S25 256GB", "Samsung S25 512GB Titanium")
    assert not pa.name_matches("Samsung S25 256GB", "Samsung S25 Titanium")
    assert pa.name_matches("Samsung S25 256GB", "Samsung S25 (256 GB) Titanium")
    assert not pa.name_matches("LG 55 inch OLED TV", "LG 65 inch OLED TV")
    assert pa.name_matches("LG 55 inch OLED TV", "LG 55inch OLED TV")
    assert pa.name_matches("Sony WH-1000XM5", "Sony WH-1000XM5 Wireless Headphones")


def test_should_alert_requires_page_source():
    assert pa.should_alert(20000, 22000, "BUY NOW", "page") is True
    assert pa.should_alert(20000, 22000, "BUY NOW", "snippet") is False


def test_sudden_drop_guard_blocks_single_source_and_allows_two_stores(tmp_path, monkeypatch):
    conn = pa.connect(tmp_path / "t.db")
    product = pa.Product("Sony WH-1000XM5", 22000)
    sent = []
    monkeypatch.setattr("price_agent.cli.notify", lambda msg: sent.append(msg) or True)

    t0 = datetime(2026, 11, 28, 9, 0)
    pa.process_product(
        conn, product, use_llm=False, now=t0,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (25000.0, "Sony WH-1000XM5"),
    )

    # Single-store >=40% drop (25000 -> 12000) must be suppressed
    t1 = t0 + timedelta(days=1)
    r1 = pa.process_product(
        conn, product, use_llm=False, now=t1,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (12000.0, "Sony WH-1000XM5"),
    )
    assert r1["alerted"] is False
    assert len(sent) == 1 and "unverified price" in sent[0]

    # Two distinct stores confirming the drop must alert
    t2 = t1 + timedelta(days=1)
    r2 = pa.process_product(
        conn, product, use_llm=False, now=t2,
        search_fn=lambda q, max_results=8: [
            {"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""},
            {"href": "https://www.flipkart.com/p/Y", "title": "Sony WH-1000XM5", "body": ""},
        ],
        fetch_fn=lambda u: (12000.0, "Sony WH-1000XM5"),
    )
    assert r2["alerted"] is True
    assert len(sent) == 2 and "BUY NOW" in sent[1]


def test_consecutive_failures_notifies_on_third_run(tmp_path, monkeypatch):
    conn = pa.connect(tmp_path / "t.db")
    product = pa.Product("Obscure Item", 5000)
    notices = []
    monkeypatch.setattr("price_agent.cli.notify", lambda msg: notices.append(msg) or True)

    for i in range(3):
        pa.process_product(
            conn, product, use_llm=False, now=datetime(2026, 11, 28, 9 + i, 0),
            search_fn=lambda q, max_results=8: [], fetch_fn=lambda u: (None, ""),
        )
    assert len(notices) == 1
    assert "3 runs in a row" in notices[0]


def test_clean_page_title_strips_retailer_suffix_and_truncates_on_word():
    raw = "Ant Esports Universe Keyboard & Gaming Mouse Pad (Black) Price - Buy Online at Best Price in India"
    cleaned = pa._clean_page_title(raw, "blinkit.com")
    assert cleaned == "Ant Esports Universe Keyboard & Gaming Mouse Pad (Black)"


def test_build_prompt_handles_none_current_price_in_past_verdicts():
    product = pa.Product("Samsung A56 5G", 38000)
    best = pa.Observation("amazon.in", 34999.0, "https://amazon.in/dp/X", "page")
    past = [{"run_ts": "2026-11-29T11:29:34", "verdict": "WAIT", "current_price": None}]
    prompt = pa.build_prompt(product, best, {"n": 0}, past, "none", datetime(2026, 11, 30, 8, 35))
    assert "WAIT at no price" in prompt


def test_should_alert_on_new_low_and_median_drop():
    stats_low = {"n": 3, "low": 25000, "median": 26000, "vs_median_pct": -7.7}
    assert pa.should_alert(24000, 20000, "WAIT", "page", stats_low) is True
    stats_med = {"n": 5, "low": 22000, "median": 28000, "vs_median_pct": -14.3}
    assert pa.should_alert(24000, 20000, "WAIT", "page", stats_med) is True
    assert pa.should_alert(24000, 20000, "WAIT", "snippet", stats_med) is False


def test_render_price_chart_creates_png(tmp_path):
    rows = [
        {"run_ts": "2026-12-03T09:00:00", "price": 24000.0},
        {"run_ts": "2026-12-02T09:00:00", "price": 25500.0},
        {"run_ts": "2026-12-01T09:00:00", "price": 25000.0},
    ]
    out = pa.render_price_chart("Sony WH-1000XM5", rows, 22000.0, tmp_path / "chart.png")
    assert out is not None and out.exists() and out.stat().st_size > 1000


def test_weekly_digest_sends_once_on_sunday(tmp_path, monkeypatch):
    conn = pa.connect(tmp_path / "t.db")
    cfg = tmp_path / "products.json"
    pa.add_product(cfg, "Sony WH-1000XM5", 22000)
    sent = []
    monkeypatch.setattr("price_agent.cli.notify", lambda msg: sent.append(msg) or True)

    monday = datetime(2026, 12, 7, 9, 0)
    assert pa.maybe_send_weekly_digest(conn, cfg, now=monday) is False
    sunday = datetime(2026, 12, 6, 9, 0)
    assert pa.maybe_send_weekly_digest(conn, cfg, now=sunday) is True
    assert pa.maybe_send_weekly_digest(conn, cfg, now=sunday) is False
    assert len(sent) == 1 and "Weekly Price Digest" in sent[0]


def test_shadow_logging_upgrades_old_db_and_records_rules_verdict(tmp_path, monkeypatch):
    import sqlite3

    db_path = tmp_path / "old.db"
    old = sqlite3.connect(db_path)
    old.executescript(
        "CREATE TABLE verdicts (id INTEGER PRIMARY KEY AUTOINCREMENT, run_ts TEXT NOT NULL, "
        "product TEXT NOT NULL, verdict TEXT NOT NULL, confidence INTEGER, reason TEXT, "
        "current_price REAL, store TEXT, target_price REAL, engine TEXT, alerted INTEGER NOT NULL DEFAULT 0);"
        "INSERT INTO verdicts(run_ts, product, verdict, current_price, engine, alerted) "
        "VALUES ('2026-11-28T09:00:00', 'Sony WH-1000XM5', 'WAIT', 24989, 'gemini-3.5-flash-lite', 0);"
    )
    old.close()

    conn = pa.connect(db_path)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(verdicts)").fetchall()}
    assert "rules_verdict" in cols
    assert conn.execute("SELECT COUNT(*) FROM verdicts").fetchone()[0] == 1

    product = pa.Product("Sony WH-1000XM5", 22000)
    monkeypatch.setattr("price_agent.cli.notify", lambda msg: True)
    monkeypatch.setattr(
        "price_agent.cli.ask_gemini",
        lambda prompt: ({"verdict": "BUY NOW", "confidence": 85, "reason": "test", "next_sale": "unknown"}, "gemini-test"),
    )
    pa.process_product(
        conn, product, use_llm=True, dry_run=True, now=datetime(2026, 12, 7, 9, 0),
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (24989.0, "Sony WH-1000XM5"),
    )
    row = conn.execute("SELECT verdict, engine, rules_verdict FROM verdicts ORDER BY id DESC LIMIT 1").fetchone()
    assert dict(row) == {"verdict": "BUY NOW", "engine": "gemini-test", "rules_verdict": "WAIT"}

    pa.process_product(
        conn, product, use_llm=False, dry_run=True, now=datetime(2026, 12, 7, 19, 0),
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (24989.0, "Sony WH-1000XM5"),
    )
    row2 = conn.execute("SELECT verdict, engine, rules_verdict FROM verdicts ORDER BY id DESC LIMIT 1").fetchone()
    assert dict(row2) == {"verdict": "WAIT", "engine": "rules", "rules_verdict": "WAIT"}


def test_detect_anomaly_mad_flat_short_and_cross_store():
    hist = [25000, 24900, 25100, 25000, 24800]
    assert pa.detect_anomaly(24950, hist)["flag"] is False

    # /10 (downward)
    res_div10 = pa.detect_anomaly(2500, hist)
    assert res_div10["flag"] is True and res_div10["direction"] == "down"

    # x1.3 (upward)
    res_mul = pa.detect_anomaly(25000 * 1.3, hist)
    assert res_mul["flag"] is True and res_mul["direction"] == "up"

    # 0 (downward)
    res_zero = pa.detect_anomaly(0.0, hist)
    assert res_zero["flag"] is True and res_zero["direction"] == "down"

    # MAD == 0 (flat history): >25% flagged, <=25% allowed
    flat = [25000, 25000, 25000, 25000, 25000]
    assert pa.detect_anomaly(20000, flat)["flag"] is False
    assert pa.detect_anomaly(18000, flat)["flag"] is True

    # Short history (<5 points): 40% drop rule + cross-store
    assert pa.detect_anomaly(14000, [25000, 24800])["flag"] is True
    assert pa.detect_anomaly(21000, [25000, 24800], [24000, 25000])["flag"] is False
    res_cross = pa.detect_anomaly(12000, [], [24000, 25000])
    assert res_cross["flag"] is True and res_cross["direction"] == "down"


def test_per_store_history_switch_not_flagged_and_upward_anomaly_silent(tmp_path, monkeypatch):
    conn = pa.connect(tmp_path / "t.db")
    product = pa.Product("Samsung S25 ultra", 99000)
    sent = []
    monkeypatch.setattr("price_agent.cli.notify", lambda msg: sent.append(msg) or True)

    # Flipkart stable at 88,075, Amazon stable at 104,999
    for day in range(5):
        t = datetime(2026, 12, 1 + day, 9, 0)
        pa.process_product(
            conn, product, use_llm=False, now=t,
            search_fn=lambda q, max_results=8: [
                {"href": "https://www.flipkart.com/p/Y", "title": "Samsung S25 ultra", "body": ""},
                {"href": "https://www.amazon.in/dp/X", "title": "Samsung S25 ultra", "body": ""},
            ],
            fetch_fn=lambda u: (88075.0 if "flipkart" in u else 104999.0, "Samsung S25 ultra"),
        )
    sent.clear()

    # Best store switches to Amazon 104,999 -> Amazon's own history is stable, so NOT flagged
    r_switch = pa.process_product(
        conn, product, use_llm=False, now=datetime(2026, 12, 6, 9, 0),
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Samsung S25 ultra", "body": ""}],
        fetch_fn=lambda u: (104999.0, "Samsung S25 ultra"),
    )
    assert r_switch["price"] == 104999.0
    assert sent == []
    row = conn.execute("SELECT suspect, engine FROM verdicts JOIN prices USING(run_ts, product) ORDER BY verdicts.id DESC LIMIT 1").fetchone()
    assert row["suspect"] == 0 and row["engine"] == "rules"

    # Upward spike (104999 * 1.3 = 136498) -> marked suspect=1 silently, NO notice
    r_up = pa.process_product(
        conn, product, use_llm=False, now=datetime(2026, 12, 7, 9, 0),
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Samsung S25 ultra", "body": ""}],
        fetch_fn=lambda u: (136498.0, "Samsung S25 ultra"),
    )
    assert sent == []
    suspect_flag = conn.execute("SELECT suspect FROM prices WHERE product=? AND is_best=1 ORDER BY id DESC LIMIT 1", (product.name,)).fetchone()["suspect"]
    assert suspect_flag == 1


def test_persistent_ge40_drop_stays_suspect_and_clears_via_ok(tmp_path, monkeypatch):
    conn = pa.connect(tmp_path / "t.db")
    cfg = tmp_path / "products.json"
    pa.add_product(cfg, "Sony WH-1000XM5", 22000)
    product = pa.load_products(cfg)[0]
    sent = []
    monkeypatch.setattr("price_agent.cli.notify", lambda msg: sent.append(msg) or True)

    t0 = datetime(2026, 12, 1, 9, 0)
    pa.process_product(
        conn, product, use_llm=False, now=t0,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (24990.0, "Sony WH-1000XM5"),
    )

    # Persistent wrong reading 2,499 twice for a 24,990 product -> stays suspect=1 both times!
    # (target=8000 so 2499 is within 0.25x-4x plausibility and reaches anomaly detection)
    cfg2 = tmp_path / "p2.json"
    pa.add_product(cfg2, "Sony WH-1000XM5", 8000)
    prod2 = pa.load_products(cfg2)[0]
    conn2 = pa.connect(tmp_path / "t2.db")
    pa.process_product(
        conn2, prod2, use_llm=False, now=t0,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (24990.0, "Sony WH-1000XM5"),
    )
    for hours in (10, 36):
        r = pa.process_product(
            conn2, prod2, use_llm=False, now=t0 + timedelta(hours=hours),
            search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
            fetch_fn=lambda u: (2499.0, "Sony WH-1000XM5"),
        )
        assert r["verdict"] == "WAIT" and r["alerted"] is False
        assert conn2.execute("SELECT suspect FROM prices WHERE is_best=1 ORDER BY id DESC LIMIT 1").fetchone()["suspect"] == 1

    # /ok 1 in Telegram clears suspect=1
    replies = []
    pa.handle_text(conn2, cfg2, "/ok 1", replies.append, use_llm=False, dry_run=True, pause=0)
    assert "Confirmed ₹2,499" in replies[-1]
    assert conn2.execute("SELECT suspect FROM prices WHERE is_best=1 ORDER BY id DESC LIMIT 1").fetchone()["suspect"] == 0


def test_30_pct_drop_clears_on_stable_repeat_and_cooldown_not_blocking_buy(tmp_path, monkeypatch):
    conn = pa.connect(tmp_path / "t.db")
    product = pa.Product("Sony WH-1000XM5", 22000)
    sent = []
    monkeypatch.setattr("price_agent.cli.notify", lambda msg: sent.append(msg) or True)

    # 5 stable readings at 25000
    for day in range(5):
        pa.process_product(
            conn, product, use_llm=False, now=datetime(2026, 12, 1 + day, 9, 0),
            search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
            fetch_fn=lambda u: (25000.0, "Sony WH-1000XM5"),
        )

    # 30% drop (25000 -> 17500) -> flagged as unverified, sends notice
    t_drop = datetime(2026, 12, 6, 9, 0)
    r1 = pa.process_product(
        conn, product, use_llm=False, now=t_drop,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (17500.0, "Sony WH-1000XM5"),
    )
    assert r1["verdict"] == "WAIT" and r1["alerted"] is False
    assert len(sent) == 1 and "unverified price" in sent[0]

    # Next reading within 3% (17600) from SAME store with source=page -> clears and sends BUY NOW despite notice cooldown!
    r2 = pa.process_product(
        conn, product, use_llm=False, now=t_drop + timedelta(hours=6),
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (17600.0, "Sony WH-1000XM5"),
    )
    assert r2["verdict"] == "BUY NOW" and r2["alerted"] is True
    assert len(sent) == 2 and "BUY NOW" in sent[1]


def test_direct_url_skips_ddg_and_sale_cache_reuses_query():
    queries = []
    prod = pa.Product("Rynox Cypher GT", 5000, urls=("https://www.amazon.in/dp/X",))
    obs = pa.collect_observations(
        prod,
        search_fn=lambda q, max_results=8: queries.append(q) or [],
        fetch_fn=lambda u: (4800.0, "Rynox Cypher GT"),
    )
    assert len(obs) == 1 and obs[0].price == 4800.0
    assert queries == []

    cache = {}
    now = datetime(2026, 12, 8, 9, 0)
    pa.get_event_context(prod, now, search_fn=lambda q, max_results=4: queries.append(q) or [], sale_cache=cache)
    pa.get_event_context(prod, now, search_fn=lambda q, max_results=4: queries.append(q) or [], sale_cache=cache)
    sale_queries = [q for q in queries if "upcoming sale India" in q]
    assert len(sale_queries) == 1


def test_amazon_price_to_pay_selector():
    html = '<html><head><title>Jacket</title></head><body><span class="priceToPay"><span class="a-offscreen">₹5,347</span></span></body></html>'
    price, title = pa.extract_price_from_html(html)
    assert price == 5347.0 and title == "Jacket"


def test_listing_pages_do_not_consume_page_fetch_budget():
    fetched = []
    results = [
        {"href": "https://www.flipkart.com/q/samsung-s26", "title": "Samsung S26", "body": ""},
        {"href": "https://www.vijaysales.com/sale/samsung-s26", "title": "Samsung S26", "body": ""},
        {"href": "https://www.amazon.in/s?k=samsung+s26", "title": "Samsung S26", "body": ""},
        {"href": "https://www.flipkart.com/samsung-s26/p/itm123", "title": "Samsung S26", "body": ""},
    ]
    prod = pa.Product("Samsung S26", 69000)
    obs = pa.collect_observations(
        prod,
        search_fn=lambda q, max_results=8: results,
        fetch_fn=lambda u: (fetched.append(u) or (68999.0, "Samsung S26")),
    )
    assert fetched == ["https://www.flipkart.com/samsung-s26/p/itm123"]
    assert len(obs) == 1 and obs[0].price == 68999.0


def test_supported_retailers_and_rating_extraction():
    assert pa.is_retailer("https://www.amazon.in/dp/X")
    assert pa.is_retailer("https://www.flipkart.com/p/Y")
    assert pa.is_retailer("https://blinkit.com/prn/x/prid/1")
    assert not pa.is_retailer("https://www.croma.com/p/1")
    assert not pa.is_retailer("https://www.reliancedigital.in/p/1")

    html_ld = '<script type="application/ld+json">{"@type":"Product","aggregateRating":{"ratingValue":"4.4"}}</script>'
    assert pa.extract_rating_from_html(html_ld) == 4.4
    html_amz = '<span id="acrPopover"><span class="a-icon-alt">4.2 out of 5 stars</span></span>'
    assert pa.extract_rating_from_html(html_amz) == 4.2


def test_recommend_buying_price_and_similar_filtering():
    assert pa.recommend_buying_price(25000, {"n": 0}) == 22500.0
    assert pa.recommend_buying_price(25000, {"n": 5, "low": 22000, "median": 26000}) == 22700.0

    def fake_llm(prompt):
        if "propose up to 5" in prompt.lower():
            return ({
                "category": "ANC Headphones",
                "specs": ["ANC", "Battery", "Codec"],
                "candidates": ["Cheaper Good", "Low Rated", "Too Expensive", "Snippet Only"],
            }, "gemini-test")
        return ({"ranked": [{"name": "Cheaper Good", "comparison": "Great ANC, 32% cheaper"}]}, "gemini-test")

    def fake_search(q, max_results=8):
        if "Cheaper Good" in q:
            return [{"href": "https://www.amazon.in/dp/A", "title": "Cheaper Good", "body": ""}]
        if "Low Rated" in q:
            return [{"href": "https://www.amazon.in/dp/B", "title": "Low Rated", "body": ""}]
        if "Too Expensive" in q:
            return [{"href": "https://www.flipkart.com/p/C", "title": "Too Expensive", "body": ""}]
        if "Snippet Only" in q:
            return [{"href": "https://www.flipkart.com/q/D", "title": "Snippet Only", "body": "₹12,000"}]
        return []

    def fake_fetch(url):
        if url.endswith("/A"):
            return (17000.0, "Cheaper Good", 4.3)
        if url.endswith("/B"):
            return (16000.0, "Low Rated", 3.2)   # <= 3.5 -> rejected
        if url.endswith("/C"):
            return (28000.0, "Too Expensive", 4.6)  # >= 25000 -> rejected
        return (None, "", None)

    res = pa.find_similar_alternatives(
        "Sony WH-1000XM5", 25000.0,
        search_fn=fake_search, fetch_details_fn=fake_fetch, llm_fn=fake_llm,
    )
    assert res["fallback_to_original"] is False
    assert [a["name"] for a in res["alternatives"]] == ["Cheaper Good"]
    assert res["alternatives"][0]["rating"] == 4.3

    # When no alternatives qualify -> fallback_to_original is True
    res_empty = pa.find_similar_alternatives(
        "Sony WH-1000XM5", 10000.0,
        search_fn=fake_search, fetch_details_fn=fake_fetch, llm_fn=fake_llm,
    )
    assert res_empty["fallback_to_original"] is True
    assert "Retaining Sony WH-1000XM5" in pa.format_similar_section(res_empty, "Sony WH-1000XM5")


def test_market_discovery_independent_of_target_and_allows_low_grocery_prices(tmp_path):
    assert pa.plausible(28.0, None) is True
    prod = pa.Product("Sony WH-1000XM5", target_price=1000.0)
    obs = pa.collect_observations(
        prod,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (23499.0, "Sony WH-1000XM5", 4.5),
    )
    assert len(obs) == 1 and obs[0].price == 23499.0

    # Deduplication in save_observations + Round 3 monitoring CSV
    conn = pa.connect(tmp_path / "t.db")
    dup_obs = [
        pa.Observation("amazon.in", 23499.0, "https://www.amazon.in/dp/X", "page", 4.5),
        pa.Observation("amazon.in", 23499.0, "https://www.amazon.in/dp/X", "page", 4.5),
    ]
    pa.save_observations(conn, "2026-12-24T23:00:00", "Sony WH-1000XM5", dup_obs, dup_obs[0])
    assert conn.execute("SELECT COUNT(*) FROM prices").fetchone()[0] == 1

    csv_path = tmp_path / "r3.csv"
    pa.run_all(
        conn, [pa.Product("Sony WH-1000XM5", target_price=None)],
        dry_run=True, use_llm=False, pause=0,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (23499.0, "Sony WH-1000XM5", 4.5),
        monitor_csv=csv_path,
    )
    assert csv_path.exists() and "23499.0" in csv_path.read_text(encoding="utf-8")
