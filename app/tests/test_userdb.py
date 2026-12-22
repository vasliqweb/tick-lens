"""TickLens database: encrypted credentials (never returned), .env import, activity log, paper-trade history."""
import os

import pytest

from core import userdb


@pytest.fixture
def db(tmp_path, monkeypatch):
    userdb.reset_for_tests(tmp_path / "t.db", tmp_path / "t.key")
    for k in userdb.CRED_KEYS:
        monkeypatch.delenv(k, raising=False)
    yield tmp_path
    userdb.reset_for_tests(tmp_path / "t.db", tmp_path / "t.key")
    for k in userdb.CRED_KEYS:
        os.environ.pop(k, None)


def test_encryption_roundtrip_and_tamper(db):
    blob = userdb.encrypt("s3cr€t pass")
    assert b"s3cr" not in blob and userdb.decrypt(blob) == "s3cr€t pass"
    bad = blob[:-1] + bytes([blob[-1] ^ 1])
    with pytest.raises(ValueError):
        userdb.decrypt(bad)
    assert userdb.encrypt("x") != userdb.encrypt("x")          # fresh nonce each time


def test_creds_saved_encrypted_applied_to_env_and_cleared(db):
    userdb.set_creds({"MIRAE_API_KEY": "key123", "MIRAE_PASSWORD": "pw!"}, client="127.0.0.1")
    raw = (db / "t.db").read_bytes()
    assert b"key123" not in raw and b"pw!" not in raw
    assert os.environ["MIRAE_API_KEY"] == "key123" and userdb.get_cred("MIRAE_PASSWORD") == "pw!"
    st = {c["key"]: c for c in userdb.cred_status()}
    assert st["MIRAE_API_KEY"]["set"] and not st["MIRAE_TOTP_SECRET"]["set"] and "value" not in st["MIRAE_API_KEY"]
    log = userdb.activity()
    assert log[0]["action"] == "credentials.update" and "key123" not in str(log) and "pw!" not in str(log)
    userdb.set_creds({"MIRAE_PASSWORD": None})
    assert "MIRAE_PASSWORD" not in os.environ and userdb.get_cred("MIRAE_PASSWORD") == ""
    with pytest.raises(ValueError):
        userdb.set_creds({"NOT_A_KEY": "x"})


def test_wrong_key_file_reads_nothing(db, tmp_path):
    userdb.set_creds({"BREEZE_API_KEY": "abc"})
    userdb.reset_for_tests(db / "t.db", tmp_path / "other.key")
    assert userdb.get_cred("BREEZE_API_KEY") == ""


def test_env_imported_once(db):
    env = db / ".env"
    env.write_text("BREEZE_API_KEY=fromenv\nTELEGRAM_HOME_CHANNEL=123\nOTHER=1\nMIRAE_USER_ID=\n")
    assert userdb.import_env(env) == ["BREEZE_API_KEY", "TELEGRAM_HOME_CHANNEL"]
    userdb.set_creds({"BREEZE_API_KEY": "fromui"})
    assert userdb.import_env(env) == []                         # the database wins after the first import
    assert userdb.get_cred("BREEZE_API_KEY") == "fromui"
    assert userdb.env_leftovers(env) == ["BREEZE_API_KEY", "TELEGRAM_HOME_CHANNEL"]


def test_activity_redacts_secrets(db):
    userdb.log_activity("ui", "POST /api/breeze/otp", "", {"body": {"otp": "123456", "symbol": "NIFTY"}, "status": 200})
    a = userdb.activity()[0]
    assert a["detail"]["body"] == {"otp": "***", "symbol": "NIFTY"}
    assert userdb.activity(q="otp")[0]["id"] == a["id"] and userdb.activity(source="ws") == []


def test_trade_events_recorded_once_and_deletes_kept(db):
    t = {"id": "a1", "symbol": "NIFTY 30DEC26 24000 CE", "status": "pending", "createdAt": 1.0,
         "events": [{"t": 1.0, "e": "created"}]}
    assert userdb.record_trades([t]) == 1
    t["events"].append({"t": 2.0, "e": "filled", "price": 101.5})
    t["status"] = "open"
    assert userdb.record_trades([t]) == 1
    assert userdb.record_trades([t]) == 0                       # same list again: nothing duplicated
    assert userdb.record_trades([]) == 1                        # trade removed from the list -> "deleted" event
    ev = userdb.trade_events(trade_id="a1")
    assert [e["event"] for e in ev] == ["deleted", "filled", "created"]
    assert ev[1]["detail"]["price"] == 101.5


def test_api_never_returns_values_and_logs_actions(db, monkeypatch):
    from fastapi.testclient import TestClient
    import app as A
    c = TestClient(A.app)
    h = {"origin": "http://localhost", "host": "localhost"}
    r = c.put("/api/creds", json={"values": {"MIRAE_TOTP_SECRET": "JBSWY3DPEHPK3PXP"}}, headers=h)
    assert r.status_code == 200 and r.json()["changed"] == ["MIRAE_TOTP_SECRET"]
    assert "JBSWY3DP" not in c.get("/api/creds").text
    assert c.put("/api/creds", json={"values": {"MIRAE_PASSWORD": "x"}},
                 headers={"origin": "http://evil.example", "host": "localhost"}).status_code == 403
    c.post("/api/breeze/otp", json={"otp": "654321"})
    acts = c.get("/api/activity").json()
    otp = next(a for a in acts if a["action"] == "POST /api/breeze/otp")
    assert otp["detail"]["body"] == {"otp": "***"} and "654321" not in str(acts)
    assert any(a["action"] == "credentials.update" for a in acts)
    assert not any(a["action"].startswith("PUT /api/creds") for a in acts)   # logged once, by key name only


def test_existing_paper_trades_copied_once_and_left_unchanged(db, monkeypatch):
    import json
    from core import paper
    store = db / "trades.json"
    trades = [{"id": "t1", "symbol": "NIFTY", "status": "closed", "pnl": 1234.5, "createdAt": 1.0,
               "events": [{"t": 1.0, "e": "created"}, {"t": 2.0, "e": "filled", "price": 100}, {"t": 3.0, "e": "closed", "price": 120}]},
              {"id": "t2", "symbol": "BANKNIFTY", "status": "open", "createdAt": 4.0, "events": [{"t": 4.0, "e": "created"}]}]
    store.write_text(json.dumps(trades))
    before = store.read_bytes()
    monkeypatch.setattr(paper, "STORE", store)
    assert userdb.startup()["migrated_trades"] == 2
    assert store.read_bytes() == before                         # trades.json (and P&L) untouched
    assert [e["event"] for e in userdb.trade_events(trade_id="t1")] == ["closed", "filled", "created"]
    assert userdb.migrate_trades() == 0                         # only once
    assert userdb.activity()[0]["action"] == "trades.migrate"
