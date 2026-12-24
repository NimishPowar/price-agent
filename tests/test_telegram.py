import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import price_agent as pa  # noqa: E402


# ---------- parsing free text
@pytest.mark.parametrize("text, name, price", [
    ("Sony WH-1000XM5 under 22000", "Sony WH-1000XM5", 22000),
    ("iPhone 15 below 60k", "iPhone 15", 60000),
    ("Galaxy S24 FE 128GB 38,000", "Galaxy S24 FE 128GB", 38000),
    ("Logitech MX Master 3S ₹8,500", "Logitech MX Master 3S", 8500),
    ("MacBook Air 1.2 lakh", "MacBook Air", 120000),
    ("Sony WH-1000XM5 for Rs. 22000.", "Sony WH-1000XM5", 22000),
])
def test_split_name_and_price_finds_price(text, name, price):
    assert pa.split_name_and_price(text) == (name, price)


@pytest.mark.parametrize("text", ["iPhone 15", "Boat Airdopes 141", "OnePlus 12", "Sony WH-1000XM5"])
def test_model_numbers_are_not_prices(text):
    assert pa.split_name_and_price(text) == (text, None)


def test_target_command_accepts_plain_numbers():
    assert pa.split_name_and_price("3 900", strict=False) == ("3", 900)
    assert pa.split_name_and_price("sony 20000", strict=False) == ("sony", 20000)


def test_parse_command_variants():
    assert pa.parse_command("/list")["cmd"] == "list"
    assert pa.parse_command("list")["cmd"] == "list"
    assert pa.parse_command("/start")["cmd"] == "help"
    assert pa.parse_command("/check@MyBot")["cmd"] == "check"
    assert pa.parse_command("/remove@MyBot 2") == {"cmd": "remove", "arg": "2"}
    assert pa.parse_command("/target 2 20000") == {"cmd": "target", "arg": "2 20000"}
    one = pa.parse_command("I'm looking for Sony WH-1000XM5 under 22k")
    assert one["items"] == [{"name": "Sony WH-1000XM5", "target": 22000}]


def test_parse_multiline_message_with_bullets_and_numbering():
    text = "/track\n- Sony WH-1000XM5 22000\n2. Boat Airdopes 141 under 1500\niPhone 15"
    items = pa.parse_command(text)["items"]
    assert items == [
        {"name": "Sony WH-1000XM5", "target": 22000},
        {"name": "Boat Airdopes 141", "target": 1500},
        {"name": "iPhone 15", "target": None},
    ]


def test_estimate_market_price_ignores_outliers():
    obs = [pa.Observation("a", 24000, "u", "page"), pa.Observation("b", 26000, "u", "page"),
           pa.Observation("c", 900, "u", "page"), pa.Observation("d", 25000, "u", "page")]
    assert pa.estimate_market_price(obs) == 25000
    assert pa.estimate_market_price([]) is None


# ---------- chat flows (offline: fake search/fetch, no LLM, dry-run)
@pytest.fixture
def env(tmp_path):
    conn = pa.connect(tmp_path / "t.db")
    config = tmp_path / "products.json"
    replies = []
    fakes = dict(
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X",
                                             "title": "Sony WH-1000XM5 Headphones", "body": "₹23,990"}],
        fetch_fn=lambda u: (23990.0, "Sony WH-1000XM5 Headphones"),
        use_llm=False, dry_run=True, pause=0,
    )

    def say(text):
        pa.handle_text(conn, config, text, replies.append, **fakes)

    return say, replies, config, conn


def _names(config):
    return [p["name"] for p in json.loads(config.read_text())["products"]]


def test_track_with_target_adds_and_checks(env):
    say, replies, config, _ = env
    say("Sony WH-1000XM5 under 25000")
    assert _names(config) == ["Sony WH-1000XM5"]
    assert json.loads(config.read_text())["products"][0]["target_price"] == 25000
    assert any("Added" in r for r in replies)
    assert any("First check" in r and "BUY NOW" in r for r in replies)


def test_track_without_target_uses_market_price(env):
    say, replies, config, _ = env
    say("Sony WH-1000XM5")
    assert json.loads(config.read_text())["products"][0]["target_price"] is None
    assert any("Recommended buy price: ₹21,600" in r for r in replies)


def test_unknown_product_is_not_added(tmp_path):
    conn = pa.connect(tmp_path / "t.db")
    config, replies = tmp_path / "products.json", []
    pa.handle_text(conn, config, "Some Obscure Gadget", replies.append,
                   search_fn=lambda q, max_results=8: [], fetch_fn=lambda u: (None, ""),
                   use_llm=False, dry_run=True, pause=0)
    assert not config.exists()
    assert any("couldn't find" in r for r in replies)


def test_list_target_remove_flow(env):
    say, replies, config, _ = env
    say("Sony WH-1000XM5 under 25000")
    replies.clear()
    say("/list")
    assert "1. Sony WH-1000XM5 - target ₹25,000" in replies[-1] and "₹23,990" in replies[-1]
    say("/target 1 20000")
    assert json.loads(config.read_text())["products"][0]["target_price"] == 20000
    say("/target sony")
    assert "Use: /target" in replies[-1]
    say("/remove 5")
    assert "no item number 5" in replies[-1].lower()
    say("/remove sony")
    assert _names(config) == []
    say("/list")
    assert "not tracking anything" in replies[-1]


def test_check_command_reports_each_product(env):
    say, replies, config, _ = env
    say("Sony WH-1000XM5 under 25000")
    replies.clear()
    say("/check")
    assert "₹23,990 -> BUY NOW" in replies[-1]


def test_message_limit_per_batch(env):
    say, replies, config, _ = env
    say("\n".join(f"Sony WH-1000XM5 {i} under 25000" for i in range(10)))
    assert any("first 8" in r for r in replies)


# ---------- inbox polling + security
def test_inbox_obeys_only_authorized_chat_and_persists_offset(env, monkeypatch):
    _, _, config, conn = env
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    updates = [
        {"update_id": 10, "message": {"chat": {"id": 99}, "text": "Sony WH-1000XM5 under 25000"}},  # stranger
        {"update_id": 11, "message": {"chat": {"id": 42}, "text": "/help"}},
        {"update_id": 12, "message": {"chat": {"id": 42}}},  # no text (e.g. a photo)
    ]
    sent, offsets = [], []

    def fake_get(offset, timeout):
        offsets.append(offset)
        return updates if offset == 0 else []

    handled = pa.poll_inbox(conn, config, get_updates=fake_get, send=sent.append,
                            search_fn=lambda q, max_results=8: [], fetch_fn=lambda u: (None, ""),
                            use_llm=False, dry_run=True, pause=0)
    assert handled == 1 and len(sent) == 1 and "Tell me what to track" in sent[0]
    assert not config.exists()                    # the stranger's request was ignored
    assert pa.poll_inbox(conn, config, get_updates=fake_get, send=sent.append) == 0
    assert offsets == [0, 13]                     # offset advanced past every update


def test_inbox_without_chat_id_does_nothing(env, monkeypatch):
    _, _, config, conn = env
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    called = []
    assert pa.poll_inbox(conn, config, get_updates=lambda o, t: called.append(1) or []) == 0
    assert called == []


def test_notify_falls_back_to_whatsapp(monkeypatch):
    import importlib
    notify_mod = importlib.import_module("price_agent.notify")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.setattr(notify_mod, "send_whatsapp", lambda text: text == "hello")
    assert pa.notify("hello") is True
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "t")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "42")
    monkeypatch.setattr(notify_mod, "tg_send", lambda text: True)
    assert pa.notify("anything") is True


def test_config_write_is_atomic_and_case_insensitive(tmp_path):
    path = tmp_path / "p.json"
    assert pa.add_product(path, "Sony WH-1000XM5", 22000) == "added"
    assert pa.add_product(path, "sony wh-1000xm5", 21000) == "updated"
    assert not (tmp_path / "p.json.tmp").exists()
    assert json.loads(path.read_text())["products"][0]["target_price"] == 21000


def test_url_and_history_commands(env):
    say, replies, config, _ = env
    say("Sony WH-1000XM5 under 25000")
    replies.clear()

    say("/url 1 https://www.amazon.in/dp/B09XS7JWHH")
    assert "Added link for Sony WH-1000XM5" in replies[-1]
    assert json.loads(config.read_text())["products"][0]["urls"] == ["https://www.amazon.in/dp/B09XS7JWHH"]

    say("/url 1 not-a-url")
    assert "Use: /url" in replies[-1]

    say("/history 1")
    assert "Sony WH-1000XM5 (last 1):" in replies[-1]
    assert "₹23,990" in replies[-1]

    say("/history 9")
    assert "no item number 9" in replies[-1].lower()


def test_pasting_link_directly_tracks_product_and_url(env):
    say, replies, config, _ = env
    say("https://www.amazon.in/dp/B09XS7JWHH")
    data = json.loads(config.read_text())["products"]
    assert len(data) == 1
    assert data[0]["name"] == "Sony WH-1000XM5 Headphones"
    assert data[0]["urls"] == ["https://www.amazon.in/dp/B09XS7JWHH"]
    assert data[0]["target_price"] is None

    say("Boat Airdopes 141 https://www.flipkart.com/p/12345 under 1500")
    data = json.loads(config.read_text())["products"]
    assert data[1]["name"] == "Boat Airdopes 141"
    assert data[1]["target_price"] == 1500
    assert data[1]["urls"] == ["https://www.flipkart.com/p/12345"]


def test_pause_resume_digest_and_chart_commands(tmp_path):
    conn = pa.connect(tmp_path / "t.db")
    config = tmp_path / "products.json"
    replies, photos = [], []
    fakes = dict(
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X",
                                             "title": "Sony WH-1000XM5 Headphones", "body": "₹23,990"}],
        fetch_fn=lambda u: (23990.0, "Sony WH-1000XM5 Headphones"),
        use_llm=False, dry_run=True, pause=0,
        send_photo=lambda path, caption="": photos.append((path, caption)) or True,
    )
    pa.handle_text(conn, config, "Sony WH-1000XM5 under 22000", replies.append, **fakes)
    pa.handle_text(conn, config, "/pause 1", replies.append, **fakes)
    assert "Paused tracking" in replies[-1]
    assert pa.load_products(config)[0].paused is True
    assert pa.run_all(conn, pa.load_products(config), use_llm=False, pause=0) == []

    pa.handle_text(conn, config, "/list", replies.append, **fakes)
    assert "[paused]" in replies[-1]

    pa.handle_text(conn, config, "/resume 1", replies.append, **fakes)
    assert "Resumed tracking" in replies[-1]
    assert pa.load_products(config)[0].paused is False

    pa.handle_text(conn, config, "/digest", replies.append, **fakes)
    assert "Weekly Price Digest" in replies[-1]
    assert "Store health:" in replies[-1]

    pa.handle_text(conn, config, "/chart 1", replies.append, **fakes)
    assert len(photos) == 1 and photos[0][0].exists()


def test_blocked_short_link_does_not_save_domain_name(tmp_path):
    conn = pa.connect(tmp_path / "t.db")
    config = tmp_path / "products.json"
    replies = []
    pa.handle_text(
        conn, config, "https://amzn.in/d/0dfmNLCg under 5000", replies.append,
        search_fn=lambda q, max_results=8: [], fetch_fn=lambda u: (None, ""),
        use_llm=False, dry_run=True, pause=0,
    )
    assert not config.exists()
    assert "Couldn't read the product name" in replies[-1]


def test_comma_input_variants_and_similar_flow(tmp_path):
    assert pa.parse_command("Sony WH-1000XM5")["items"] == [{"name": "Sony WH-1000XM5", "target": None}]
    assert pa.parse_command("Sony WH-1000XM5, 22000")["items"] == [{"name": "Sony WH-1000XM5", "target": 22000}]
    assert pa.parse_command("Sony WH-1000XM5, similar")["items"] == [
        {"name": "Sony WH-1000XM5", "target": None, "similar": True}
    ]
    assert pa.parse_command("Sony WH-1000XM5, 22000, similar")["items"] == [
        {"name": "Sony WH-1000XM5", "target": 22000, "similar": True}
    ]

    conn = pa.connect(tmp_path / "t.db")
    config = tmp_path / "products.json"
    replies = []
    pa.handle_text(
        conn, config, "Sony WH-1000XM5, 22000, similar", replies.append,
        search_fn=lambda q, max_results=8: [{"href": "https://www.amazon.in/dp/X",
                                             "title": "Sony WH-1000XM5", "body": "₹24,990"}],
        fetch_fn=lambda u: (24990.0, "Sony WH-1000XM5", 4.5),
        use_llm=False, dry_run=True, pause=0,
    )
    joined = "\n".join(replies)
    assert "Recommended buy price: ₹22,500" in joined
    assert "Your target (₹22,000)" in joined
    assert "Retaining Sony WH-1000XM5" in joined


def test_round2_input_validation_and_single_discovery_without_auto_target(tmp_path):
    conn = pa.connect(tmp_path / "t.db")
    config = tmp_path / "products.json"
    net_calls = []

    def fail_if_called(*args, **kwargs):
        net_calls.append(args)
        return []

    for bad in ("Sony WH-1000XM5, -500", "Sony WH-1000XM5, abc", "123456"):
        replies = []
        pa.handle_text(conn, config, bad, replies.append,
                       search_fn=fail_if_called, fetch_fn=fail_if_called,
                       use_llm=False, dry_run=True, pause=0)
        assert net_calls == []
        assert not config.exists()

    # Nonexistent product is not added and never splits trailing digits
    replies = []
    pa.handle_text(conn, config, "xyzproduct123456", replies.append,
                   search_fn=lambda q, max_results=8: [], fetch_fn=lambda u: (None, "", None),
                   use_llm=False, dry_run=True, pause=0)
    assert not config.exists()
    assert any("couldn't find" in r.lower() for r in replies)

    # Model number with digits preserved & single market discovery & target_price stays None
    search_calls = []
    replies = []
    pa.handle_text(
        conn, config, "Philips OneBlade QP1424/10", replies.append,
        search_fn=lambda q, max_results=8: search_calls.append(q) or [
            {"href": "https://www.amazon.in/dp/P", "title": "Philips OneBlade QP1424/10", "body": ""}
        ],
        fetch_fn=lambda u: (1499.0, "Philips OneBlade QP1424/10", 4.4),
        use_llm=False, dry_run=True, pause=0,
    )
    assert len(search_calls) == 1
    saved = json.loads(config.read_text())["products"]
    assert saved[0]["name"] == "Philips OneBlade QP1424/10"
    assert saved[0]["target_price"] is None
