"""Configuration, environment loading, logging, and products.json management."""
from __future__ import annotations

import json
import logging
import os
import re
import sys
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "price_tracker.db"
CONFIG_PATH = BASE_DIR / "products.json"
LOG_PATH = BASE_DIR / "price_agent.log"
DEBUG_DIR = BASE_DIR / "debug"

# Model names change often: override with GEMINI_MODELS in .env (comma separated, tried in order).
DEFAULT_MODELS = "gemini-3.5-flash-lite,gemini-3.1-flash-lite,gemini-2.5-flash"

RETAILERS = (
    "amazon.in", "amzn.in",
    "flipkart.com", "dl.flipkart.com",
    "blinkit.com",
)
PLAUSIBLE_LOW, PLAUSIBLE_HIGH = 0.25, 4.0   # accepted price range as a multiple of target price
MAX_PAGE_FETCHES = 3                        # retailer pages fetched per product per run
MAX_DEBUG_FILES = 10
SUDDEN_DROP_RATIO = 0.6                     # >=40% drop vs last best price requires 2-store confirmation
FAILURE_NOTIFY_STREAK = 3
ALERT_COOLDOWN_HOURS = 24
HISTORY_DAYS = 180
REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "en-IN,en;q=0.9",
    "Accept": "text/html,application/xhtml+xml",
}

log = logging.getLogger("price_agent")


def setup_logging() -> None:
    if log.handlers:
        return
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    fh = RotatingFileHandler(LOG_PATH, maxBytes=512_000, backupCount=2, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if sys.stdout is not None:  # pythonw.exe (Task Scheduler) has no console
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(sh)


def load_env(path: Path = BASE_DIR / ".env") -> None:
    """Tiny .env loader (avoids an extra dependency). Real env vars win."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


@dataclass
class Product:
    name: str
    target_price: float | None = None
    query: str = ""
    urls: tuple = ()
    paused: bool = False


def _to_float(value) -> float | None:
    try:
        cleaned = re.sub(r"[₹,\s]|rs\.?|inr", "", str(value), flags=re.IGNORECASE)
        number = float(cleaned)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _read_config(path: Path) -> dict:
    if not path.exists():
        return {"products": []}
    return json.loads(path.read_text(encoding="utf-8"))


def _write_config(path: Path, data: dict) -> None:
    """Atomic write: the scheduled run may read the file while the Telegram inbox edits it."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_products(path: Path = CONFIG_PATH) -> list[Product]:
    data = json.loads(path.read_text(encoding="utf-8"))
    products = []
    for item in data.get("products", []):
        raw_target = item.get("target_price")
        target = float(raw_target) if raw_target is not None else None
        if target is not None and target <= 0:
            raise ValueError(f"target_price must be positive for {item.get('name')}")
        name = item["name"].strip()
        products.append(Product(
            name=name,
            target_price=target,
            query=item.get("query") or f"{name} price India buy",
            urls=tuple(item.get("urls", [])),
            paused=bool(item.get("paused", False)),
        ))
    return products


def parse_target(text: str) -> float:
    value = _to_float(re.sub(r"[₹\s]|rs\.?|inr", "", str(text), flags=re.IGNORECASE))
    if value is None:
        raise ValueError(f"invalid target price: {text!r}")
    return value


def parse_product_line(line: str) -> dict | None:
    """'Sony WH-1000XM5 | 22000 | https://url1 https://url2' -> dict. Blank/# lines -> None."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    parts = [p.strip() for p in line.split("|")]
    if len(parts) < 2 or not parts[0]:
        raise ValueError(f"expected 'name | target | optional url', got: {line!r}")
    urls = parts[2].split() if len(parts) > 2 else []
    return {"name": parts[0], "target_price": parse_target(parts[1]), "urls": urls}


def add_product(path: Path, name: str, target: float | None = None, urls=()) -> str:
    """Add or update (matched by name, case-insensitive). Returns 'added' or 'updated'."""
    if target is not None and target <= 0:
        raise ValueError("target_price must be positive")
    data = _read_config(path)
    products = data.setdefault("products", [])
    for item in products:
        if item["name"].strip().lower() == name.strip().lower():
            item["target_price"] = target
            item["urls"] = list(dict.fromkeys([*item.get("urls", []), *urls]))
            _write_config(path, data)
            return "updated"
    products.append({"name": name.strip(), "target_price": target, "urls": list(urls)})
    _write_config(path, data)
    return "added"


def remove_product(path: Path, name: str) -> bool:
    data = _read_config(path)
    before = len(data.get("products", []))
    data["products"] = [p for p in data.get("products", []) if p["name"].strip().lower() != name.strip().lower()]
    _write_config(path, data)
    return len(data["products"]) < before


def set_product_paused(path: Path, name: str, paused: bool) -> bool:
    """Pause or resume tracking for an existing product."""
    data = _read_config(path)
    for item in data.get("products", []):
        if item["name"].strip().lower() == name.strip().lower():
            if paused:
                item["paused"] = True
            else:
                item.pop("paused", None)
            _write_config(path, data)
            return True
    return False


def add_url_to_product(path: Path, name: str, url: str) -> bool:
    """Attach a direct product URL to an existing tracked product."""
    data = _read_config(path)
    for item in data.get("products", []):
        if item["name"].strip().lower() == name.strip().lower():
            item["urls"] = list(dict.fromkeys([*item.get("urls", []), url]))
            _write_config(path, data)
            return True
    return False


def import_products(path: Path, text_file: Path) -> tuple[int, list[str]]:
    """Bulk import from a text file. Returns (count_imported, error_messages)."""
    count, errors = 0, []
    for number, line in enumerate(text_file.read_text(encoding="utf-8").splitlines(), start=1):
        try:
            item = parse_product_line(line)
        except ValueError as exc:
            errors.append(f"line {number}: {exc}")
            continue
        if item:
            add_product(path, item["name"], item["target_price"], item["urls"])
            count += 1
    return count, errors


def find_in_config(path: Path, ident: str) -> tuple[str | None, str | None]:
    """Resolve '2' (list position) or part of a name to a tracked product name."""
    names = [p["name"] for p in _read_config(path).get("products", [])]
    ident = ident.strip()
    if not ident:
        return None, "Tell me which one: a number from /list or part of the name."
    if ident.isdigit():
        index = int(ident) - 1
        if 0 <= index < len(names):
            return names[index], None
        return None, f"There is no item number {ident}. Send /list to see them."
    matches = [n for n in names if ident.lower() in n.lower()]
    if len(matches) == 1:
        return matches[0], None
    if not matches:
        return None, f"I'm not tracking anything matching '{ident}'."
    return None, "That matches several items: " + ", ".join(matches)
