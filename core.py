"""core.py - local storage + business logic (v2).

Everything lives in one SQLite file in your home folder
(override with the DT_DATA_DIR environment variable). No network access.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import sys
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

import pandas as pd

DATA_DIR = Path(os.environ.get("DT_DATA_DIR", Path.home() / "DisciplineTracker"))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "tracker.db"
TS = "%Y-%m-%d %H:%M:%S"
SKIP_PHRASE = "I AM SKIPPING THIS WEEK"

DEFAULTS = {
    "sweep_amount": "200",
    "supper_cutoff": "19:30",
    "rules": json.dumps(["No impulse purchases", "No snacking after supper", "Phone down at bedtime"]),
    "target_shares": "1000",
    "milestones": "100,250,500,750,1000",
    "tickers": "SCOM,ABSA",
    "reminder_enabled": "1",
    "reminder_time": "20:00",
    "reminder_repeat_min": "30",
    "reminder_until": "22:30",
    "lock_enabled": "1",
    "lock_time": "10:00",
    "bind_host": "0.0.0.0",
    "port": "8765",
    "mmf_buffer": "0",
    "last_backup_at": "",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS daily_log (
    day TEXT PRIMARY KEY,
    sweep_done INTEGER NOT NULL DEFAULT 0,
    sweep_amount REAL NOT NULL DEFAULT 0,
    supper_ok INTEGER NOT NULL DEFAULT 0,
    supper_time TEXT,
    rules_json TEXT NOT NULL DEFAULT '{}',
    note TEXT DEFAULT '',
    source TEXT DEFAULT 'app',
    updated_at TEXT
);
CREATE TABLE IF NOT EXISTS transactions (            -- v1 table, kept only for migration
    id INTEGER PRIMARY KEY AUTOINCREMENT, day TEXT NOT NULL, ticker TEXT NOT NULL,
    side TEXT NOT NULL, shares INTEGER NOT NULL, price REAL NOT NULL DEFAULT 0,
    fee REAL NOT NULL DEFAULT 0, note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS orders (
    ref TEXT PRIMARY KEY,
    ticker TEXT NOT NULL,
    side TEXT NOT NULL CHECK (side IN ('BUY','SELL','BONUS')),
    shares REAL NOT NULL,
    value REAL NOT NULL DEFAULT 0,
    price REAL NOT NULL DEFAULT 0,
    fee REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL CHECK (status IN ('PENDING','EXECUTED')),
    submitted_at TEXT NOT NULL,
    weekday TEXT,
    executed_at TEXT,
    exec_shares REAL,
    exec_value REAL,
    raw_submit TEXT,
    raw_exec TEXT,
    note TEXT DEFAULT '',
    source TEXT DEFAULT 'app'                         -- app | phone | manual | legacy
);
CREATE TABLE IF NOT EXISTS week_skips (week TEXT PRIMARY KEY, at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS dividends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    day TEXT NOT NULL,
    ticker TEXT NOT NULL,
    amount REAL NOT NULL,
    shares_held INTEGER,
    note TEXT DEFAULT ''
);
"""

EXPORTS = {"daily_log": "day", "orders": "submitted_at", "dividends": "day"}


# ---------------------------------------------------------------- db helpers
def _connect() -> sqlite3.Connection:
    c = sqlite3.connect(DB_PATH, timeout=15)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA journal_mode=WAL")
    return c


def query(sql: str, params: tuple = ()) -> list[dict]:
    c = _connect()
    try:
        return [dict(r) for r in c.execute(sql, params).fetchall()]
    finally:
        c.close()


def execute(sql: str, params: tuple = ()) -> int:
    c = _connect()
    try:
        cur = c.execute(sql, params)
        c.commit()
        return cur.lastrowid
    finally:
        c.close()


def init_db() -> None:
    c = _connect()
    try:
        c.executescript(SCHEMA)
        for k, v in DEFAULTS.items():
            c.execute("INSERT OR IGNORE INTO settings VALUES (?,?)", (k, v))
        c.execute("INSERT OR IGNORE INTO settings VALUES ('token', ?)", (secrets.token_urlsafe(18),))
        # one-time migration of v1 transactions into orders (as EXECUTED, source=legacy)
        if not c.execute("SELECT 1 FROM settings WHERE key='migrated_v2'").fetchone():
            for r in c.execute("SELECT * FROM transactions").fetchall():
                ts = f"{r['day']} 00:00:00"
                try:
                    wd = date.fromisoformat(r["day"]).strftime("%A")
                except ValueError:
                    wd = None
                c.execute(
                    """INSERT OR IGNORE INTO orders(ref,ticker,side,shares,value,price,fee,status,
                       submitted_at,weekday,executed_at,note,source)
                       VALUES (?,?,?,?,?,?,?,'EXECUTED',?,?,?,?, 'legacy')""",
                    (f"LEGACY-{r['id']}", r["ticker"], r["side"], r["shares"], r["shares"] * r["price"],
                     r["price"], r["fee"], ts, wd, ts, r["note"]))
            c.execute("INSERT INTO settings VALUES ('migrated_v2','1')")
        c.commit()
    finally:
        c.close()


# ------------------------------------------------------------------ settings
def get_setting(key: str) -> str:
    rows = query("SELECT value FROM settings WHERE key=?", (key,))
    return rows[0]["value"] if rows else DEFAULTS.get(key, "")


def set_setting(key: str, value) -> None:
    execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, str(value)))


def rules() -> list[str]:
    try:
        return list(json.loads(get_setting("rules")))
    except ValueError:
        return []


def tickers() -> list[str]:
    return [t.strip().upper() for t in get_setting("tickers").split(",") if t.strip()]


def milestones() -> list[int]:
    return sorted({int(x) for x in get_setting("milestones").replace(" ", "").split(",") if x.isdigit()})


def fmt_shares(x: float) -> str:
    return f"{float(x):,.6f}".rstrip("0").rstrip(".")


def fmt_duration(seconds) -> str:
    if seconds is None or pd.isna(seconds):
        return "-"
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


# ------------------------------------------------------------- daily logging
def get_log(day: str) -> dict | None:
    rows = query("SELECT * FROM daily_log WHERE day=?", (day,))
    return rows[0] if rows else None


def save_log(day: str, sweep_done=None, sweep_amount=None, supper_ok=None,
             supper_time=None, rule_status: dict | None = None, note=None,
             source: str = "app") -> None:
    """Upsert a day. Any argument left as None keeps the existing value."""
    cur = get_log(day) or {}
    rs = json.loads(cur.get("rules_json") or "{}")
    if rule_status:
        rs.update({k: bool(v) for k, v in rule_status.items()})
    sd = cur.get("sweep_done", 0) if sweep_done is None else int(bool(sweep_done))
    sa = cur.get("sweep_amount", 0.0) if sweep_amount is None else float(sweep_amount)
    if sd and not sa:
        sa = float(get_setting("sweep_amount"))
    if not sd:
        sa = 0.0
    so = cur.get("supper_ok", 0) if supper_ok is None else int(bool(supper_ok))
    st_ = cur.get("supper_time") if supper_time is None else supper_time
    nt = cur.get("note", "") if note is None else note
    execute(
        """INSERT INTO daily_log(day,sweep_done,sweep_amount,supper_ok,supper_time,
                                 rules_json,note,source,updated_at)
           VALUES (?,?,?,?,?,?,?,?,datetime('now','localtime'))
           ON CONFLICT(day) DO UPDATE SET
             sweep_done=excluded.sweep_done, sweep_amount=excluded.sweep_amount,
             supper_ok=excluded.supper_ok, supper_time=excluded.supper_time,
             rules_json=excluded.rules_json, note=excluded.note,
             source=excluded.source, updated_at=excluded.updated_at""",
        (day, sd, sa, so, st_, json.dumps(rs), nt, source))


def is_compliant(row: dict | None) -> bool:
    if not row:
        return False
    rs = json.loads(row.get("rules_json") or "{}")
    return bool(row["sweep_done"]) and bool(row["supper_ok"]) and all(rs.get(r) for r in rules())


def missing_items(row: dict | None) -> list[str]:
    if not row:
        return ["sweep", "supper"] + rules()
    rs = json.loads(row.get("rules_json") or "{}")
    out = []
    if not row["sweep_done"]:
        out.append("sweep")
    if not row["supper_ok"]:
        out.append("supper")
    return out + [r for r in rules() if not rs.get(r)]


def checked_in(day: str | None = None) -> bool:
    """A check-in exists for the day (even a failed one counts)."""
    return get_log(day or date.today().isoformat()) is not None


def streaks() -> tuple[int, int]:
    """(current, longest). A still-pending today does not break the streak."""
    rows = {r["day"]: r for r in query("SELECT * FROM daily_log")}

    def ok(d: date) -> bool:
        return is_compliant(rows.get(d.isoformat()))

    d = date.today()
    if not ok(d):
        d -= timedelta(days=1)
    current = 0
    while ok(d):
        current += 1
        d -= timedelta(days=1)
    good = sorted(date.fromisoformat(k) for k in rows if ok(date.fromisoformat(k)))
    longest = run = 0
    prev = None
    for x in good:
        run = run + 1 if prev and (x - prev).days == 1 else 1
        longest = max(longest, run)
        prev = x
    return current, longest


def total_swept() -> float:
    return float(query("SELECT COALESCE(SUM(sweep_amount),0) AS s FROM daily_log")[0]["s"])


def log_df() -> pd.DataFrame:
    rows = query("SELECT * FROM daily_log ORDER BY day DESC")
    rl = rules()
    for r in rows:
        rs = json.loads(r["rules_json"] or "{}")
        r["rules_kept"] = sum(bool(rs.get(x)) for x in rl)
        r["rules_total"] = len(rl)
        r["compliant"] = is_compliant(r)
    return pd.DataFrame(rows)


# --------------------------------------------------- order / M-PESA message parser
_NUM = r"\d[\d,]*(?:\.\d+)?"
_CUR = r"(?:ksh|kshs|kes)\.?"


def _f(s: str) -> float:
    return float(s.replace(",", ""))


def parse_order_message(text: str) -> dict:
    """Parse a Ziidi / M-PESA share order or confirmation message.

    Known format (submitted / PENDING):
      Your buy order of 27.000000 SCOM shares valued at Ksh 810.00 via UKRDW3SYTM
      has been submitted. Kindly wait for a confirmation message.
    Also accepted: "74.00 of SCOM shares valued at Ksh 2453.10 via transaction code UKUDW47784"
    (optional "of", optional "transaction code"). Executed messages are recognised by keywords
    (executed / confirmed / completed / filled / bought / sold / "successfully") plus the same
    share, ticker, value and reference fields, so wording can vary a little. Returns {"ok": bool, "error": str|None, ...fields}.
    """
    out: dict = {"ok": False, "error": None, "warnings": []}
    t = " ".join((text or "").split())
    if not t:
        out["error"] = "Nothing to parse. Paste the full message."
        return out
    low = t.lower()

    if re.search(r"\b(sell|sold)\b", low):
        side = "SELL"
    elif re.search(r"\b(buy|bought|purchase|purchased)\b", low):
        side = "BUY"
    else:
        out["error"] = "Could not tell if this is a BUY or SELL order."
        return out

    m = re.search(rf"({_NUM})\s+(?:(?i:of)\s+)?([A-Z][A-Z0-9]{{1,9}})\s+(?i:shares?)\b", t)
    if not m:
        out["error"] = "Could not find '<number> [of] <TICKER> shares' in the message."
        return out
    shares, ticker = _f(m.group(1)), m.group(2)
    if shares <= 0:
        out["error"] = "Share count must be above zero."
        return out

    per = re.search(rf"{_CUR}\s*({_NUM})\s*(?:per share|/share|each|per unit)", t, re.I)
    val = re.search(rf"(?:valued at|worth|total(?: value| cost| amount)?(?: of)?|amount(?: of)?|for)\s*{_CUR}\s*({_NUM})", t, re.I)
    any_amt = [x for x in re.finditer(rf"{_CUR}\s*({_NUM})", t, re.I)]
    price = None
    if val:
        value = _f(val.group(1))
    elif any_amt and not (per and len(any_amt) == 1):
        value = _f(any_amt[0].group(1))
    elif per:
        value = _f(per.group(1)) * shares
    else:
        out["error"] = "Could not find the KES value (e.g. 'Ksh 810.00')."
        return out
    price = _f(per.group(1)) if per else value / shares

    ref = None
    r = re.search(r"\bvia\s+(?:(?i:transaction|txn)(?:\s+(?i:code|id|ref(?:erence)?|no\.?|number))?\s*[:#]?\s*)?"
                  r"([A-Z0-9]{8,14})\b", t) or re.search(
        r"(?i:ref(?:erence)?|transaction(?: id| ref| code)?|order(?: id| no\.?| number)?)[:\s#]*([A-Z0-9]{8,14})\b", t)
    if r:
        ref = r.group(1)
    else:
        for c in re.findall(r"\b[A-Z0-9]{9,12}\b", t):
            if re.search(r"\d", c) and re.search(r"[A-Z]", c):
                ref = c
                break
    if not ref:
        ref = f"NOREF-{datetime.now():%Y%m%d%H%M%S}-{ticker}"
        out["warnings"].append("No transaction reference found; generated a temporary one.")

    if re.search(r"\b(executed|confirmed|completed|filled|bought|sold)\b", low):
        status = "EXECUTED"          # e.g. "You have successfully bought 74.00 of SCOM shares ..."
    elif re.search(r"submitted|wait for a confirmation|awaiting|pending", low):
        status = "PENDING"
    elif re.search(r"\bsuccessful(?:ly)?\b", low):
        status = "EXECUTED"          # "successfully" alone counts only when nothing says "submitted"
    else:
        out["error"] = "Could not tell if the order is submitted (pending) or executed."
        return out

    out.update(ok=True, side=side, shares=shares, ticker=ticker, value=round(value, 2),
               price=round(price, 4), ref=ref, status=status)
    return out


def get_order(ref: str) -> dict | None:
    rows = query("SELECT * FROM orders WHERE ref=?", (ref,))
    return rows[0] if rows else None


def record_order_message(text: str, when: datetime | None = None, source: str = "app") -> dict:
    """Parse and store a message. `when` = timestamp of the message (default: now).

    PENDING  -> new pending order (submission timestamp + weekday recorded)
    EXECUTED -> matched by reference (else by ticker+shares) and confirmed; the
                submit-to-execute duration is derived from the two timestamps.
    Returns the parse dict plus action (submitted | executed | duplicate | executed_new)
    and the stored order.
    """
    p = parse_order_message(text)
    if not p["ok"]:
        return p
    now = (when or datetime.now()).replace(microsecond=0)
    ts = now.strftime(TS)
    ref = p["ref"]
    existing = get_order(ref)

    if p["status"] == "PENDING":
        if existing:
            return {**p, "action": "duplicate", "order": existing}
        execute(
            """INSERT INTO orders(ref,ticker,side,shares,value,price,status,submitted_at,weekday,raw_submit,source)
               VALUES (?,?,?,?,?,?,'PENDING',?,?,?,?)""",
            (ref, p["ticker"], p["side"], p["shares"], p["value"], p["price"], ts,
             now.strftime("%A"), text, source))
        return {**p, "action": "submitted", "order": get_order(ref)}

    # EXECUTED
    if not existing:
        cand = query(
            """SELECT * FROM orders WHERE status='PENDING' AND ticker=? AND side=?
               AND ABS(shares-?)<0.0000005 ORDER BY submitted_at LIMIT 1""",
            (p["ticker"], p["side"], p["shares"]))
        if cand:
            existing = cand[0]
            ref = existing["ref"]
            p["warnings"].append(f"Matched pending order {ref} by ticker and share count.")
    if existing and existing["status"] == "EXECUTED":
        return {**p, "action": "duplicate", "order": existing}
    if existing:
        execute("""UPDATE orders SET status='EXECUTED', executed_at=?, exec_shares=?, exec_value=?, raw_exec=?
                   WHERE ref=?""", (ts, p["shares"], p["value"], text, ref))
        return {**p, "action": "executed", "order": get_order(ref)}
    execute(
        """INSERT INTO orders(ref,ticker,side,shares,value,price,status,submitted_at,weekday,
                              executed_at,exec_shares,exec_value,raw_exec,source)
           VALUES (?,?,?,?,?,?,'EXECUTED',?,?,?,?,?,?,?)""",
        (ref, p["ticker"], p["side"], p["shares"], p["value"], p["price"], ts, now.strftime("%A"),
         ts, p["shares"], p["value"], text, source))
    p["warnings"].append("No earlier 'submitted' message found; submission time unknown.")
    return {**p, "action": "executed_new", "order": get_order(ref)}


def add_manual_order(day: str, ticker: str, side: str, shares: float, price: float, fee: float, note: str) -> None:
    ts = f"{day} 00:00:00"
    execute(
        """INSERT INTO orders(ref,ticker,side,shares,value,price,fee,status,submitted_at,weekday,
                              executed_at,note,source)
           VALUES (?,?,?,?,?,?,?,'EXECUTED',?,?,?,?, 'manual')""",
        (f"MANUAL-{secrets.token_hex(3).upper()}", ticker.upper().strip(), side, float(shares),
         float(shares) * float(price), float(price), float(fee), ts,
         date.fromisoformat(day).strftime("%A"), ts, note))


def delete_order(ref: str) -> None:
    execute("DELETE FROM orders WHERE ref=?", (ref,))


# ------------------------------------------------------------ orders, holdings
def orders_df() -> pd.DataFrame:
    rows = query("SELECT * FROM orders ORDER BY submitted_at DESC")
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    for c in ("exec_shares", "exec_value"):
        df[c] = pd.to_numeric(df[c])
    df["eff_shares"] = df["exec_shares"].fillna(df["shares"])
    df["eff_value"] = df["exec_value"].fillna(df["value"])
    df["eff_cash"] = df["eff_value"] + df["fee"]
    df["sub_dt"] = pd.to_datetime(df["submitted_at"])
    df["exec_dt"] = pd.to_datetime(df["executed_at"])
    df["took_s"] = (df["exec_dt"] - df["sub_dt"]).dt.total_seconds()
    df["took"] = df["took_s"].map(fmt_duration)
    df.loc[df["source"].isin(["legacy", "manual", "sync"]), "took"] = "-"
    return df


def holdings() -> pd.DataFrame:
    """Confirmed (EXECUTED) holdings only. Pending orders never count here."""
    rows = query(
        """SELECT ticker,
                  SUM(CASE WHEN side='SELL' THEN -COALESCE(exec_shares,shares)
                           ELSE COALESCE(exec_shares,shares) END) AS shares,
                  SUM(CASE WHEN side='BUY' OR (side='BONUS' AND source='sync' AND value>0)
                           THEN COALESCE(exec_value,value)+fee ELSE 0 END) AS invested,
                  SUM(CASE WHEN side='BUY' OR (side='BONUS' AND source='sync' AND value>0)
                           THEN COALESCE(exec_shares,shares) ELSE 0 END) AS bought
           FROM orders WHERE status='EXECUTED' GROUP BY ticker""")
    have = {r["ticker"] for r in rows}
    rows += [{"ticker": t, "shares": 0.0, "invested": 0.0, "bought": 0.0} for t in tickers() if t not in have]
    if not rows:
        return pd.DataFrame(columns=["ticker", "shares", "invested", "bought", "avg_price"])
    df = pd.DataFrame(rows)
    df["avg_price"] = df.apply(lambda r: r["invested"] / r["bought"] if r["bought"] else 0.0, axis=1)
    return df.sort_values("shares", ascending=False).reset_index(drop=True)


def pending_df() -> pd.DataFrame:
    df = orders_df()
    if df.empty:
        return df
    p = df[df["status"] == "PENDING"].copy()
    p["age"] = (pd.Timestamp.now() - p["sub_dt"]).dt.total_seconds().map(fmt_duration)
    return p


def milestone_info(shares: float) -> dict:
    ms = milestones()
    nxt = next((m for m in ms if m > shares), None)
    return {"reached": [m for m in ms if shares >= m], "next": nxt, "to_next": (nxt - shares) if nxt else 0}


def rollup(level: str) -> pd.DataFrame:
    """Confirmed BUY orders grouped by Day / Week / Month / Year (by submission date).
    The Week view adds extra_orders / extra_cash for top-ups made on days other than Monday."""
    df = orders_df()
    if df.empty:
        return pd.DataFrame()
    b = df[(df["status"] == "EXECUTED") & (df["side"] == "BUY")].copy()
    if b.empty:
        return pd.DataFrame()
    s = b["sub_dt"]
    if level == "Day":
        b["period"] = s.dt.strftime("%Y-%m-%d %a")
    elif level == "Week":
        b["period"] = (s.dt.normalize() - pd.to_timedelta(s.dt.weekday, unit="D")).dt.strftime("%Y-%m-%d")
    elif level == "Month":
        b["period"] = s.dt.strftime("%Y-%m")
    else:
        b["period"] = s.dt.strftime("%Y")
    g = b.groupby("period").agg(orders=("ref", "count"), shares=("eff_shares", "sum"), cash=("eff_cash", "sum"))
    g = g.join(b.pivot_table(index="period", columns="ticker", values="eff_shares", aggfunc="sum", fill_value=0))
    if level == "Week":
        ex = b[s.dt.weekday != 0].groupby("period").agg(extra_orders=("ref", "count"), extra_cash=("eff_cash", "sum"))
        g = g.join(ex).fillna(0)
        g["extra_orders"] = g["extra_orders"].astype(int)
    return g.sort_index(ascending=False).round(6).reset_index()


# ------------------------------------------------------- Monday investment lock
def monday_status(now: datetime | None = None) -> dict:
    """Weekly top-up lock. Active from Monday `lock_time` until a valid BUY order message
    (pending or executed) has been recorded this week, or the week was emergency-skipped.
    Manual and legacy entries do not unlock it."""
    now = now or datetime.now()
    monday = now.date() - timedelta(days=now.weekday())
    try:
        hh, mm = (int(x) for x in get_setting("lock_time").split(":"))
    except ValueError:
        hh, mm = 10, 0
    due = datetime.combine(monday, dtime(hh, mm))
    wk = monday.isoformat()
    buy = query("""SELECT ref,status FROM orders WHERE side='BUY' AND submitted_at>=?
                   AND source NOT IN ('manual','legacy') ORDER BY submitted_at LIMIT 1""", (f"{wk} 00:00:00",))
    skip = query("SELECT at FROM week_skips WHERE week=?", (wk,))
    done = bool(buy or skip)
    state = "DONE" if done else ("PENDING" if now >= due else "WAITING")
    return {"week": wk, "due": due, "state": state, "done": done, "skipped": bool(skip and not buy),
            "order_ref": buy[0]["ref"] if buy else None,
            "lock": get_setting("lock_enabled") == "1" and state == "PENDING"}


def skip_week() -> None:
    wk = monday_status()["week"]
    execute("INSERT OR REPLACE INTO week_skips VALUES (?,?)", (wk, datetime.now().strftime(TS)))


def skipped_weeks() -> list[dict]:
    return query("SELECT * FROM week_skips ORDER BY week DESC")


# ---------------------------------------------------------------- dividends
def add_div(day: str, ticker: str, amount: float, shares_held: int | None, note: str) -> None:
    execute("INSERT INTO dividends(day,ticker,amount,shares_held,note) VALUES (?,?,?,?,?)",
            (day, ticker.upper().strip(), float(amount), shares_held or None, note))


def dividends_df() -> pd.DataFrame:
    return pd.DataFrame(query("SELECT * FROM dividends ORDER BY day DESC"))


def delete_dividend(row_id) -> None:
    execute("DELETE FROM dividends WHERE id=?", (int(row_id),))


# ------------------------------------------------------------------- export
def table_df(name: str) -> pd.DataFrame:
    if name not in EXPORTS:
        raise ValueError(name)
    return pd.DataFrame(query(f"SELECT * FROM {name} ORDER BY {EXPORTS[name]} DESC"))


# ------------------------------------------------- MMF buffer + direct holdings sync
TICKER_RE = re.compile(r"^[A-Z][A-Z0-9]{1,9}$")


def get_mmf() -> float:
    try:
        return float(get_setting("mmf_buffer") or 0)
    except ValueError:
        return 0.0


def set_mmf(amount: float) -> None:
    set_setting("mmf_buffer", round(max(float(amount), 0.0), 2))


def sync_holdings(targets: dict, costs: dict | None = None, mmf: float | None = None) -> list[str]:
    """Set exact confirmed share counts and/or the MMF buffer without touching history.

    For each ticker the difference to the current confirmed holding is stored as one EXECUTED
    'SYNC-xxxxxx' order (BONUS when adding, SELL when reducing, source='sync'). Optional `costs`
    (KES paid for the added shares) feeds invested / average price. Delete the SYNC ref to undo.
    Sync entries are never BUY orders, so they do not unlock the Monday lock or appear in rollups.
    """
    cur = {r["ticker"]: float(r["shares"]) for r in holdings().to_dict("records")}
    now = datetime.now().replace(microsecond=0)
    ts, wd = now.strftime(TS), now.strftime("%A")
    msgs: list[str] = []
    for raw_t, target in targets.items():
        t = raw_t.upper().strip()
        if not TICKER_RE.match(t):
            raise ValueError(f"'{raw_t}' is not a valid ticker (letters/digits, 2-10 chars).")
        target = float(target)
        if target < 0:
            raise ValueError(f"{t}: share count cannot be negative.")
        if t not in tickers():
            set_setting("tickers", ",".join(tickers() + [t]))
        have = cur.get(t, 0.0)
        delta = round(target - have, 6)
        if abs(delta) < 1e-9:
            msgs.append(f"{t}: already {fmt_shares(have)} shares, no change.")
            continue
        cost = float((costs or {}).get(t) or 0) if delta > 0 else 0.0
        side = "BONUS" if delta > 0 else "SELL"
        qty = abs(delta)
        execute(
            """INSERT INTO orders(ref,ticker,side,shares,value,price,fee,status,submitted_at,weekday,
                                  executed_at,note,source)
               VALUES (?,?,?,?,?,?,0,'EXECUTED',?,?,?,?, 'sync')""",
            (f"SYNC-{secrets.token_hex(3).upper()}", t, side, qty, cost, cost / qty if cost else 0.0, ts, wd, ts,
             f"Quick Set: {fmt_shares(have)} -> {fmt_shares(target)} shares"))
        msgs.append(f"{t}: {fmt_shares(have)} -> {fmt_shares(target)} shares ({'+' if delta > 0 else '-'}{fmt_shares(qty)}).")
    if mmf is not None:
        if mmf < 0:
            raise ValueError("MMF buffer cannot be negative.")
        if abs(float(mmf) - get_mmf()) > 0.004:
            msgs.append(f"MMF buffer: KES {get_mmf():,.2f} -> KES {float(mmf):,.2f}.")
            set_mmf(mmf)
        else:
            msgs.append(f"MMF buffer already KES {get_mmf():,.2f}.")
    return msgs


# ------------------------------------------------------------ copyable summary
def summary_text(selected: str | None = None) -> str:
    """Plain-text report for st.code (has a one-click copy button). selected=None -> whole portfolio."""
    hold, target = holdings(), int(get_setting("target_shares") or 1000)
    cur, best = streaks()
    pend = pending_df()
    dv = dividends_df()
    L = [f"{'PORTFOLIO' if not selected else selected} SUMMARY - {datetime.now():%a %d %b %Y %H:%M}"]
    rows = hold.to_dict("records") if not hold.empty else []
    if selected and selected != "MMF":
        rows = [r for r in rows if r["ticker"] == selected]
    if selected != "MMF":
        for r in rows:
            L.append(f"{r['ticker']}: {fmt_shares(r['shares'])} shares ({min(r['shares'] / target * 100, 100):.1f}% of {target:,})"
                     f" | invested KES {r['invested']:,.2f} | avg KES {r['avg_price']:,.2f}")
    if selected in (None, "MMF"):
        L.append(f"MMF buffer: KES {get_mmf():,.2f} | total swept KES {total_swept():,.0f}")
    if selected is None and not hold.empty:
        L.append(f"Total: {fmt_shares(float(hold['shares'].sum()))} shares | invested KES {float(hold['invested'].sum()):,.2f}")
    if not pend.empty:
        pp = pend if selected in (None, "MMF") else pend[pend["ticker"] == selected]
        if not pp.empty:
            L.append(f"Pending (not counted): {len(pp)} order(s), KES {float(pp['eff_value'].sum()):,.2f}")
    if not dv.empty:
        d = dv if selected in (None, "MMF") else dv[dv["ticker"] == selected]
        if not d.empty:
            L.append("Dividends: " + ", ".join(f"{t} KES {a:,.2f}" for t, a in d.groupby("ticker")["amount"].sum().items()))
    L.append(f"Discipline streak: {cur} days (best {best})")
    return "\n".join(L)


# ------------------------------------------------------------ storage status
def storage_info() -> dict:
    """Is the SQLite file on a durable disk, or on an ephemeral cloud container?
    Override with DT_STORAGE=local|ephemeral (e.g. if you mount a persistent volume)."""
    forced = os.environ.get("DT_STORAGE", "").strip().lower()
    cloud_env = any(k in os.environ for k in ("DYNO", "RENDER", "K_SERVICE", "SPACE_ID", "RAILWAY_ENVIRONMENT", "FLY_APP_NAME"))
    cloud_path = os.getcwd().startswith("/mount/src") or os.path.exists("/mount/src") or os.environ.get("HOME") == "/home/adminuser"
    desktop = bool(getattr(sys, "frozen", False)) or os.name == "nt"
    eph = forced == "ephemeral" if forced in ("local", "ephemeral") else (cloud_env or cloud_path) and not desktop
    size = DB_PATH.stat().st_size if DB_PATH.exists() else 0
    return {"ephemeral": bool(eph), "mode": "ephemeral cloud" if eph else "local disk", "path": str(DB_PATH), "size": size}


def db_is_empty() -> bool:
    return not query("SELECT 1 FROM orders LIMIT 1") and not query("SELECT 1 FROM daily_log LIMIT 1")


# ---------------------------------------------------------- backup / restore (JSON)
BACKUP_TABLES = ["settings", "daily_log", "orders", "week_skips", "dividends"]
BACKUP_APP = "discipline-tracker"
KEEP_ON_RESTORE = {"bind_host", "port"}  # machine-specific, never overwritten by a restore


def export_backup() -> dict:
    return {"app": BACKUP_APP, "schema": 2, "exported_at": datetime.now().strftime(TS),
            "tables": {t: query(f"SELECT * FROM {t}") for t in BACKUP_TABLES}}


def backup_json() -> str:
    return json.dumps(export_backup(), indent=1, default=str)


def backup_filename() -> str:
    return f"discipline_tracker_backup_{datetime.now():%Y%m%d_%H%M}.json"


def mark_backup() -> None:
    """Called when the backup download is clicked."""
    set_setting("last_backup_at", datetime.now().strftime("%Y-%m-%d %H:%M"))


def _load_backup(raw) -> tuple[dict | None, str | None]:
    try:
        data = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
    except ValueError:
        return None, "That file is not valid JSON."
    if not isinstance(data, dict) or data.get("app") != BACKUP_APP or not isinstance(data.get("tables"), dict):
        return None, "That is not a Discipline Tracker backup file."
    tabs = {t: data["tables"][t] for t in BACKUP_TABLES if t in data["tables"]}
    if not tabs or any(not isinstance(v, list) or any(not isinstance(r, dict) for r in v) for v in tabs.values()):
        return None, "The backup has no readable tables."
    return {"exported_at": data.get("exported_at", "unknown"), "tables": tabs}, None


def inspect_backup(raw) -> dict:
    data, err = _load_backup(raw)
    if err:
        return {"ok": False, "error": err}
    return {"ok": True, "exported_at": data["exported_at"], "counts": {t: len(v) for t, v in data["tables"].items()}}


def snapshot_to_disk(tag: str = "auto") -> str | None:
    try:
        d = DATA_DIR / "backups"
        d.mkdir(exist_ok=True)
        f = d / f"{tag}_{datetime.now():%Y%m%d_%H%M%S}.json"
        f.write_text(backup_json(), encoding="utf-8")
        return str(f)
    except OSError:
        return None


def auto_snapshot() -> None:
    """Local disk only: one snapshot per day in DATA_DIR/backups, newest 14 kept."""
    if storage_info()["ephemeral"] or db_is_empty():
        return
    d = DATA_DIR / "backups"
    if not list(d.glob(f"auto_{datetime.now():%Y%m%d}_*.json")):
        snapshot_to_disk("auto")
    for old in sorted(d.glob("auto_*.json"))[:-14]:
        try:
            old.unlink()
        except OSError:
            pass


def restore_backup(raw, mode: str = "replace") -> dict:
    """mode='replace': tables present in the file are wiped and reloaded.
    mode='merge': rows are added/updated by key; dividends already present are skipped.
    All-or-nothing (rolls back on any bad row). A safety snapshot of the current data is written first."""
    data, err = _load_backup(raw)
    if err:
        return {"ok": False, "error": err}
    init_db()
    snapshot_to_disk("pre_restore")
    c = _connect()
    counts: dict[str, int] = {}
    try:
        for t, rows in data["tables"].items():
            cols = [r[1] for r in c.execute(f"PRAGMA table_info({t})")]
            if mode == "replace":
                c.execute(f"DELETE FROM {t}")
            n = 0
            for r in rows:
                if t == "settings" and r.get("key") in KEEP_ON_RESTORE:
                    continue
                row = {k: v for k, v in r.items() if k in cols}
                if t == "dividends" and mode == "merge":
                    row.pop("id", None)
                    if c.execute("SELECT 1 FROM dividends WHERE day=? AND ticker=? AND amount=? AND COALESCE(note,'')=?",
                                 (row.get("day"), row.get("ticker"), row.get("amount"), row.get("note") or "")).fetchone():
                        continue
                if not row:
                    continue
                c.execute(f"INSERT OR REPLACE INTO {t}({','.join(row)}) VALUES ({','.join('?' * len(row))})", tuple(row.values()))
                n += 1
            counts[t] = n
        c.execute("INSERT OR IGNORE INTO settings VALUES ('migrated_v2','1')")
        c.commit()
    except (sqlite3.Error, TypeError, ValueError) as e:
        c.rollback()
        return {"ok": False, "error": f"Restore failed and nothing was changed: {e}"}
    finally:
        c.close()
    init_db()
    return {"ok": True, "counts": counts, "exported_at": data["exported_at"]}
