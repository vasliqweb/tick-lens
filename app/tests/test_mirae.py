"""Mirae MAPS (Type A) adapter: TOTP, binary feed parsing, script master, login / re-login, live feed fan-out."""
import asyncio
import json
import struct
from datetime import date

import pytest

from core import broker, mirae


# ------------------------------------------------------------ TOTP
def test_totp_matches_rfc6238_vector():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"                  # base32("12345678901234567890")
    assert mirae.totp(secret, at=59, digits=8) == "94287082"
    assert mirae.totp(secret, at=1111111109, digits=8) == "07081804"
    assert mirae.totp(secret, at=59) == "287082"


def test_totp_secret_from_uri_and_spaces():
    uri = "otpauth://totp/MAPS:ABC?secret=gezd gnbv-gy3t&issuer=MAPS"
    assert mirae.totp_secret(uri) == "GEZDGNBVGY3T"
    assert mirae.totp_secret(" gezd gnbv ") == "GEZDGNBV"


# ------------------------------------------------------------ binary feed
def _full_packet(tok=2885, ltp=1412.35, vol=123456, oi=0):
    p = struct.pack(">IIIIIIIIIIIIIIII", tok, round(ltp * 100), 25, round(1410.5 * 100), vol, 5000, 7000,
                    round(1400 * 100), round(1420 * 100), round(1395 * 100), round(1401.1 * 100), 0, oi, oi + 10, max(oi - 10, 0), 0)
    for k in range(5):                                         # bids 1412.30, 1412.25 ...
        p += struct.pack(">IIHH", 100 + k, round((1412.30 - k * 0.05) * 100), 3 + k, 0)
    for k in range(5):                                         # asks 1412.40, 1412.45 ...
        p += struct.pack(">IIHH", 200 + k, round((1412.40 + k * 0.05) * 100), 4 + k, 0)
    p += struct.pack(">IIII", 155000, 127000, 160000, 120000)
    assert len(p) == 200
    return p


def _index_packet(tok=26000):
    return struct.pack(">IIIIIIIIIIII", tok, 2415055, 2420000, 2400000, 2405000, 2410000, 50, 0, 0, 0, 0, 0)


def _msg(*packets):
    out = struct.pack(">H", len(packets))
    for p in packets:
        out += struct.pack(">H", len(p)) + p
    return out


def test_parse_full_packet_into_breeze_shape():
    ticks = mirae.parse_message(_msg(_full_packet(oi=4500)), now=1.0)
    assert len(ticks) == 1
    t = ticks[0]
    assert t["symbol"] == "M!2885" and t["last"] == pytest.approx(1412.35)
    assert t["ttq"] == 123456 and t["ltq"] == 25 and t["close"] == pytest.approx(1401.1)
    assert t["totalBuyQt"] == 5000 and t["totalSellQ"] == 7000 and t["OI"] == 4500
    assert t["bPrice"] == pytest.approx(1412.30) and t["sPrice"] == pytest.approx(1412.40) and t["bQty"] == 100
    from core.quotes import parse_depth
    d = parse_depth(t, t["last"])
    assert len(d["bids"]) == 5 and len(d["asks"]) == 5
    assert d["bids"][0] == [pytest.approx(1412.30), 100.0, 3.0] and d["asks"][4][0] == pytest.approx(1412.60)


def test_parse_index_and_ltp_packets_and_tick_fields():
    from core.breeze import tick_fields
    ticks = mirae.parse_message(_msg(_index_packet(), struct.pack(">II", 57346, 9920)))
    idx, ltp = ticks
    assert idx["index"] and idx["last"] == pytest.approx(24150.55) and idx["close"] == pytest.approx(24100.0)
    assert "ttq" not in idx                                    # index packets carry no volume
    assert ltp["symbol"] == "M!57346" and ltp["last"] == pytest.approx(99.2)
    f = tick_fields(idx)
    assert f["last"] == pytest.approx(24150.55) and f["prev"] == pytest.approx(24100.0) and f["ttq"] != f["ttq"]


def test_truncated_message_is_ignored():
    assert mirae.parse_message(b"\x00") == []
    m = _msg(_full_packet())[:50]                              # cut mid-packet: no crash, nothing invented
    assert all(t["symbol"] == "M!2885" for t in mirae.parse_message(m))


def test_depth_token_for_mirae_is_the_price_token():
    from core.quotes import depth_token
    assert depth_token("M!2885") == "M!2885"
    assert depth_token("4.1!2885") == "4.2!2885"


# ------------------------------------------------------------ script master + candles
MASTER = """instrument_token,exchange_token,tradingsymbol,name,last_price,expiry,strike,tick_size,lot_size,instrument_type,segment,exchange\r
2885,2885,RELIANCE,RELIANCE INDUSTRIES LTD,,,,,1,EQ,EQ,NSE\r
2886,2886,RELIANCE,RELIANCE INDUSTRIES LTD,,,,,1,BL,BL,NSE\r
35013,35013,NIFTY27FEBFUT,,25135.3,2027-02-25,0,,75,XX,FUTIDX,NFO\r
57346,57346,NIFTY27FEB24150CE,,99.2,2027-02-25,24150,,75,CE,OPTIDX,NFO\r
36366,36366,NIFTYNXT5027FEB59300CE,,14608.15,2027-02-25,59300,,25,CE,OPTIDX,NFO\r
830077,1,SENSEX2712477400PE,,333.15,2027-01-24,77400,,20,PE,OPTIDX,BFO\r
12,12,NIFTY25JANFUT,,1,2025-01-30,0,,75,XX,FUTIDX,NFO\r
"""


def test_build_master_labels_contracts_like_breeze():
    m = mirae.build_master(MASTER, today=date(2027, 1, 1))
    assert [e["symbol"] for e in m["eq"]] == ["RELIANCE"]
    names = set(m["by_name"])
    assert names == {"NIFTY 25FEB27 FUT", "NIFTY 25FEB27 24150 CE", "NIFTYNXT50 25FEB27 59300 CE", "SENSEX 24JAN27 77400 PE"}
    s = m["by_name"]["SENSEX 24JAN27 77400 PE"]
    assert s["exch"] == "BFO" and s["token"] == "M!830077" and s["tsym"] == "BFO:SENSEX2712477400PE" and s["lot"] == 20
    assert m["by_name"]["NIFTY 25FEB27 FUT"]["kind"] == "FUT"


def test_underlying_weekly_and_monthly():
    assert mirae.underlying("NIFTY2512477400PE", date(2025, 1, 24), False, "77400", "PE") == "NIFTY"
    assert mirae.underlying("NIFTYNXT5025FEB59300CE", date(2025, 2, 28), False, "59300", "CE") == "NIFTYNXT50"
    assert mirae.underlying("M&M25MARFUT", date(2025, 3, 27), True, "0", "") == "M&M"
    assert mirae.underlying("BANKNIFTY25N0652000CE", date(2025, 11, 6), False, "52000", "CE") == "BANKNIFTY"


def test_candles_are_ist_wall_clock():
    j = {"status": "success", "data": {"candles": [["2025-03-13T12:02:00+05", 502.8, 502.95, 502.7, 502.7, 4069],
                                                   ["2025-03-13T12:03:00+05", 502.95, 502.95, 502.6, 502.65, 4634]]}}
    df = mirae.candles_df(j)
    assert str(df.index[0]) == "2025-03-13 06:32:00"          # 12:02 IST in naive UTC
    assert list(df.columns) == ["open", "high", "low", "close", "volume"] and df["volume"].iloc[1] == 4634
    assert mirae.candles_df({"data": {"candles": []}}).empty


# ------------------------------------------------------------ hub: login, re-login, quotes, feed
class FakeResp:
    def __init__(self, status, body):
        self.status_code, self._b = status, body
        self.text = body if isinstance(body, str) else json.dumps(body)

    def json(self):
        if isinstance(self._b, str):
            raise ValueError
        return self._b


class FakeHTTP:
    """Records calls; answers like the Mirae Type A docs."""

    def __init__(self):
        self.calls, self.tokens, self.expire_next = [], 0, False

    def request(self, method, url, params=None, data=None, headers=None, timeout=None):
        path = url.split("openapi/typea/")[1]
        self.calls.append((method, path, params, data, headers))
        if path == "connect/login":
            return FakeResp(200, {"status": "success", "data": {"cid": "X"}})
        if path == "session/verifytotp":
            self.tokens += 1
            return FakeResp(200, {"status": "success", "data": {"access_token": f"jwt{self.tokens}"}})
        if self.expire_next:
            self.expire_next = False
            return FakeResp(401, {"status": "error", "message": "Invalid request", "error_type": "TokenException"})
        if path == "user/fundsummary":
            return FakeResp(200, {"status": "success", "data": [{"AVAILABLE_BALANCE": "1"}]})
        if path == "instruments/scriptmaster":
            return FakeResp(200, MASTER)
        if path.startswith("instruments/historical/"):
            return FakeResp(200, {"status": "success", "data": {"candles": [
                ["2027-01-04T09:15:00+05", 24000, 24100, 23950, 24050, 0],
                ["2027-01-05T09:15:00+05", 24050, 24200, 24000, 24150, 0]]}})
        if path == "instruments/quote/ohlc":
            k = params[0][1]
            return FakeResp(200, {"status": "success", "data": {k: {"instrument_token": 2885, "last_price": 1373.3,
                                                                    "ohlc": {"open": 1390, "high": 1393.2, "low": 1370.2, "close": 1383.2}}}})
        return FakeResp(404, {"status": "error", "message": "not found"})


@pytest.fixture
def hub(tmp_path, monkeypatch):
    http = FakeHTTP()
    env = {"MIRAE_API_KEY": "key/abc@@", "MIRAE_USER_ID": "U1", "MIRAE_PASSWORD": "pw", "MIRAE_TOTP_SECRET": "GEZDGNBVGY3TQOJQ"}
    monkeypatch.setattr(mirae, "_env", lambda: dict(env))
    monkeypatch.setattr(mirae, "CACHE", tmp_path)
    real = mirae.MiraeClient.__init__
    monkeypatch.setattr(mirae.MiraeClient, "__init__", lambda self, k, t=None, http_=None: real(self, k, t, http))
    monkeypatch.setattr(mirae.MiraeHub, "_inst", None)
    h = mirae.MiraeHub()
    h.session_file = tmp_path / "session.json"
    h.http, h.env = http, env
    h._master_task = True                                      # no background instrument download in these tests
    return h


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def test_totp_login_without_hands_and_token_reuse(hub):
    async def go():
        c = await hub.client()
        assert c.access_token == "jwt1"
        login = [x for x in hub.http.calls if x[1] == "connect/login"][0]
        assert login[3] == {"username": "U1", "password": "pw"} and "Authorization" not in login[4]
        v = [x for x in hub.http.calls if x[1] == "session/verifytotp"][0]
        assert v[3]["api_key"] == "key/abc@@" and len(v[3]["totp"]) == 6 and v[3]["totp"].isdigit()
        st = hub.status()
        assert st["connected"] and st["broker"] == "mirae" and st["totp"] and not st["missing"]
        saved = json.loads(hub.session_file.read_text())
        assert saved["token"] == "jwt1" and "key/abc" not in json.dumps(saved)      # key stored only as a hash
        r = await hub.call("get_funds")
        assert r["Success"][0]["AVAILABLE_BALANCE"] == "1"
        f = [x for x in hub.http.calls if x[1] == "user/fundsummary"][0]
        assert f[4]["Authorization"] == "token key/abc@@:jwt1" and f[4]["X-Mirae-Version"] == "1"
        # a restart the same day reuses the token: no new login
        hub.breeze = None
        n = len(hub.http.calls)
        await hub.client()
        assert hub.breeze.access_token == "jwt1" and len(hub.http.calls) == n
    run(go())


def test_expired_token_logs_in_again_once(hub):
    async def go():
        await hub.client()
        hub.http.expire_next = True
        assert await hub.check() == ""
        assert hub.breeze.access_token == "jwt2"
        assert sum(1 for x in hub.http.calls if x[1] == "session/verifytotp") == 2
    run(go())


def test_no_totp_secret_needs_otp(hub, monkeypatch):
    env = dict(hub.env)
    env.pop("MIRAE_TOTP_SECRET")
    monkeypatch.setattr(mirae, "_env", lambda: dict(env))
    with pytest.raises(RuntimeError, match="OTP"):
        run(hub.client())


def test_resolve_history_and_quotes(hub, monkeypatch):
    async def go():
        info = await hub.resolve("RELIANCE")
        assert info["token"] == "M!2885" and info["m"] == ("NSE", 2885, "NSE:RELIANCE-EQ")
        q = await hub.quote(info["isec"])
        assert q["last"] == 1373.3 and q["prev"] == 1383.2
        n = await hub.resolve("NIFTY")
        assert n["m"] == ("NSE", 26000, None) and n["token"] == "M!26000"
        df = await hub._call_hist("NIFTY", "1day", date(2027, 1, 1), date(2027, 1, 5))
        h = [x for x in hub.http.calls if x[1].startswith("instruments/historical/")][0]
        assert h[1] == "instruments/historical/NSE/26000/day" and h[2] == {"from": "2027-01-01 00:00:00", "to": "2027-01-05 23:59:59"}
        assert len(df) == 2
        qn = await hub.quote("NIFTY")                           # index: last two daily bars
        assert qn["last"] == 24150 and qn["prev"] == 24050
        with pytest.raises(ValueError):
            await hub._call_hist("NIFTY", "2minute", date(2027, 1, 1), date(2027, 1, 5))
    run(go())


class FakeWS:
    def __init__(self, msgs):
        self.sent, self.msgs = [], list(msgs)

    async def send(self, m):
        self.sent.append(m)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.sleep(0)
        if not self.msgs:
            raise StopAsyncIteration
        return self.msgs.pop(0)


def test_live_feed_logs_in_subscribes_full_mode_and_fans_out(hub):
    async def go():
        got = []
        await hub.client()
        hub.subs["M!2885"].append(got.append)                  # as subscribe() would, without starting the real socket
        ws = FakeWS([_msg(_full_packet()), json.dumps({"type": "error", "data": "x"})])
        urls = []

        def connect(url):
            urls.append(url)
            return ws
        task = asyncio.get_running_loop().create_task(hub._ws_loop(connect))
        for _ in range(50):
            await asyncio.sleep(0)
            if got:
                break
        task.cancel()
        assert urls[0] == "wss://ws.miraeassetmaps.in?API_KEY=key%2Fabc%40%40&ACCESS_TOKEN=jwt1"
        assert ws.sent[0] == "LOGIN:jwt1"
        assert json.loads(ws.sent[1]) == {"a": "subscribe", "v": [2885]}
        assert json.loads(ws.sent[2]) == {"a": "mode", "v": ["full", [2885]]}
        assert got and got[0]["last"] == pytest.approx(1412.35) and hub.last_tick["M!2885"]["ttq"] == 123456
    run(go())


def test_broker_choice_routes_breezehub(monkeypatch, tmp_path):
    from core import breeze
    monkeypatch.setattr(broker, "CHOICE_FILE", tmp_path / "broker.json")
    monkeypatch.setattr(broker, "_env_value", lambda k: "")
    monkeypatch.setattr(broker, "_active", None)
    assert broker.active_broker() == "breeze"
    broker.save_choice("mirae")
    i = broker.info()
    assert i["active"] == "breeze" and i["chosen"] == "mirae" and i["restart"]     # takes effect after restart
    monkeypatch.setattr(broker, "_active", "mirae")
    monkeypatch.setattr(breeze, "active_broker", lambda: "mirae")
    monkeypatch.setattr(mirae.MiraeHub, "_inst", None)
    monkeypatch.setattr(breeze.BreezeHub, "_inst", None)
    h = breeze.BreezeHub.get()
    assert isinstance(h, mirae.MiraeHub) and breeze.BreezeHub.get() is h
    with pytest.raises(ValueError):
        broker.save_choice("zerodha")


def test_search_uses_mirae_script_master(hub):
    async def go():
        hub._master = mirae.build_master(MASTER, today=date(2027, 1, 1))
        hub.master = lambda: _done(hub._master)
        eq = await hub.search("RELI")
        assert eq[0] == {"symbol": "RELIANCE", "name": "RELIANCE INDUSTRIES LTD", "type": "EQ", "exchange": "NSE"}
        opts = [r["symbol"] for r in await hub.search("NIFTY 24150")]
        assert opts == ["NIFTY 25FEB27 24150 CE"]
        assert [r["symbol"] for r in await hub.search("SENSEX", kind="opt")] == ["SENSEX 24JAN27 77400 PE"]

    async def _done(v):
        return v
    asyncio.run(go())
