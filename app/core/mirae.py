"""
Mirae Asset MAPS Trading API, Type A (docs: https://tradingapi.miraeassetmaps.in/docs/v1/Introduction/).

  MiraeHub   drop-in for BreezeHub when the active broker is "mirae" (core/broker.py). Same methods and the same
             tick / quote / contract shapes, so charts, watchlist, depth, paper trading and index volume run unchanged.

Login without hands (TOTP):
  1. Enable TOTP once at trade.miraeassetmaps.in > menu > Trading APIs > Enable TOTP, and keep its secret.
  2. Keys page (saved encrypted in the TickLens database, core/userdb.py): MIRAE_API_KEY, MIRAE_USER_ID,
     MIRAE_PASSWORD, MIRAE_TOTP_SECRET
  3. TickLens logs in at start-up and again each trading morning (08:35 IST, after Mirae's 07:00-08:30 start of day):
     POST connect/login (user id + password), then POST session/verifytotp (api key + the 6-digit code computed
     here from the secret). With TOTP on, Mirae sends no SMS OTP. The access token lasts until midnight / 12 h and is
     kept in cache/mirae/session.json (never in git) so a restart the same day reuses it.
  Without MIRAE_TOTP_SECRET the Connect dialog works like Breeze: Mirae SMSes an OTP and you type it in.

Data used (Type A):
  GET instruments/scriptmaster                          instrument list (CSV): equities, NFO/BFO contracts, tokens
  GET instruments/historical/{exch}/{token}/{interval}  candles, max 1000 per call (minute .. 60minute, day)
  GET instruments/quote/ohlc?i=NSE:RELIANCE-EQ          last price + day OHLC (close = previous close)
  GET user/fundsummary                                  session check
  wss://ws.miraeassetmaps.in                            binary ticks, "full" mode: LTP, volume, buy/sell qty, OI,
                                                        5-level depth with order counts (big-endian, prices x100)
Limitations (Mirae, not this code): no OI in candles, no per-strike option OI history, option chain marked
"coming soon", index packets carry no volume (index volume stays the sum of constituents), data APIs 1 call/s.
Nothing here places orders: TickLens trading is paper only.
"""
from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import hmac
import io
import json
import logging
import os
import re
import struct
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional
from urllib.parse import parse_qs, quote as urlquote, urlparse

import pandas as pd

from . import breeze as bz
from .data_sources import COLS

log = logging.getLogger("ltv.mirae")

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "cache" / "mirae"
API_ROOT = os.environ.get("MIRAE_API_ROOT", "https://api.miraeassetmaps.in/")
WS_URL = os.environ.get("MIRAE_WS_URL", "wss://ws.miraeassetmaps.in")
REQUIRED = ("MIRAE_API_KEY", "MIRAE_USER_ID", "MIRAE_PASSWORD")
DATA_PER_MIN = int(os.environ.get("MIRAE_DATA_PER_MIN", "55"))      # Mirae: data APIs 1/s (1000/min, 5000/h)
QUOTE_PER_MIN = int(os.environ.get("MIRAE_QUOTE_PER_MIN", "600"))   # Mirae: quote APIs 20/s
PRICE_DIV = 100.0                                                    # feed prices are in paise (Mirae SDK)
LOGIN_AT = (8, 35)                                                   # IST, daily fresh login on trading days
NEED_OTP = "Mirae login needs the SMS OTP: save the TOTP secret on the Keys page for automatic login, or press Connect"
# Breeze interval names used by the app -> Mirae Type A interval names
INTERVAL = {"1minute": "minute", "3minute": "3minute", "5minute": "5minute", "10minute": "10minute",
            "15minute": "15minute", "30minute": "30minute", "60minute": "60minute", "1day": "day"}
# app / Breeze index codes -> (exchange, Mirae index token, name)   [Annexure: Index Tokens]
INDEX = {"NIFTY": ("NSE", 26000, "Nifty 50"), "CNXBAN": ("NSE", 26009, "Nifty Bank"),
         "NIFFIN": ("NSE", 26037, "Nifty Fin Service"), "CNXIT": ("NSE", 26008, "Nifty IT"),
         "NIFMID": ("NSE", 26074, "Nifty Mid Select"), "INDVIX": ("NSE", 26017, "India VIX"),
         "BSESEN": ("BSE", 51, "SENSEX"), "BANKEX": ("BSE", 69, "BANKEX")}
MONTH_CODE = "123456789OND"                                          # weekly-expiry month letter in symbols


# ------------------------------------------------------------ config
def _env() -> Dict[str, str]:
    env: Dict[str, str] = {}
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    env.update({k: v for k, v in os.environ.items() if k.startswith("MIRAE_")})
    return env


def missing_config() -> List[str]:
    env = _env()
    return [k for k in REQUIRED if not env.get(k)]


# ------------------------------------------------------------ TOTP (RFC 6238, same as authenticator apps)
def totp_secret(raw: str) -> str:
    """Accepts the bare base32 secret or a full otpauth://totp/...?secret=... URI."""
    raw = (raw or "").strip()
    if raw.lower().startswith("otpauth://"):
        raw = (parse_qs(urlparse(raw).query).get("secret") or [""])[0]
    return re.sub(r"[\s-]", "", raw).upper()


def totp(secret: str, at: Optional[float] = None, step: int = 30, digits: int = 6) -> str:
    s = totp_secret(secret)
    key = base64.b32decode(s + "=" * (-len(s) % 8))
    counter = int((time.time() if at is None else at) // step)
    h = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    o = h[-1] & 0x0F
    code = (struct.unpack(">I", h[o:o + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return f"{code:0{digits}d}"


# ------------------------------------------------------------ REST client (blocking; called via asyncio.to_thread)
class MiraeError(RuntimeError):
    def __init__(self, msg: str, status: int = 0, kind: str = ""):
        super().__init__(msg)
        self.status, self.kind = status, kind

    @property
    def expired(self) -> bool:
        return self.status == 401 or self.kind == "TokenException"


class MiraeClient:
    def __init__(self, api_key: str, access_token: Optional[str] = None, http=None):
        import requests
        self.api_key, self.access_token = api_key, access_token
        self.http = http or requests.Session()

    def _req(self, method: str, path: str, params=None, data=None, auth: bool = True, raw: bool = False, timeout=20):
        headers = {"X-Mirae-Version": "1"}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if auth and self.access_token:
            headers["Authorization"] = f"token {self.api_key}:{self.access_token}"
        r = self.http.request(method, API_ROOT + path, params=params, data=data, headers=headers, timeout=timeout)
        if raw and r.status_code == 200:
            return r.text
        try:
            j = r.json()
        except ValueError:
            raise MiraeError(f"Mirae HTTP {r.status_code}: {r.text[:200]}", r.status_code) from None
        if r.status_code >= 400 or (isinstance(j, dict) and str(j.get("status")).lower() == "error"):
            raise MiraeError(str((j or {}).get("message") or f"HTTP {r.status_code}")[:300], r.status_code,
                             str((j or {}).get("error_type") or ""))
        return j

    def login(self, user_id: str, password: str) -> dict:
        return self._req("POST", "openapi/typea/connect/login", data={"username": user_id, "password": password}, auth=False)

    def _take_token(self, j: dict) -> str:
        tok = ((j or {}).get("data") or {}).get("access_token")
        if not tok:
            raise MiraeError("Mirae returned no access token")
        self.access_token = tok
        return tok

    def verify_totp(self, code: str) -> str:
        return self._take_token(self._req("POST", "openapi/typea/session/verifytotp",
                                          data={"api_key": self.api_key, "totp": code}, auth=False))

    def session_token(self, otp: str) -> str:
        return self._take_token(self._req("POST", "openapi/typea/session/token",
                                          data={"api_key": self.api_key, "request_token": otp, "checksum": "L"}, auth=False))

    def funds(self) -> dict:
        return self._req("GET", "openapi/typea/user/fundsummary")

    def historical(self, exch: str, token: int, interval: str, start: str, end: str) -> dict:
        return self._req("GET", f"openapi/typea/instruments/historical/{exch}/{token}/{interval}",
                         params={"from": start, "to": end})

    def ohlc(self, keys: List[str]) -> dict:
        return self._req("GET", "openapi/typea/instruments/quote/ohlc", params=[("i", k) for k in keys])

    def scriptmaster(self) -> str:
        return self._req("GET", "openapi/typea/instruments/scriptmaster", raw=True, timeout=120)


# ------------------------------------------------------------ parsing
def candles_df(j: dict) -> pd.DataFrame:
    """{"data": {"candles": [["2025-01-06T09:15:00+05", o, h, l, c, v], ...]}} -> naive-UTC OHLCV frame.
    The clock part of the time is IST wall-clock (Mirae prints the +05:30 offset as "+05")."""
    rows = ((j or {}).get("data") or {}).get("candles") or []
    rows = [r for r in rows if isinstance(r, (list, tuple)) and len(r) >= 6]
    if not rows:
        return pd.DataFrame(columns=COLS, dtype="float64", index=pd.DatetimeIndex([]))
    idx = pd.to_datetime([str(r[0])[:19] for r in rows]).tz_localize(bz.IST).tz_convert("UTC").tz_localize(None)
    df = pd.DataFrame([r[1:6] for r in rows], columns=COLS, index=pd.DatetimeIndex(idx)).apply(pd.to_numeric, errors="coerce")
    df = df.astype("float64")
    return df[~df.index.duplicated(keep="last")].sort_index()


def _i(b: bytes, a: int) -> int:
    return struct.unpack_from(">I", b, a)[0]


def _h(b: bytes, a: int) -> int:
    return struct.unpack_from(">H", b, a)[0]


def split_packets(msg: bytes) -> List[bytes]:
    """[count:2][len:2][packet][len:2][packet]... (Mirae SDK mticker._split_packets)."""
    if len(msg) < 4:
        return []
    n, j, out = _h(msg, 0), 2, []
    for _ in range(n):
        if j + 2 > len(msg):
            break
        ln = _h(msg, j)
        out.append(msg[j + 2:j + 2 + ln])
        j += 2 + ln
    return out


def parse_packet(p: bytes, now: Optional[float] = None) -> Optional[dict]:
    """One binary packet -> tick dict in the Breeze shape the app reads (last, close = previous close, ttq = day
    volume, ltq, avgPrice, bPrice/bQty/sPrice/sQty, totalBuyQt/totalSellQ, OI, depth list)."""
    now = time.time() if now is None else now
    if len(p) < 8:
        return None
    tok, d = _i(p, 0), PRICE_DIV
    t = {"symbol": f"M!{tok}", "mtoken": tok, "last": _i(p, 4) / d, "time": now}
    L = len(p)
    if L in (28, 32, 48):                       # index: LTP, high, low, open, close (+ change, ts, circuits)
        t.update(high=_i(p, 8) / d, low=_i(p, 12) / d, open=_i(p, 16) / d, close=_i(p, 20) / d, index=True)
        return t
    if L >= 44:                                 # quote (44) / full (184, 200)
        t.update(ltq=_i(p, 8), avgPrice=_i(p, 12) / d, ttq=_i(p, 16), totalBuyQt=_i(p, 20), totalSellQ=_i(p, 24),
                 open=_i(p, 28) / d, high=_i(p, 32) / d, low=_i(p, 36) / d, close=_i(p, 40) / d)
    if L >= 64:
        t.update(OI=_i(p, 48), oi_high=_i(p, 52), oi_low=_i(p, 56))
    if L >= 184:                                # 5 bid levels then 5 ask levels, 12 bytes each from byte 64
        depth = []
        for k in range(5):
            b, a = 64 + 12 * k, 124 + 12 * k
            depth.append({f"BestBuyQty-{k + 1}": _i(p, b), f"BestBuyRate-{k + 1}": _i(p, b + 4) / d,
                          f"BuyNoOfOrders-{k + 1}": _h(p, b + 8),
                          f"BestSellQty-{k + 1}": _i(p, a), f"BestSellRate-{k + 1}": _i(p, a + 4) / d,
                          f"SellNoOfOrders-{k + 1}": _h(p, a + 8)})
        t["depth"] = depth
        t.update(bQty=depth[0]["BestBuyQty-1"], bPrice=depth[0]["BestBuyRate-1"],
                 sQty=depth[0]["BestSellQty-1"], sPrice=depth[0]["BestSellRate-1"])
    if L >= 200:
        t.update(upper_circuit=_i(p, 184) / d, lower_circuit=_i(p, 188) / d)
    return t


def parse_message(msg: bytes, now: Optional[float] = None) -> List[dict]:
    out = []
    for p in split_packets(msg):
        try:
            t = parse_packet(p, now)
        except struct.error:
            t = None
        if t:
            out.append(t)
    return out


def underlying(tsym: str, expiry: date, fut: bool, strike: str, right: str) -> Optional[str]:
    """NIFTY25FEBFUT / NIFTY25FEB24000CE (monthly) / SENSEX2512477400PE (weekly: yy + month code + dd) -> root."""
    yy, mon = expiry.strftime("%y"), expiry.strftime("%b").upper()
    k = ""
    if not fut:
        try:
            k = f"{float(strike):g}"
        except (TypeError, ValueError):
            return None
    for code in (f"{yy}{mon}", f"{yy}{MONTH_CODE[expiry.month - 1]}{expiry.day:02d}"):
        suffix = code + ("FUT" if fut else f"{k}{right}")
        if tsym.endswith(suffix) and len(tsym) > len(suffix):
            return tsym[:-len(suffix)]
    return None


def build_master(text: str, today: Optional[date] = None) -> dict:
    """Script master CSV -> {"eq": [...], "fno": [...], "by_name": {...}} in BreezeHub's master shape."""
    today = today or date.today()
    eq, fno, seen = [], [], set()
    rd = csv.DictReader(io.StringIO(text.replace("\r", "")))
    for r in rd:
        ex, typ, seg = (r.get("exchange") or "").strip(), (r.get("instrument_type") or "").strip(), (r.get("segment") or "").strip()
        tsym, tok = (r.get("tradingsymbol") or "").strip(), (r.get("instrument_token") or "").strip()
        if not tsym or not tok.isdigit():
            continue
        if ex == "NSE" and seg == "EQ":
            eq.append({"symbol": tsym, "isec": tsym, "name": (r.get("name") or "").strip(), "token": f"M!{tok}",
                       "mtoken": int(tok)})
            continue
        if ex not in ("NFO", "BFO") or seg not in ("FUTIDX", "FUTSTK", "OPTIDX", "OPTSTK"):
            continue
        try:
            exp = datetime.strptime((r.get("expiry") or "")[:10], "%Y-%m-%d").date()
        except ValueError:
            continue
        if exp < today:
            continue
        fut = seg.startswith("FUT")
        right = None if fut else typ
        if not fut and right not in ("CE", "PE"):
            continue
        under = underlying(tsym, exp, fut, r.get("strike") or "", right or "")
        if not under:
            continue
        k = None if fut else float(r["strike"])
        label = f"{under} {exp.strftime('%d%b%y').upper()} " + ("FUT" if fut else f"{k:g} {right}")
        if label in seen:
            continue
        seen.add(label)
        try:
            lot = int(float(r.get("lot_size") or 0))
        except ValueError:
            lot = 0
        fno.append({"symbol": label, "isec": label, "kind": "FUT" if fut else "OPT", "expiry": exp, "strike": k,
                    "right": right, "token": f"M!{tok}", "mtoken": int(tok), "under": under, "exch": ex,
                    "tsym": f"{ex}:{tsym}", "lot": lot})
    fno.sort(key=lambda c: (c["under"], c["expiry"], c["kind"] != "FUT", c["strike"] or 0, c["right"] or ""))
    return {"eq": eq, "fno": fno, "by_name": {c["symbol"]: c for c in fno},
            "eq_by": {e["symbol"]: e for e in eq}}


def _audit(action: str, target: str = "", detail=None):
    try:
        from . import userdb
        userdb.log_activity("system", action, target, detail)
    except Exception:  # pragma: no cover
        pass


def _ist_now() -> datetime:
    return bz._ist_now()


# ------------------------------------------------------------ manual OTP login state (when no TOTP secret)
class _OtpFlow:
    WAIT = 300

    def __init__(self):
        self.stage, self.prompt, self.expires, self.client = "idle", "", 0.0, None

    def state(self) -> dict:
        if self.stage == "otp" and time.time() > self.expires:
            self.reset()
        left = max(0, int(self.expires - time.time())) if self.stage == "otp" else 0
        return {"stage": self.stage, "prompt": self.prompt, "expires_in": left}

    @property
    def active(self) -> bool:
        return self.state()["stage"] != "idle"

    def ask(self, client: MiraeClient, prompt: str):
        self.stage, self.prompt, self.expires, self.client = "otp", prompt, time.time() + self.WAIT, client

    def reset(self):
        self.stage, self.prompt, self.expires, self.client = "idle", "", 0.0, None

    def cancel(self):
        self.reset()


# ------------------------------------------------------------ hub
class MiraeHub(bz.BreezeHub):
    _inst: Optional["MiraeHub"] = None
    broker = "mirae"

    def __init__(self):
        super().__init__()
        self.names, self._by_isec = {}, {}
        self.limiter = bz.RateLimiter(DATA_PER_MIN)
        self.qlimiter = bz.RateLimiter(QUOTE_PER_MIN)
        self.flow = _OtpFlow()
        self.session_file = CACHE / "session.json"
        self.session_at = ""
        self.last_tick: Dict[str, dict] = {}
        self._ws = None
        self._ws_task: Optional[asyncio.Task] = None
        self._daily_task: Optional[asyncio.Task] = None
        self._master_task = None

    # ---------------------------------------------------------- session
    def _saved_token(self, key: str) -> Optional[str]:
        try:
            s = json.loads(self.session_file.read_text())
        except Exception:
            return None
        fresh = s.get("day") == _ist_now().date().isoformat() and time.time() - float(s.get("at", 0)) < 12 * 3600
        if fresh and s.get("key") == hashlib.sha256(key.encode()).hexdigest()[:16] and s.get("token"):
            self.session_at = s.get("stamp", "")
            return s["token"]
        return None

    def _save_token(self, key: str, token: str):
        self.session_at = _ist_now().strftime("%Y-%m-%d %H:%M IST")
        try:
            self.session_file.parent.mkdir(parents=True, exist_ok=True)
            self.session_file.write_text(json.dumps({"token": token, "day": _ist_now().date().isoformat(), "at": time.time(),
                                                     "key": hashlib.sha256(key.encode()).hexdigest()[:16],
                                                     "stamp": self.session_at}))
        except OSError as e:  # pragma: no cover
            log.warning("Mirae session not saved: %s", e)

    def _forget_token(self):
        try:
            self.session_file.unlink()
        except OSError:
            pass

    def _totp_login(self) -> MiraeClient:
        env = _env()
        miss = [k for k in REQUIRED if not env.get(k)]
        if miss:
            raise RuntimeError("Mirae login needs " + ", ".join(miss) + " on the Keys page")
        if not env.get("MIRAE_TOTP_SECRET"):
            raise RuntimeError(NEED_OTP)
        c = MiraeClient(env["MIRAE_API_KEY"])
        c.login(env["MIRAE_USER_ID"], env["MIRAE_PASSWORD"])
        try:
            tok = c.verify_totp(totp(env["MIRAE_TOTP_SECRET"]))
        except MiraeError as e:
            if "totp" not in str(e).lower():
                raise
            time.sleep(max(0.0, 30 - time.time() % 30) + 1)          # code rolled over mid-request: next one
            tok = c.verify_totp(totp(env["MIRAE_TOTP_SECRET"]))
        self._save_token(env["MIRAE_API_KEY"], tok)
        log.info("Mirae session ready (TOTP login)")
        _audit("mirae.login", "totp")
        return c

    def _open_session(self) -> MiraeClient:
        env = _env()
        key = env.get("MIRAE_API_KEY", "")
        tok = self._saved_token(key) if key else None
        if tok:
            log.info("Mirae: reusing today's session token")
            return MiraeClient(key, tok)
        return self._totp_login()

    def _use(self, c: MiraeClient):
        self.breeze, self.last_error = c, ""
        self.flow.reset()
        if not self._master_task:
            self._master_task = asyncio.get_running_loop().create_task(self._warm_master())
        if self.subs and asyncio.current_task() is not self._ws_task:   # a new token: reconnect the feed with it
            self._ensure_ws(restart=True)

    async def _warm_master(self):
        try:
            await self.master()
        except Exception as e:
            log.warning("Mirae instrument list: %s", e)
        finally:
            self._master_task = None

    async def client(self):
        if self.breeze is not None:
            return self.breeze
        async with self._login_lock:
            if self.breeze is None:
                self.loop = asyncio.get_running_loop()
                try:
                    c = await asyncio.to_thread(self._open_session)
                except Exception as e:
                    self.last_error = str(e)[:300]
                    raise
                self._use(c)
        return self.breeze

    async def _drop(self, c=None, forget: bool = True):
        async with self._login_lock:
            if c is None or self.breeze is c:
                self.breeze = None
                if forget:
                    self._forget_token()

    async def start(self):
        """App start-up: log in now (TOTP) and keep a fresh session every trading morning."""
        if self._daily_task is None:
            self._daily_task = asyncio.get_running_loop().create_task(self._daily())
        if not missing_config() and _env().get("MIRAE_TOTP_SECRET"):
            try:
                await self.client()
            except Exception as e:
                log.warning("Mirae start-up login failed: %s", e)

    async def _daily(self):
        done = ""
        while True:
            await asyncio.sleep(60)
            now = _ist_now()
            day = now.date().isoformat()
            if now.weekday() >= 5 or (now.hour, now.minute) < LOGIN_AT or done == day:
                continue
            if not _env().get("MIRAE_TOTP_SECRET") or missing_config():
                continue
            try:
                stale = self.breeze is None or not self._saved_token(_env()["MIRAE_API_KEY"]) \
                    or not self.session_at.startswith(day)
                if stale:
                    log.info("Mirae: daily login")
                    await self._drop()
                    await self.client()
                done = day
            except Exception as e:
                log.warning("Mirae daily login failed (retry in 5 min): %s", e)
                _audit("mirae.login_failed", "daily", {"error": str(e)[:200]})
                await asyncio.sleep(240)

    async def connect_start(self) -> dict:
        self.last_error = ""
        miss = missing_config()
        if miss:
            raise RuntimeError("Mirae login needs " + ", ".join(miss) + " on the Keys page")
        env = _env()
        await self._drop()
        try:
            if env.get("MIRAE_TOTP_SECRET"):
                self.loop = asyncio.get_running_loop()
                c = await asyncio.to_thread(self._totp_login)
                async with self._login_lock:
                    self._use(c)
            else:
                c = MiraeClient(env["MIRAE_API_KEY"])
                await asyncio.to_thread(c.login, env["MIRAE_USER_ID"], env["MIRAE_PASSWORD"])
                self.flow.ask(c, "Mirae sent an OTP to your registered mobile")
        except Exception as e:
            self.last_error = f"Login failed: {e}"[:300]
            raise
        return self.status()

    async def connect_otp(self, otp: str) -> dict:
        otp = re.sub(r"\D", "", otp or "")
        if not 4 <= len(otp) <= 8:
            raise ValueError("enter the 4-8 digit OTP from the SMS")
        c = self.flow.client
        if self.flow.state()["stage"] != "otp" or c is None:
            raise RuntimeError("no Mirae login is waiting for an OTP; press Connect again")
        try:
            tok = await asyncio.to_thread(c.session_token, otp)
        except MiraeError as e:
            self.flow.prompt = str(e)[:200]
            return self.status()
        self._save_token(c.api_key, tok)
        _audit("mirae.login", "otp")
        self.loop = asyncio.get_running_loop()
        async with self._login_lock:
            self._use(c)
        return self.status()

    def connect_cancel(self) -> dict:
        self.flow.cancel()
        return self.status()

    def status(self) -> dict:
        n = len(self.subs)
        down = n if (n and not self.ws_ok and self.feed_error) else 0
        return {"connected": self.breeze is not None, "renewing": self.flow.active, "login": self.flow.state(),
                "error": self.last_error or self.feed_error, "feed": {"ok": n - down, "failed": down, "error": self.feed_error},
                "missing": missing_config(), "updated": self.session_at, "broker": "mirae",
                "totp": bool(_env().get("MIRAE_TOTP_SECRET"))}

    async def _api(self, fn: str, *args, limiter=None):
        """REST call; an expired token is replaced by a fresh TOTP login once and the call retried."""
        for attempt in (0, 1):
            c = await self.client()
            if limiter:
                await limiter.wait()
            try:
                return await asyncio.to_thread(getattr(c, fn), *args)
            except MiraeError as e:
                if attempt or not e.expired:
                    raise
                log.info("Mirae token expired; logging in again")
                await self._drop(c)

    async def call(self, fn: str, **kw):
        """Breeze-SDK style calls used outside the hub. Only the session check maps onto Mirae."""
        if fn == "get_funds":
            return {"Success": (await self._api("funds")).get("data")}
        return {"Error": f"{fn} is not available with Mirae (Breeze only)"}

    async def check(self) -> str:
        if self.flow.active:
            return "a login is waiting for the OTP"
        try:
            await self._api("funds")
        except Exception as e:
            return str(e)[:200]
        self.last_error = ""
        return ""

    # ---------------------------------------------------------- instruments
    def _master_file(self) -> Path:
        return CACHE / f"scriptmaster_{date.today()}.csv"

    async def master(self):
        if self._master is not None and self._master.get("day") == date.today():
            return self._master
        f = self._master_file()
        if f.exists():
            text = await asyncio.to_thread(f.read_text, encoding="utf-8")
        else:
            text = await self._api("scriptmaster", limiter=self.limiter)
            try:
                f.parent.mkdir(parents=True, exist_ok=True)
                await asyncio.to_thread(f.write_text, text, encoding="utf-8")
                for old in f.parent.glob("scriptmaster_*.csv"):
                    if old != f:
                        old.unlink()
            except OSError as e:  # pragma: no cover
                log.debug("script master cache: %s", e)
        t0 = time.time()
        m = await asyncio.to_thread(build_master, text)
        m["day"] = date.today()
        self._master = m
        log.info("Mirae master: %d equities, %d F&O contracts (%d BFO) in %.1fs", len(m["eq"]), len(m["fno"]),
                 sum(c["exch"] == "BFO" for c in m["fno"]), time.time() - t0)
        return m

    def _build_master(self):                 # BreezeHub API (sync); only used if something calls it directly
        return self._master

    async def resolve(self, symbol: str) -> dict:
        symbol = " ".join(symbol.upper().split())
        if symbol in self.names:
            return self.names[symbol]
        from .symbols import FNO_RE
        if symbol in INDEX:
            ex, tok, nm = INDEX[symbol]
            info = {"isec": symbol, "token": f"M!{tok}", "name": nm, "exch": ex, "m": (ex, tok, None), "index": True}
        elif FNO_RE.match(symbol):
            c = (await self.master())["by_name"].get(symbol)
            if not c:
                raise ValueError(f"contract not found: {symbol}")
            info = {"isec": symbol, "token": c["token"], "name": symbol, "exch": c["exch"], "lot": c["lot"],
                    "m": (c["exch"], c["mtoken"], c["tsym"]),
                    "fno": {"product": "futures" if c["kind"] == "FUT" else "options", "exch": c["exch"],
                            "expiry": c["expiry"].isoformat(), "strike": "" if c["strike"] is None else f"{c['strike']:g}",
                            "right": "others" if c["kind"] == "FUT" else ("call" if c["right"] == "CE" else "put")}}
        else:
            e = (await self.master())["eq_by"].get(symbol)
            if not e:
                raise ValueError(f"{symbol} is not in the Mirae NSE equity list")
            info = {"isec": symbol, "token": e["token"], "name": e["name"] or symbol, "exch": "NSE",
                    "m": ("NSE", e["mtoken"], f"NSE:{symbol}-EQ")}
        self.names[symbol] = info
        self._by_isec[info["isec"]] = info
        return info

    async def _info(self, isec: str) -> dict:
        return self._by_isec.get(isec) or await self.resolve(isec)

    # ---------------------------------------------------------- history + quotes
    async def _call_hist(self, isec: str, interval: str, start: date, end: date, fno: Optional[dict] = None) -> pd.DataFrame:
        info = await self._info(isec)
        ex, tok, _ = info["m"]
        iv = INTERVAL.get(interval)
        if iv is None:
            raise ValueError(f"interval {interval} not supported by Mirae")
        j = await self._api("historical", ex, tok, iv, f"{start.isoformat()} 00:00:00", f"{end.isoformat()} 23:59:59",
                            limiter=self.limiter)
        return candles_df(j)

    async def quote(self, isec: str, fno: Optional[dict] = None) -> Optional[dict]:
        info = await self._info(isec)
        _, _, key = info["m"]
        t = self.last_tick.get(info["token"])
        t = t if t and time.time() - t.get("time", 0) < 120 else None
        out = None
        if key:
            j = await self._api("ohlc", [key], limiter=self.qlimiter)
            d = ((j or {}).get("data") or {}).get(key)
            if isinstance(d, dict) and float(d.get("last_price") or 0) > 0:
                o = d.get("ohlc") or {}
                num = lambda k: float(o.get(k) or 0) or None
                out = {"last": float(d["last_price"]), "prev": float(o.get("close") or 0), "volume": 0.0,
                       "bid": None, "ask": None, "open": num("open"), "high": num("high"), "low": num("low")}
        if out is None and t and t.get("last"):
            out = {"last": t["last"], "prev": t.get("close") or 0.0, "volume": 0.0, "bid": None, "ask": None,
                   "open": t.get("open"), "high": t.get("high"), "low": t.get("low")}
        if out is None and info.get("index"):               # no REST quote key for indices: last two daily bars
            df = (await self._call_hist(isec, "1day", date.today() - timedelta(days=10), date.today())).dropna(subset=["close"])
            if df.empty:
                return None
            out = {"last": float(df["close"].iloc[-1]), "prev": float(df["close"].iloc[-2]) if len(df) > 1 else 0.0,
                   "volume": float(df["volume"].iloc[-1] or 0), "bid": None, "ask": None,
                   "open": float(df["open"].iloc[-1]), "high": float(df["high"].iloc[-1]), "low": float(df["low"].iloc[-1])}
        if out and t:                                        # the live feed adds what the REST quote lacks
            out["volume"] = float(t.get("ttq") or out["volume"] or 0)
            out["bid"] = t.get("bPrice") or None
            out["ask"] = t.get("sPrice") or None
        return out

    # ---------------------------------------------------------- live feed
    async def subscribe(self, token: str, cb: Callable[[dict], None]) -> None:
        await self.client()
        first = not self.subs[token]
        self.subs[token].append(cb)
        if first and self._ws is not None:
            await self._send_subscribe([token])
        self._ensure_ws()

    async def unsubscribe(self, token: str, cb) -> None:
        lst = self.subs.get(token, [])
        if cb in lst:
            lst.remove(cb)
        if not lst:
            self.subs.pop(token, None)
            if self._ws is not None and token.startswith("M!"):
                try:
                    await self._ws.send(json.dumps({"a": "unsubscribe", "v": [int(token[2:])]}))
                except Exception as e:  # pragma: no cover
                    log.debug("unsubscribe %s: %s", token, e)

    def _ensure_ws(self, restart: bool = False):
        if restart and self._ws_task and not self._ws_task.done():
            self._ws_task.cancel()
        if self._ws_task is None or self._ws_task.done():
            self._ws_task = asyncio.get_running_loop().create_task(self._ws_loop())

    async def _send_subscribe(self, tokens: List[str]):
        ids = [int(t[2:]) for t in tokens if t.startswith("M!") and t[2:].isdigit()]
        for k in range(0, len(ids), 100):
            part = ids[k:k + 100]
            await self._ws.send(json.dumps({"a": "subscribe", "v": part}))
            await self._ws.send(json.dumps({"a": "mode", "v": ["full", part]}))

    def ws_url(self, c: MiraeClient) -> str:
        return f"{WS_URL}?API_KEY={urlquote(c.api_key, safe='')}&ACCESS_TOKEN={urlquote(c.access_token or '', safe='')}"

    async def _ws_loop(self, connect=None):
        if connect is None:
            import websockets
            connect = lambda url: websockets.connect(url, ping_interval=10, ping_timeout=20, open_timeout=15,
                                                     max_size=2 ** 22)
        wait = 2.0
        while self.subs:
            try:
                c = await self.client()
                async with connect(self.ws_url(c)) as ws:
                    self._ws = ws
                    await ws.send(f"LOGIN:{c.access_token}")
                    await self._send_subscribe(list(self.subs))
                    self.ws_ok, self.feed_error, wait = True, "", 2.0
                    self.feed_bad.clear()
                    log.info("Mirae live feed connected (%d symbols)", len(self.subs))
                    async for msg in ws:
                        if isinstance(msg, (bytes, bytearray)):
                            self._on_binary(bytes(msg))
                        else:
                            self._on_text(msg)
                self.feed_error = self.feed_error or "Live feed closed by Mirae"
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.feed_error = f"Live feed: {type(e).__name__}: {e}"[:300]
                code = getattr(getattr(e, "response", None), "status_code", None) or getattr(e, "status_code", None)
                if code in (401, 403):
                    await self._drop(forget=True)               # token refused: next round logs in again
                log.warning("Mirae %s", self.feed_error)
            finally:
                self._ws, self.ws_ok = None, False
            if not self.subs:
                break
            await asyncio.sleep(wait)
            wait = min(wait * 2, 60.0)

    def _on_text(self, msg: str):
        try:
            j = json.loads(msg)
        except ValueError:
            return
        if isinstance(j, dict) and j.get("type") == "error":
            self.feed_error = f"Live feed: {j.get('data')}"[:300]
            log.warning("Mirae %s", self.feed_error)

    def _on_binary(self, msg: bytes):
        for t in parse_message(msg):
            tok = t["symbol"]
            self.last_tick[tok] = t
            for cb in list(self.subs.get(tok, [])):
                try:
                    cb(t)
                except Exception:  # pragma: no cover
                    log.exception("tick callback")
