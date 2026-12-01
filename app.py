"""app.py - single-screen Streamlit UI (v2). Start through launcher.py."""
import json
import re
import secrets
import threading
from datetime import date, datetime, time as dtime, timedelta

import altair as alt
import pandas as pd
import streamlit as st

import core
import services

BLUE, GREEN, YELLOW, GREY = "#2563EB", "#16A34A", "#FACC15", "#64748B"
COLORS = {"SCOM": BLUE, "ABSA": GREEN, "MMF": YELLOW}
NAMES = {"SCOM": "Safaricom", "ABSA": "Absa Bank Kenya", "MMF": "Cash buffer & alerts"}
HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


def color(t: str) -> str:
    return COLORS.get(t, GREY)


def tint(hex_: str, a: float = 0.13) -> str:
    r, g, b = (int(hex_[i:i + 2], 16) for i in (1, 3, 5))
    return f"rgba({r},{g},{b},{a})"


st.set_page_config(page_title="Discipline & Shares", page_icon="🟦", layout="wide")
core.init_db()
if "snap_done" not in st.session_state:   # one safety snapshot per day on local disk
    core.auto_snapshot()
    st.session_state["snap_done"] = True

st.markdown("""<style>
.block-container{padding-top:1.1rem;max-width:1280px}
.kpi{border-radius:12px;padding:10px 14px;border:1px solid rgba(128,128,128,.25)}
.kpi b{font-size:1.45rem;display:block;line-height:1.3}
.kpi span{opacity:.7;font-size:.74rem;text-transform:uppercase;letter-spacing:.05em}
.tcard{border-radius:14px;padding:12px 14px;margin-bottom:6px}
.bar{height:9px;border-radius:6px;background:rgba(128,128,128,.25);overflow:hidden;margin:6px 0}
.bar>div{height:100%}
.banner{border-radius:12px;padding:12px 16px;font-weight:600;margin:8px 0}
h3{margin-top:.4rem}
.badge{display:inline-block;border-radius:999px;padding:4px 14px;font-size:.82rem;font-weight:700}
</style>""", unsafe_allow_html=True)

# ----------------------------------------------------------------- data
target = int(core.get_setting("target_shares"))
hold = core.holdings()
hrows = {r["ticker"]: r for r in hold.to_dict("records")}
odf = core.orders_df()
pend = core.pending_df()
ms = core.monday_status()
cur_streak, longest_streak = core.streaks()
today_str = date.today().isoformat()
today_row = core.get_log(today_str)
total_invested = float(hold["invested"].sum()) if not hold.empty else 0.0
total_shares = float(hold["shares"].sum()) if not hold.empty else 0.0
pend_cash = float(pend["eff_value"].sum()) if not pend.empty else 0.0
mmf_buf = core.get_mmf()
stg = core.storage_info()


def kpi(label: str, value: str, c: str) -> str:
    return f'<div class="kpi" style="border-top:5px solid {c};background:{tint(c, .09)}"><span>{label}</span><b>{value}</b></div>'


# ----------------------------------------------------------------- header
st.markdown(f"## <span style='color:{BLUE}'>Discipline</span> · "
            f"<span style='color:{GREEN}'>Shares</span> · "
            f"<span style='color:{YELLOW}'>Buffer</span>", unsafe_allow_html=True)

if ms["lock"]:
    st.markdown(f'<div class="banner" style="background:{YELLOW};color:#1f1a00">🔒 MONDAY INVESTMENT LOCK ACTIVE '
                f'(since {ms["due"]:%a %d %b %H:%M}). Paste a BUY order message below to unlock Windows and Android.</div>',
                unsafe_allow_html=True)
elif ms["state"] == "DONE":
    why = "emergency skip logged" if ms["skipped"] else f"order {ms['order_ref']}"
    st.markdown(f'<div class="banner" style="background:{tint(GREEN, .18)}">✅ This week\'s investment is DONE ({why}).</div>',
                unsafe_allow_html=True)
elif ms["state"] == "WAITING":
    st.markdown(f'<div class="banner" style="background:{tint(BLUE, .14)}">⏳ Monday lock starts '
                f'{ms["due"]:%a %d %b %H:%M}.</div>', unsafe_allow_html=True)

last_b = core.get_setting("last_backup_at") or "never"
if stg["ephemeral"]:
    st.markdown(f'<span class="badge" style="background:{YELLOW};color:#1f1a00">☁️ EPHEMERAL CLOUD STORAGE - a restart wipes data. '
                f'Last backup export: {last_b}</span>', unsafe_allow_html=True)
else:
    st.markdown(f'<span class="badge" style="background:{tint(GREEN, .2)};color:{GREEN}">💾 LOCAL DISK - persistent · {stg["path"]} '
                f'({stg["size"] / 1024:,.0f} KB) · last backup export: {last_b}</span>', unsafe_allow_html=True)

empty_cloud = stg["ephemeral"] and core.db_is_empty()
st.session_state.setdefault("restore_n", 0)
with st.expander("💾 Backup & Restore (JSON)", expanded=empty_cloud):
    if empty_cloud:
        st.warning("The database is empty. If this app just restarted, restore your latest backup below.")
    rf = st.session_state.pop("restore_flash", None)
    if rf:
        if rf["ok"]:
            st.success("Restored: " + ", ".join(f"{t} {n}" for t, n in rf["counts"].items()) + f" (backup from {rf['exported_at']}).")
        else:
            st.error(rf["error"])
    bc1, bc2 = st.columns(2)
    with bc1:
        st.markdown("**Full backup**")
        st.caption("Settings, daily log, orders, week skips, dividends, plus the phone token. Keep the file private.")
        st.download_button("⬇ Full Backup (JSON)", core.backup_json(), file_name=core.backup_filename(),
                           mime="application/json", type="primary", on_click=core.mark_backup, key="dl_backup")
        if stg["ephemeral"]:
            st.caption("On Streamlit Community Cloud, download a backup after every change you care about.")
    with bc2:
        st.markdown("**Restore from Backup (JSON)**")
        up = st.file_uploader("Choose a backup file", type=["json"], key=f"restore_file_{st.session_state['restore_n']}",
                              label_visibility="collapsed")
        if up is not None:
            raw = up.getvalue()
            info = core.inspect_backup(raw)
            if not info["ok"]:
                st.error(info["error"])
            else:
                st.caption(f"Backup from {info['exported_at']}: " + ", ".join(f"{t} {n}" for t, n in info["counts"].items()))
                rmode = st.radio("Mode", ["Replace current data", "Merge into current data"], horizontal=True, key="restore_mode",
                                 help="Replace wipes the tables in the file first. Merge adds/updates rows and skips duplicate dividends.")
                okc = st.checkbox("I understand this changes my current data (a safety snapshot is saved first)", key="restore_ok")
                if st.button("Restore now", disabled=not okc, type="primary"):
                    st.session_state["restore_flash"] = core.restore_backup(raw, "replace" if rmode.startswith("Replace") else "merge")
                    st.session_state["restore_n"] += 1
                    st.session_state["restore_ok"] = False
                    st.rerun()
    st.caption("Phone port and listen address are never overwritten by a restore.")

k = st.columns(6)
k[0].markdown(kpi("Cash invested (confirmed)", f"KES {total_invested:,.2f}", BLUE), unsafe_allow_html=True)
k[1].markdown(kpi("Shares held (confirmed)", core.fmt_shares(total_shares), GREEN), unsafe_allow_html=True)
k[2].markdown(kpi("Pending orders", f"{len(pend)} · KES {pend_cash:,.2f}", YELLOW), unsafe_allow_html=True)
k[3].markdown(kpi("Discipline streak", f"{cur_streak} days (best {longest_streak})", YELLOW), unsafe_allow_html=True)
k[4].markdown(kpi("Total swept", f"KES {core.total_swept():,.0f}", YELLOW), unsafe_allow_html=True)
k[5].markdown(kpi("MMF buffer", f"KES {mmf_buf:,.0f}", YELLOW), unsafe_allow_html=True)

# ------------------------------------------------------------- share-bot
st.markdown("### 🤖 Share-Bot: paste order / confirmation message")


def _record() -> None:
    when = None
    if st.session_state.get("use_when"):
        when = datetime.combine(st.session_state["when_d"], st.session_state["when_t"])
    res = core.record_order_message(st.session_state.get("msg", ""), when=when)
    st.session_state["order_flash"] = res
    if res["ok"]:
        st.session_state["msg"] = ""


flash = st.session_state.pop("order_flash", None)
if flash:
    if not flash["ok"]:
        st.error(flash["error"])
    else:
        o = flash["order"]
        base = (f"{core.fmt_shares(flash['shares'])} {flash['ticker']} · KES {flash['value']:,.2f} · "
                f"KES {flash['price']:,.2f}/share · ref {o['ref']} · {o['weekday']} {o['submitted_at']}")
        if flash["action"] == "submitted":
            st.success(f"PENDING order recorded: {base}")
        elif flash["action"] in ("executed", "executed_new"):
            took = ""
            if o.get("executed_at") and flash["action"] == "executed":
                secs = (datetime.strptime(o["executed_at"], core.TS) - datetime.strptime(o["submitted_at"], core.TS)).total_seconds()
                took = f" · took {core.fmt_duration(secs)} from submission"
            st.success(f"EXECUTED and counted: {base}{took}")
        else:
            st.info(f"Already recorded, nothing changed: {base}")
        for w in flash.get("warnings", []):
            st.warning(w)
        if flash["side"] == "BUY" and core.monday_status()["done"]:
            st.success("Monday investment is DONE. Windows and Android unlock on their next sync.")

st.text_area("Paste the SMS / M-PESA message", key="msg", height=100,
             placeholder="Your buy order of 27.000000 SCOM shares valued at Ksh 810.00 via UKRDW3SYTM "
                         "has been submitted. Kindly wait for a confirmation message.")
c1, c2, c3, c4 = st.columns([1.2, 1.6, 1, 1])
c1.button("Parse & record", type="primary", on_click=_record)
use_when = c2.checkbox("Message arrived at a different time", key="use_when")
c3.date_input("Date", value=date.today(), key="when_d", disabled=not use_when, max_value=date.today())
c4.time_input("Time", value=datetime.now().time().replace(second=0, microsecond=0), key="when_t", disabled=not use_when)

msg_now = st.session_state.get("msg", "").strip()
if msg_now:
    pv = core.parse_order_message(msg_now)
    if pv["ok"]:
        st.dataframe(pd.DataFrame([{
            "Status": "SUBMITTED (Pending)" if pv["status"] == "PENDING" else "EXECUTED (Confirmed)",
            "Side": pv["side"], "Ticker": pv["ticker"], "Shares": core.fmt_shares(pv["shares"]),
            "KES value": pv["value"], "Price/share": pv["price"], "Ref": pv["ref"],
            "Day": datetime.now().strftime("%A")}]), hide_index=True)
    else:
        st.caption(f"Preview: {pv['error']}")

if not pend.empty:
    st.markdown("**Pending (not counted until EXECUTED)**")
    st.dataframe(pend[["ref", "ticker", "side", "shares", "value", "price", "weekday", "submitted_at", "age"]],
                 hide_index=True)

# ------------------------------------------------------------- portfolio
st.markdown("### 📊 Holdings")


def _select(t: str) -> None:
    st.session_state["selected"] = t


all_t = []
for t in ["SCOM", "ABSA"] + core.tickers() + list(hold["ticker"]) + ["MMF"]:
    if t not in all_t:
        all_t.append(t)
all_t.remove("MMF")
all_t.append("MMF")

left, right = st.columns([1, 3])
with left:
    inv = pd.DataFrame(columns=["ticker", "invested", "shares"])
    if not hold.empty:
        inv = hold[hold["invested"] > 0][["ticker", "invested", "shares"]].copy()
    if mmf_buf > 0:
        inv = pd.concat([inv, pd.DataFrame([{"ticker": "MMF", "invested": mmf_buf, "shares": 0.0}])], ignore_index=True)
    if inv.empty:
        st.info("No holdings yet. Paste an order, or use Quick Set below.")
    else:
        sel = alt.selection_point(name="pick", fields=["ticker"])
        chart = (alt.Chart(inv).mark_arc(innerRadius=48)
                 .encode(theta=alt.Theta("invested:Q"),
                         color=alt.Color("ticker:N", legend=alt.Legend(title=None, orient="bottom"),
                                         scale=alt.Scale(domain=list(inv["ticker"]), range=[color(t) for t in inv["ticker"]])),
                         opacity=alt.condition(sel, alt.value(1), alt.value(0.6)),
                         tooltip=["ticker", "invested", "shares"])
                 .add_params(sel).properties(height=230, title="Capital (invested + MMF buffer)"))
        try:
            ev = st.altair_chart(chart, on_select="rerun", key="donut")
            pts = (ev.selection.get("pick") or []) if ev else []
            pick = pts[0].get("ticker") if pts else None
            if pick and pick != st.session_state.get("last_donut"):
                st.session_state["selected"] = pick
            st.session_state["last_donut"] = pick
        except Exception:
            st.altair_chart(chart)

pend_sh = pend.groupby("ticker")["eff_shares"].sum().to_dict() if not pend.empty else {}
pend_val = pend.groupby("ticker")["eff_value"].sum().to_dict() if not pend.empty else {}
with right:
    for i in range(0, len(all_t), 3):
        cols = st.columns(3)
        for col, t in zip(cols, all_t[i:i + 3]):
            c = color(t)
            h = hrows.get(t, {"shares": 0.0, "invested": 0.0})
            if t == "MMF":
                body = (f'<div style="font-size:1.45rem;font-weight:700">KES {mmf_buf:,.0f} <span style="font-size:.8rem;opacity:.7">buffer</span></div>'
                        f'<div style="font-size:.85rem;opacity:.85">swept so far KES {core.total_swept():,.0f} · streak {cur_streak}d<br>'
                        f'pending orders KES {pend_cash:,.0f}<br>'
                        f'daily check-in: {"DONE" if today_row else "PENDING"} · Monday: {ms["state"]}</div>')
                if h["shares"]:
                    body += f'<div style="font-size:.8rem">+ {core.fmt_shares(h["shares"])} MMF units</div>'
            else:
                n = h["shares"]
                pct = min(100.0, n / target * 100) if target else 0.0
                extra = f" · {core.fmt_shares(pend_sh[t])} pending" if t in pend_sh else ""
                body = (f'<div style="font-size:1.6rem;font-weight:700">{core.fmt_shares(n)} <span style="font-size:.8rem;opacity:.7">shares</span></div>'
                        f'<div class="bar"><div style="width:{pct:.1f}%;background:{c}"></div></div>'
                        f'<div style="font-size:.8rem;opacity:.85">{pct:.1f}% of {target:,} · KES {h["invested"]:,.0f} invested{extra}</div>')
            with col:
                st.markdown(f'<div class="tcard" style="border-left:8px solid {c};background:{tint(c)}">'
                            f'<div style="font-weight:700">{t} <span style="opacity:.65;font-weight:400;font-size:.85rem">{NAMES.get(t, "")}</span></div>'
                            f'{body}</div>', unsafe_allow_html=True)
                st.button(f"Open {t}", key=f"open_{t}", on_click=_select, args=(t,))

# ------------------------------------------- quick set holdings & MMF buffer
sf = st.session_state.pop("sync_flash", None)
if sf:
    for line in sf:
        st.success(line)
with st.expander("⚡ Quick Set Holdings & MMF Buffer", expanded=(total_shares == 0 and mmf_buf == 0 and pend.empty)):
    st.caption("Type your exact confirmed share counts and MMF buffer. The difference is stored as one SYNC entry, so order, "
               "dividend and check-in history stay intact (delete the SYNC ref under Settings to undo). Cost is optional: "
               "enter what the added shares cost so invested, average price and the chart include them.")
    with st.form("quickset"):
        sync_t = [t for t in all_t if t != "MMF"]
        qc = st.columns(3)
        q_sh, q_cost = {}, {}
        for i, t in enumerate(sync_t):
            have = float(hrows.get(t, {"shares": 0.0})["shares"])
            with qc[i % 3]:
                q_sh[t] = st.number_input(f"{t} shares", min_value=0.0, step=1.0, value=have, format="%g", key=f"qs_sh_{t}_{have:.6f}")
                q_cost[t] = st.number_input(f"{t} cost of added shares (KES, optional)", min_value=0.0, step=100.0, value=0.0,
                                            key=f"qs_c_{t}_{have:.6f}")
        n1, n2, n3 = st.columns(3)
        new_t = n1.text_input("Add another ticker (e.g. AIRTEL)", key="qs_new_t")
        new_sh = n2.number_input("Shares", min_value=0.0, step=1.0, format="%g", key="qs_new_sh")
        new_cost = n3.number_input("Cost (KES, optional)", min_value=0.0, step=100.0, key="qs_new_c")
        q_mmf = st.number_input("MMF buffer (KES)", min_value=0.0, step=100.0, value=float(mmf_buf), key=f"qs_mmf_{mmf_buf:.2f}")
        if st.form_submit_button("Apply Quick Set", type="primary"):
            if new_t.strip():
                q_sh[new_t.upper().strip()] = new_sh
                q_cost[new_t.upper().strip()] = new_cost
            try:
                st.session_state["sync_flash"] = core.sync_holdings(q_sh, q_cost, q_mmf)
                st.rerun()
            except ValueError as e:
                st.error(str(e))
with st.expander("📋 Copy portfolio summary"):
    st.code(core.summary_text(), language="text")

# ----------------------------------------------------- inline ticker detail
selected = st.session_state.get("selected")
if selected:
    c = color(selected)
    with st.container(border=True):
        hh, hx = st.columns([6, 1])
        hh.markdown(f"<h3 style='color:{c};margin:0'>{selected} <span style='font-size:.9rem;opacity:.7'>{NAMES.get(selected, '')}</span></h3>",
                    unsafe_allow_html=True)
        hx.button("Close", key="close_detail", on_click=lambda: st.session_state.update(selected=None, last_donut=None))
        h = hrows.get(selected, {"shares": 0.0, "invested": 0.0, "avg_price": 0.0})
        n = h["shares"]
        m = st.columns(4)
        m[0].metric("Total shares", core.fmt_shares(n))
        m[1].metric(f"Progress to {target:,}", f"{min(n / target * 100, 100):.1f}%" if target else "n/a",
                    f"{max(target - n, 0):,.0f} to go", delta_color="off")
        m[2].metric("Cash spent", f"KES {h['invested']:,.2f}")
        m[3].metric("Avg price", f"KES {h.get('avg_price', 0):,.2f}")
        st.markdown(f'<div class="bar"><div style="width:{min(n / target * 100, 100) if target else 0:.1f}%;background:{c}"></div></div>',
                    unsafe_allow_html=True)
        info = core.milestone_info(n)
        st.caption("Milestones reached: " + (", ".join(f"{x:,}" for x in info["reached"]) or "none yet") +
                   (f"  |  next {info['next']:,} ({info['to_next']:,.0f} to go)" if info["next"] else "  |  all reached"))
        if selected == "MMF":
            st.metric("MMF buffer", f"KES {mmf_buf:,.2f}", help="Set it under Quick Set Holdings & MMF Buffer.")
            lg = core.log_df()
            st.markdown("**Cash buffer (daily sweeps)**")
            if lg.empty:
                st.caption("No sweeps logged yet.")
            else:
                st.dataframe(lg[["day", "sweep_done", "sweep_amount", "compliant", "source"]].head(14), hide_index=True)
        st.markdown("**Copy summary**")
        st.code(core.summary_text(selected), language="text")
        st.markdown("**Order history**")
        oh = odf[odf["ticker"] == selected] if not odf.empty else odf
        if oh.empty:
            st.caption("No orders for this ticker yet.")
        else:
            oh = oh.assign(status=oh["status"].map({"PENDING": "SUBMITTED (Pending)", "EXECUTED": "EXECUTED (Confirmed)"}))
            st.dataframe(oh[["submitted_at", "weekday", "side", "shares", "value", "price", "status",
                             "executed_at", "took", "ref"]], hide_index=True)
        dv = core.dividends_df()
        st.markdown("**Dividends**")
        dsel = dv[dv["ticker"] == selected] if not dv.empty else dv
        if dsel.empty:
            st.caption("No dividends logged for this ticker.")
        else:
            st.metric("Total dividends", f"KES {dsel['amount'].sum():,.2f}")
            st.dataframe(dsel[["day", "amount", "shares_held", "note"]], hide_index=True)

# ---------------------------------------------------------------- rollups
st.markdown("### 🗓️ Rollups (confirmed buys only, by submission date)")
r1, r2 = st.columns(2)
for col, level in ((r1, "Day"), (r2, "Week"), (r1, "Month"), (r2, "Year")):
    with col:
        st.markdown(f"**By {level.lower()}**" + ("  ·  yellow rows = extra mid-week top-ups" if level == "Week" else ""))
        ru = core.rollup(level)
        if ru.empty:
            st.caption("Nothing confirmed yet.")
        elif level == "Week":
            st.dataframe(ru.style.apply(
                lambda r: ["background-color: rgba(250,204,21,.35)" if r["extra_orders"] > 0 else ""] * len(r), axis=1),
                hide_index=True)
        else:
            st.dataframe(ru.head(24), hide_index=True)

st.markdown("### 💰 Dividends")
dv = core.dividends_df()
d1, d2 = st.columns([2, 1])
with d1:
    if dv.empty:
        st.caption("No dividends logged yet.")
    else:
        mm = st.columns(3)
        mm[0].metric("Total", f"KES {dv['amount'].sum():,.2f}")
        mm[1].metric("This year", f"KES {dv[dv['day'].str.startswith(str(date.today().year))]['amount'].sum():,.2f}")
        mm[2].metric("Payments", len(dv))
        y1, y2 = st.columns(2)
        y1.dataframe(dv.groupby("ticker")["amount"].sum().reset_index(), hide_index=True)
        y2.dataframe(dv.assign(year=dv["day"].str[:4]).groupby("year")["amount"].sum().reset_index(), hide_index=True)
        st.dataframe(dv, hide_index=True)
with d2:
    with st.form("div", clear_on_submit=True):
        st.markdown("**Log a dividend**")
        v_day = st.date_input("Date received", value=date.today())
        v_tick = st.text_input("Ticker", value=selected if selected and selected != "MMF" else "SCOM")
        v_amt = st.number_input("Amount (KES)", min_value=0.0, step=10.0)
        v_sh = st.number_input("Shares held (optional)", min_value=0, step=1)
        v_note = st.text_input("Note")
        if st.form_submit_button("Add dividend") and v_tick.strip() and v_amt > 0:
            core.add_div(v_day.isoformat(), v_tick, v_amt, int(v_sh), v_note)
            st.rerun()

# ------------------------------------------------------- daily check-in
st.markdown("### ✅ Daily discipline check-in (20:00)")
fl = st.session_state.pop("flash", None)
if fl:
    getattr(st, fl[0])(fl[1])
day = st.date_input("Day", value=date.today(), max_value=date.today(), key="ci_day")
d = day.isoformat()
row = core.get_log(d) or {}
saved_rs = json.loads(row.get("rules_json") or "{}")
default_sweep = float(core.get_setting("sweep_amount"))
cutoff = core.get_setting("supper_cutoff")
with st.form(f"daily_{d}"):
    a, b = st.columns(2)
    sweep = a.checkbox(f"KES {default_sweep:g} sweep done", value=bool(row.get("sweep_done")), key=f"sw_{d}")
    amt = a.number_input("Amount swept (KES)", min_value=0.0, step=50.0,
                         value=float(row.get("sweep_amount") or default_sweep), key=f"amt_{d}")
    supper_ok = b.checkbox("Supper within my limit", value=bool(row.get("supper_ok")), key=f"sp_{d}")
    supper_time = b.time_input(f"Supper time (cutoff {cutoff})",
                               value=datetime.strptime(row.get("supper_time") or "19:00", "%H:%M").time(), key=f"st_{d}")
    st.markdown("**Strict rules**")
    rs = {r: st.checkbox(r, value=bool(saved_rs.get(r)), key=f"rule_{d}_{r}") for r in core.rules()}
    note = st.text_area("Note (slips, triggers, wins)", value=row.get("note") or "", key=f"note_{d}", height=70)
    submitted = st.form_submit_button("Save check-in", type="primary")
if submitted:
    t_str = supper_time.strftime("%H:%M")
    late = t_str > cutoff
    core.save_log(d, sweep_done=sweep, sweep_amount=amt, supper_ok=supper_ok and not late,
                  supper_time=t_str, rule_status=rs, note=note, source="app")
    if supper_ok and late:
        st.session_state["flash"] = ("warning", f"Saved, but supper at {t_str} is past your {cutoff} cutoff, so it counts as a miss.")
    elif core.is_compliant(core.get_log(d)):
        st.session_state["flash"] = ("success", "Saved. Fully compliant, streak is alive.")
    else:
        st.session_state["flash"] = ("error", "Saved. Something was missed, so this day does not count toward the streak.")
    st.rerun()
lg = core.log_df()
by_day = {r["day"]: r["compliant"] for r in lg.to_dict("records")} if not lg.empty else {}
strip = " ".join("🟩" if by_day.get((date.today() - timedelta(days=i)).isoformat()) is True else
                 "🟥" if (date.today() - timedelta(days=i)).isoformat() in by_day else "⬜"
                 for i in range(13, -1, -1))
st.caption(f"Last 14 days (oldest to today): {strip}")

# ------------------------------------------------- device sync guide
ip, port, token = services.lan_ip(), core.get_setting("port"), core.get_setting("token")
base = f"http://{ip}:{port}"
st.markdown("### 📱 Device sync & MacroDroid setup")
with st.container(border=True):
    st.markdown(
        "Windows and Android both read one source of truth on this PC. A Monday order message from either "
        "device unlocks both. Away from home Wi-Fi, install Tailscale on both and use the PC's Tailscale IP instead.")
    st.code(f"Status   GET  {base}/status?token={token}&fmt=text\n"
            f"         -> DAILY=PENDING|DONE  MONDAY=WAITING|PENDING|DONE  LOCK=0|1\n"
            f"Order    POST {base}/order?token={token}&fmt=text   (body = the SMS text)\n"
            f"Check-in GET  {base}/checkin?token={token}&all=1&fmt=text", language="text")
    st.markdown(f"""
**Step 0 - app whitelist (so you can still buy shares and copy the SMS while locked).**
Allow these apps in every lock macro: **M-PESA app** (Ziidi is inside it), your **Messages app**
(Google Messages or Samsung Messages), **Phone/Dialer**, **MacroDroid**, your **browser**, **Settings**
and the **launcher / System UI**. Pick them from MacroDroid's app picker, never type package names.
Grant MacroDroid: *Display over other apps*, *Accessibility*, *Notification access*, *SMS*, and set battery to *Unrestricted*.
Menu labels differ a little between MacroDroid versions; use the search box in the action/trigger picker.

**Macro 1 - Sync poll** (keeps the phone lock in step with the PC)
1. Trigger: *Regular Interval* every 1 min, plus *Device Unlocked* and *Wi-Fi Connected* (your home network).
2. Action: *HTTP Request*, GET, URL = the Status URL above. Save the response body to global variable `dt_state`.
3. Constraint: only run when the HTTP response code is 200, so an unreachable PC leaves the last known state unchanged.

**Macro 2 - Monday lock enforcer**
1. Trigger: *Application Launched* (any app), plus *Device Unlocked* and *Screen On*.
2. Constraints: variable `dt_state` contains `LOCK=1` **and** the launched app is **not** in the whitelist from Step 0.
3. Actions: show a full-screen overlay or floating message ("Monday investment lock: buy shares, copy the confirmation SMS")
   and send the user to M-PESA: *Launch Application* then M-PESA, or *UI Interaction / Global action: Home*.
   If your version has an app-lock or app-block action, use it with the Step 0 whitelist; if not, the trigger/constraint/launch combo above does the same job.
4. Add a second trigger *Variable changes* on `dt_state`: when it no longer contains `LOCK=1`, dismiss the overlay and notification.

**Macro 3 - Order forwarder** (this is how the phone "pastes" into the tracker)
1. Trigger A: *SMS Received* with message containing `shares`. Trigger B (fallback): *Clipboard Changed* with content containing `order`,
   so copying the confirmation from M-PESA or Messages also works.
2. Action: *HTTP Request*, POST, URL = the Order URL above, content type `text/plain`, body = the SMS-message magic text
   (tap the magic-text button in the body field and choose the SMS message, or the clipboard for trigger B).
3. Action: run the Sync poll macro again so the lock clears within seconds. If the reply starts with `OK`, show a notification "Order logged".
   `ERR ...` means the text was not recognised; copy the whole message.

**Macro 4 - Daily 20:00 discipline sync**
1. Trigger: *Day/Time* 20:00 (add 21:00 and 22:00 as repeats). Action: HTTP GET the Status URL.
2. If the reply contains `DAILY=PENDING`: notification plus alarm, and launch your browser or this tracker. A failed request also nags.
3. Optional one-tap logger: home-screen widget or notification button, GET the Check-in URL (`all=1` for a clean day, or `sweep=1&supper=0&rules=1` for an honest partial).

**Windows side:** the `.exe` starts the same server and watcher. At the lock time it opens a fullscreen overlay with its own paste box; it closes by itself when an order is accepted.
Windows Firewall will ask once: allow **Private networks only**.
""")

# ---------------------------------------------------------------- settings
with st.expander("⚙️ Settings, manual entries, exports"):
    with st.form("settings"):
        s1, s2, s3 = st.columns(3)
        sweep_amt = s1.number_input("Daily sweep (KES)", min_value=0.0, step=50.0, value=float(core.get_setting("sweep_amount")))
        cutoff_in = s2.text_input("Supper cutoff (HH:MM)", value=core.get_setting("supper_cutoff"))
        target_in = s3.number_input("Share target per stock", min_value=1, step=50, value=int(core.get_setting("target_shares")))
        rules_in = st.text_area("Strict rules (one per line)", value="\n".join(core.rules()), height=110)
        t1, t2 = st.columns(2)
        tick_in = t1.text_input("Tracked tickers (comma separated)", value=core.get_setting("tickers"))
        ms_in = t2.text_input("Milestones (comma separated)", value=core.get_setting("milestones"))
        r0, r1_, r2_, r3 = st.columns(4)
        rem_on = r0.checkbox("Daily PC reminder", value=core.get_setting("reminder_enabled") == "1")
        rem_t = r1_.text_input("Start (HH:MM)", value=core.get_setting("reminder_time"))
        rem_u = r2_.text_input("Stop (HH:MM)", value=core.get_setting("reminder_until"))
        rem_r = r3.number_input("Repeat (min)", min_value=1, step=5, value=int(core.get_setting("reminder_repeat_min")))
        l0, l1 = st.columns(2)
        lock_on = l0.checkbox("Monday investment lock", value=core.get_setting("lock_enabled") == "1")
        lock_t = l1.text_input("Lock time on Monday (HH:MM)", value=core.get_setting("lock_time"))
        if st.form_submit_button("Save settings", type="primary"):
            if not all(HHMM.match(x) for x in (cutoff_in, rem_t, rem_u, lock_t)):
                st.error("Times must be 24h HH:MM, e.g. 10:00.")
            else:
                for key, val in (("sweep_amount", sweep_amt), ("supper_cutoff", cutoff_in),
                                 ("rules", json.dumps([x.strip() for x in rules_in.splitlines() if x.strip()])),
                                 ("tickers", tick_in.upper()), ("target_shares", int(target_in)),
                                 ("milestones", ms_in), ("reminder_enabled", "1" if rem_on else "0"),
                                 ("reminder_time", rem_t), ("reminder_until", rem_u),
                                 ("reminder_repeat_min", int(rem_r)), ("lock_enabled", "1" if lock_on else "0"),
                                 ("lock_time", lock_t)):
                    core.set_setting(key, val)
                st.rerun()

    b1, b2 = st.columns(2)
    if b1.button("Test daily popup"):
        threading.Thread(target=services.popup, args=("Test reminder.",), daemon=True).start()
    if b2.button("Test Monday lock overlay (has a Close button)"):
        services.spawn_overlay(test=True)

    with st.form("manual", clear_on_submit=True):
        st.markdown("**Manual order entry** (bonus shares or corrections; does not unlock the Monday lock)")
        q1, q2, q3, q4, q5 = st.columns(5)
        m_day = q1.date_input("Date", value=date.today(), key="m_day")
        m_t = q2.text_input("Ticker", value="SCOM", key="m_t")
        m_side = q3.selectbox("Type", ["BUY", "SELL", "BONUS"])
        m_sh = q4.number_input("Shares", min_value=0.000001, value=1.0, format="%.6f")
        m_pr = q5.number_input("Price (KES)", min_value=0.0, step=0.05, format="%.2f")
        m_fee = st.number_input("Fees (KES)", min_value=0.0, step=1.0)
        m_note = st.text_input("Note", key="m_note")
        if st.form_submit_button("Add manual order") and m_t.strip():
            core.add_manual_order(m_day.isoformat(), m_t, m_side, m_sh, m_pr, m_fee, m_note)
            st.rerun()
    x1, x2 = st.columns(2)
    del_ref = x1.text_input("Delete an order by ref")
    if x1.button("Delete order") and del_ref.strip():
        core.delete_order(del_ref.strip())
        st.rerun()
    del_dv = x2.number_input("Delete dividend by id", min_value=0, step=1)
    if x2.button("Delete dividend") and del_dv:
        core.delete_dividend(del_dv)
        st.rerun()

    st.markdown("**Network**")
    with st.form("net"):
        n1, n2 = st.columns(2)
        host_in = n1.selectbox("Trigger server listens on", ["0.0.0.0", "127.0.0.1"],
                               index=0 if core.get_setting("bind_host") == "0.0.0.0" else 1,
                               help="127.0.0.1 turns the phone sync off.")
        port_in = n2.number_input("Port", min_value=1024, max_value=65535, value=int(port))
        if st.form_submit_button("Save network settings"):
            core.set_setting("bind_host", host_in)
            core.set_setting("port", int(port_in))
            st.success("Saved. Restart the app to apply.")
    if st.button("Regenerate token (phone URLs stop working until updated)"):
        core.set_setting("token", secrets.token_urlsafe(18))
        st.rerun()

    st.markdown("**Emergency skip for this week's Monday lock** (logged and visible, ends the lock)")
    phrase = st.text_input(f"Type exactly: {core.SKIP_PHRASE}", key="skip_phrase")
    if st.button("Skip this week"):
        if phrase.strip() == core.SKIP_PHRASE:
            core.skip_week()
            st.rerun()
        else:
            st.error("Phrase did not match.")
    sk = core.skipped_weeks()
    if sk:
        st.caption("Skipped weeks: " + ", ".join(s["week"] for s in sk))

    e1, e2, e3 = st.columns(3)
    e1.download_button("Orders CSV", core.table_df("orders").to_csv(index=False), "orders.csv", "text/csv")
    e2.download_button("Dividends CSV", core.table_df("dividends").to_csv(index=False), "dividends.csv", "text/csv")
    e3.download_button("Daily log CSV", core.table_df("daily_log").to_csv(index=False), "daily_log.csv", "text/csv")
    st.caption(f"All data stays in: {core.DATA_DIR} ({stg['mode']}). Daily snapshots (local only) go to the backups subfolder; use Backup & Restore above for portable copies.")
