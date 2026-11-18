"""
Broker connection monitor: at most two Telegram alerts a day, only when Breeze is not connected.

  BREEZE_ALERT_TIMES  default "09:00,22:00" (IST). At each time the session is checked once (read-only get_funds);
                      if it is dead, one Telegram message asks you to press Connect in TickLens.
  BREEZE_ALERTS=0     turn the alerts off on this machine (e.g. the PC, when the server already sends them).

A slot that was missed (app restarted) is still checked up to 30 min late. Sent slots are kept in
cache/breeze/alerts.json so a restart never repeats a message.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import List

log = logging.getLogger("ltv.breeze.monitor")
GRACE = timedelta(minutes=30)


def alert_times() -> List[tuple]:
    out = []
    for part in os.environ.get("BREEZE_ALERT_TIMES", "09:00,22:00").split(","):
        try:
            h, m = part.strip().split(":")
            out.append((int(h), int(m)))
        except ValueError:
            pass
    return sorted(set(out))[:2]                          # never more than two a day


def enabled() -> bool:
    return os.environ.get("BREEZE_ALERTS", "1").strip().lower() not in ("0", "false", "no", "off")


def due_slot(now: datetime, done: set) -> str:
    """The slot key ("YYYY-MM-DD HH:MM") to check now, or ""."""
    for h, m in alert_times():
        at = now.replace(hour=h, minute=m, second=0, microsecond=0)
        key = f"{at:%Y-%m-%d %H:%M}"
        if at <= now < at + GRACE and key not in done:
            return key
    return ""


class Monitor:
    def __init__(self, hub, env_path: Path, state_file: Path, now=None, notify=None):
        self.hub, self.env_path, self.state_file = hub, env_path, state_file
        if now is None:
            from .breeze import _ist_now as now
        if notify is None:
            from .breeze_login import notify
        self._now, self._notify = now, notify
        try:
            self.done = set(json.loads(state_file.read_text()))
        except Exception:
            self.done = set()

    def _save(self):
        cutoff = f"{self._now() - timedelta(days=3):%Y-%m-%d}"
        self.done = {k for k in self.done if k >= cutoff}
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            self.state_file.write_text(json.dumps(sorted(self.done)))
        except OSError as e:
            log.warning("alert state not saved: %s", e)

    async def tick(self) -> str:
        """Run one check if a slot is due. Returns the message sent ("" if none)."""
        if not enabled():
            return ""
        now = self._now()
        key = due_slot(now, self.done)
        if not key:
            return ""
        self.done.add(key)
        self._save()
        why = await self.hub.check()
        if not why:
            log.info("Breeze monitor %s: connected", key)
            return ""
        msg = (f"🔌 Breeze is not connected ({why}). Open TickLens, press the Breeze button → Connect "
               "and enter the OTP ICICI sends to your mobile.")
        await asyncio.to_thread(self._notify, self.env_path, msg)
        log.warning("Breeze monitor %s: not connected, alert sent", key)
        return msg

    async def run(self):
        while True:
            try:
                await self.tick()
            except Exception as e:  # pragma: no cover
                log.warning("Breeze monitor: %s", e)
            await asyncio.sleep(60)
