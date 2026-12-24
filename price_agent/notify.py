"""Telegram/WhatsApp notifications and alert gating rules."""
from __future__ import annotations

import os
from pathlib import Path

import requests

from .config import SUDDEN_DROP_RATIO, Product, log


def tg_call(method: str, params: dict | None = None, timeout: int = 30):
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if not token:
        return None
    try:
        resp = requests.post(f"https://api.telegram.org/bot{token}/{method}", json=params or {}, timeout=timeout)
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        # never log the exception text: requests includes the URL, which contains the bot token
        log.warning("Telegram %s failed (%s)", method, type(exc).__name__)
        return None
    if not data.get("ok"):
        log.warning("Telegram %s error: %s", method, data.get("description"))
        return None
    return data.get("result")


def sync_telegram_commands() -> bool:
    """Register bot commands in Telegram's '/' menu."""
    commands = [
        {"command": "list", "description": "Show tracked products"},
        {"command": "check", "description": "Check all prices now"},
        {"command": "target", "description": "Change target price (/target 2 20000)"},
        {"command": "url", "description": "Attach a product link (/url 2 https://...)"},
        {"command": "history", "description": "Recent prices and low (/history 2)"},
        {"command": "chart", "description": "Price history chart (/chart 2)"},
        {"command": "digest", "description": "Weekly summary & store health"},
        {"command": "ok", "description": "Confirm an unverified price (/ok 2)"},
        {"command": "pause", "description": "Pause tracking (/pause 2)"},
        {"command": "resume", "description": "Resume tracking (/resume 2)"},
        {"command": "remove", "description": "Stop tracking (/remove 2)"},
        {"command": "help", "description": "Show usage examples"},
    ]
    return tg_call("setMyCommands", {"commands": commands}) is not None


def tg_send(text: str, chat_id: str | None = None) -> bool:
    chat = chat_id or os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not chat or not os.environ.get("TELEGRAM_BOT_TOKEN"):
        return False
    ok = True
    for start in range(0, len(text) or 1, 4000):
        ok = tg_call("sendMessage", {"chat_id": chat, "text": text[start:start + 4000],
                                     "disable_web_page_preview": True}) is not None and ok
    return ok


def tg_send_photo(photo_path: Path, caption: str = "", chat_id: str | None = None) -> bool:
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = chat_id or os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat or not photo_path.exists():
        return False
    try:
        with photo_path.open("rb") as fh:
            resp = requests.post(
                f"https://api.telegram.org/bot{token}/sendPhoto",
                data={"chat_id": chat, "caption": caption[:1000]},
                files={"photo": fh},
                timeout=30,
            )
        data = resp.json()
    except (requests.RequestException, ValueError) as exc:
        log.warning("Telegram sendPhoto failed (%s)", type(exc).__name__)
        return False
    if not data.get("ok"):
        log.warning("Telegram sendPhoto error: %s", data.get("description"))
        return False
    return True


def tg_get_updates(offset: int, timeout: int = 0):
    return tg_call("getUpdates", {"offset": offset, "timeout": timeout, "allowed_updates": ["message"]},
                   timeout=timeout + 15)


def send_whatsapp(text: str) -> bool:
    phone, apikey = os.environ.get("CALLMEBOT_PHONE"), os.environ.get("CALLMEBOT_APIKEY")
    if not phone or not apikey:
        log.warning("CALLMEBOT_PHONE / CALLMEBOT_APIKEY missing; cannot send WhatsApp message")
        return False
    try:
        resp = requests.get(
            "https://api.callmebot.com/whatsapp.php",
            params={"phone": phone, "text": text, "apikey": apikey},
            timeout=20,
        )
    except requests.RequestException as exc:
        log.warning("WhatsApp send failed: %s", exc)
        return False
    ok = resp.status_code == 200
    if not ok:
        log.warning("CallMeBot HTTP %s: %s", resp.status_code, resp.text[:200])
    return ok


def notify(text: str) -> bool:
    """Telegram if configured, else WhatsApp (CallMeBot)."""
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        if tg_send(text):
            return True
    return send_whatsapp(text)


def format_alert(product: Product, best, stats: dict, verdict: dict) -> str:
    tag = ""
    if stats.get("n", 0) >= 3 and best.price < stats["low"]:
        tag = " (New recorded low!)"
    elif stats.get("n", 0) >= 5 and stats.get("vs_median_pct", 0) <= -10.0:
        tag = f" ({abs(stats['vs_median_pct']):.0f}% below median!)"
    tgt_part = f" (target ₹{product.target_price:,.0f})" if product.target_price else ""
    lines = [
        f"{verdict['verdict']}: {product.name}{tag}",
        f"Price: ₹{best.price:,.0f} at {best.store}{tgt_part}",
    ]
    if stats.get("n"):
        lines.append(f"Recorded low: ₹{stats['low']:,.0f} | median: ₹{stats['median']:,.0f}")
    lines.append(f"Why: {verdict['reason']}")
    if verdict.get("next_sale") and verdict["next_sale"].lower() != "unknown":
        lines.append(f"Upcoming: {verdict['next_sale']}")
    lines.append(best.url)
    return "\n".join(lines)


def should_alert(price: float, target: float | None, verdict: str, source: str = "page", stats: dict | None = None) -> bool:
    """Only page-verified prices may trigger alerts (target hit, BUY NOW, new low, or >=10% below median)."""
    if source != "page":
        return False
    if (target is not None and price <= target) or verdict == "BUY NOW":
        return True
    if stats:
        if stats.get("n", 0) >= 3 and price < stats["low"]:
            return True
        if stats.get("n", 0) >= 5 and stats.get("vs_median_pct", 0) <= -10.0:
            return True
    return False


def is_sudden_drop(last_price: float | None, current_price: float) -> bool:
    """True when price drops >=40% from the last recorded best price."""
    return last_price is not None and current_price <= last_price * SUDDEN_DROP_RATIO


def cooldown_allows(last_price: float | None, price: float) -> bool:
    """Alert if nothing was sent recently, or the price dropped >=2% since the last alert."""
    return last_price is None or price < last_price * 0.98
