"""Hilega Milega: standard RSI / EMA / WMA values, per-bar state colours, no repaint on closed bars."""
import numpy as np
import pandas as pd
from pathlib import Path

from core.scripting import ema, rsi, run_script, wma

CODE = (Path(__file__).resolve().parents[1] / "builtins" / "hilega_milega.py").read_text()
CTX = {"syminfo": {"timezone": "Asia/Kolkata", "session": "0915-1530", "mintick": 0.05, "is24x7": False}, "tf": 300}
NAMES = ("RSI", "Volume Strength (WMA 21)", "Cross Up", "Cross Down", "Price Strength (EMA 3)")


def frame(days=8, seed=4):
    rng = np.random.default_rng(seed)
    idx = []
    for d in pd.bdate_range("2026-10-26", periods=days):
        idx += list(pd.date_range(d + pd.Timedelta(hours=3, minutes=45), periods=75, freq="5min"))
    idx = pd.DatetimeIndex(idx)
    c = 24000 + np.cumsum(rng.normal(0, 8, len(idx)))
    o = np.r_[c[0], c[:-1]]
    return pd.DataFrame({"open": o, "high": np.maximum(o, c) + 3, "low": np.minimum(o, c) - 3, "close": c,
                         "volume": 1000.0}, index=idx)


def get(r, title):
    return next(p for p in r["plots"] if p["title"] == title)


def nums(x):
    return np.array([np.nan if v is None else v for v in x], float)


def same(a, b):
    a, b = nums(a), nums(b)
    assert (np.isnan(a) == np.isnan(b)).all()
    k = ~np.isnan(a)
    assert np.allclose(a[k], b[k], atol=1e-6)


def test_values_match_definition():
    df = frame()
    r = run_script(CODE, df, {}, None, CTX)
    base = rsi(df.close, 9)
    same(get(r, "RSI")["values"], base.to_numpy())
    same(get(r, "Price Strength (EMA 3)")["values"], ema(base, 3).to_numpy())
    same(get(r, "Volume Strength (WMA 21)")["values"], wma(base, 21).to_numpy())
    assert not r["markers"]                                         # dots in the pane, no BUY/SELL marks


def test_no_repaint_closed_bars():
    df = frame()
    full = run_script(CODE, df, {}, None, CTX)
    for k in (120, 301, 455):
        part = run_script(CODE, df.iloc[:k], {}, None, CTX)
        for t in NAMES:
            same(get(part, t)["values"][:k - 1], get(full, t)["values"][:k - 1])
        pc, fc = get(part, NAMES[-1]).get("colors"), get(full, NAMES[-1]).get("colors")
        assert pc and fc and pc[:k - 1] == fc[:k - 1]
