"""
Breeze login with the OTP typed in TickLens.

  .env  BREEZE_API_KEY, BREEZE_USER_ID, BREEZE_PASSWORD  (TELEGRAM_BOT_TOKEN + TELEGRAM_HOME_CHANNEL only for alerts)
  needs pip install playwright && python -m playwright install chromium

Connect -> start(): Playwright fills user id + password on the ICICI login page, ICICI sends the OTP by SMS and the
headless page waits. The Connect dialog posts the OTP -> submit_otp() types it, reads the apisession token from the
redirect, writes BREEZE_SESSION_TOKEN to .env. One login at a time; it is dropped after OTP_WAIT seconds.
Tokens and OTPs are never logged.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import socket
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Awaitable, Callable, Dict, Optional
from urllib.parse import parse_qs, quote, urlparse

log = logging.getLogger("ltv.breeze.login")
IST = timezone(timedelta(hours=5, minutes=30))
OTP_WAIT = int(os.environ.get("BREEZE_OTP_WAIT", "180"))      # seconds the login page waits for the OTP
OTP_TRIES = 3                                                  # wrong OTPs allowed before the login is dropped
SESSION_STAMP = "# BREEZE_SESSION_TOKEN last updated: "
TOKEN_KEYS = ("apisession", "apisessiontoken", "API_Session", "API_SessionToken", "APISESSION", "APISESSIONTOKEN")
HOST = os.environ.get("BREEZE_INSTANCE") or socket.gethostname()   # tells PC and server messages apart
REQUIRED = ("BREEZE_API_KEY", "BREEZE_USER_ID", "BREEZE_PASSWORD")


def _read_env(path: Path) -> Dict[str, str]:
    env = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    return {**env, **{k: v for k, v in os.environ.items() if k.startswith(("BREEZE_", "TELEGRAM_"))}}


def missing_config(path: Path):
    env = _read_env(path)
    return [k for k in REQUIRED if not env.get(k)]


def notify(env_path: Path, text: str) -> bool:
    """One Telegram message; skipped (False) when Telegram is not configured."""
    env = _read_env(env_path)
    chat = env.get("TELEGRAM_HOME_CHANNEL") or env.get("TELEGRAM_CHAT_ID")
    if not (env.get("TELEGRAM_BOT_TOKEN") and chat):
        return False
    import requests
    try:
        requests.post(f"https://api.telegram.org/bot{env['TELEGRAM_BOT_TOKEN']}/sendMessage",
                      json={"chat_id": str(chat), "text": f"TickLens ({HOST}): {text}"[:400]}, timeout=10)
        return True
    except Exception as e:
        log.warning("Telegram send failed: %s", type(e).__name__)
        return False


def _token_from_url(url: str) -> Optional[str]:
    q = parse_qs(urlparse(url).query)
    for k in TOKEN_KEYS:
        if q.get(k):
            return q[k][0]
    return None


OtpSource = Callable[[str], Awaitable[str]]     # (why we ask again, "" the first time) -> OTP digits


async def _browser_login(env: Dict[str, str], get_otp: OtpSource, shots: Path) -> str:
    from playwright.async_api import async_playwright
    shots.mkdir(parents=True, exist_ok=True)
    url = f"https://api.icicidirect.com/apiuser/login?api_key={quote(env['BREEZE_API_KEY'])}"
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True, args=["--disable-blink-features=AutomationControlled"])
        page = await (await browser.new_context(viewport={"width": 1280, "height": 800})).new_page()
        posted = {}

        def on_request(req):
            if req.method == "POST" and req.post_data:
                for k in TOKEN_KEYS:
                    m = re.search(rf"{k}=([^&\s]+)", req.post_data)
                    if m:
                        posted["token"] = m.group(1)
        page.on("request", on_request)

        def found():
            return _token_from_url(page.url) or posted.get("token")
        try:
            await page.goto(url, wait_until="networkidle", timeout=30000)
            await page.fill("#txtuid", env["BREEZE_USER_ID"])
            await page.fill("#txtPass", env["BREEZE_PASSWORD"])
            chk = await page.query_selector("#chkssTnc")
            if chk and not await chk.is_checked():
                await chk.check()
            await page.click("#btnSubmit")
            await asyncio.sleep(4)
            if found():
                return found()
            why = ""
            for _ in range(OTP_TRIES):
                otp = await get_otp(why)                       # ICICI has sent the SMS; the TickLens dialog answers
                boxes = await page.query_selector_all('input[tg-nm="otp"]')
                if len(boxes) >= len(otp):
                    for box, digit in zip(boxes, otp):
                        await box.fill(digit)
                else:
                    await page.evaluate("(v) => { const h = document.getElementById('hiotp'); if (h) h.value = v; }", otp)
                await asyncio.sleep(1)
                for sel in ("#btnSubmit", "#btnValidate", "#btnVerify", 'input[value*="Submit" i]',
                            'input[value*="Verify" i]', 'button[type="submit"]'):
                    el = await page.query_selector(sel)
                    if el and await el.is_visible():
                        await el.click()
                        break
                else:
                    await page.keyboard.press("Enter")
                for _ in range(20):                               # redirect carries ?apisession=
                    await asyncio.sleep(0.5)
                    if found():
                        return found()
                m = re.search(r"apisession[=:]\s*([A-Za-z0-9]+)", await page.inner_text("body"), re.I)
                if m:
                    return m.group(1)
                if not await page.query_selector('input[tg-nm="otp"], #hiotp'):
                    break                                         # left the OTP page without a token
                why = "ICICI did not accept that OTP. Check the SMS and try again."
            raise RuntimeError("login finished without a session token (wrong or expired OTP?)")
        except Exception:
            try:
                await page.screenshot(path=str(shots / "breeze_login_error.png"))
            except Exception:
                pass
            raise
        finally:
            await browser.close()


def _write_env(path: Path, token: str):
    """New Breeze session token: kept in the TickLens database. A .env other than the app's own (tests, a custom
    path) still gets the line, the way it used to."""
    from . import userdb
    if Path(path).resolve() == userdb.ENV_PATH.resolve():
        userdb.set_creds({"BREEZE_SESSION_TOKEN": token}, source="system")
        return
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True) if path.exists() else []
    lines = [l for l in lines if not l.startswith(SESSION_STAMP)]
    stamp = f"{SESSION_STAMP}{datetime.now(IST):%Y-%m-%d %H:%M:%S} IST\n"
    for i, l in enumerate(lines):
        if l.strip().startswith("BREEZE_SESSION_TOKEN="):
            lines[i:i + 1] = [stamp, f"BREEZE_SESSION_TOKEN={token}\n"]
            break
    else:
        if lines and not lines[-1].endswith("\n"):
            lines[-1] += "\n"
        lines += [stamp, f"BREEZE_SESSION_TOKEN={token}\n"]
    path.write_text("".join(lines), encoding="utf-8")


class LoginFlow:
    """The one interactive login in progress. stage: idle | starting | otp | verifying."""

    def __init__(self, login=None):
        self._login = login or _browser_login
        self.stage, self.prompt, self.expires = "idle", "", 0.0
        self._otp: Optional[asyncio.Future] = None
        self._asked = asyncio.Event()
        self._task: Optional[asyncio.Task] = None

    def state(self) -> dict:
        left = max(0, int(self.expires - time.time())) if self.stage == "otp" else 0
        return {"stage": self.stage, "prompt": self.prompt, "expires_in": left}

    @property
    def active(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self, env_path: Path, shots: Path, wait: float = 45.0) -> dict:
        """Begin a login; returns once ICICI asked for the OTP ({"stage": "otp"}) or the login ended
        ({"stage": "done", "token": ...}). Raises on failure."""
        if self.active:
            if self.stage == "otp":
                return self.state()
            raise RuntimeError("a Breeze login is already starting")
        miss = missing_config(env_path)
        if miss:
            raise RuntimeError("Breeze login needs " + ", ".join(miss) + " in .env")
        env = _read_env(env_path)
        self._asked = asyncio.Event()
        self.stage, self.prompt = "starting", ""
        self._task = asyncio.create_task(self._run(env, env_path, shots))
        asked = asyncio.create_task(self._asked.wait())
        done, _ = await asyncio.wait({self._task, asked}, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
        asked.cancel()
        if self._task in done:
            return {"stage": "done", "token": self._task.result()}      # raises the login error, if any
        if not done:
            self.cancel()
            raise RuntimeError("the ICICI login page did not respond")
        return self.state()

    async def submit_otp(self, otp: str, wait: float = 40.0) -> dict:
        otp = re.sub(r"\D", "", otp or "")
        if not 4 <= len(otp) <= 8:
            raise ValueError("enter the 4-8 digit OTP from the SMS")
        if self.stage != "otp" or not self._otp or self._otp.done():
            raise RuntimeError("no Breeze login is waiting for an OTP; press Connect again")
        self.stage = "verifying"
        asked = asyncio.Event()
        self._asked = asked
        self._otp.set_result(otp)
        again = asyncio.create_task(asked.wait())
        done, _ = await asyncio.wait({self._task, again}, timeout=wait, return_when=asyncio.FIRST_COMPLETED)
        again.cancel()
        if self._task in done:
            return {"stage": "done", "token": self._task.result()}
        if done:                                                    # wrong OTP, ICICI waits for another
            return self.state()
        self.cancel()
        raise RuntimeError("ICICI did not answer after the OTP")

    def cancel(self):
        if self._task and not self._task.done():
            self._task.cancel()
        self.stage, self.prompt, self.expires = "idle", "", 0.0

    async def _ask(self, why: str) -> str:
        self._otp = asyncio.get_running_loop().create_future()
        self.stage, self.prompt, self.expires = "otp", why, time.time() + OTP_WAIT
        self._asked.set()
        log.info("Breeze login: waiting up to %ss for the OTP from the TickLens dialog", OTP_WAIT)
        try:
            return await asyncio.wait_for(self._otp, OTP_WAIT)
        except asyncio.TimeoutError:
            raise RuntimeError(f"no OTP entered within {OTP_WAIT}s; press Connect again") from None

    async def _run(self, env, env_path: Path, shots: Path) -> str:
        try:
            token = await self._login(env, self._ask, shots)
            _write_env(env_path, token)
            os.environ["BREEZE_SESSION_TOKEN"] = token
            log.info("Breeze session token renewed")
            return token
        finally:
            self.stage, self.prompt, self.expires = "idle", "", 0.0
