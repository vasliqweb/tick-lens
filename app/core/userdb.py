"""
TickLens database (SQLite, userstate/ticklens.db): broker credentials, activity log, paper-trade history.

  credentials   API keys, user ids, passwords, TOTP secret, Telegram token: entered on the Settings > Broker keys page,
                stored ENCRYPTED (HMAC-SHA256 stream + HMAC tag) with a key kept in a separate file,
                userstate/ticklens.key. A copy of the .db alone does not reveal them; anyone with both files does.
                Values never go back to the browser: the page only shows which keys are set and when.
  activity      every action that reaches the server: UI requests, chart/watchlist ops, logins, broker switches,
                credential changes (key names only, never values), paper-trade events from the browser or the
                server order engine.
  trades        latest snapshot of every paper trade (data/paper/trades.json stays the working copy);
  trade_events  each trade event once (created, filled, modified, partial, closed, cancelled, deleted ...).

On start-up, credentials found in .env are imported once (then .env can be emptied) and every stored credential is
put into os.environ, which is where the Breeze / Mirae / Telegram code reads them.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets as _rand
import sqlite3
import threading
import time
from pathlib import Path
from typing import Dict, Iterable, List, Optional

log = logging.getLogger("ltv.db")

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get("TICKLENS_DB", ROOT / "userstate" / "ticklens.db"))
KEY_PATH = Path(os.environ.get("TICKLENS_DB_KEY", ROOT / "userstate" / "ticklens.key"))
ENV_PATH = ROOT / ".env"

# key -> (group, label, secret?)    secret values are never shown, not even partly
CRED_KEYS: Dict[str, tuple] = {
    "BREEZE_API_KEY": ("Breeze (ICICI Direct)", "API key", True),
    "BREEZE_API_SECRET": ("Breeze (ICICI Direct)", "API secret", True),
    "BREEZE_USER_ID": ("Breeze (ICICI Direct)", "User id", False),
    "BREEZE_PASSWORD": ("Breeze (ICICI Direct)", "Password", True),
    "BREEZE_SESSION_TOKEN": ("Breeze (ICICI Direct)", "Session token (filled by Connect)", True),
    "MIRAE_API_KEY": ("Mirae Asset MAPS", "API key", True),
    "MIRAE_USER_ID": ("Mirae Asset MAPS", "User id", False),
    "MIRAE_PASSWORD": ("Mirae Asset MAPS", "Password", True),
    "MIRAE_TOTP_SECRET": ("Mirae Asset MAPS", "TOTP secret (from Enable TOTP)", True),
    "TELEGRAM_BOT_TOKEN": ("Telegram alerts", "Bot token", True),
    "TELEGRAM_HOME_CHANNEL": ("Telegram alerts", "Chat / channel id", False),
}
REDACT = ("password", "secret", "token", "otp", "api_key", "apikey", "values", "code")

_lock = threading.RLock()
_conn: Optional[sqlite3.Connection] = None
_key: Optional[bytes] = None
_applied: Dict[str, str] = {}       # what apply_env() last put in os.environ (so a clear can take it out again)


# ------------------------------------------------------------ connection
def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(str(DB_PATH), check_same_thread=False, isolation_level=None, timeout=10)
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript("""
            CREATE TABLE IF NOT EXISTS credentials (key TEXT PRIMARY KEY, value BLOB NOT NULL, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS activity (id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL,
                source TEXT NOT NULL, action TEXT NOT NULL, target TEXT, detail TEXT, client TEXT);
            CREATE INDEX IF NOT EXISTS activity_ts ON activity(ts);
            CREATE TABLE IF NOT EXISTS trades (id TEXT PRIMARY KEY, symbol TEXT, status TEXT, created REAL,
                updated REAL NOT NULL, deleted INTEGER NOT NULL DEFAULT 0, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS trade_events (trade_id TEXT NOT NULL, n INTEGER NOT NULL, ts REAL,
                event TEXT, symbol TEXT, detail TEXT, PRIMARY KEY (trade_id, n));
            CREATE INDEX IF NOT EXISTS trade_events_ts ON trade_events(ts);
        """)
        _conn = c
    return _conn


def reset_for_tests(db: Path, key: Path):
    """Point the module at other files (tests)."""
    global DB_PATH, KEY_PATH, _conn, _key
    with _lock:
        if _conn is not None:
            _conn.close()
        DB_PATH, KEY_PATH, _conn, _key = Path(db), Path(key), None, None
        _applied.clear()


# ------------------------------------------------------------ encryption (stdlib only)
def _master_key() -> bytes:
    global _key
    if _key is None:
        if KEY_PATH.exists():
            _key = bytes.fromhex(KEY_PATH.read_text().strip())
        else:
            KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
            _key = _rand.token_bytes(32)
            KEY_PATH.write_text(_key.hex())
            try:
                os.chmod(KEY_PATH, 0o600)
            except OSError:  # pragma: no cover (Windows)
                pass
    return _key


def _stream(key: bytes, nonce: bytes, n: int) -> bytes:
    out, i = b"", 0
    while len(out) < n:
        out += hmac.new(key, b"enc" + nonce + i.to_bytes(8, "big"), hashlib.sha256).digest()
        i += 1
    return out[:n]


def encrypt(text: str) -> bytes:
    k = _master_key()
    nonce, data = _rand.token_bytes(16), text.encode("utf-8")
    ct = bytes(a ^ b for a, b in zip(data, _stream(k, nonce, len(data))))
    tag = hmac.new(k, b"mac" + nonce + ct, hashlib.sha256).digest()
    return b"\x01" + nonce + tag + ct


def decrypt(blob: bytes) -> str:
    k = _master_key()
    if not blob or blob[:1] != b"\x01":
        raise ValueError("unknown credential format")
    nonce, tag, ct = blob[1:17], blob[17:49], blob[49:]
    if not hmac.compare_digest(tag, hmac.new(k, b"mac" + nonce + ct, hashlib.sha256).digest()):
        raise ValueError("credential does not match this machine's key file (userstate/ticklens.key)")
    return bytes(a ^ b for a, b in zip(ct, _stream(k, nonce, len(ct)))).decode("utf-8")


# ------------------------------------------------------------ credentials
def get_cred(key: str) -> str:
    with _lock:
        row = _db().execute("SELECT value FROM credentials WHERE key=?", (key,)).fetchone()
    if not row:
        return ""
    try:
        return decrypt(row[0])
    except ValueError as e:
        log.warning("credential %s unreadable: %s", key, e)
        return ""


def creds() -> Dict[str, str]:
    with _lock:
        rows = _db().execute("SELECT key, value FROM credentials").fetchall()
    out = {}
    for k, v in rows:
        try:
            out[k] = decrypt(v)
        except ValueError as e:
            log.warning("credential %s unreadable: %s", k, e)
    return out


def set_creds(values: Dict[str, Optional[str]], source: str = "ui", client: str = "") -> List[str]:
    """values: key -> new value ("" or None clears it). Returns the keys changed. Logs key names only."""
    changed = []
    now = time.time()
    with _lock:
        db = _db()
        for k, v in values.items():
            if k not in CRED_KEYS:
                raise ValueError(f"unknown setting {k}")
            v = (v or "").strip()
            if v:
                db.execute("INSERT INTO credentials(key, value, updated) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET "
                           "value=excluded.value, updated=excluded.updated", (k, encrypt(v), now))
            else:
                db.execute("DELETE FROM credentials WHERE key=?", (k,))
            changed.append(k)
    if changed:
        apply_env()
        log_activity(source, "credentials.update", ",".join(changed), {"keys": changed}, client)
    return changed


def cred_status() -> List[dict]:
    with _lock:
        rows = dict(_db().execute("SELECT key, updated FROM credentials").fetchall())
    return [{"key": k, "group": g, "label": lbl, "secret": sec, "set": k in rows, "updated": rows.get(k)}
            for k, (g, lbl, sec) in CRED_KEYS.items()]


def apply_env() -> None:
    """Stored credentials -> os.environ (the database wins over .env). Cleared ones are taken out again."""
    cur = creds()
    for k in list(_applied):
        if k not in cur and os.environ.get(k) == _applied[k]:
            os.environ.pop(k, None)
            _applied.pop(k, None)
    for k, v in cur.items():
        os.environ[k] = v
        _applied[k] = v


def _read_env_file(path: Path) -> Dict[str, str]:
    env = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def import_env(path: Path = None) -> List[str]:
    """One-time move: credentials in .env that the database does not have yet are copied in."""
    env = _read_env_file(path or ENV_PATH)
    with _lock:
        have = {r[0] for r in _db().execute("SELECT key FROM credentials").fetchall()}
    new = {k: v for k, v in env.items() if k in CRED_KEYS and v and k not in have}
    if new:
        set_creds(new, source="system", client="")
        log_activity("system", "credentials.import_env", ",".join(new), {"keys": sorted(new)})
    return sorted(new)


def env_leftovers(path: Path = None) -> List[str]:
    """Credential keys still written in .env (safe to delete there once they are in the database)."""
    env = _read_env_file(path or ENV_PATH)
    return sorted(k for k, v in env.items() if k in CRED_KEYS and v)


def migrate_trades() -> int:
    """One-time copy of the existing paper trades (data/paper/trades.json) into the database. trades.json stays the
    source of truth for trades and P&L; nothing in it is changed."""
    with _lock:
        if _db().execute("SELECT 1 FROM trades LIMIT 1").fetchone():
            return 0
    from . import paper
    trades = paper.load()
    if not trades:
        return 0
    n = record_trades(trades)
    log_activity("system", "trades.migrate", "", {"trades": len(trades), "events": n})
    return len(trades)


def startup() -> dict:
    imported = import_env()
    apply_env()
    try:
        migrated = migrate_trades()
    except Exception:  # pragma: no cover - never block start-up
        log.exception("trade migration failed")
        migrated = 0
    return {"imported": imported, "migrated_trades": migrated}


# ------------------------------------------------------------ activity
def _redact(v, depth: int = 0):
    if depth > 4:
        return "…"
    if isinstance(v, dict):
        return {k: ("***" if any(r in str(k).lower() for r in REDACT) else _redact(x, depth + 1)) for k, x in v.items()}
    if isinstance(v, list):
        return [_redact(x, depth + 1) for x in v[:50]]
    if isinstance(v, str) and len(v) > 300:
        return v[:300] + "…"
    return v


def log_activity(source: str, action: str, target: str = "", detail=None, client: str = "") -> None:
    try:
        d = json.dumps(_redact(detail), default=str)[:4000] if detail is not None else None
        with _lock:
            _db().execute("INSERT INTO activity(ts, source, action, target, detail, client) VALUES(?,?,?,?,?,?)",
                          (time.time(), source, action, str(target or "")[:200], d, (client or "")[:80]))
    except Exception as e:  # never break the app for a log line
        log.warning("activity log: %s", e)


def activity(limit: int = 200, before: Optional[int] = None, q: str = "", source: str = "") -> List[dict]:
    sql, args = "SELECT id, ts, source, action, target, detail, client FROM activity WHERE 1=1", []
    if before:
        sql += " AND id < ?"
        args.append(int(before))
    if source:
        sql += " AND source = ?"
        args.append(source)
    if q:
        sql += " AND (action LIKE ? OR target LIKE ? OR detail LIKE ?)"
        args += [f"%{q}%"] * 3
    sql += " ORDER BY id DESC LIMIT ?"
    args.append(max(1, min(int(limit), 1000)))
    with _lock:
        rows = _db().execute(sql, args).fetchall()
    return [{"id": r[0], "ts": r[1], "source": r[2], "action": r[3], "target": r[4],
             "detail": json.loads(r[5]) if r[5] else None, "client": r[6]} for r in rows]


# ------------------------------------------------------------ paper trades
def record_trades(trades: Iterable[dict], source: str = "") -> int:
    """Mirror the paper-trade list: upsert each trade, add events not stored yet, mark removed trades deleted.
    Returns the number of new events."""
    now, added = time.time(), 0
    trades = [t for t in trades if isinstance(t, dict) and t.get("id")]
    with _lock:
        db = _db()
        db.execute("BEGIN")
        try:
            known = {r[0]: r[1] for r in db.execute("SELECT trade_id, MAX(n) FROM trade_events GROUP BY trade_id")}
            live = set()
            for t in trades:
                tid = str(t["id"])
                live.add(tid)
                db.execute("INSERT INTO trades(id, symbol, status, created, updated, deleted, data) VALUES(?,?,?,?,?,0,?) "
                           "ON CONFLICT(id) DO UPDATE SET symbol=excluded.symbol, status=excluded.status, "
                           "updated=excluded.updated, deleted=0, data=excluded.data",
                           (tid, t.get("symbol"), t.get("status"), t.get("createdAt"), now, json.dumps(t, default=str)))
                evs = t.get("events") or []
                last = known.get(tid, -1)
                for n, e in enumerate(evs):
                    if n <= last or not isinstance(e, dict):
                        continue
                    db.execute("INSERT OR IGNORE INTO trade_events(trade_id, n, ts, event, symbol, detail) VALUES(?,?,?,?,?,?)",
                               (tid, n, e.get("t"), e.get("e"), t.get("symbol"), json.dumps(e, default=str)))
                    added += 1
            gone = [r[0] for r in db.execute("SELECT id FROM trades WHERE deleted=0") if r[0] not in live]
            for tid in gone:
                db.execute("UPDATE trades SET deleted=1, updated=? WHERE id=?", (now, tid))
                db.execute("INSERT OR IGNORE INTO trade_events(trade_id, n, ts, event, symbol, detail) "
                           "SELECT ?, COALESCE(MAX(e.n), -1) + 1, ?, 'deleted', t.symbol, ? FROM trades t "
                           "LEFT JOIN trade_events e ON e.trade_id = t.id WHERE t.id = ?",
                           (tid, now, json.dumps({"e": "deleted", "t": now, "source": source}), tid))
                added += 1
            db.execute("COMMIT")
        except Exception:
            db.execute("ROLLBACK")
            raise
    return added


def trade_events(limit: int = 500, trade_id: str = "") -> List[dict]:
    sql, args = "SELECT trade_id, n, ts, event, symbol, detail FROM trade_events", []
    if trade_id:
        sql += " WHERE trade_id = ?"
        args.append(trade_id)
    sql += " ORDER BY ts DESC, n DESC LIMIT ?"
    args.append(max(1, min(int(limit), 5000)))
    with _lock:
        rows = _db().execute(sql, args).fetchall()
    return [{"trade": r[0], "n": r[1], "ts": r[2], "event": r[3], "symbol": r[4], "detail": json.loads(r[5]) if r[5] else None}
            for r in rows]
