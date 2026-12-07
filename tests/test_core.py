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
    # Normal history with small variance
    hist = [25000, 24900, 25100, 25000, 24800]
    assert pa.detect_anomaly(24950, hist)["flag"] is False
    assert pa.detect_anomaly(2500, hist)["flag"] is True          # price / 10
    assert pa.detect_anomaly(25000 * 1.3, hist)["flag"] is True   # +30% spike

    # Flat history (MAD == 0): >25% flagged, <=25% allowed
    flat = [25000, 25000, 25000, 25000, 25000]
    assert pa.detect_anomaly(20000, flat)["flag"] is False        # 20% drop on flat history
    assert pa.detect_anomaly(18000, flat)["flag"] is True         # 28% drop on flat history

    # Short history (<5 points): 40% drop rule + cross-store
    assert pa.detect_anomaly(14000, [25000, 24800])["flag"] is True
    assert pa.detect_anomaly(21000, [25000, 24800], [24000, 25000])["flag"] is False
    assert pa.detect_anomaly(12000, [], [24000, 25000])["flag"] is True


def test_unverified_drop_confirmed_by_next_reading_and_separate_cooldown(tmp_path, monkeypatch):
    conn = pa.connect(tmp_path / "t.db")
    product = pa.Product("Sony WH-1000XM5", 22000)
    sent = []
    monkeypatch.setattr("price_agent.cli.notify", lambda msg: sent.append(msg) or True)

    t0 = datetime(2026, 12, 1, 9, 0)
    pa.process_product(
        conn, product, use_llm=False, now=t0,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (25000.0, "Sony WH-1000XM5"),
    )

    # First single-store 40%+ drop -> unverified, WAIT, sends unverified notice, excluded from stats
    t1 = t0 + timedelta(hours=10)
    r1 = pa.process_product(
        conn, product, use_llm=False, now=t1,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (12000.0, "Sony WH-1000XM5"),
    )
    assert r1["verdict"] == "WAIT" and r1["alerted"] is False
    assert len(sent) == 1 and "unverified price" in sent[0]
    assert pa.history_prices(conn, product.name, now=t1) == [25000.0]

    # Next reading confirms the same 12000 price -> verified BUY NOW, and separate cooldown allows real alert!
    t2 = t1 + timedelta(hours=10)
    r2 = pa.process_product(
        conn, product, use_llm=False, now=t2,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X", "title": "Sony WH-1000XM5", "body": ""}],
        fetch_fn=lambda u: (12000.0, "Sony WH-1000XM5"),
    )
    assert r2["verdict"] == "BUY NOW" and r2["alerted"] is True
    assert len(sent) == 2 and "BUY NOW" in sent[1]
