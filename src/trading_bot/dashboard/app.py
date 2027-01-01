"""The dashboard page. Start it with `python -m trading_bot dashboard`.

It displays what data.py loads. Its only button writes AI notes (actions.py). Do not
add controls that trade, cancel or change settings.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import altair as alt
import pandas as pd
import streamlit as st

from trading_bot.config import DEFAULT_CONFIG, ConfigError, Settings, load_settings
from trading_bot.dashboard import actions, data
from trading_bot.portfolio import LedgerError
from trading_bot.scheduler import ET, SystemClock
from trading_bot.storage import StorageError

REFRESH_SECONDS = 60
LEVELS = {
    "good": (":material/check_circle:", "green"),
    "warning": (":material/warning:", "orange"),
    "critical": (":material/error:", "red"),
    "idle": (":material/schedule:", "gray"),
}


def main() -> None:
    st.set_page_config("Paper trading bot", ":material/monitoring:", layout="wide")
    try:
        settings = _settings(*sys.argv[1:3])
        title, ledger_id = _choose_ledger(settings)
        _page(settings, title, ledger_id)
    except ConfigError as exc:
        st.error(f"Settings problem: {exc}")
    except StorageError as exc:
        st.error(f"Database problem: {exc}")


def _settings(config: str = str(DEFAULT_CONFIG), backend: str = "") -> Settings:
    settings = load_settings(Path(config))
    if backend:
        settings = replace(settings, storage=replace(settings.storage, backend=backend))
    return settings


def _choose_ledger(settings: Settings) -> tuple[str, str]:
    with st.sidebar:
        st.header("What to show")
        source = st.radio("Ledger", ["Paper account", "Simulated run"], label_visibility="collapsed")
        if source == "Paper account":
            return "Paper account", data.paper_ledger(settings)
        runs = _simulated_runs(settings)
        if not runs:
            st.info("No simulated runs yet.")
            return "Simulated run", "none"
        run = st.selectbox(
            "Run", runs, format_func=lambda r: f"{_when(r.started_at)} ({r.run_id[:6]})")
        return "Simulated run", run.strategy_id


@st.cache_data(ttl=REFRESH_SECONDS, show_spinner="Loading runs")
def _simulated_runs(settings: Settings) -> list[data.RunRecord]:
    return data.simulated_runs(settings)


# Shorter than the refresh, so each automatic refresh reads fresh data.
@st.cache_data(ttl=REFRESH_SECONDS / 2, show_spinner="Reading the database")
def _load(settings: Settings, ledger_id: str) -> data.LedgerView:
    return data.load_ledger(settings, ledger_id, SystemClock().now())


@st.fragment(run_every=REFRESH_SECONDS)
def _page(settings: Settings, title: str, ledger_id: str) -> None:
    st.title(title)
    try:
        view = _load(settings, ledger_id)
    except StorageError as exc:
        st.error(f"Database problem: {exc}")
        view = None
    except LedgerError as exc:
        st.error(f"The saved fills do not add up: {exc}")
        view = None
    names = ["Overview", "Trades", "Sessions and risk", "Backtests", "Costs", "AI notes", "ML practice", "Scanner"]
    overview, trades, sessions, backtests, costs, notes, practice, scanner = st.tabs(names)
    if view:
        with overview:
            _overview(settings, view, live=ledger_id == data.paper_ledger(settings))
        with trades:
            _trades(view)
        with sessions:
            _sessions(view)
        with costs:
            _costs(settings, view)
    with backtests:
        _backtests()
    with notes:
        _notes(settings)
    with practice:
        _practice()
    with scanner:
        _scanner(settings)


def _overview(settings: Settings, view: data.LedgerView, live: bool) -> None:
    now = SystemClock().now()
    with st.container(horizontal=True):
        if live:
            level, text = data.session_status(view, now)
            _badge(level, text)
            if settings.storage.kill_switch_path.exists():
                _badge("warning", "Kill switch on: no new purchases")
        if view.days and view.days[-1][0].loss_locked:
            _badge("warning", f"Daily loss limit reached on {view.days[-1][0].session_date}")
    st.caption(f"Pretend money, read-only page. Last read {_when(view.loaded_at)} ET.")

    equity, change = view.equity, None
    if equity is not None:
        change = equity - view.start_value
    tiles = st.columns(4)
    tiles[0].metric("Portfolio value", _money(equity),
                    None if change is None else f"{change:+.2f} since the start",
                    delta_color="off" if not change else "normal",
                    delta_arrow="off" if not change else "auto")
    tiles[1].metric("Profit from finished sales", _money(view.realized))
    tiles[2].metric("Profit on open positions", _money(view.unrealized))
    tiles[3].metric("Cash", _money(view.cash), help="Includes sale money that has not settled yet.")
    if view.unsettled:
        st.caption(f"{_money(view.unsettled)} of the cash settles on the next trading day.")

    st.subheader("Open positions")
    exposed = [p.symbol for p in view.positions if not p.protected]
    if exposed:
        st.error(f"No working stop: {', '.join(exposed)}", icon=":material/error:")
    _table([{
        "Symbol": p.symbol, "Shares": _plain(p.qty), "Average price": _price(p.avg_price),
        "Last price": _price(p.mark), "Priced at (ET)": _when(p.marked_at),
        "Profit": _money(p.unrealized), "Protection": p.protection,
    } for p in view.positions], "No open positions.")

    st.subheader("Portfolio value by session")
    if len(view.days) < 2:
        if live:
            st.info("The chart appears after the second session.")
    else:
        frame = pd.DataFrame({
            "Session": [d.session_date.isoformat() for d, _ in view.days],
            "Value": [float(d.ending_equity) for d, _ in view.days],
        })
        _line(frame, "Session:O", "Value", float(view.start_value), "Starting value")
    _table([{
        "Session": d.session_date.isoformat(), "Started at": _money(d.baseline_equity),
        "Ended at": _money(d.ending_equity), "Change": _money(d.ending_equity - d.baseline_equity),
        "From sales": _money(d.realized_pnl), "Loss limit reached": "Yes" if d.loss_locked else "No",
    } for d, _ in reversed(view.days)], "No sessions yet.")


def _trades(view: data.LedgerView) -> None:
    st.subheader("Finished trades")
    _table([{
        "Symbol": t.symbol, "Bought (ET)": _when(t.entered), "Sold (ET)": _when(t.exited),
        "Paid": _money(t.cost), "Received": _money(t.proceeds), "Profit": _money(t.pnl),
        "Return": f"{t.pnl / t.cost:+.2%}", "Why it was sold": t.exit_reason,
    } for t in view.closed], "No finished trades yet.")

    st.subheader("Signals")
    _table([{
        "Bar ended (ET)": _when(s.bar_end), "Symbol": s.symbol, "Signal": _words(s.action),
        "Price": _price(s.price), "Reason": s.reason,
    } for s in view.signals], "No signals yet.")

    st.subheader("Orders")
    _table([{
        "Created (ET)": _when(o.created_at), "Symbol": o.symbol, "Side": _words(o.side),
        "Purpose": _words(o.purpose), "Type": _words(o.order_type), "Shares": _plain(o.qty),
        "Filled": _plain(o.filled_qty), "Limit": _price(o.limit_price),
        "Stop": _price(o.stop_price), "Status": _words(o.status), "Reason": o.reason,
    } for o in view.orders], "No orders yet.")

    st.subheader("Fills")
    _table([{
        "Filled (ET)": _when(f.filled_at), "Symbol": f.symbol, "Side": _words(f.side),
        "Shares": _plain(f.qty), "Price": _price(f.price), "Amount": _money(f.qty * f.price),
    } for f in reversed(view.fills)], "No fills yet.")


def _sessions(view: data.LedgerView) -> None:
    st.subheader("Risk events")
    _table([{
        "Time (ET)": _when(e.occurred_at), "Severity": _words(e.severity),
        "Event": _words(e.kind), "Symbol": e.symbol or "", "Details": e.message,
    } for e in view.events], "No risk events.")
    st.subheader("Bot runs")
    _table([{
        "Started (ET)": _when(r.started_at), "Finished (ET)": _when(r.finished_at) or (
            "" if r.status == "RUNNING" else "Not recorded"),
        "Status": _words(r.status), "Mode": _words(r.mode),
    } for r in view.runs], "No runs yet.")


def _backtests() -> None:
    reports = data.backtest_reports()
    if not reports:
        st.info("No saved backtests yet.")
        return
    st.caption("Past results do not predict future ones. Pass marks were fixed before each run.")
    _table([{
        "Test": r.title, "Overall": {True: "Pass", False: "Fail", None: "Unknown"}[r.passed],
        "Marks passed": f"{sum(ok for ok, _ in r.marks)} of {len(r.marks)}",
        "Known problem": "Yes, see details" if r.note else "",
    } for r in reports], "")
    report = st.selectbox("Details", reports, format_func=lambda r: r.title)
    if report.note:
        st.warning(report.note)
    for ok, name in report.marks:
        icon, color = LEVELS["good" if ok else "critical"]
        st.markdown(f":{color}[{icon}] {'Pass' if ok else 'Fail'}: {name}")
    if report.trades:
        st.subheader("Running profit in this backtest")
        curve = data.trade_curve(report.trades)
        frame = pd.DataFrame(curve, columns=["Date", "Profit"])
        frame["Date"] = pd.to_datetime(frame["Date"], utc=True)
        _line(frame, "Date:T", "Profit", 0.0, "Break-even")
        st.caption(f"{len(curve)} trades on a $200 portfolio, at base costs, "
                   "added up as each trade finished.")
    with st.expander("Full report"):
        st.code(report.text, language=None)


def _notes(settings: Settings) -> None:
    ai = settings.research
    if st.button("Run research", icon=":material/article:", disabled=ai.provider == "none",
                 help="Reads recent news and writes new notes. It cannot trade."):
        with st.spinner("Reading the news and writing notes. This can take a few minutes."):
            config = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_CONFIG
            # Kept in the session, because a page refresh may follow at once.
            st.session_state.research = actions.run_research(config)
    if ai.provider == "anthropic":
        st.caption(f"Each run can cost money ({ai.model}). Limits: {ai.max_calls_per_day} AI calls "
                   f"a day and \\${ai.monthly_cost_limit} a month. News it has already read is free.")
    if "research" in st.session_state:
        worked, message = st.session_state.research
        st.text(message if worked else f"Not finished: {message}")
    report = data.latest_json(data.RESEARCH)
    if report is None:
        st.info("No AI notes yet. They are optional: see the AI notes section of README.md.")
        return
    created = datetime.fromisoformat(report["created_at"])
    st.caption(f"Written by an AI ({report['provider']}, {report['model']}) from news read "
               f"{_when(created)} ET. It can be wrong. This is not advice, and the bot ignores it.")
    # Everything below comes from outside, so it is never rendered as Markdown.
    for result in report["symbols"]:
        with st.container(border=True):
            st.subheader(result["symbol"])
            st.text(f"News tone: {result['tone']}" if result["tone"] else
                    result["status"].capitalize())
            titles = {a["id"]: a["headline"] for a in result["articles"]}
            for point in result["points"]:
                st.text(f"\u2022 {point['text']}")
                st.text("   From: " + "; ".join(titles.get(i, "?") for i in point["articles"]))
            if result["removed"]:
                st.caption(f"{result['removed']} point(s) removed because they failed the checks.")
            _table([{
                "Published (ET)": _when(datetime.fromisoformat(a["published"])),
                "Headline": a["headline"], "Source": a["source"],
                "Used": "No: contains text aimed at an AI" if a["held_back"] else "Yes",
            } for a in result["articles"]], "")


def _scanner(settings: Settings) -> None:
    scan = data.latest_json(data.SCANNER)
    if scan is None:
        st.info("No scan yet. Run the scan command in a terminal, outside market hours.")
        return
    st.caption(f"Stocks that are suitable to trade, from prices up to {scan['last_session']}. "
               "This does not predict which will go up, and it never changes the bot's list.")
    now = set(settings.paper.watchlist)

    def rows(stocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{
            "Symbol": s["symbol"], "Name": s["name"],
            "Bot watches it": "Yes" if s["symbol"] in now else "No",
            "Price": _money(Decimal(str(s["price"]))),
            "Traded per day": f"${s['dollars'] / 1e9:.1f}B", "Moves per day": f"{s['atr']:.1%}",
            "Spread": "" if s["spread_bps"] is None else f"{s['spread_bps'] / 100:.3f}%",
            "Live prices": f"{s['live']:.0%}" if s["live"] else "",
            "Moves together with": s["together_with"], "Refused because": s["reason"],
        } for s in stocks]

    _table([{k: v for k, v in r.items() if k != "Refused because"} for r in rows(scan["stocks"])],
           "No stock passed.")
    with st.expander("How the list was narrowed down"):
        _table([{"Filter": label, "Stocks left": count} for label, count in scan["funnel"]], "")
    with st.expander("Refused at the last steps"):
        _table([{k: v for k, v in r.items() if k not in ("Bot watches it", "Moves together with")}
                for r in rows(scan["rejected"])], "None.")


def _practice() -> None:
    trials = [t for t in map(data.shadow_report, data.SHADOW) if t]
    if not trials:
        st.info("ML practice is off. See the Machine learning section of README.md.")
        return
    st.caption("What the machine learning models would have bought. No orders were placed. "
               "Each trial is judged once, on its own trades. Do not pick the one that is ahead.")

    def average(value: float | None) -> str:
        return "" if value is None else f"{value:+.3%}"

    _table([{
        "Trial": f"{s['name']}: {s['title']}", "Sessions": s["sessions"],
        "Trades": f"{s['trades']} of {s['needed']}",
        "Result, normal costs": _money(Decimal(str(s.get("profit_base", 0)))),
        "Per trade": average(s.get("average_base")),
        "Result, high costs": _money(Decimal(str(s.get("profit_harsh", 0)))),
        "Per trade, high costs": average(s.get("average_harsh")), "Verdict": s["verdict"],
    } for s, _, _ in trials], "")
    for summary, text, trades in trials:
        st.subheader(f"Trial {summary['name']}: {summary['title']}")
        _table([{
            "Would buy (ET)": _when(datetime.fromisoformat(t["signal_at"])), "Symbol": t["symbol"],
            "Would sell (ET)": _when(datetime.fromisoformat(t["exited"])),
            "Price": _price(Decimal(t["entry_price"])),
            "Result": f"{float(t['net_return']):+.2%}",
        } for t in trades], "It has not wanted to buy anything yet.")
        with st.expander("Full report"):
            st.code(text, language=None)


def _costs(settings: Settings, view: data.LedgerView) -> None:
    c = data.estimate_costs(view.fills)
    tiles = st.columns(3)
    tiles[0].metric("Services per month", _money(settings.dashboard.monthly_service_cost))
    tiles[1].metric("Estimated sale fees", _money(c.fees))
    tiles[2].metric("Estimated slippage", _money(c.slippage))
    st.markdown(
        f"- **Services** is the number you set as `dashboard.monthly_service_cost` in "
        f"`config/settings.yaml`. The page cannot see your bills.\n"
        f"- **Fees and slippage** are estimates of what this ledger's {c.sales} sale orders and "
        f"{_money(c.traded).replace('$', chr(92) + '$')} of trading could have cost with real "
        f"money, using the backtest's assumptions. They are not subtracted from the results "
        f"on this page."
    )


def _line(frame: pd.DataFrame, x: str, y: str, reference: float, reference_name: str) -> None:
    dark = st.context.theme.type == "dark"
    color, muted = ("#338ced", "#9c9c9c") if dark else ("#257de0", "#666666")
    ticks = {"format": "%Y", "tickCount": "year"} if x.endswith(":T") else {}
    axis = alt.X(x, title=None, axis=alt.Axis(grid=False, labelAngle=0, labelOverlap=True, **ticks))
    tip = [alt.Tooltip(x), alt.Tooltip(f"{y}:Q", format="$,.2f")]
    values = alt.Y(f"{y}:Q", title=None, scale=alt.Scale(zero=False), axis=alt.Axis(format="$,.2f"))
    hover = alt.selection_point(nearest=True, on="pointerover", encodings=["x"], empty=False)
    base = alt.Chart(frame).encode(x=axis)
    line = base.mark_line(color=color, strokeWidth=2).encode(y=values)
    points = base.mark_point(color=color, filled=True, size=70).encode(
        y=values, tooltip=tip, opacity=alt.condition(hover, alt.value(1), alt.value(0)),
    ).add_params(hover)
    level = alt.Chart(pd.DataFrame({"y": [reference], "name": [reference_name]}))
    rule = level.mark_rule(color=muted, strokeWidth=1).encode(y="y:Q")
    label = level.mark_text(color=muted, align="right", dy=-7, fontSize=12).encode(
        y="y:Q", x=alt.value("width"), text="name:N")
    st.altair_chart(rule + label + line + points, width="stretch", height=280)


def _table(rows: Sequence[dict[str, Any]], empty: str) -> None:
    if rows:
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    else:
        st.caption(empty)


def _badge(level: str, text: str) -> None:
    icon, color = LEVELS[level]
    st.badge(text, icon=icon, color=color)


def _money(value: Decimal | None) -> str:
    if value is None:
        return "Not priced yet"
    rounded = round(value, 2)
    return f"{'-' if rounded < 0 else ''}${abs(rounded):,.2f}"


def _price(value: Decimal | None) -> str:
    """Two decimals, or up to four when the price needs them."""
    if value is None:
        return ""
    return f"${value:,.2f}" if value == round(value, 2) else f"${value:,.4f}"


def _plain(value: Decimal) -> str:
    return f"{value.normalize():f}"


def _when(value: datetime | None) -> str:
    return "" if value is None else f"{value.astimezone(ET):%Y-%m-%d %H:%M}"


def _words(value: str) -> str:
    return str(value).replace("_", " ").capitalize()


main()
