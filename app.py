"""app.py - single-page investment & discipline command center (Streamlit)."""
from __future__ import annotations

import os
import sys
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

import core
import services

st.set_page_config(page_title="Command Center", page_icon="📈", layout="wide")
for _k in ("GITHUB_TOKEN", "GIST_ID"):  # Streamlit Cloud secrets -> environment
    try:
        if _k in st.secrets:
            os.environ[_k] = str(st.secrets[_k])
    except Exception:  # noqa: BLE001  (no secrets file locally)
        pass


@st.cache_resource
def _boot() -> str:
    return core.bootstrap()


_boot_msg = _boot()
core.init_db()


@st.cache_resource
def _start_services() -> bool:
    return services.ensure_started()


_start_services()

st.markdown("""<style>
[data-testid="stMetric"]{background:rgba(128,128,128,.08);border-left:4px solid #1D63ED;
padding:10px 14px;border-radius:10px}
.block-container{padding-top:1.4rem}
</style>""", unsafe_allow_html=True)
st.session_state.setdefault("donut_key", 0)

# ------------------------------------------------------------------ data
orders = core.orders_df()
pos = core.positions(orders)
mmf = float(core.get_setting("mmf_balance", "0") or 0)
slices = [(r.ticker, float(r.spent)) for r in pos.itertuples() if r.spent > 0]
funds = core.get_funds()
slices += [(n, b) for n, b in funds.items() if b > 0]
labels = [s[0] for s in slices]
chart_key = f"donut_{st.session_state.donut_key}"


def read_selection(key: str, valid: list[str]) -> str | None:
    """Read the donut's click selection from widget state (so the chart can dim slices on the same run)."""
    try:
        pts = st.session_state.get(key)["selection"]["points"]
    except Exception:  # noqa: BLE001
        return None
    if not pts:
        return None
    p = pts[0]
    lab = p.get("label")
    if lab is None and "point_index" in p and p["point_index"] < len(valid):
        lab = valid[p["point_index"]]
    return lab if lab in valid else None


selected = read_selection(chart_key, labels)


def build_donut(selected: str | None) -> go.Figure:
    if not slices:
        fig = go.Figure(go.Pie(labels=["No data yet"], values=[1], hole=0.62, marker=dict(colors=["#94A3B8"]),
                               textinfo="none", hoverinfo="skip"))
        center = "KES 0"
    else:
        vals = [s[1] for s in slices]
        base = [core.color_for(l, labels) for l in labels]
        fills = [c if selected in (None, l) else core.hex_rgba(c, 0.25) for l, c in zip(labels, base)]
        fig = go.Figure(go.Pie(
            labels=labels, values=vals, hole=0.62, sort=False, direction="clockwise",
            pull=[0.06 if l == selected else 0 for l in labels], textinfo="label+percent",
            marker=dict(colors=fills, line=dict(color="rgba(128,128,128,0.35)", width=2)),
            hovertemplate="%{label}<br>KES %{value:,.0f}<br>%{percent}<extra></extra>"))
        total = sum(vals)
        if selected:
            v = dict(slices)[selected]
            center = f"<b>{selected}</b><br>KES {v:,.0f}<br>{v / total:.1%}"
        else:
            center = f"<b>KES {total:,.0f}</b><br>total capital"
    fig.update_layout(showlegend=False, height=400, margin=dict(t=10, b=10, l=10, r=10),
                      paper_bgcolor="rgba(0,0,0,0)", annotations=[dict(text=center, x=0.5, y=0.5, showarrow=False,
                                                                      font=dict(size=20))])
    return fig


# ------------------------------------------------------------------ callbacks
SAMPLE_SUBMITTED = ("Your buy order of 27.000000 SCOM shares valued at Ksh 810.00 via UKRDW3SYTM has been "
                    "submitted. Kindly wait for a confirmation message.")
SAMPLE_TRADER = ("You have successfully bought 74.00 of SCOM shares valued at Ksh 2453.10 via transaction code "
                 "UKUDW47784. To check your portfolio go to the M-PESA App> ZiiDi > Trader.")
SAMPLE_EXECUTED = ("Your buy order of 27.000000 SCOM shares valued at Ksh 810.00 via UKRDW3SYTM has been "
                   "executed successfully on {d} at {t}.")


def _paste(kind: str) -> None:
    n = core.now()
    if kind == "trader":
        st.session_state.msg = SAMPLE_TRADER
    else:
        st.session_state.msg = SAMPLE_SUBMITTED if kind == "sub" else SAMPLE_EXECUTED.format(
            d=n.strftime("%d/%m/%Y"), t=n.strftime("%I:%M %p"))


def _process() -> None:
    parsed = core.parse_messages(st.session_state.get("msg", ""))
    if not parsed:
        st.session_state.parse_result = ("warning", "Could not read that message. I look for: 'bought|buy order of N [of] TICKER shares valued at Ksh X'. "
                                                 "Copy the exact text and send it to me.")
        return
    res = []
    for p in parsed:
        res.append(f"{core.save_parsed(p)} ({p['day']} {p['ts']:%H:%M}, KES {p['total_kes']:,.2f}"
                   + (f" @ {p['price']:,.2f}/share)" if p["shares"] else ")"))
    st.session_state.parse_result = ("success", "\n\n".join(res))
    st.session_state.msg = ""


def _reset() -> None:
    st.session_state.donut_key += 1


# ------------------------------------------------------------------ header + KPI strip
st.title("📈 Investment & Discipline Command Center")
ms = core.monday_state()
if ms["state"] == "DUE":
    st.warning("🔒 **Monday 10:00 lock is active** - log this week's investment check-in below.")
elif ms["state"] == "MISSED":
    st.error("⛔ This week's Monday 10:00 investment check-in was missed. Log it as soon as you can.")

stg = core.storage_status()
if stg["remote"]:
    rs = stg["remote_status"]
    badge = ("#16A34A", "#fff", f"🔒 PERMANENT STORAGE ON · auto-saves every change · last save: {rs['at'] or 'on next change'}"
             + ("" if rs["ok"] in (True, None) else f" · ⚠ {rs['msg']}"))
elif stg["ephemeral"]:
    badge = ("#FACC15", "#1f1a00", "⚠️ TEMPORARY STORAGE - a restart ERASES your data. Turn on permanent storage below (2 min).")
else:
    badge = ("#2563EB", "#fff", f"💾 LOCAL DISK · {stg['path']}")
st.markdown(f'<span style="display:inline-block;border-radius:999px;padding:4px 14px;font-size:.82rem;font-weight:700;'
            f'background:{badge[0]};color:{badge[1]}">{badge[2]}</span>', unsafe_allow_html=True)
if "restored" in _boot_msg:
    st.success("Your saved data was restored automatically after the restart.")
elif "error" in _boot_msg or "failed" in _boot_msg:
    st.error(f"Permanent storage problem: {_boot_msg}")

st.session_state.setdefault("restore_n", 0)
need_setup = stg["ephemeral"] and not stg["remote"]
with st.expander("💾 Permanent storage, backup & restore", expanded=need_setup):
    rf = st.session_state.pop("restore_flash", None)
    if rf:
        st.success("Restored: " + ", ".join(f"{t} {n}" for t, n in rf["counts"].items())) if rf["ok"] else st.error(rf["error"])
    if need_setup:
        st.warning("Right now your data lives only in this container and disappears when the app restarts or sleeps.")
    st.markdown("""**Make it permanent (one time, ~2 minutes) - saves every change automatically to a private GitHub Gist:**
1. github.com → **Gists** → create a **secret gist**. File name exactly `tracker_backup.json`, content `{}`. Copy the gist id from its URL.
2. github.com → Settings → Developer settings → **Personal access tokens (classic)** → new token, tick only the **gist** scope.
3. Streamlit Cloud → your app → **Settings → Secrets**, paste (with your values), save:
""")
    st.code('GITHUB_TOKEN = "ghp_xxxxxxxx"\nGIST_ID = "your_gist_id"', language="toml")
    st.caption("After that, every order/check-in is saved within seconds, and a restart restores everything on its own. "
               "A secret gist is unlisted, not password-protected: never share its URL.")
    if stg["remote"] and st.button("Save to permanent storage now"):
        ok, msg = core.remote_push()
        st.success("Saved.") if ok else st.error(msg)
    bc1, bc2 = st.columns(2)
    with bc1:
        st.markdown("**Manual backup file**")
        st.download_button("⬇ Full Backup (JSON)", core.backup_json(), file_name=core.backup_filename(),
                           mime="application/json", type="primary", key="dl_backup")
    with bc2:
        st.markdown("**Restore from Backup (JSON)**")
        up = st.file_uploader("Backup file", type=["json"], key=f"restore_file_{st.session_state['restore_n']}",
                              label_visibility="collapsed")
        if up is not None:
            raw = up.getvalue()
            info = core.inspect_backup(raw)
            if not info["ok"]:
                st.error(info["error"])
            else:
                st.caption(f"Backup from {info['exported_at']}: " + ", ".join(f"{t} {n}" for t, n in info["counts"].items()))
                rmode = st.radio("Mode", ["Replace current data", "Merge into current data"], horizontal=True, key="restore_mode")
                okc = st.checkbox("I understand this changes my current data", key="restore_ok")
                if st.button("Restore now", disabled=not okc, type="primary"):
                    st.session_state["restore_flash"] = core.restore_backup(raw, "replace" if rmode.startswith("Replace") else "merge")
                    st.session_state["restore_n"] += 1
                    st.session_state["restore_ok"] = False
                    st.rerun()

k1, k2, k3, k4 = st.columns(4)
k1.metric("Total Invested", f"KES {pos.spent.sum():,.0f}")
k2.metric("Total Shares Held", f"{pos.shares.sum():,.0f}")
k3.metric("MMF Buffer", f"KES {mmf:,.0f}")
k4.metric("Discipline Streak", f"{core.streak()} days")


# ------------------------------------------------------------------ pending queue (live)
@st.fragment(run_every=1)
def pending_queue() -> None:
    o = core.orders_df()
    p = o[(o.status == "PENDING") & (o.side != "DIVIDEND")]
    st.markdown("##### ⏳ Pending Orders Queue")
    if p.empty:
        st.caption("No pending orders.")
        return
    for r in p.itertuples():
        el = str(timedelta(seconds=max(0, int((core.now() - r.order_ts).total_seconds()))))
        a, b, c = st.columns([3, 1, 1])
        a.markdown(f"**{r.side} {r.shares:,.2f} {r.ticker}** · KES {r.total_kes:,.2f}  \n`{r.ref}` · "
                   f"{r.day} · ⏱ {el}")
        if b.button("✅ Confirm", key=f"ok_{r.ref}"):
            core.set_status(r.ref, "EXECUTED")
            st.rerun(scope="app")
        if c.button("↩ Reverse", key=f"rv_{r.ref}"):
            core.set_status(r.ref, "REVERSED")
            st.rerun(scope="app")


# ------------------------------------------------------------------ detail panel
def show_table(df: pd.DataFrame) -> None:
    if df.empty:
        st.caption("Nothing to show yet.")
        return
    st.dataframe(df, hide_index=True, use_container_width=True)


def feed(o: pd.DataFrame) -> pd.DataFrame:
    f = o[["ts", "day", "side", "ticker", "shares", "total_kes", "price", "fee", "status", "ref"]].copy()
    return f.rename(columns={"ts": "Time", "day": "Day", "side": "Type", "ticker": "Ticker", "shares": "Shares",
                             "total_kes": "KES", "price": "Price/Share", "fee": "Fee", "status": "Status", "ref": "Ref"})


def render_detail(sel: str | None) -> None:
    sched_all = core.dividend_schedule(pos)
    if sel is None:
        st.subheader("All-Portfolio Overview")
        a, b, c = st.columns(3)
        a.metric("Cash invested", f"KES {pos.spent.sum():,.0f}")
        b.metric("Combined shares", f"{pos.shares.sum():,.0f}")
        c.metric("Fees paid", f"KES {pos.fees.sum():,.2f}")
        for r in pos.itertuples():
            st.progress(min(r.shares / core.MILESTONE, 1.0), text=f"{r.ticker}: {r.shares:,.0f} / {core.MILESTONE:,}")
        st.markdown("**Combined dividend calendar**")
        show_table(sched_all[["pay_date", "ticker", "per_share", "shares", "gross", "net"]]
                   if not sched_all.empty else sched_all)
        st.markdown("**Full order feed**")
        show_table(feed(orders))
        st.download_button("⬇ Order feed CSV", feed(orders).to_csv(index=False), "orders_all.csv", "text/csv",
                           key="dl_all")
        st.code(core.summary_text(pos, mmf, sched_all, funds=funds), language="text")
        return

    if sel in funds:
        bal = funds[sel]
        st.subheader(f"{sel} - Cash Fund")
        total = sum(v for _, v in slices)
        a, b = st.columns(2)
        a.metric("Balance", f"KES {bal:,.0f}")
        b.metric("Share of capital", f"{bal / total:.1%}" if total else "-")
        st.caption("Change it in ➕ Add Program / Set Holdings below.")
        st.code(f"{sel}: KES {bal:,.2f}", language="text")
        return

    row = pos[pos.ticker == sel]
    r = row.iloc[0] if not row.empty else None
    sh = float(r.shares) if r is not None else 0.0
    st.subheader(f"{sel} - Asset Drill-Down")
    a, b, c, d = st.columns(4)
    a.metric("Shares owned", f"{sh:,.0f}")
    b.metric("KES spent", f"{r.spent:,.0f}" if r is not None else "0")
    c.metric("Avg buy price", f"{r.avg_price:,.2f}" if r is not None else "0")
    d.metric("Fees paid", f"{r.fees:,.2f}" if r is not None else "0")
    st.progress(min(sh / core.MILESTONE, 1.0), text=f"{sh:,.0f} / {core.MILESTONE:,} shares "
                                                   f"({sh / core.MILESTONE:.1%}) · {max(core.MILESTONE - sh, 0):,.0f} to go")
    sched = core.dividend_schedule(pos, sel)
    st.markdown(f"**Dividend schedule** · projected net payout (after {core.get_setting('tax_pct', '5')}% tax): "
                f"**KES {sched.net.sum():,.2f}**")
    show_table(sched[["pay_date", "per_share", "shares", "gross", "tax", "net"]] if not sched.empty else sched)
    st.markdown("**Transactions**")
    tx = feed(orders[orders.ticker == sel])
    show_table(tx)
    st.markdown("**Time-horizon breakdown (Day → Week → Month → Year)**")
    show_table(core.horizon_summary(orders, sel))
    st.download_button(f"⬇ {sel} transactions CSV", tx.to_csv(index=False), f"orders_{sel}.csv", "text/csv",
                       key=f"dl_{sel}")
    st.code(core.summary_text(pos, mmf, sched, sel), language="text")


# ------------------------------------------------------------------ middle command zone
left, right = st.columns([1.05, 1], gap="large")
with left:
    with st.container(border=True):
        st.plotly_chart(build_donut(selected), use_container_width=True, on_select="rerun",
                        selection_mode="points", key=chart_key)
        if selected:
            st.button("↺ Reset to Overview", on_click=_reset, type="primary")
        else:
            st.caption("Click a slice to drill down into that asset.")
    with st.container(border=True):
        st.markdown("##### 📋 Paste M-PESA / Ziidi Order Message")
        st.text_area("Paste M-PESA / Ziidi Order Message", key="msg", height=120, label_visibility="collapsed",
                     placeholder="Your buy order of 27.000000 SCOM shares valued at Ksh 810.00 via ... ")
        b1, b2, b3, b4 = st.columns(4)
        b1.button("Parse & Save", on_click=_process, type="primary", use_container_width=True)
        b2.button("Paste Sample", on_click=_paste, args=("sub",), use_container_width=True)
        b3.button("Executed Sample", on_click=_paste, args=("exe",), use_container_width=True)
        b4.button("Ziidi Trader Sample", on_click=_paste, args=("trader",), use_container_width=True)
        res = st.session_state.pop("parse_result", None)
        if res:
            getattr(st, res[0])(res[1])
    with st.container(border=True):
        pending_queue()
with right:
    with st.container(border=True):
        render_detail(selected)

# ------------------------------------------------------------------ add program / set holdings
pf = st.session_state.pop("prog_flash", None)
if pf:
    st.success(pf)
with st.expander("➕ Add Program / Set Holdings (new stock or cash fund)", expanded=(pos.empty and sum(funds.values()) == 0)):
    st.caption("Enter what you hold RIGHT NOW. History is kept: the difference is saved as one OPEN- entry "
               "(delete that ref in Settings to undo). New message pastes keep adding on top automatically.")
    ptype = st.radio("Program type", ["Shares (NSE stock, e.g. SCOM, ABSA)", "Cash fund (e.g. Ziidi MMF)"], horizontal=True,
                     key="ptype")
    if ptype.startswith("Shares"):
        with st.form("prog_shares", clear_on_submit=True):
            f1, f2, f3 = st.columns(3)
            pt = f1.text_input("Ticker", placeholder="SCOM")
            psh = f2.number_input("Shares I hold now", min_value=0.0, step=1.0, format="%g")
            pc = f3.number_input("KES paid for the shares being added (for chart & avg price)", min_value=0.0, step=100.0)
            if st.form_submit_button("Save holding", type="primary"):
                try:
                    st.session_state["prog_flash"] = core.set_holding(pt, psh, pc)
                    st.rerun()
                except ValueError as e:
                    st.error(str(e))
    else:
        with st.form("prog_fund", clear_on_submit=True):
            g1, g2 = st.columns(2)
            fn = g1.text_input("Fund name", value=core.MMF_LABEL)
            fb = g2.number_input("Balance now (KES)", min_value=0.0, step=100.0, value=float(funds.get(core.MMF_LABEL, 0.0)))
            if st.form_submit_button("Save fund", type="primary"):
                try:
                    st.session_state["prog_flash"] = core.set_fund(fn, fb)
                    st.rerun()
                except ValueError as e:
                    st.error(str(e))
    mine = [{"Program": r.ticker, "Type": "Shares", "Holding": f"{r.shares:,.2f}", "KES": f"{r.spent:,.2f}"} for r in pos.itertuples()]
    mine += [{"Program": n, "Type": "Cash fund", "Holding": "-", "KES": f"{b:,.2f}"} for n, b in funds.items()]
    st.dataframe(pd.DataFrame(mine), hide_index=True, use_container_width=True) if mine else None

# ------------------------------------------------------------------ lower zone
st.divider()
low1, low2 = st.columns(2, gap="large")
with low1, st.container(border=True):
    st.markdown("##### 🗓️ Time Rollups" + (f" · {selected}" if selected and selected not in funds else ""))
    period = st.radio("Horizon", ["Day", "Week", "Month", "Year"], horizontal=True, key="period",
                      label_visibility="collapsed")
    ru = core.rollup(orders, period, selected if selected not in (None, *funds) else None)
    if ru.empty:
        st.caption("No executed buys yet.")
    else:
        piv = ru.pivot_table(index="period", columns="bucket", values="kes", aggfunc="sum", fill_value=0)
        colors = {"Monday lock": "#1D63ED", "Mid-week top-up": "#FACC15", "Other": "#94A3B8"}
        fig = go.Figure([go.Bar(x=piv.index, y=piv[b], name=b, marker_color=colors[b]) for b in colors if b in piv])
        fig.update_layout(barmode="stack", height=260, margin=dict(t=10, b=10, l=10, r=10),
                          paper_bgcolor="rgba(0,0,0,0)", legend=dict(orientation="h", y=-0.2),
                          yaxis_title="KES")
        st.plotly_chart(fig, use_container_width=True)
        mid = ru[ru.bucket == "Mid-week top-up"]
        st.caption(f"Mid-week top-ups (Tue-Thu): {len(mid)} buys · KES {mid.kes.sum():,.0f}")
        agg = ru.groupby("period").agg(KES=("kes", "sum"), Shares=("shares", "sum"), Buys=("kes", "count"))
        st.dataframe(agg.reset_index().sort_values("period", ascending=False), hide_index=True,
                     use_container_width=True)

with low2, st.container(border=True):
    st.markdown("##### 🔥 Daily Discipline & Monday 10:00 Lock")
    today = core.get_daily()
    sweep_kes = int(float(core.get_setting("sweep_kes", "200") or 200))
    d1, d2 = st.columns(2)
    sw = d1.checkbox(f"KES {sweep_kes} sweep done", value=bool(today["sweep"]), key=f"sw_{today['day']}")
    sp = d2.checkbox("Supper rule kept", value=bool(today["supper"]), key=f"sp_{today['day']}")
    note = st.text_input("Note (optional)", value=today.get("note") or "", key=f"nt_{today['day']}")
    if st.button("Save today's check-in", type="primary"):
        core.record_daily(sw, sp, sweep_kes if sw else 0, note)
        st.rerun()
    st.caption("Last 14 days: " + " ".join("🟩" if ok else "⬜" for _, ok in core.last_days(14)))
    st.markdown({"DONE": "**Monday check-in:** ✅ done this week", "DUE": "**Monday check-in:** 🔒 DUE now",
                 "UPCOMING": "**Monday check-in:** opens at 10:00 today",
                 "MISSED": "**Monday check-in:** ⛔ missed this week"}[ms["state"]])
    if ms["state"] != "DONE":
        m1, m2 = st.columns([1, 1])
        mk = m1.number_input("Top-up KES", min_value=0.0, step=100.0, key="mon_kes")
        if m2.button("Log Monday 10:00 check-in", use_container_width=True):
            core.record_monday(mk, "")
            st.rerun()

with st.expander("📲 Device Sync - Windows popup & Android MacroDroid"):
    token, ip = core.get_token(), services.lan_ip()
    base = f"http://{ip}:{services.PORT}"
    st.markdown("Endpoints are protected by the token below. Keep them on your home Wi-Fi - **do not port-forward**.")
    st.code(token, language="text")
    st.code(f"{base}/status?token={token}\n{base}/checkin?token={token}&kind=daily\n"
            f"{base}/checkin?token={token}&kind=monday&kes=1000", language="text")
    st.markdown("""
**MacroDroid (Android):** create a macro → Trigger *Day/Time* 20:00 daily (and Mondays 10:00) → Action *HTTP Request*
GET the `/status` URL → Constraint/If `response contains "alert":true` → Action *Display Notification* or *Alarm*.
For a one-tap done button use a second macro (widget/notification button) that GETs `/checkin?...&kind=daily`
(a bare check-in marks sweep and supper both done; add `&sweep=0` or `&supper=0` to override).

**Windows:** `launcher.py` / the `.exe` starts the server and shows a popup at 20:00 (daily) and Monday 10:00 when due.
Phone and PC must be on the same network; allow Python/the exe through Windows Firewall (Private networks only).
Set `TRACKER_HOST=127.0.0.1` to disable phone access, `TRACKER_PORT` to change the port.
""")
    if not services.PORT:
        st.error("Service port not configured.")
    if st.button("Regenerate token"):
        core.new_token()
        st.rerun()

with st.expander("⚙️ Settings, dividends & data tools"):
    with st.form("settings"):
        s1, s2, s3, s4 = st.columns(4)
        v_mmf = s1.number_input("MMF buffer (KES)", min_value=0.0, value=mmf, step=100.0)
        v_fee = s2.number_input("Est. fee % per trade", min_value=0.0, value=float(core.get_setting("fee_pct", "0")),
                                step=0.01)
        v_tax = s3.number_input("Dividend tax %", min_value=0.0, value=float(core.get_setting("tax_pct", "5")),
                                step=0.5)
        v_sw = s4.number_input("Daily sweep (KES)", min_value=0.0, value=float(sweep_kes), step=10.0)
        if st.form_submit_button("Save settings"):
            for k, v in (("mmf_balance", v_mmf), ("fee_pct", v_fee), ("tax_pct", v_tax), ("sweep_kes", v_sw)):
                core.set_setting(k, v)
            st.rerun()
    st.markdown("**Add dividend schedule entry**")
    with st.form("div", clear_on_submit=True):
        f1, f2, f3, f4 = st.columns(4)
        dt = f1.text_input("Ticker", placeholder="SCOM")
        dps = f2.number_input("Dividend / share (KES)", min_value=0.0, step=0.1)
        dd = f3.date_input("Pay date")
        dn = f4.text_input("Note")
        if st.form_submit_button("Add dividend") and dt.strip():
            core.add_dividend(dt, dps, dd, dn)
            st.rerun()
    all_div = core.dividend_schedule(pos)
    if not all_div.empty:
        show_table(all_div[["id", "ticker", "pay_date", "per_share", "net", "note"]])
        did = st.selectbox("Delete dividend id", all_div.id.tolist(), key="del_div")
        if st.button("Delete dividend"):
            core.delete_dividend(int(did))
            st.rerun()
    if not orders.empty:
        st.markdown("**Fix a wrong entry**")
        ref = st.selectbox("Order ref", orders.ref.tolist(), key="del_ref")
        e1, e2 = st.columns(2)
        if e1.button("Delete order"):
            core.delete_order(ref)
            st.rerun()
        e2.download_button("⬇ Full backup CSV", orders.drop(columns=["raw"]).to_csv(index=False), "orders_backup.csv",
                           "text/csv", key="dl_orders_csv")
