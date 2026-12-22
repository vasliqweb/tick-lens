"""
Watchlist quotes: last price, change and % change per symbol, pushed to the browser.

  breeze  websocket ticks (BreezeHub), initial value from REST quote
  yf      yfinance fast_info polling
  nse     jugaad-data NSELive polling
  ccxt    fetch_ticker polling
  sim     random walk
"""
from __future__ import annotations

import asyncio
import time
import logging
import random
from typing import Dict

log = logging.getLogger("ltv.quotes")
POLL = {"yf": 15.0, "nse": 10.0, "ccxt": 5.0, "sim": 1.0}
FLUSH = 0.5


def _yf_quote(sym):
    import yfinance as yf
    fi = yf.Ticker(sym).fast_info
    return float(fi["lastPrice"]), float(fi["previousClose"])


def _nse_quote(sym):
    from jugaad_data.nse import NSELive
    p = NSELive().stock_quote(sym)["priceInfo"]
    return float(p["lastPrice"]), float(p["previousClose"])


def _ccxt_quote(sym, exchange="binance"):
    import ccxt
    t = getattr(ccxt, exchange)().fetch_ticker(sym)
    last, pct = float(t["last"]), float(t.get("percentage") or 0)
    return last, last / (1 + pct / 100)


class QuoteWatcher:
    def __init__(self, send):
        self.send = send
        self.tasks: Dict[str, asyncio.Task] = {}
        self.pending: Dict[str, dict] = {}
        self.flusher = asyncio.create_task(self._flush())

    async def set(self, items):
        from .symbols import to_source
        want = {}
        for i in items:
            key = f"{i['source']}:{i['symbol']}"
            try:
                want[key] = (i["source"], to_source(i["symbol"], i["source"]))
            except ValueError as e:
                self.pending[key] = {"key": key, "error": str(e)}
        for key in list(self.tasks):
            if key not in want:
                self.tasks.pop(key).cancel()
        for key, (src, sym) in want.items():
            if key not in self.tasks:
                runner = self._breeze if src == "breeze" else self._tv if src == "tv" else self._poll
                self.tasks[key] = asyncio.create_task(self._guard(key, runner(key, src, sym)))

    async def _guard(self, key, coro):
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("quote %s failed: %s", key, e)
            self.pending[key] = {"key": key, "error": f"{type(e).__name__}: {e}"[:120]}

    def _put(self, key, last, prev, stale=False):
        if last is None or last != last or last <= 0:
            return
        chg = last - prev if prev and prev == prev else None
        self.pending[key] = {"key": key, "last": last, "prev": prev, "chg": chg,
                             "pct": (chg / prev * 100) if chg is not None and prev else None,
                             "stale": stale, "t": time.time()}

    async def _flush(self):
        while True:
            await asyncio.sleep(FLUSH)
            if self.pending:
                items, self.pending = list(self.pending.values()), {}
                try:
                    await self.send({"type": "quotes", "items": items})
                except Exception:
                    return

    async def _breeze(self, key, src, sym):
        from .breeze import BreezeHub, tick_fields
        hub = BreezeHub.get()
        info = await hub.resolve(sym)
        state = {"prev": None}
        q = None
        try:
            q = await hub.quote(info["isec"], info.get("fno"))
        except Exception as e:
            log.warning("breeze quote %s: %s", sym, e)
        stale = False
        if not q or not q.get("last") or not q.get("prev"):
            # F&O quotes often come back empty after hours. The daily bar only fills the GAP: its close is the last
            # finished session's close, not a live price, so it never replaces a live LTP and is flagged stale
            # (paper-trade SL/target checks ignore stale prices).
            d = await self._breeze_daily(hub, info, sym)
            if d and q and q.get("last"):
                q = {**q, "prev": q.get("prev") or d.get("prev") or d.get("last")}
            elif d:
                q, stale = d, True
        if q and q.get("last"):
            state["prev"] = q.get("prev") or None
            self._put(key, q["last"], state["prev"], stale)
        else:
            self.pending[key] = {"key": key, "error": "no quote from Breeze"}
        if not info.get("token"):
            return

        def cb(t):
            f = tick_fields(t)
            if f["prev"] == f["prev"] and f["prev"]:
                state["prev"] = f["prev"]
            self._put(key, f["last"], state["prev"])

        await hub.subscribe(info["token"], cb)
        try:
            await asyncio.Event().wait()
        finally:
            await hub.unsubscribe(info["token"], cb)

    @staticmethod
    async def _breeze_daily(hub, info, sym):
        """Last price and previous close from the last two daily bars."""
        from datetime import date, timedelta
        try:
            df = await hub._call_hist(info["isec"], "1day", date.today() - timedelta(days=10), date.today(), info.get("fno"))
        except Exception as e:
            log.warning("breeze daily %s: %s", sym, e)
            return None
        df = df.dropna(subset=["close"])
        if df.empty:
            return None
        return {"last": float(df["close"].iloc[-1]), "prev": float(df["close"].iloc[-2]) if len(df) > 1 else None}

    async def _tv(self, key, src, sym):
        from .tradingview import TVHub, quote_of
        hub = TVHub.get()

        def cb(st):
            q = quote_of(st)
            if q:
                self._put(key, q[0], q[1])

        await hub.subscribe(sym, cb)
        try:
            await asyncio.Event().wait()
        finally:
            await hub.unsubscribe(sym, cb)

    async def _poll(self, key, src, sym):
        if src == "sim":
            prev = last = 100.0
            while True:
                last *= 1 + random.gauss(0, 0.0008)
                self._put(key, round(last, 2), prev)
                await asyncio.sleep(POLL["sim"])
        fn = {"yf": _yf_quote, "nse": _nse_quote, "ccxt": _ccxt_quote}.get(src)
        if fn is None:
            return
        while True:
            try:
                last, prev = await asyncio.to_thread(fn, sym)
                self._put(key, last, prev)
            except Exception as e:
                self.pending[key] = {"key": key, "error": f"{type(e).__name__}"}
                log.debug("quote %s: %s", key, e)
            await asyncio.sleep(POLL[src])

    async def close(self):
        self.flusher.cancel()
        for t in self.tasks.values():
            t.cancel()
        self.tasks.clear()


# ---------------------------------------------------------------- market depth (Breeze only)
def depth_token(l1: str) -> str | None:
    """Breeze level-1 token '4.1!2885' -> market-depth token '4.2!2885' (same exchange, data type 2)."""
    if l1 and l1.startswith("M!"):            # Mirae: depth arrives in the same "full" packet as the price
        return l1
    if not l1 or ".1!" not in l1:
        return None
    return l1.replace(".1!", ".2!", 1)


def parse_depth(t: dict, ref: float | None = None) -> dict | None:
    """Normalise a Breeze 'Market Depth' tick into bid/ask ladders. Only the levels the exchange actually sent are
    returned (NSE/BSE broadcast 5); empty levels (rate 0) are dropped, nothing is padded or invented."""
    rows = t.get("depth")
    if not isinstance(rows, list):
        return None

    def num(d, k):
        try:
            return float(d.get(k) or 0)
        except (TypeError, ValueError):
            return 0.0

    bids, asks = [], []
    for i, d in enumerate(rows, 1):
        if not isinstance(d, dict):
            continue
        bp, bq, bn = num(d, f"BestBuyRate-{i}"), num(d, f"BestBuyQty-{i}"), num(d, f"BuyNoOfOrders-{i}")
        sp, sq, sn = num(d, f"BestSellRate-{i}"), num(d, f"BestSellQty-{i}"), num(d, f"SellNoOfOrders-{i}")
        if bp > 0 and bq > 0:
            bids.append([bp, bq, bn or None])
        if sp > 0 and sq > 0:
            asks.append([sp, sq, sn or None])
    # some segments send rates in paise: rescale only when clearly ~100x the last traded price
    if ref and ref > 0:
        best = (bids or asks or [[0]])[0][0]
        if best > ref * 50:
            for lv in bids + asks:
                lv[0] /= 100.0
    return {"bids": bids, "asks": asks, "levels": len(rows), "time": t.get("time")}


class DepthWatcher:
    """Per browser connection: live Breeze market depth for the watchlist rows the user expanded."""
    MAX = 4

    def __init__(self, send):
        self.send = send
        self.tasks: Dict[str, asyncio.Task] = {}

    async def set(self, symbol: str, on: bool):
        if not on:
            t = self.tasks.pop(symbol, None)
            if t:
                t.cancel()
            return
        if symbol in self.tasks:
            return
        while len(self.tasks) >= self.MAX:                      # oldest expanded row closes
            self.tasks.pop(next(iter(self.tasks))).cancel()
        self.tasks[symbol] = asyncio.create_task(self._run(symbol))

    async def _err(self, symbol, msg):
        try:
            await self.send({"type": "depth", "symbol": symbol, "error": msg})
        except Exception:
            pass

    async def _run(self, symbol: str):
        from .breeze import BreezeHub, INDEX_TOKENS, BSE_INDEX_TOKENS, tick_fields
        from .symbols import to_source
        try:
            sym = to_source(symbol, "breeze")
        except ValueError as e:
            return await self._err(symbol, str(e))
        if sym in INDEX_TOKENS or sym in BSE_INDEX_TOKENS:
            return await self._err(symbol, "Indices have no order book")
        hub = BreezeHub.get()
        try:
            info = await hub.resolve(sym)
        except Exception as e:
            return await self._err(symbol, f"Breeze: {e}"[:120])
        l1, l2 = info.get("token"), depth_token(info.get("token") or "")
        if not l2:
            return await self._err(symbol, "No Breeze market-depth feed for this symbol")
        st = {"ref": None, "tb": None, "ts": None, "depth": None, "dirty": False, "t": None}
        try:
            q = await hub.quote(info["isec"], info.get("fno"))
            st["ref"] = (q or {}).get("last") or None
        except Exception:
            pass

        def on_l1(t):
            f = tick_fields(t)
            if f["last"] == f["last"] and f["last"] > 0:
                st["ref"] = f["last"]
            for k, src in (("tb", ("totalBuyQt", "TotalBuyQnt")), ("ts", ("totalSellQ", "TotalSellQnt"))):
                for s in src:
                    try:
                        v = float(t.get(s))
                        st[k] = v
                        break
                    except (TypeError, ValueError):
                        continue

        def on_l2(t):
            d = parse_depth(t, st["ref"])
            if d is not None:
                st["depth"], st["dirty"], st["t"] = d, True, time.time()

        try:
            await hub.subscribe(l2, on_l2)
            if l1:
                await hub.subscribe(l1, on_l1)
        except Exception as e:
            await hub.unsubscribe(l2, on_l2)
            return await self._err(symbol, f"Breeze feed: {e}"[:120])
        started = time.time()
        try:
            await self.send({"type": "depth", "symbol": symbol, "waiting": True})
            while True:
                await asyncio.sleep(0.4)
                if st["dirty"]:
                    st["dirty"] = False
                    await self.send({"type": "depth", "symbol": symbol, **st["depth"], "ltp": st["ref"],
                                     "totalBuy": st["tb"], "totalSell": st["ts"], "t": st["t"]})
                elif st["depth"] is None and time.time() - started > 15:
                    started = time.time() + 1e9
                    await self._err(symbol, "No depth received yet (market closed or feed not sending depth)")
        finally:
            await hub.unsubscribe(l2, on_l2)
            if l1:
                await hub.unsubscribe(l1, on_l1)

    async def close(self):
        for t in self.tasks.values():
            t.cancel()
        self.tasks.clear()
