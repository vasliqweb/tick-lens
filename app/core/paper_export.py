"""
Excel export of the paper trades: GET /api/paper/export.xlsx

Read-only: it reads data/paper/trades.json and account.json and never changes them.
Sheets:
  Trades   one row per trade (partial exits are their own rows, Parent id links them), every stored field;
           P&L is the stored value, Brokerage / Net P&L use the same per-order rule as the account ledger.
  Events   the event history of every trade (created, filled, modified, closed ...), one row per event.
  Account  the capital ledger exactly as the Trades panel shows it.
Times are India time (IST), written as real Excel date-times.
"""
from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30))

# (column title, trade key); every other stored key is appended after these, in first-seen order
COLUMNS = [
    ("Trade id", "id"), ("Parent id", "parentId"), ("Status", "status"), ("Symbol", "symbol"), ("Kind", "kind"),
    ("Underlying", "under"), ("Side", "side"), ("Lots", "lots"), ("Lot size", "lotSize"), ("Qty", "qty"),
    ("Order type", "entryType"), ("Limit", "limit"), ("Placed (IST)", "createdAt"),
    ("Entry price", "entry"), ("Entry time (IST)", "entryAt"),
    ("Exit price", "exit"), ("Exit time (IST)", "exitAt"), ("Exit reason", "exitReason"),
    ("P&L", "pnl"), ("Stop loss", "sl"), ("Auto SL", "autoSl"), ("Target", "target"), ("Target qty", "targetQty"),
    ("Exit limit", "exitLimit"), ("Exit limit qty", "exitLimitQty"), ("Spot at order", "spot"),
    ("Price source", "src"), ("Entry quote", "entryQuote"), ("Exit quote", "exitQuote"), ("Engine", "engine"), ("Shown on chart", "show"), ("Algorithm", "algorithmVersion"),
]
TIME_KEYS = {"createdAt", "entryAt", "exitAt"}
SKIP = {"events"}                                  # its own sheet


def _dt(x):
    try:
        return datetime.fromtimestamp(float(x), IST).replace(tzinfo=None) if x else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _cell(v):
    if isinstance(v, (dict, list)):
        return json.dumps(v, separators=(", ", ": "))
    return v


def _orders(t: dict) -> int:
    """Executed orders of one trade, the account ledger's rule (core/paper.py account_summary)."""
    if t.get("status") == "closed":
        return 1 if t.get("parentId") else 2
    return 1 if t.get("status") == "open" else 0


def build(trades: list, account: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    brk = float(account.get("brokerage") or 0)
    since = account.get("since") or 0
    known = {k for _, k in COLUMNS}
    extra = []
    for t in trades:
        for k in t:
            if k not in known and k not in SKIP and k not in extra:
                extra.append(k)
    cols = COLUMNS[:19] + [("Brokerage", None), ("Net P&L", None), ("Counts in capital", None)] \
        + COLUMNS[19:] + [(k, k) for k in extra]

    wb = Workbook()
    head = Font(bold=True, color="FFFFFF")
    fill = PatternFill("solid", fgColor="2A2E39")

    def sheet(ws, titles, rows, time_cols=(), money_cols=()):
        ws.append(titles)
        for c in ws[1]:
            c.font, c.fill = head, fill
        for r in rows:
            ws.append(r)
        ws.freeze_panes = "A2"
        for i, title in enumerate(titles, 1):
            letter = get_column_letter(i)
            if title in time_cols:
                for c in ws[letter][1:]:
                    c.number_format = "dd-mmm-yyyy hh:mm:ss"
            elif title in money_cols:
                for c in ws[letter][1:]:
                    c.number_format = "#,##0.00"
            width = max([len(str(title))] + [len(str(c.value)) for c in ws[letter][1:200] if c.value is not None])
            ws.column_dimensions[letter].width = min(max(10, width + 2), 48)
        if rows:
            ws.auto_filter.ref = ws.dimensions

    # ---- Trades
    rows = []
    for t in sorted(trades, key=lambda x: x.get("createdAt") or 0):
        fees = _orders(t) * brk
        pnl = t.get("pnl")
        row = []
        for title, k in cols:
            if title == "Brokerage":
                row.append(round(fees, 2))
            elif title == "Net P&L":
                row.append(round(pnl - fees, 2) if isinstance(pnl, (int, float)) else None)
            elif title == "Counts in capital":
                row.append("yes" if (t.get("createdAt") or 0) >= since else "no (before capital reset)")
            elif k in TIME_KEYS:
                row.append(_dt(t.get(k)))
            else:
                row.append(_cell(t.get(k)))
        rows.append(row)
    ws = wb.active
    ws.title = "Trades"
    times = {"Placed (IST)", "Entry time (IST)", "Exit time (IST)"}
    money = {"Limit", "Entry price", "Exit price", "P&L", "Brokerage", "Net P&L", "Stop loss", "Target", "Exit limit",
             "Spot at order"}
    sheet(ws, [c[0] for c in cols], rows, times, money)

    # ---- Events
    ev_rows = []
    for t in sorted(trades, key=lambda x: x.get("createdAt") or 0):
        for e in t.get("events") or []:
            details = {k: v for k, v in e.items() if k not in ("t", "e")}
            ev_rows.append([t.get("id"), t.get("symbol"), _dt(e.get("t")), e.get("e"),
                            "; ".join(f"{k}={_cell(v)}" for k, v in details.items() if v is not None)])
    sheet(wb.create_sheet("Events"), ["Trade id", "Symbol", "Time (IST)", "Event", "Details"], ev_rows, {"Time (IST)"})

    # ---- Account
    a = account
    acc_rows = [["Starting capital", a.get("capital")],
                ["Ledger since (IST)", _dt(a.get("since")) or "beginning"],
                ["Booked P&L", a.get("booked")], ["Orders", a.get("orders")],
                ["Brokerage per order", a.get("brokerage")], ["Brokerage total", a.get("fees")],
                ["Balance", a.get("balance")], ["Blocked in open / pending", a.get("blocked")],
                ["Available", a.get("available")], ["Trades in file", len(trades)],
                ["Exported at (IST)", datetime.now(IST).replace(tzinfo=None)],
                ["Note", "Simulated paper trades only; nothing was sent to a broker."]]
    ws = wb.create_sheet("Account")
    sheet(ws, ["Item", "Value"], acc_rows)
    for r in (3, 12):
        ws.cell(r, 2).number_format = "dd-mmm-yyyy hh:mm:ss"
    for r in (2, 4, 6, 7, 8, 9, 10):
        ws.cell(r, 2).number_format = "#,##0.00"

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
