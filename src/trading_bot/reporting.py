"""Plain-text end-of-session report."""

from __future__ import annotations

from .engine import TradingEngine
from .models import OrderStatus
from .scheduler import ET


def session_report(engine: TradingEngine) -> str:
    today = engine.plan.session.date
    ledger, daily = engine.ledger, engine.daily
    unprotected = engine.unprotected()
    kind = "ALPACA PAPER" if engine.settings.mode == "paper" else "dry run, simulated fills"
    lines = [
        "",
        f"=== Session report {today} ({kind}) ===",
        f"Baseline equity : ${daily.baseline_equity:.2f}",
        f"Ending equity   : ${daily.ending_equity:.2f}",
        f"Day P&L         : ${daily.ending_equity - daily.baseline_equity:.2f}"
        f" (realized ${daily.realized_pnl:.2f}, open positions ${daily.unrealized_pnl:.2f})",
        f"Cash            : ${ledger.cash:.2f}"
        f" (${ledger.unsettled_cash(today):.2f} not yet settled)",
        f"Loss lock       : {'ON' if daily.loss_locked else 'off'}",
        "",
        "Orders:",
    ]
    orders = [o for o in engine.storage.orders() if o.session_date == today]
    for o in orders:
        when = o.created_at.astimezone(ET).strftime("%H:%M")
        lines.append(f"  {when} {o.side:<4} {o.qty} {o.symbol} {o.order_type} {o.status} (filled {o.filled_qty})")
        lines.append(f"        why: {o.reason}")
    if not orders:
        lines.append("  none")
    unresolved = [o for o in engine.storage.orders() if o.status is OrderStatus.UNKNOWN]
    if unresolved:
        lines.append(f"  WARNING: {len(unresolved)} order(s) have an unknown outcome")

    lines += ["", "Open positions:"]
    for symbol, p in ledger.positions.items():
        guard = "NO WORKING STOP" if symbol in unprotected else "broker-held stop"
        lines.append(f"  {symbol}: {p.qty} @ avg {p.avg_price:.4f}, peak {p.peak_price} - {guard}")
    if not ledger.positions:
        lines.append("  none")
    elif unprotected:
        lines.append("  An overnight gap can move past any stop level. The bot places")
        lines.append("  a new stop at the next open, and buys nothing until then.")

    lines += ["", "Risk events:"]
    events = engine.storage.events(engine.run_id)
    for e in events:
        when = e.occurred_at.astimezone(ET).strftime("%H:%M")
        lines.append(f"  {when} {e.severity:<8} {e.kind} {e.symbol or '-'}: {e.message}")
    if not events:
        lines.append("  none")
    return "\n".join(lines)
