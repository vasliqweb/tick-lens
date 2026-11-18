"""Paper trading partial close: lots for F&O, qty for cash; booked / open P&L, brokerage and blocked capital."""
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


def test_partial_lots_fno(q):
    t = run(paper.open_trade({"symbol": OPT, "side": "buy", "lots": 3, "lotSize": 65, "under": "NIFTY"}))
    assert t["qty"] == 195 and t["entry"] == 100
    q["q"].update(bid=110.0, last=110.0)
    r = run(paper.exit_trade(t["id"], {"reason": "market", "qty": 65}))
    assert r["status"] == "open" and r["qty"] == 130 and r["lots"] == 2 and r["origQty"] == 195 and r["booked"] == 650
    c = r["partial"]
    assert c["status"] == "closed" and c["parentId"] == t["id"] and c["qty"] == 65 and c["lots"] == 1 and c["pnl"] == 650
    a = paper.account_summary()
    assert a["booked"] == 650 and a["orders"] == 2 and a["blocked"] == 100 * 130      # entry + one partial exit
    with pytest.raises(HTTPException):
        run(paper.exit_trade(t["id"], {"reason": "market", "qty": 30}))            # not whole lots
    with pytest.raises(HTTPException):
        run(paper.exit_trade(t["id"], {"reason": "market", "qty": 195}))           # more than open
    q["q"].update(bid=90.0, last=90.0)
    r = run(paper.exit_trade(t["id"], {"reason": "market", "qty": 130}))          # the rest = full close
    assert r["status"] == "closed" and r["pnl"] == -1300 and r["qty"] == 130
    a = paper.account_summary()
    assert a["booked"] == -650 and a["orders"] == 3 and a["blocked"] == 0
    assert len(paper.load()) == 2


def test_partial_qty_cash_and_sell(q):
    t = run(paper.open_trade({"symbol": "RELIANCE", "side": "sell", "lots": 10, "lotSize": 1, "src": "chart", "price": 1500}))
    r = run(paper.exit_trade(t["id"], {"reason": "market", "qty": 4, "price": 1490}))
    assert r["qty"] == 6 and r["partial"]["pnl"] == 40
    r = run(paper.exit_trade(t["id"], {"reason": "market", "price": 1510}))       # no qty = whole position
    assert r["status"] == "closed" and r["pnl"] == -60
