"""core.py - SQLite persistence, Kenyan broker/Ziidi message parser and analytics."""
from __future__ import annotations

import hashlib
import json
import sys
import threading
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
        before = conn.total_changes
        yield conn
        conn.commit()
        if conn.total_changes != before:
            _schedule_push()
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
    r"\b(?P<side>buy|bought|sell|sold|purchased?|sale)\b(?:\s+order)?(?:\s+(?:of|for))?\s+"
    r"(?P<shares>\d[\d,]*\.?\d*)\s+(?:(?:of|for)\s+)?(?P<ticker>[A-Za-z]{2,8})\s+shares?\s+"
    r"(?:valued\s+at|worth|for|at)\s+" + _AMT + r"(?P<kes>\d[\d,]*\.?\d*)", re.I)
# "via UKRDW3SYTM", "via transaction code UKUDW47784", "via txn code X", "via code X", "Ref: X", "reference no. X"
REF_RE = re.compile(
    r"\b(?i:via|ref(?:erence)?|txn|transaction|trans)(?:\s+(?i:transaction|txn|trans))?"
    r"(?:\s+(?i:code|id|ref(?:erence)?|no\.?|number))?\s*[:#]?\s*(?P<ref>[A-Z0-9]{8,14})\b")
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
        word = m.group("side").lower()
        # keyword after the match, else before it ("You have successfully bought ..."), else tense of the verb
        status = _status(seg) or _status(prefix) or ("EXECUTED" if word in ("bought", "sold", "purchased") else "PENDING")
        shares, kes = _num(m.group("shares")), _num(m.group("kes"))
        side = "BUY" if word.startswith(("buy", "bought", "purch")) else "SELL"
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
                         avg_price=(b[b.total_kes > 0].total_kes.sum() / b[b.total_kes > 0].shares.sum()) if b[b.total_kes > 0].shares.sum() else 0.0, fees=g.fee.sum(), dividends=divs))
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
    ex = ex[~ex.ref.str.startswith("OPEN-")]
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
    ex = ex[~ex.ref.str.startswith("OPEN-")]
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
def summary_text(pos: pd.DataFrame, mmf: float, sched: pd.DataFrame, selected: str | None = None,
                 funds: dict | None = None) -> str:
    rows = pos if selected in (None, MMF_LABEL) else pos[pos.ticker == selected]
    title = "ALL PORTFOLIO" if selected is None else selected.upper()
    L = [f"{title} SUMMARY - {now():%a %d %b %Y %H:%M}"]
    for r in rows.itertuples():
        L.append(f"{r.ticker}: {r.shares:,.0f}/{MILESTONE:,} shares ({r.shares / MILESTONE:.1%}) | "
                 f"spent KES {r.spent:,.2f} | avg KES {r.avg_price:,.2f} | fees KES {r.fees:,.2f}")
    if selected in (None, MMF_LABEL):
        for n_, b_ in (funds or {MMF_LABEL: mmf}).items():
            L.append(f"{n_}: KES {b_:,.2f}")
        L.append(f"Total invested: KES {pos.spent.sum():,.2f} | Total shares: {pos.shares.sum():,.0f}")
    if not sched.empty:
        L.append(f"Dividends (net of {get_setting('tax_pct', '5')}% tax):")
        L += [f"  {r.pay_date} {r.ticker}: KES {r.net:,.2f}" for r in sched.itertuples()]
        L.append(f"  Projected net total: KES {sched.net.sum():,.2f}")
    return "\n".join(L)


# ================================================== programs: holdings + cash funds
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}$")
_MMF_NAMES = {"MMF", "ZIIDI", "ZIIDI MMF"}


def get_funds() -> dict:
    """Cash-type programs (balance in KES). 'Ziidi MMF' is always present."""
    try:
        extra = json.loads(get_setting("funds_json", "{}") or "{}")
    except ValueError:
        extra = {}
    funds = {MMF_LABEL: float(get_setting("mmf_balance", "0") or 0)}
    funds.update({k: float(v) for k, v in extra.items()})
    return funds


def set_fund(name: str, balance: float) -> str:
    n, b = name.strip(), round(float(balance), 2)
    if not n or len(n) > 24:
        raise ValueError("Give the fund a name (max 24 characters).")
    if b < 0:
        raise ValueError("Balance cannot be negative.")
    if n.upper() in _MMF_NAMES:
        set_setting("mmf_balance", b)
        return f"{MMF_LABEL} balance set to KES {b:,.2f}."
    try:
        extra = json.loads(get_setting("funds_json", "{}") or "{}")
    except ValueError:
        extra = {}
    extra[n] = b
    set_setting("funds_json", json.dumps(extra))
    return f"{n} balance set to KES {b:,.2f}."


def delete_fund(name: str) -> None:
    try:
        extra = json.loads(get_setting("funds_json", "{}") or "{}")
    except ValueError:
        extra = {}
    extra.pop(name, None)
    set_setting("funds_json", json.dumps(extra))


def set_holding(ticker: str, shares: float, cost: float = 0.0) -> str:
    """Set the exact CURRENT confirmed share count for a stock (new or existing) without touching history.
    The difference is stored as one EXECUTED 'OPEN-xxxxxx' order (BUY if adding, SELL if reducing).
    `cost` = KES paid for the shares being added (feeds invested / average price / donut)."""
    t = ticker.upper().strip()
    if not TICKER_RE.match(t):
        raise ValueError(f"'{ticker}' is not a valid ticker (2-10 letters/digits, e.g. SCOM).")
    if shares < 0:
        raise ValueError("Share count cannot be negative.")
    pos = positions(orders_df())
    cur = float(pos.loc[pos.ticker == t, "shares"].sum())
    delta = round(float(shares) - cur, 6)
    if abs(delta) < 1e-9:
        return f"{t}: already {cur:,.6g} shares, no change."
    side, qty = ("BUY", delta) if delta > 0 else ("SELL", -delta)
    total = float(cost) if side == "BUY" else 0.0
    ts = now()
    with db() as c:
        c.execute("INSERT INTO orders(ref,ticker,side,shares,total_kes,price,fee,status,order_ts,exec_ts,day,raw) "
                  "VALUES(?,?,?,?,?,?,0,'EXECUTED',?,?,?,?)",
                  (f"OPEN-{secrets.token_hex(3).upper()}", t, side, qty, total, total / qty if total else 0.0,
                   ts.isoformat(timespec="seconds"), ts.isoformat(timespec="seconds"), ts.strftime("%A"),
                   f"Quick Set {cur:g} -> {shares:g}"))
    return f"{t}: {cur:,.6g} -> {float(shares):,.6g} shares" + (f" (cost KES {total:,.2f})." if total else ".")


# ================================================== backup / restore / permanent storage
BACKUP_TABLES = ["settings", "checkins", "orders", "dividends"]
BACKUP_APP = "command-center"
REMOTE_FILE = "tracker_backup.json"
_remote = {"at": None, "ok": None, "msg": "no sync yet"}
_timer = None
_tlock = threading.Lock()


def db_is_empty() -> bool:
    with db() as c:
        if any(c.execute(f"SELECT 1 FROM {t} LIMIT 1").fetchone() for t in ("orders", "checkins", "dividends")):
            return False
    return not any(v > 0 for v in get_funds().values())


def export_backup() -> dict:
    with db() as c:
        tabs = {t: [dict(r) for r in c.execute(f"SELECT * FROM {t}")] for t in BACKUP_TABLES}
    return {"app": BACKUP_APP, "schema": 1, "exported_at": now().strftime("%Y-%m-%d %H:%M:%S"), "tables": tabs}


def backup_json() -> str:
    return json.dumps(export_backup(), indent=1, default=str)


def backup_filename() -> str:
    return f"command_center_backup_{now():%Y%m%d_%H%M}.json"


def _load_backup(raw):
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
    except ValueError:
        return None, "That file is not valid JSON."
    if not isinstance(data, dict) or data.get("app") != BACKUP_APP or not isinstance(data.get("tables"), dict):
        return None, "That is not a Command Center backup file."
    tabs = {t: data["tables"][t] for t in BACKUP_TABLES if t in data["tables"]}
    if not tabs or any(not isinstance(v, list) or any(not isinstance(r, dict) for r in v) for v in tabs.values()):
        return None, "The backup has no readable tables."
    return {"exported_at": data.get("exported_at", "unknown"), "tables": tabs}, None


def inspect_backup(raw) -> dict:
    data, err = _load_backup(raw)
    if err:
        return {"ok": False, "error": err}
    return {"ok": True, "exported_at": data["exported_at"], "counts": {t: len(v) for t, v in data["tables"].items()}}


def restore_backup(raw, mode: str = "replace", push: bool = True) -> dict:
    """replace: tables in the file are wiped and reloaded. merge: rows added/updated by key.
    All-or-nothing: any bad row rolls everything back."""
    data, err = _load_backup(raw)
    if err:
        return {"ok": False, "error": err}
    init_db()
    c = sqlite3.connect(DB_PATH, timeout=10)
    counts = {}
    try:
        for t, rows in data["tables"].items():
            cols = [r[1] for r in c.execute(f"PRAGMA table_info({t})")]
            if mode == "replace":
                c.execute(f"DELETE FROM {t}")
            n = 0
            for r in rows:
                row = {k: v for k, v in r.items() if k in cols}
                if mode == "merge":
                    row.pop("id", None)
                    if t == "dividends" and c.execute(
                            "SELECT 1 FROM dividends WHERE ticker=? AND per_share=? AND pay_date=? AND COALESCE(note,'')=?",
                            (row.get("ticker"), row.get("per_share"), row.get("pay_date"), row.get("note") or "")).fetchone():
                        continue
                if not row:
                    continue
                c.execute(f"INSERT OR REPLACE INTO {t}({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
                n += 1
            counts[t] = n
        c.commit()
    except (sqlite3.Error, TypeError, ValueError) as e:
        c.rollback()
        return {"ok": False, "error": f"Restore failed and nothing was changed: {e}"}
    finally:
        c.close()
    init_db()
    if push:
        _schedule_push()
    return {"ok": True, "counts": counts, "exported_at": data["exported_at"]}


# ---- permanent storage: private GitHub Gist (token + gist id come from Streamlit secrets)
def remote_enabled() -> bool:
    return bool(os.environ.get("GITHUB_TOKEN") and os.environ.get("GIST_ID"))


def _api(method: str, url: str, body: dict | None = None) -> dict:
    import urllib.request
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, method=method,
                                 headers={"Authorization": f"Bearer {os.environ['GITHUB_TOKEN']}",
                                          "Accept": "application/vnd.github+json", "User-Agent": "command-center",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read().decode())


def _gist_url() -> str:
    return f"{os.environ.get('GITHUB_API', 'https://api.github.com')}/gists/{os.environ['GIST_ID']}"


def remote_push() -> tuple[bool, str]:
    if not remote_enabled():
        return False, "not configured"
    if db_is_empty():  # never overwrite a good remote copy with an empty database
        _remote.update(ok=None, msg="skipped: local data is empty")
        return False, _remote["msg"]
    try:
        _api("PATCH", _gist_url(), {"files": {REMOTE_FILE: {"content": backup_json()}}})
        _remote.update(at=now().strftime("%H:%M:%S"), ok=True, msg="saved")
    except Exception as e:  # noqa: BLE001
        _remote.update(ok=False, msg=f"{type(e).__name__}: {e}")
    return bool(_remote["ok"]), _remote["msg"]


def remote_pull() -> tuple[bool, str, str]:
    if not remote_enabled():
        return False, "not configured", ""
    try:
        g = _api("GET", _gist_url())
        f = (g.get("files") or {}).get(REMOTE_FILE)
        if not f:
            return False, f"Gist has no file named {REMOTE_FILE}", ""
        content = f.get("content", "")
        if f.get("truncated"):
            import urllib.request
            content = urllib.request.urlopen(f["raw_url"], timeout=15).read().decode()
        return True, "ok", content
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}", ""


def _schedule_push() -> None:
    global _timer
    if not remote_enabled():
        return
    with _tlock:
        if _timer:
            _timer.cancel()
        _timer = threading.Timer(3.0, remote_push)
        _timer.daemon = True
        _timer.start()


def bootstrap() -> str:
    """Run once per process: create the DB and, on a fresh/wiped container, pull the saved data back."""
    init_db()
    if db_is_empty() and remote_enabled():
        ok, msg, raw = remote_pull()
        if ok and raw.strip() not in ("", "{}"):
            res = restore_backup(raw, "replace", push=False)
            return "restored from permanent storage" if res["ok"] else f"restore failed: {res['error']}"
        return "permanent storage reachable, nothing saved yet" if ok else f"permanent storage error: {msg}"
    return "ready"


def storage_status() -> dict:
    forced = os.environ.get("DT_STORAGE", "").strip().lower()
    cloud = (os.getcwd().startswith("/mount/src") or os.path.exists("/mount/src") or os.environ.get("HOME") == "/home/adminuser"
             or any(k in os.environ for k in ("DYNO", "RENDER", "K_SERVICE", "SPACE_ID", "RAILWAY_ENVIRONMENT", "FLY_APP_NAME")))
    desktop = bool(getattr(sys, "frozen", False)) or os.name == "nt"
    eph = forced == "ephemeral" if forced in ("local", "ephemeral") else cloud and not desktop
    return {"ephemeral": bool(eph), "remote": remote_enabled(), "remote_status": dict(_remote), "path": str(DB_PATH)}
