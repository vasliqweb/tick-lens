"""Lots on target / exit limit (partial), SL always closes every lot; server engine partial index target; FUT-driven orders."""
import asyncio

import pytest
from fastapi import HTTPException

from core import paper
from core.paper_engine import Engine
from test_paper_engine import FakeFeed, ist

OPT = "NIFTY 10NOV26 24400 CE"
FUT = "NIFTY 24NOV26 FUT"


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


def test_partial_target_then_sl_closes_rest(q):
    t = run(paper.open_trade({"symbol": OPT, "side": "buy", "lots": 3, "lotSize": 65, "under": "NIFTY"}))
    t = paper.update_trade(t["id"], {"sl": 90, "target": 120, "targetQty": 130})
    assert t["targetQty"] == 130
    with pytest.raises(HTTPException):
        paper.update_trade(t["id"], {"targetQty": 30})                 # not whole lots
    q["q"].update(last=121.0, bid=121.0)
    r = run(paper.exit_trade(t["id"], {"reason": "target", "price": 121}))
    c = r["partial"]
    assert c["qty"] == 130 and c["exitReason"] == "target" and c["exit"] == 120 and c["pnl"] == 2600
    assert r["status"] == "open" and r["qty"] == 65 and r["lots"] == 1 and r["target"] is None and r["targetQty"] is None
    assert r["sl"] == 90                                              # the SL stays on the lots left
    q["q"].update(last=89.0, bid=89.0)
    r = run(paper.exit_trade(t["id"], {"reason": "sl", "price": 89}))
    assert r["status"] == "closed" and r["qty"] == 65 and r["exitReason"] == "sl"


def test_exit_limit_lots_and_level_qty_capped(q):
    t = run(paper.open_trade({"symbol": OPT, "side": "buy", "lots": 4, "lotSize": 65, "under": "NIFTY"}))
    paper.update_trade(t["id"], {"exitLimit": 110, "exitLimitQty": 65, "target": 130, "targetQty": 195})
    r = run(paper.exit_trade(t["id"], {"reason": "market", "qty": 65}))  # manual exit of 1 lot: 3 left
    assert r["qty"] == 195 and r["targetQty"] is None                 # target for 3 of 3 = all lots
    q["q"].update(last=111.0)
    r = run(paper.exit_trade(t["id"], {"reason": "limit", "price": 111}))
    assert r["partial"]["qty"] == 65 and r["partial"]["exitReason"] == "limit" and r["exitLimit"] is None and r["qty"] == 130
    assert r["target"] == 130


def test_full_qty_level_closes_all(q):
    t = run(paper.open_trade({"symbol": OPT, "side": "buy", "lots": 2, "lotSize": 65, "under": "NIFTY"}))
    paper.update_trade(t["id"], {"target": 120, "targetQty": 130})
    q["q"].update(last=121.0)
    r = run(paper.exit_trade(t["id"], {"reason": "target", "price": 121}))
    assert r["status"] == "closed" and "partial" not in r


def test_engine_partial_index_target_on_fut(tmp_path, monkeypatch, q):
    clock = {"t": ist(9, 20, 5)}
    feed = FakeFeed()
    eng = Engine(feed, clock=lambda: clock["t"])
    monkeypatch.setattr(Engine, "_inst", eng)
    monkeypatch.setattr(paper.time, "time", lambda: clock["t"])
    eng.start = lambda: None
    t = run(paper.open_trade({"symbol": OPT, "side": "buy", "lots": 2, "lotSize": 65, "under": FUT, "src": "breeze", "price": 100,
                              "entryType": "market", "cond": {"under": FUT, "tf": 60, "dir": "above", "level": 24500},
                              "rules": {"sl": {"mode": "none"}, "target": {"mode": "index", "value": 24600}}}))
    assert t["under"] == FUT and t["cond"]["under"] == FUT

    async def go():
        async def at(ts, sym=None, px=None):
            clock["t"] = ts
            if sym:
                feed.cbs[sym](px)
            await eng.step()
            await asyncio.sleep(0)
            await eng.step()
        await at(ist(9, 20, 6))
        await at(ist(9, 20, 10), FUT, 24490)
        await at(ist(9, 20, 59), FUT, 24510)              # 1m close above 24500
        feed.q[OPT] = {"last": 100, "bid": 99.9, "ask": 100.1}
        await at(ist(9, 21, 2))
        x = paper.load()[0]
        assert x["status"] == "open" and x["idxTarget"] == 24600
        paper.update_trade(x["id"], {"targetQty": 65})
        feed.q[OPT] = {"last": 130, "bid": 129.9, "ask": 130.1}
        await at(ist(9, 21, 30), FUT, 24601)
        all_ = paper.load()
        par = next(y for y in all_ if y["id"] == x["id"])
        child = next(y for y in all_ if y.get("parentId") == x["id"])
        assert par["status"] == "open" and par["qty"] == 65 and par["idxTarget"] is None
        assert child["qty"] == 65 and child["exitReason"] == "target" and child["exit"] == 129.9
    asyncio.run(go())
