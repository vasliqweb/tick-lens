"""Hilega Milega check on NIFTY (research only, causal).

Bars: 3m / 5m from the local 1m cache, 09:15-15:15 IST. Signals use builtins/hilega_milega.py's definitions
(RSI 9, EMA 3 of RSI, WMA 21 of RSI, RSI vs 50). Decisions on bars closing 10:00-14:30.
Outcome: NIFTY points moved in the signal's direction after 30 / 60 min, same session. Net = points - 2.
Baseline: every bar in the same window, weighted to the group's own up/down mix, so market drift cannot pass as edge.
Edge = n >= 40 in each half, hit above baseline in both halves, and average net points > 0 in both halves.
Run: python hm_study.py <app_dir>
"""
import glob
import os
import sys

import numpy as np
import pandas as pd

APP = sys.argv[1] if len(sys.argv) > 1 else "."
sys.path.insert(0, APP)
from core.scripting import crossover, crossunder, ema, rsi, wma  # noqa: E402

COST = 2.0
RNG = np.random.default_rng(9)
fs = sorted(glob.glob(os.path.join(APP, "data", "Breeze", "NIFTY", "1m", "*.csv")))
d = pd.concat(pd.read_csv(f) for f in fs).drop_duplicates("time").sort_values("time")
d.index = pd.to_datetime(d.time, unit="s") + pd.Timedelta(hours=5, minutes=30)
m = d.index.hour * 60 + d.index.minute
d = d[(m >= 555) & (m < 915)]
days = sorted(set(d.index.strftime("%Y-%m-%d")))
half = days[len(days) // 2]


def bars(tf):
    k = d.index.normalize() + pd.to_timedelta(((d.index.hour * 60 + d.index.minute - 555) // tf) * tf + 555, unit="min")
    g = d.groupby(k)
    return pd.DataFrame({"open": g.open.first(), "high": g.high.max(), "low": g.low.min(), "close": g.close.last()})


def events(tf):
    b = bars(tf)
    r, c = rsi(b.close, 9), b.close
    e, w = ema(r, 3), wma(r, 21)
    groups = {"Cross dots": ((crossover(r, w) & (e > w)) | (crossover(e, w) & (r > w)),
                             (crossunder(r, w) & (e < w)) | (crossunder(e, w) & (r < w))),
              "Bull/bear state bars": ((r > w) & (e > w) & (r > 50), (r < w) & (e < w) & (r < 50))}
    close_m = b.index.hour * 60 + b.index.minute + tf
    day = b.index.strftime("%Y-%m-%d").to_numpy()
    base = pd.DataFrame({"day": day}, index=b.index)
    for h in (30, 60):
        x = c.reindex(b.index + pd.Timedelta(minutes=h)).to_numpy()
        same = pd.Series(b.index + pd.Timedelta(minutes=h)).dt.strftime("%Y-%m-%d").to_numpy() == day
        base[f"mv{h}"] = np.where(same, x - c.to_numpy(), np.nan)
    base = base[(close_m >= 600) & (close_m <= 870)]
    out = {}
    for nm, (u, n_) in groups.items():
        out[nm] = pd.concat([base[u.reindex(base.index).fillna(False)].assign(dr=1),
                             base[n_.reindex(base.index).fillna(False)].assign(dr=-1)])
    return out, base


def base_hit(base, ev, h):
    x = base[f"mv{h}"].dropna()
    x = x[x != 0]
    if not len(x) or not len(ev):
        return np.nan
    up = (x > 0).mean()
    su = (ev.dr == 1).mean()
    return su * up + (1 - su) * (1 - up)


def ci(t):
    g = t.groupby("day").hit.agg(["sum", "count"])
    a = g.to_numpy()
    v = [(lambda p: p[:, 0].sum() / p[:, 1].sum())(a[RNG.integers(0, len(a), len(a))]) for _ in range(1000)]
    return 100 * np.percentile(v, 5), 100 * np.percentile(v, 95)


print(f"Days {len(days)} ({days[0]} .. {days[-1]}), split at {half}\n")
print("| Bars | Group | After | n (days) | Hit (90% CI) | Baseline | Hit 1st / 2nd half | Baseline 1st / 2nd | Avg net pts 1st / 2nd | Edge? |")
print("|---|---|---|---|---|---|---|---|---|---|")
for tf in (3, 5):
    ev, base = events(tf)
    for nm, x in ev.items():
        for h in (30, 60):
            t = x.dropna(subset=[f"mv{h}"]).copy()
            t["pts"] = t[f"mv{h}"] * t.dr
            t = t[t.pts != 0]
            t["hit"] = (t.pts > 0).astype(float)
            a, b_ = t[t.day < half], t[t.day >= half]
            ba, bb = base[base.day < half], base[base.day >= half]
            b1, b2 = base_hit(ba, a, h), base_hit(bb, b_, h)
            lo, hi = ci(t)
            edge = len(a) >= 40 and len(b_) >= 40 and a.hit.mean() > b1 and b_.hit.mean() > b2 \
                and a.pts.mean() > COST and b_.pts.mean() > COST
            print(f"| {tf}m | {nm} | {h}m | {len(t)} ({t.day.nunique()}) | {100 * t.hit.mean():.1f}% ({lo:.0f}-{hi:.0f}) | "
                  f"{100 * base_hit(base, t, h):.1f}% | {100 * a.hit.mean():.1f}% / {100 * b_.hit.mean():.1f}% | "
                  f"{100 * b1:.1f}% / {100 * b2:.1f}% | {a.pts.mean() - COST:+.1f} / {b_.pts.mean() - COST:+.1f} | {'YES' if edge else 'no'} |")
