"""Breeze login: OTP typed in the Connect dialog (no Telegram OTP), expiry never starts a login, and the
connection monitor sends at most two Telegram alerts a day (09:00 / 22:00 IST) and only when disconnected."""
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from core import breeze, breeze_login, breeze_monitor

IST = ZoneInfo("Asia/Kolkata")


def run(c):
    return asyncio.run(c)


@pytest.fixture
def env(tmp_path, monkeypatch):
    p = tmp_path / ".env"
    p.write_text("BREEZE_API_KEY=k\nBREEZE_USER_ID=u\nBREEZE_PASSWORD=p\nBREEZE_SESSION_TOKEN=old\n")
    for k in ("BREEZE_API_KEY", "BREEZE_USER_ID", "BREEZE_PASSWORD", "BREEZE_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    return p


def fake_login(otps_ok=("123456",)):
    async def login(env, get_otp, shots):
        why = ""
        for _ in range(breeze_login.OTP_TRIES):
            otp = await get_otp(why)
            if otp in otps_ok:
                return "newtok"
            why = "wrong"
        raise RuntimeError("wrong OTP")
    return login


def test_otp_from_dialog_writes_token(env, tmp_path):
    async def go():
        f = breeze_login.LoginFlow(fake_login())
        r = await f.start(env, tmp_path)
        assert r["stage"] == "otp" and r["expires_in"] > 0
        r = await f.submit_otp("12 34 56")
        assert r == {"stage": "done", "token": "newtok"} and f.stage == "idle"
    run(go())
    assert "BREEZE_SESSION_TOKEN=newtok" in env.read_text()


def test_wrong_otp_asks_again(env, tmp_path):
    async def go():
        f = breeze_login.LoginFlow(fake_login())
        await f.start(env, tmp_path)
        r = await f.submit_otp("999999")
        assert r["stage"] == "otp" and r["prompt"] == "wrong"
        assert (await f.submit_otp("123456"))["stage"] == "done"
    run(go())


def test_otp_without_login_and_bad_format(env, tmp_path):
    async def go():
        f = breeze_login.LoginFlow(fake_login())
        with pytest.raises(ValueError):
            await f.submit_otp("12")
        with pytest.raises(RuntimeError, match="press Connect"):
            await f.submit_otp("123456")
    run(go())


def test_no_telegram_needed_for_login(env):
    assert breeze_login.missing_config(env) == []


def test_expired_session_never_starts_login(monkeypatch):
    monkeypatch.setattr(breeze, "_file_token", lambda *a: "")
    h = breeze.BreezeHub()
    with pytest.raises(RuntimeError, match="press Connect"):
        run(h._renew())
    assert h.flow is None and h.last_error == breeze.SESSION_EXPIRED


class Hub:
    def __init__(self, why):
        self.why, self.checks = why, 0

    async def check(self):
        self.checks += 1
        return self.why


def mon(tmp_path, why, clock):
    sent = []
    m = breeze_monitor.Monitor(Hub(why), tmp_path / ".env", tmp_path / "alerts.json",
                               now=lambda: clock[0], notify=lambda p, t: sent.append(t))
    return m, sent


def test_monitor_two_alerts_a_day_only_when_down(tmp_path, monkeypatch):
    monkeypatch.delenv("BREEZE_ALERT_TIMES", raising=False)
    monkeypatch.delenv("BREEZE_ALERTS", raising=False)
    clock = [datetime(2026, 11, 18, 0, 0, tzinfo=IST)]
    m, sent = mon(tmp_path, "session expired", clock)
    for minute in range(0, 24 * 60):
        clock[0] = datetime(2026, 11, 18, minute // 60, minute % 60, tzinfo=IST)
        run(m.tick())
    assert len(sent) == 2 and m.hub.checks == 2
    m2, sent2 = mon(tmp_path, "", clock)           # restart: slots already done, no repeat
    clock[0] = datetime(2026, 11, 18, 22, 10, tzinfo=IST)
    run(m2.tick())
    assert sent2 == [] and m2.hub.checks == 0


def test_monitor_silent_when_connected_or_off(tmp_path, monkeypatch):
    clock = [datetime(2026, 11, 18, 9, 0, tzinfo=IST)]
    m, sent = mon(tmp_path, "", clock)
    run(m.tick())
    assert sent == [] and m.hub.checks == 1
    monkeypatch.setenv("BREEZE_ALERTS", "0")
    clock[0] = datetime(2026, 11, 18, 22, 0, tzinfo=IST)
    m2, sent2 = mon(tmp_path, "down", clock)
    run(m2.tick())
    assert sent2 == [] and m2.hub.checks == 0


def test_missed_slot_checked_within_grace_only(tmp_path):
    clock = [datetime(2026, 11, 18, 9, 25, tzinfo=IST)]
    m, sent = mon(tmp_path, "down", clock)
    run(m.tick())
    assert len(sent) == 1
    clock[0] = datetime(2026, 11, 18, 22, 45, tzinfo=IST)
    run(m.tick())
    assert len(sent) == 1
