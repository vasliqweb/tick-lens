# Hilega Milega on NIFTY, study of 2026-11-23

**Verdict: no edge on this data.** Neither the cross dots nor the bullish/bearish state predicted NIFTY's next 30 or 60 minutes better than an average bar. Use it as a momentum display, not as a trade trigger.

## Setup (`hm_study.py`, all causal)
- Data: local Breeze NIFTY 1m, 97 days (2026-06-17 .. 2026-11-04), 09:15-15:15 IST, built into 3m and 5m bars. First/second half split at 2026-08-25.
- Indicator: RSI 9, EMA 3 of RSI, WMA 21 of RSI, as in `builtins/hilega_milega.py`.
- Groups: cross dots, and every bar in a bullish or bearish state (state bars overlap heavily, so their n overstates the independent evidence).
- Decisions on bars closing 10:00-14:30. Outcome: move in the signal's direction after 30 and 60 min in the same session, with 2 points of cost.
- Baseline: all bars in the same window, weighted to each group's up/down mix.
- An edge needs at least 40 events in each half, a hit rate above baseline in both halves, and positive average points after cost in both halves.

## Results
| Bars | Signal | After | n | Right | Baseline | 1st / 2nd half | Avg points after cost, 1st / 2nd | Edge? |
|---|---|---|---|---|---|---|---|---|
| 3m | Cross dots | 30 min | 1323 | 48.8% | 50.0% | 47.0% / 50.5% | -2.1 / -2.1 | no |
| 3m | Cross dots | 60 min | 1249 | 48.4% | 50.0% | 45.3% / 51.5% | -3.0 / -1.2 | no |
| 3m | State bars | 30 min | 5629 | 49.6% | 50.1% | 46.3% / 53.0% | -2.1 / +1.2 | no |
| 3m | State bars | 60 min | 5282 | 49.1% | 50.1% | 45.9% / 52.2% | -2.5 / +1.5 | no |
| 5m | Cross dots | 30 min | 796 | 46.0% | 49.9% | 44.4% / 47.6% | -2.4 / -1.7 | no |
| 5m | Cross dots | 60 min | 750 | 49.6% | 49.9% | 46.3% / 53.0% | -4.2 / +0.7 | no |
| 5m | State bars | 30 min | 3311 | 49.1% | 50.1% | 45.4% / 52.6% | -2.5 / +1.0 | no |
| 5m | State bars | 60 min | 3116 | 49.3% | 50.1% | 47.0% / 51.4% | -2.1 / +0.8 | no |

CIs and per-half baselines are in `hm_table.md`.

## Limits
- NIFTY index only, 3m and 5m, one 97-day period. Other symbols, timeframes and exit rules were not tested.
- Published versions often combine it with VWAP, CPR or pivots; those combinations were not tested.
- Index points are not directly tradable, and 2 points is a rough futures cost.
