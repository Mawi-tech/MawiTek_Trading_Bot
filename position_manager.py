"""
position_manager.py — exit management for the catalyst (Strategy 1) book.

Tracks the catalyst strategy's open long-call positions in
open_positions.json and manages their exits. The other strategies keep
their own books (hft_positions.json, iv_rank_positions.json,
pead_positions.json, bounce_positions.json) with strategy-specific exit
logic.

Exit rules for this book:
    - +TAKE_PROFIT_PCT (currently +100%)  → close at double-up
    - -STOP_LOSS_PCT   (currently  -50%)  → cut losers
    - DTE ≤ FORCE_CLOSE_DTE (currently 1) → flat before expiry / pin risk
    - earnings_date passed                → catalyst played out, close

All exits go through Tradier sell_to_close orders. Multi-process safe:
record_entry/remove_position are wrapped in a cross-process file lock so
two strategies (or a reconciler) writing simultaneously can't corrupt or
lose entries.

Closed positions are journaled to closed_trades.json BEFORE the delete so
trade history survives a mid-close crash. record_entry stashes the setup
score + signal snapshot so the Trade History tab can later answer "what
did this setup look like at entry?"
"""

import json
import os
import datetime
from typing import Any
from tradier_client import get_option_mid, MOCK_MODE
from order_manager import place_and_confirm
from trade_journal import record_closed_trade
from decision_log import log_decision, ACTION_EXITED
from utils import now_est, today_est
from event_notifier import notify_position_closed, notify_big_move
from state_io import file_lock, atomic_write_json


# ─── Exit Config ───────────────────────────────────────────────────────────────

TAKE_PROFIT_PCT   = 1.00    # Close at +100% (2x your money)
STOP_LOSS_PCT     = -0.50   # Close at -50% (standard for long options)
FORCE_CLOSE_DTE   = 1       # Force close with 1 day left to avoid pin risk

# File to persist entry prices across restarts
POSITIONS_FILE = "open_positions.json"


# ─── Position Storage ──────────────────────────────────────────────────────────

def load_positions() -> dict:
    if not os.path.exists(POSITIONS_FILE):
        return {}
    try:
        with open(POSITIONS_FILE, "r") as f:
            return json.load(f)
    except Exception:
        return {}


def save_positions(positions: dict):
    atomic_write_json(POSITIONS_FILE, positions)


def record_entry(
    option_symbol: str,
    underlying: str,
    entry_price: float,
    quantity: int,
    expiration: str,
    earnings_date: str | None = None,
    setup_score: float | None = None,
    signals: dict[str, Any] | None = None,
    strategy: str = "unknown",
):
    """
    Record a new position entry.

    setup_score, signals, and strategy are stashed so the eventual
    closed-trade record can answer "what did this trade look like at
    entry?" and "which strategy did it come from?"
    """
    # Locked read-modify-write — another strategy process may be reconciling
    # or recording at the same moment.
    with file_lock(POSITIONS_FILE):
        positions = load_positions()
        positions[option_symbol] = {
            "underlying":    underlying,
            "entry_price":   entry_price,
            "quantity":      quantity,
            "expiration":    expiration,
            "earnings_date": earnings_date,
            # ET-anchored, tz-aware so hold-time math against now_est() works
            # without any local-clock surprises.
            "entry_time":    now_est().isoformat(),
            "setup_score":   setup_score,
            "signals":       signals or {},
            "strategy":      strategy,
        }
        save_positions(positions)
    print(f"[PositionManager] Recorded entry: {option_symbol} @ ${entry_price:.2f} x{quantity} ({strategy})")


def remove_position(
    option_symbol: str,
    exit_price: float | None = None,
    exit_reason: str = "manual_close",
    quantity: int | None = None,
):
    """
    Remove a position from the open book (or `quantity` of it), journaling
    the closed quantity first.

    `exit_price` must be a CONFIRMED fill price. When it is None or not
    positive the close is journaled with UNKNOWN P&L. (This used to fall back
    to the current mid, then to the entry price — so a position closed outside
    the bot was recorded as a breakeven trade.)
    """
    positions = load_positions()
    if option_symbol not in positions:
        return

    data = positions[option_symbol]
    known = exit_price is not None and float(exit_price) > 0

    # Atomically claim the position: under the lock, re-check it still exists
    # (another process may have closed it first), journal it, then delete.
    # Journaling before the delete preserves history if we crash mid-way, and
    # the existence re-check guarantees exactly one caller journals it.
    with file_lock(POSITIONS_FILE):
        positions = load_positions()
        if option_symbol not in positions:
            return  # already handled by another process
        data = positions[option_symbol]
        held = int(data.get("quantity", 0) or 0)
        closed = held if quantity is None else max(0, min(int(quantity), held))
        record_closed_trade(
            option_symbol = option_symbol,
            underlying    = data.get("underlying", ""),
            entry_price   = float(data.get("entry_price", 0) or 0),
            exit_price    = float(exit_price) if known else None,
            quantity      = closed,
            expiration    = data.get("expiration", ""),
            entry_time    = data.get("entry_time"),
            exit_reason   = exit_reason,
            earnings_date = data.get("earnings_date"),
            setup_score   = data.get("setup_score"),
            signals       = data.get("signals"),
            strategy      = data.get("strategy", "unknown"),
            pnl_status    = "computed" if known else "unknown",
        )
        if closed >= held:
            del positions[option_symbol]
        else:
            positions[option_symbol]["quantity"] = held - closed
        save_positions(positions)

    # Everything below is logging / notification — slow or network-bound, so
    # it runs OUTSIDE the position lock.
    log_decision(
        ticker = data.get("underlying", "?"),
        action = ACTION_EXITED,
        reason = exit_reason,
        extras = {
            "option_symbol": option_symbol,
            "exit_price":    round(float(exit_price), 4) if known else None,
        },
        force = True,   # never collapse a position exit out of the audit log
    )

    entry_px = float(data.get("entry_price", 0) or 0)
    qty      = int(data.get("quantity", 0) or 0) if quantity is None else int(quantity)
    pnl_dollar = (float(exit_price) - entry_px) * qty * 100 if known else 0.0
    pnl_pct    = ((float(exit_price) - entry_px) / entry_px * 100) if known and entry_px > 0 else 0.0
    if not known:
        exit_reason = f"{exit_reason} (P&L unknown)"
    try:
        notify_position_closed(
            ticker   = data.get("underlying", "?"),
            contract = option_symbol,
            pnl_dollar = round(pnl_dollar, 2),
            pnl_pct    = round(pnl_pct, 1),
            reason   = exit_reason,
            strategy = data.get("strategy", "unknown"),
            entry_time = data.get("entry_time"),
        )
    except Exception as e:
        print(f"[PositionManager] notify_position_closed failed: {e}")


# ─── Current Price ─────────────────────────────────────────────────────────────

# ─── Exit Logic ────────────────────────────────────────────────────────────────

def days_until_expiry(expiration: str) -> int:
    try:
        exp_date = datetime.datetime.strptime(expiration, "%Y-%m-%d").date()
        # Compare against the US/Eastern trading date so DTE math doesn't
        # drift when the host machine is in a different timezone.
        return (exp_date - today_est()).days
    except Exception:
        return 999


def earnings_have_passed(earnings_date: str | None) -> bool:
    if not earnings_date:
        return False
    try:
        edate = datetime.datetime.strptime(earnings_date, "%Y-%m-%d").date()
        return today_est() > edate
    except Exception:
        return False


def should_exit(
    option_symbol: str,
    entry_price: float,
    current_price: float,
    expiration: str,
    earnings_date: str | None
) -> tuple[bool, str]:
    """
    Determine if we should exit a position.

    `current_price` should be the EXECUTABLE (bid) price. The expiry and
    post-earnings rules need no quote and are checked first — they used to be
    skipped whenever the quote was missing, which is exactly when an option
    near expiry most needs closing.

    Returns:
        (should_exit: bool, reason: str)
    """
    # Force close near expiry
    dte = days_until_expiry(expiration)
    if dte <= FORCE_CLOSE_DTE:
        return True, f"Force close — only {dte} DTE remaining"

    # Post-earnings close
    if earnings_have_passed(earnings_date):
        return True, "Earnings catalyst played out — closing position"

    if current_price <= 0 or entry_price <= 0:
        return False, "No price available"

    pnl_pct = (current_price - entry_price) / entry_price

    # Take profit
    if pnl_pct >= TAKE_PROFIT_PCT:
        return True, f"Take profit hit (+{pnl_pct*100:.1f}%)"

    # Stop loss
    if pnl_pct <= STOP_LOSS_PCT:
        return True, f"Stop loss hit ({pnl_pct*100:.1f}%)"

    return False, ""


# ─── Main Monitor Loop ─────────────────────────────────────────────────────────

def _bid_for(option_symbol: str, underlying: str, expiration: str) -> float:
    try:
        from tradier_client import get_options_chain
        for c in get_options_chain(underlying, expiration):
            if c.get("symbol") == option_symbol:
                return float(c.get("bid", 0) or 0)
    except Exception as e:
        print(f"[PositionManager] bid lookup failed for {option_symbol}: {e}")
    return 0.0


def _close_confirmed(option_symbol: str, data: dict, quantity: int, reason: str) -> bool:
    """
    Close with a CONFIRMED order and journal only what actually filled.

    The old path sent an unconfirmed market order and, if the submit did not
    error, journaled the whole position at the pre-exit MID and deleted it —
    whether or not (or at what price) the order filled. Now the exit is sticky
    (`pending_exit`), the fill quantity and price come from the broker, and a
    partial fill leaves the remainder booked for the next pass.
    """
    with file_lock(POSITIONS_FILE):
        positions = load_positions()
        if option_symbol in positions and not positions[option_symbol].get("pending_exit"):
            positions[option_symbol]["pending_exit"] = reason
            save_positions(positions)
    if MOCK_MODE:
        return False
    try:
        from tradier_client import get_open_positions, get_open_orders, working_order_symbols
        held = sum(int(float(p.get("quantity", 0) or 0)) for p in get_open_positions(strict=True)
                   if p.get("symbol") == option_symbol)
        busy = option_symbol in working_order_symbols(get_open_orders(strict=True))
    except Exception as e:
        print(f"[PositionManager] {option_symbol}: broker state unreadable ({e}) — close deferred")
        return False
    if held <= 0:
        remove_position(option_symbol, exit_price=None, exit_reason="closed_externally")
        return True
    if busy:
        print(f"[PositionManager] {option_symbol}: close already working — waiting")
        return False
    fill = place_and_confirm(
        symbol=data.get("underlying", ""), option_symbol=option_symbol, side="sell_to_close",
        quantity=min(quantity, held), order_type="market",
        strategy=data.get("strategy", "catalyst_long_call"), timeout=20.0,
    )
    if not fill.resolved or fill.filled_qty <= 0:
        print(f"[PositionManager] ❌ Close of {option_symbol} not confirmed: {fill.reason} — retrying next pass")
        return False
    price = fill.avg_fill_price if fill.price_source == "broker" and fill.avg_fill_price > 0 else None
    remove_position(option_symbol, exit_price=price, exit_reason=reason,
                    quantity=int(fill.filled_qty))
    print(f"[PositionManager] ✅ Closed {int(fill.filled_qty)} of {option_symbol} | Reason: {reason}")
    return True


def monitor_positions():
    """
    Check all open positions and exit those that hit
    take profit, stop loss, expiry, or post-earnings criteria.
    """
    positions = load_positions()

    if not positions:
        print("[PositionManager] No open positions to monitor.")
        return

    print(f"\n[PositionManager] Monitoring {len(positions)} open positions...\n")

    for option_symbol, data in list(positions.items()):
        underlying    = data["underlying"]
        entry_price   = float(data["entry_price"])
        quantity      = int(data["quantity"])
        expiration    = data["expiration"]
        earnings_date = data.get("earnings_date")

        current_price = get_option_mid(option_symbol, underlying, expiration)
        pnl_pct = ((current_price - entry_price) / entry_price * 100) if current_price > 0 else 0
        # Exit decisions use the BID (what the option can actually be sold
        # for); the mid above is only for display and alerts.
        bid_price = _bid_for(option_symbol, underlying, expiration)

        print(
            f"[PositionManager] {option_symbol} | "
            f"Entry: ${entry_price:.2f} | Current: ${current_price:.2f} | "
            f"P&L: {pnl_pct:+.1f}% | DTE: {days_until_expiry(expiration)}"
        )

        # Alert on big moves (±20%+). Deduped per threshold bucket in-memory.
        if current_price > 0:
            try:
                notify_big_move(
                    ticker        = underlying,
                    option_symbol = option_symbol,
                    contract      = option_symbol,
                    pnl_pct       = pnl_pct,
                    entry_price   = entry_price,
                    current_price = current_price,
                )
            except Exception as e:
                print(f"[PositionManager] notify_big_move failed: {e}")

        exit_now, reason = should_exit(
            option_symbol, entry_price, bid_price, expiration, earnings_date
        )

        if data.get("pending_exit") and not exit_now:
            exit_now, reason = True, data["pending_exit"]

        if exit_now:
            print(f"[PositionManager] 🚪 Exiting {option_symbol} — {reason}")
            _close_confirmed(option_symbol, data, quantity, reason)
