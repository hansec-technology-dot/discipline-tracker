"""core.py - SQLite persistence, Kenyan broker/Ziidi message parser and analytics."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

EAT = timezone(timedelta(hours=3))  # Kenya has no DST
DATA_DIR = Path(os.environ.get("TRACKER_DATA_DIR", Path.home() / ".discipline_dashboard"))
DB_PATH = DATA_DIR / "tracker.db"
MILESTONE = 1000
MMF_LABEL = "Ziidi MMF"
BASE_COLORS = {"SCOM": "#1D63ED", "ABSA": "#22C55E", MMF_LABEL: "#FACC15"}
EXTRA_COLORS = ["#8B5CF6", "#F97316", "#14B8A6", "#EC4899", "#06B6D4", "#84CC16", "#EF4444", "#A855F7"]
DEFAULTS = {"mmf_balance": "0", "fee_pct": "0", "tax_pct": "5", "sweep_kes": "200"}
ORDER_COLS = ["ref", "ticker", "side", "shares", "total_kes", "price", "fee", "status",
              "order_ts", "exec_ts", "day", "raw"]


def now() -> datetime:
    return datetime.now(EAT).replace(tzinfo=None)


@contextmanager
def db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS orders(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ref TEXT UNIQUE, ticker TEXT, side TEXT,
            shares REAL, total_kes REAL, price REAL, fee REAL DEFAULT 0, status TEXT,
            order_ts TEXT, exec_ts TEXT, day TEXT, raw TEXT);
        CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS checkins(
            day TEXT, kind TEXT, sweep INTEGER, supper INTEGER, kes REAL, note TEXT, ts TEXT,
            PRIMARY KEY(day, kind));
        CREATE TABLE IF NOT EXISTS dividends(
            id INTEGER PRIMARY KEY AUTOINCREMENT, ticker TEXT, per_share REAL, pay_date TEXT, note TEXT);
        """)
        for k, v in DEFAULTS.items():
            c.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", (k, v))
        c.execute("INSERT OR IGNORE INTO settings VALUES('token', ?)", (secrets.token_urlsafe(18),))


def get_setting(key: str, default: str | None = None) -> str | None:
    with db() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return r["value"] if r else default


def set_setting(key: str, value) -> None:
    with db() as c:
        c.execute("INSERT INTO settings VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, str(value)))


def get_token() -> str:
    return get_setting("token") or ""


def new_token() -> str:
    t = secrets.token_urlsafe(18)
    set_setting("token", t)
    return t


# ----------------------------------------------------------------- colours
def hex_rgba(h: str, a: float) -> str:
    h = h.lstrip("#")
    return f"rgba({int(h[0:2], 16)},{int(h[2:4], 16)},{int(h[4:6], 16)},{a})"


def color_for(label: str, labels: list[str]) -> str:
    if label in BASE_COLORS:
        return BASE_COLORS[label]
    extras = sorted(l for l in labels if l not in BASE_COLORS)
    idx = extras.index(label) if label in extras else 0
    return EXTRA_COLORS[idx % len(EXTRA_COLORS)]


# ----------------------------------------------------------------- parser
_AMT = r"(?:Ksh|KES|Kshs|KSh)\.?\s*"
ORDER_RE = re.compile(
    r"(?P<side>buy|sell)\s+order\s+of\s+(?P<shares>\d[\d,]*\.?\d*)\s+(?P<ticker>[A-Za-z]{2,8})\s+shares?\s+"
    r"(?:valued\s+at|worth|for|at)\s+" + _AMT + r"(?P<kes>\d[\d,]*\.?\d*)", re.I)
REF_RE = re.compile(r"(?i:via|ref(?:erence)?(?:\s*(?:no|number|id)\.?)?)\s*:?\s*(?P<ref>[A-Z0-9]{8,14})\b")
FEE_RE = re.compile(r"(?i)(?:fees?|charges?|commission)\D{0,20}?" + _AMT + r"(\d[\d,]*\.?\d*)")
_STOP = {"KSH", "KES", "NSE", "CDS", "CDSC", "THE", "YOUR", "DEAR", "ZIIDI", "MPESA", "NET", "TAX", "WHT", "SMS",
         "PAID", "FROM", "HAS", "BEEN"}
_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                        "nov", "dec"], 1)}


def _num(s: str) -> float:
    return float(s.replace(",", ""))


def _dt(y, mo, d, h, mi, ap) -> datetime | None:
    try:
        y = int(y) + (2000 if int(y) < 100 else 0)
        if h is None:
            n = now()
            h, mi = n.hour, n.minute
        h, mi = int(h), int(mi)
        if ap:
            h = h % 12 + (12 if ap.lower() == "pm" else 0)
        return datetime(y, int(mo), int(d), h, mi)
    except (ValueError, TypeError):
        return None


def parse_ts(text: str) -> datetime | None:
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})", text)
    if m:
        y, mo, d, h, mi = m.groups()
        return _dt(y, mo, d, h, mi, None)
    tm = r"(?:\s*(?:at|,|@)?\s*(\d{1,2}):(\d{2})\s*([AaPp][Mm])?)?"
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{2,4})" + tm, text)
    if m:
        d, mo, y, h, mi, ap = m.groups()
        return _dt(y, mo, d, h, mi, ap)
    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+([A-Za-z]{3,9})\.?,?\s+(\d{4})" + tm, text)
    if m and m.group(2)[:3].lower() in _MONTHS:
        d, mon, y, h, mi, ap = m.groups()
        return _dt(y, _MONTHS[mon[:3].lower()], d, h, mi, ap)
    return None


def _status(s: str) -> str | None:
    s = s.lower()
    if re.search(r"revers|cancel|fail|reject|unsuccess|refund", s):
        return "REVERSED"
    if "submitted" in s:
        return "PENDING"
    if re.search(r"execut|confirm|success|complet|filled|settled|matched", s):
        return "EXECUTED"
    return None


def _ref(*chunks: str) -> str | None:
    for ch in chunks:
        m = REF_RE.search(ch)
        if m:
            return m.group("ref")
    return None


def parse_messages(text: str) -> list[dict]:
    """Parse one or many pasted messages into normalized order/dividend dicts."""
    text = (text or "").strip()
    if not text:
        return []
    ts = parse_ts(text) or now()
    out: list[dict] = []
    ms = list(ORDER_RE.finditer(text))
    for i, m in enumerate(ms):
        end = ms[i + 1].start() if i + 1 < len(ms) else len(text)
        rest = text[m.end():end]
        seg = re.split(r"\.\s", rest, maxsplit=1)[0]
        prefix = re.split(r"\.\s", text[:m.start()])[-1]
        status = _status(seg) or _status(prefix) or "PENDING"
        shares, kes = _num(m.group("shares")), _num(m.group("kes"))
        side = m.group("side").upper()
        ref = _ref(seg, rest, prefix, text if len(ms) == 1 else "")
        if not ref:
            ref = "NOREF" + hashlib.md5(f"{side}{m.group('ticker')}{shares}{kes}{ts:%Y%m%d}".encode()).hexdigest()[:6].upper()
        fee = FEE_RE.search(rest)
        out.append(dict(kind=side, ticker=m.group("ticker").upper(), shares=shares, total_kes=kes,
                        price=kes / shares if shares else 0.0, status=status, ref=ref, ts=ts,
                        day=ts.strftime("%A"), fee=_num(fee.group(1)) if fee else None, raw=text))
    if not out and re.search(r"dividend", text, re.I):
        a = re.search(_AMT + r"(\d[\d,]*\.?\d*)", text)
        t = re.search(r"(?:from|on|for|of)\s+([A-Z]{3,6})\b", text)
        tk = t.group(1) if t and t.group(1) not in _STOP else next(
            (w for w in re.findall(r"\b[A-Z]{3,6}\b", text) if w not in _STOP), None)
        if a and tk:
            kes = _num(a.group(1))
            ref = _ref(text) or "DIV" + hashlib.md5(f"{tk}{kes}{ts:%Y%m%d}".encode()).hexdigest()[:7].upper()
            out.append(dict(kind="DIVIDEND", ticker=tk, shares=0.0, total_kes=kes, price=0.0, status="EXECUTED",
                            ref=ref, ts=ts, day=ts.strftime("%A"), fee=0.0, raw=text))
    return out


# ----------------------------------------------------------------- orders
def _calc_fee(total: float) -> float:
    return total * float(get_setting("fee_pct", "0") or 0) / 100


def save_parsed(p: dict) -> str:
    iso = p["ts"].isoformat(timespec="seconds")
    trade = p["kind"] in ("BUY", "SELL")
    tag = f"{p['kind']} {p['ticker']} {p['ref']}"
    with db() as c:
        row = c.execute("SELECT * FROM orders WHERE ref=?", (p["ref"],)).fetchone()
        if row is None and trade and p["status"] in ("EXECUTED", "REVERSED"):  # auto-match without ref
            row = c.execute("SELECT * FROM orders WHERE status='PENDING' AND side=? AND ticker=? "
                            "AND ABS(shares-?)<0.000001 AND ABS(total_kes-?)<0.01 ORDER BY order_ts LIMIT 1",
                            (p["kind"], p["ticker"], p["shares"], p["total_kes"])).fetchone()
        if row is None:
            fee = p["fee"] if p["fee"] is not None else (_calc_fee(p["total_kes"]) if trade and p["status"] == "EXECUTED" else 0.0)
            c.execute("INSERT INTO orders(ref,ticker,side,shares,total_kes,price,fee,status,order_ts,exec_ts,day,raw) "
                      "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                      (p["ref"], p["ticker"], p["kind"], p["shares"], p["total_kes"], p["price"], fee, p["status"],
                       iso, iso if p["status"] == "EXECUTED" else None, p["day"], p["raw"]))
            return f"{tag} saved as {p['status']}"
        if row["status"] == p["status"] or (row["status"] == "EXECUTED" and p["status"] == "PENDING"):
            return f"{tag}: already recorded, ignored"
        fee = row["fee"] or (p["fee"] if p["fee"] is not None else _calc_fee(row["total_kes"]))
        c.execute("UPDATE orders SET status=?, exec_ts=?, fee=? WHERE id=?",
                  (p["status"], iso if p["status"] == "EXECUTED" else row["exec_ts"],
                   fee if p["status"] == "EXECUTED" else row["fee"], row["id"]))
        return f"{row['ref']}: {row['status']} -> {p['status']} (auto-matched)"


def set_status(ref: str, status: str) -> None:
    with db() as c:
        r = c.execute("SELECT * FROM orders WHERE ref=?", (ref,)).fetchone()
        if not r:
            return
        fee = r["fee"] or (_calc_fee(r["total_kes"]) if status == "EXECUTED" else 0.0)
        c.execute("UPDATE orders SET status=?, exec_ts=?, fee=? WHERE ref=?",
                  (status, now().isoformat(timespec="seconds") if status == "EXECUTED" else r["exec_ts"], fee, ref))


def delete_order(ref: str) -> None:
    with db() as c:
        c.execute("DELETE FROM orders WHERE ref=?", (ref,))


def orders_df() -> pd.DataFrame:
    with db() as c:
        rows = [dict(r) for r in c.execute("SELECT * FROM orders")]
    df = pd.DataFrame(rows, columns=["id"] + ORDER_COLS)
    for col in ("order_ts", "exec_ts"):
        df[col] = pd.to_datetime(df[col])
    for col in ("shares", "total_kes", "price", "fee"):
        df[col] = pd.to_numeric(df[col]).fillna(0.0)
    df["ts"] = df["exec_ts"].fillna(df["order_ts"])
    return df.sort_values("ts", ascending=False).reset_index(drop=True)


def positions(o: pd.DataFrame) -> pd.DataFrame:
    ex = o[(o.status == "EXECUTED") & o.side.isin(["BUY", "SELL"])]
    rows = []
    for t, g in ex.groupby("ticker"):
        b, s = g[g.side == "BUY"], g[g.side == "SELL"]
        bs = b.shares.sum()
        divs = o[(o.ticker == t) & (o.side == "DIVIDEND") & (o.status == "EXECUTED")].total_kes.sum()
        rows.append(dict(ticker=t, shares=bs - s.shares.sum(), spent=b.total_kes.sum() - s.total_kes.sum(),
                         avg_price=b.total_kes.sum() / bs if bs else 0.0, fees=g.fee.sum(), dividends=divs))
    return pd.DataFrame(rows, columns=["ticker", "shares", "spent", "avg_price", "fees", "dividends"])


# ----------------------------------------------------------------- dividends
def add_dividend(ticker: str, per_share: float, pay_date, note: str = "") -> None:
    with db() as c:
        c.execute("INSERT INTO dividends(ticker,per_share,pay_date,note) VALUES(?,?,?,?)",
                  (ticker.upper().strip(), per_share, str(pay_date), note))


def delete_dividend(div_id: int) -> None:
    with db() as c:
        c.execute("DELETE FROM dividends WHERE id=?", (div_id,))


def dividend_schedule(pos: pd.DataFrame, ticker: str | None = None) -> pd.DataFrame:
    with db() as c:
        d = pd.DataFrame([dict(r) for r in c.execute("SELECT * FROM dividends ORDER BY pay_date")],
                         columns=["id", "ticker", "per_share", "pay_date", "note"])
    if ticker:
        d = d[d.ticker == ticker]
    tax = float(get_setting("tax_pct", "5") or 5)
    d = d.copy()
    d["shares"] = d.ticker.map(dict(zip(pos.ticker, pos.shares))).fillna(0.0)
    d["gross"] = d.per_share * d.shares
    d["tax"] = d.gross * tax / 100
    d["net"] = d.gross - d.tax
    return d


# ----------------------------------------------------------------- rollups
def _bucket(wd: int) -> str:
    return "Monday lock" if wd == 0 else ("Mid-week top-up" if wd in (1, 2, 3) else "Other")


def rollup(o: pd.DataFrame, period: str, ticker: str | None = None) -> pd.DataFrame:
    ex = o[(o.status == "EXECUTED") & (o.side == "BUY")]
    if ticker:
        ex = ex[ex.ticker == ticker]
    if ex.empty:
        return pd.DataFrame(columns=["period", "bucket", "kes", "shares"])
    t = ex.ts
    key = {"Day": t.dt.strftime("%Y-%m-%d"),
           "Week": (t.dt.normalize() - pd.to_timedelta(t.dt.weekday, unit="D")).dt.strftime("wk %Y-%m-%d"),
           "Month": t.dt.strftime("%Y-%m"), "Year": t.dt.strftime("%Y")}[period]
    return pd.DataFrame({"period": key, "bucket": t.dt.weekday.map(_bucket),
                         "kes": ex.total_kes, "shares": ex.shares}).sort_values("period")


def horizon_summary(o: pd.DataFrame, ticker: str | None = None) -> pd.DataFrame:
    ex = o[(o.status == "EXECUTED") & (o.side == "BUY")]
    if ticker:
        ex = ex[ex.ticker == ticker]
    n = now()
    wk = n.date() - timedelta(days=n.weekday())
    d = ex.ts.dt.date
    masks = {"Today": d == n.date(), "This week": d >= wk,
             "This month": (ex.ts.dt.year == n.year) & (ex.ts.dt.month == n.month), "This year": ex.ts.dt.year == n.year}
    return pd.DataFrame([{"Horizon": k, "Buys": int(m.sum()), "KES": ex.total_kes[m].sum(),
                          "Shares": ex.shares[m].sum()} for k, m in masks.items()])


# ----------------------------------------------------------------- discipline
def get_daily(day=None) -> dict:
    day = (day or now().date()).isoformat()
    with db() as c:
        r = c.execute("SELECT * FROM checkins WHERE day=? AND kind='DAILY'", (day,)).fetchone()
    return dict(r) if r else {"day": day, "sweep": 0, "supper": 0, "kes": None, "note": ""}


def record_daily(sweep: bool, supper: bool, kes: float | None = None, note: str = "") -> None:
    with db() as c:
        c.execute("INSERT INTO checkins VALUES(?,?,?,?,?,?,?) ON CONFLICT(day,kind) DO UPDATE SET "
                  "sweep=excluded.sweep, supper=excluded.supper, kes=excluded.kes, note=excluded.note, ts=excluded.ts",
                  (now().date().isoformat(), "DAILY", int(sweep), int(supper), kes, note,
                   now().isoformat(timespec="seconds")))


def record_monday(kes: float | None = None, note: str = "") -> None:
    mon = (now().date() - timedelta(days=now().weekday())).isoformat()
    with db() as c:
        c.execute("INSERT INTO checkins VALUES(?,?,?,?,?,?,?) ON CONFLICT(day,kind) DO UPDATE SET "
                  "kes=excluded.kes, note=excluded.note, ts=excluded.ts",
                  (mon, "MONDAY", 1, 1, kes, note, now().isoformat(timespec="seconds")))


def monday_state() -> dict:
    n = now()
    mon = (n.date() - timedelta(days=n.weekday())).isoformat()
    with db() as c:
        done = c.execute("SELECT 1 FROM checkins WHERE day=? AND kind='MONDAY'", (mon,)).fetchone()
    if done:
        st = "DONE"
    elif n.weekday() == 0:
        st = "DUE" if n.hour >= 10 else "UPCOMING"
    else:
        st = "MISSED"
    return {"state": st, "week_start": mon}


def _done_days() -> set[str]:
    with db() as c:
        return {r["day"] for r in c.execute("SELECT day FROM checkins WHERE kind='DAILY' AND sweep=1 AND supper=1")}


def streak() -> int:
    days, d, n = _done_days(), now().date(), 0
    if d.isoformat() not in days:
        d -= timedelta(days=1)
    while d.isoformat() in days:
        n += 1
        d -= timedelta(days=1)
    return n


def last_days(n: int = 14) -> list[tuple[str, bool]]:
    days, today = _done_days(), now().date()
    return [((today - timedelta(days=i)).strftime("%a %d"), (today - timedelta(days=i)).isoformat() in days)
            for i in range(n - 1, -1, -1)]


# ----------------------------------------------------------------- reports
def summary_text(pos: pd.DataFrame, mmf: float, sched: pd.DataFrame, selected: str | None = None) -> str:
    rows = pos if selected in (None, MMF_LABEL) else pos[pos.ticker == selected]
    title = "ALL PORTFOLIO" if selected is None else selected.upper()
    L = [f"{title} SUMMARY - {now():%a %d %b %Y %H:%M}"]
    for r in rows.itertuples():
        L.append(f"{r.ticker}: {r.shares:,.0f}/{MILESTONE:,} shares ({r.shares / MILESTONE:.1%}) | "
                 f"spent KES {r.spent:,.2f} | avg KES {r.avg_price:,.2f} | fees KES {r.fees:,.2f}")
    if selected in (None, MMF_LABEL):
        L.append(f"{MMF_LABEL} buffer: KES {mmf:,.2f}")
        L.append(f"Total invested: KES {pos.spent.sum():,.2f} | Total shares: {pos.shares.sum():,.0f}")
    if not sched.empty:
        L.append(f"Dividends (net of {get_setting('tax_pct', '5')}% tax):")
        L += [f"  {r.pay_date} {r.ticker}: KES {r.net:,.2f}" for r in sched.itertuples()]
        L.append(f"  Projected net total: KES {sched.net.sum():,.2f}")
    return "\n".join(L)
