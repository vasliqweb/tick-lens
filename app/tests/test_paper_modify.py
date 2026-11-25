"""Paper trading: editing pending orders (price / qty), Auto Stop Loss flag, last closed candle for Auto SL."""
import asyncio

import pytest
from fastapi import HTTPException

from core import paper

OPT = "NIFTY 10NOV26 24400 CE"


@pytest.fixture
def q(tmp_path, monkeypatch):
    monkeypatch.setattr(paper, "STORE", tmp_path / "trades.json")
    monkeypatch.setattr(paper, "ACCOUNT", tmp_path / "account.json")
    box = {"q": {"last": 100.0, "bid": 100.0, "ask": 100.0, "source": "breeze"}}

    async def quote(sym):
        return dict(box["q"])
    monkeypatch.setattr(paper, "quote", quote)
    return box


def run(c):
    return asyncio.run(c)


def test_edit_pending_limit_and_lots(q):
    t = run(paper.open_trade({"symbol": OPT, "side": "buy", "lots": 1, "lotSize": 65, "entryType": "limit", "limit": 90}))
    assert t["status"] == "pending"
    r = paper.update_trade(t["id"], {"limit": 92.5, "lots": 3, "sl": 80})
    assert r["limit"] == 92.5 and r["lots"] == 3 and r["qty"] == 195 and r["sl"] == 80
    assert r["events"][-1]["e"] == "modified" and r["events"][-1]["limit"] == 92.5
    assert paper.account_summary()["blocked"] == 92.5 * 195
    with pytest.raises(HTTPException):
        paper.update_trade(t["id"], {"limit": 75})           # SL 80 would be above entry
    with pytest.raises(HTTPException):
        paper.update_trade(t["id"], {"lots": 0})
    with pytest.raises(HTTPException):
        paper.update_trade(t["id"], {"lots": 100000})        # capital
    assert paper.load()[0]["limit"] == 92.5                  # rejected edits are not saved


def test_open_trade_ignores_qty_edit(q):
    t = run(paper.open_trade({"symbol": OPT, "side": "buy", "lots": 1, "lotSize": 65}))
    r = paper.update_trade(t["id"], {"lots": 4, "limit": 50, "sl": 95, "target": 120})
    assert r["lots"] == 1 and r["qty"] == 65 and r["sl"] == 95 and r["target"] == 120


def test_auto_sl_flag(q):
    t = run(paper.open_trade({"symbol": OPT, "side": "buy", "lots": 1, "lotSize": 65, "autoSl": True}))
    assert t["autoSl"] is True and t["sl"] is None
    r = paper.update_trade(t["id"], {"sl": 96, "autoSl": False})
    assert r["autoSl"] is False and r["sl"] == 96


def test_closed_bar():
    s0, s1 = 9 * 3600 + 15 * 60, 15 * 3600 + 30 * 60
    day = 20000 * 86400
    mins = [(day + s0 + i * 60, 10 + i, 20 + i, 5 + i, 15 + i) for i in range(12)]   # 09:15 .. 09:26
    now = day + s0 + 12 * 60 + 5                                                     # 09:27:05
    b = paper.closed_bar(mins, 300, now, s0, s1)
    assert b["t"] == day + s0 + 300 and b["h"] == 29 and b["l"] == 10 and b["o"] == 15 and b["c"] == 24   # 09:20-09:25
    assert paper.closed_bar(mins[:3], 300, day + s0 + 200, s0, s1) is None           # first 5m candle still open
