"""
Which live broker feeds the app's "breeze" source: ICICI Breeze (default) or Mirae MAPS.

The app keeps one source id ("breeze") for "the logged-in Indian broker", so charts, watchlists, paper trading
and index volume work unchanged; BreezeHub.get() returns the hub of the broker chosen here.

Choice, first found wins:
  1. LIVE_BROKER in the environment / .env  ("breeze" | "mirae")
  2. cache/broker.json  {"broker": "mirae"}   (written by the in-app switch)
The choice is read once per process: switching saves the file and needs a TickLens restart, so caches,
background jobs and live feeds never mix two brokers.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CHOICE_FILE = ROOT / "cache" / "broker.json"
BROKERS = {"breeze": "Breeze (ICICI Direct)", "mirae": "Mirae Asset MAPS"}
_active = None


def _env_value(key: str) -> str:
    if os.environ.get(key):
        return os.environ[key].strip()
    try:
        for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def saved_choice() -> str:
    try:
        b = str(json.loads(CHOICE_FILE.read_text()).get("broker", "")).lower()
        return b if b in BROKERS else ""
    except Exception:
        return ""


def active_broker() -> str:
    """The broker this process runs with (fixed at first call)."""
    global _active
    if _active is None:
        b = _env_value("LIVE_BROKER").lower() or saved_choice()
        _active = b if b in BROKERS else "breeze"
    return _active


def save_choice(broker: str) -> dict:
    broker = (broker or "").lower()
    if broker not in BROKERS:
        raise ValueError(f"unknown broker {broker!r}; use one of {', '.join(BROKERS)}")
    CHOICE_FILE.parent.mkdir(parents=True, exist_ok=True)
    CHOICE_FILE.write_text(json.dumps({"broker": broker}))
    return info()


def info() -> dict:
    act = active_broker()
    chosen = _env_value("LIVE_BROKER").lower() or saved_choice() or "breeze"
    return {"active": act, "name": BROKERS[act], "chosen": chosen if chosen in BROKERS else act,
            "restart": (chosen in BROKERS and chosen != act), "pinned_by_env": bool(_env_value("LIVE_BROKER")),
            "brokers": [{"id": k, "name": v} for k, v in BROKERS.items()]}
