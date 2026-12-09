"""
kill_switch.py — emergency "flatten everything and stop".

One command that, in order:

    1. Cancels every working order at the broker (so nothing new fills).
    2. Closes every open option position at market (longs sell_to_close,
       shorts buy_to_close), using the BROKER as the source of truth so it
       catches positions the local files don't know about.
    3. Sets the halt flag in risk_state.json so none of the running strategy
       processes will open new trades — they all honour the same flag via
       risk_manager.pre_trade_check().

Use it when something is clearly wrong and you want the bot OUT of the market
NOW, without hunting through three terminals.

Usage:
    python kill_switch.py             # asks for confirmation first
    python kill_switch.py --force     # skip the prompt (for scripts/hotkeys)
    python kill_switch.py --status    # show what WOULD be flattened, do nothing

Programmatic:
    from kill_switch import flatten_all
    summary = flatten_all(reason="manual panic")

NOTE: setting the halt flag stops NEW trades but does not kill the running
processes. To also stop the loops, Ctrl+C start_all.py (or stop the services).
The halt flag alone is enough to make them idle safely.

ORDER OF OPERATIONS (hardened 2026-09)
  1. Halt FIRST — both the daily flag and the PERSISTENT operator halt
     (bot_control), so no strategy opens a trade while the flatten runs and
     the halt does not silently expire at the next trading day.
  2. Cancel working orders, then re-read and report any that are still open.
  3. Close SHORT legs before long legs, so a spread never passes through a
     naked-short state.
  4. Broker reads are STRICT: a failed read is reported as a failure, never as
     "nothing to flatten".
  5. Re-read positions afterwards and report exactly what is still open.
     A partial fill is reported as partial, not closed.
"""

from __future__ import annotations

import argparse
import datetime

from tradier_client import (
    get_open_positions, get_open_orders, cancel_order, MOCK_MODE,
)
from order_manager import place_and_confirm
from logger import get_logger
from state_io import file_lock
from utils import today_est

log = get_logger("kill_switch")

RISK_STATE_FILE = "risk_state.json"


def _occ_underlying(symbol: str) -> str:
    """Pull the underlying ticker off the front of an OCC option symbol."""
    out = []
    for ch in symbol:
        if ch.isdigit():
            break
        out.append(ch)
    return "".join(out) or symbol


def cancel_all_orders() -> int:
    """Cancel every working order. Returns the count cancelled.
    Raises BrokerReadError if the order list can't be read."""
    orders = get_open_orders(strict=True)
    n = 0
    for o in orders:
        oid = o.get("id")
        if oid is None:
            continue
        if cancel_order(str(oid)):
            n += 1
            log.info("Cancelled order %s (%s %s)", oid, o.get("side"), o.get("option_symbol", o.get("symbol")))
        else:
            log.error("Could NOT cancel order %s", oid)
    return n


def close_all_positions() -> dict:
    """
    Market-close every open option position at the broker.

    Returns {"closed": n, "failed": n, "details": [...]}.
    """
    positions = get_open_positions(strict=True)
    closed, failed, partial, details = 0, 0, 0, []

    # Shorts first: closing a spread's long leg before its short would leave a
    # naked short for the time in between.
    options = [p for p in positions
               if float(p.get("quantity", 0) or 0) != 0 and len(p.get("symbol", "")) > 6]
    options.sort(key=lambda p: 0 if float(p.get("quantity", 0) or 0) < 0 else 1)
    skipped = [p.get("symbol") for p in positions
               if float(p.get("quantity", 0) or 0) != 0 and len(p.get("symbol", "")) <= 6]
    if skipped:
        details.append(f"NOT flattened (non-option positions): {', '.join(map(str, skipped))}")

    for pos in options:
        symbol = pos.get("symbol", "")
        qty    = float(pos.get("quantity", 0) or 0)

        underlying = _occ_underlying(symbol)
        side = "sell_to_close" if qty > 0 else "buy_to_close"

        log.info("Flattening %s x%d via %s", symbol, abs(int(qty)), side)
        fill = place_and_confirm(
            symbol=underlying,
            option_symbol=symbol,
            side=side,
            quantity=abs(int(qty)),
            order_type="market",
            strategy="kill_switch",
            timeout=20.0,
        )
        want = abs(int(qty))
        if fill.ok and fill.filled_qty >= want:
            closed += 1
            details.append(f"{symbol}: closed {fill.filled_qty} @ ${fill.avg_fill_price:.2f}")
        elif fill.filled_qty > 0:
            partial += 1
            details.append(f"{symbol}: PARTIAL — closed {fill.filled_qty} of {want} ({fill.reason})")
            log.error("Partial flatten of %s: %d of %d", symbol, fill.filled_qty, want)
        else:
            failed += 1
            details.append(f"{symbol}: CLOSE FAILED — {fill.reason}"
                           + ("" if getattr(fill, "resolved", True) else " (outcome unconfirmed)"))
            log.error("Failed to flatten %s: %s", symbol, fill.reason)

    return {"closed": closed, "partial": partial, "failed": failed, "details": details}


def remaining_exposure() -> dict:
    """What is still open after a flatten (strict reads). Raises on failure."""
    positions = [p for p in get_open_positions(strict=True)
                 if float(p.get("quantity", 0) or 0) != 0]
    orders = get_open_orders(strict=True)
    return {"positions": [f"{p.get('symbol')} x{p.get('quantity')}" for p in positions],
            "orders": [f"{o.get('id')} {o.get('status')}" for o in orders]}


def set_halt(reason: str = "kill_switch") -> None:
    """Force the daily halt flag on so no strategy opens new trades."""
    # Local import to avoid importing risk_manager's broker calls unless needed.
    from risk_manager import load_state, save_state
    with file_lock(RISK_STATE_FILE):
        state = load_state()
        state["halted"] = True
        state["halt_reason"] = reason
        state["halt_time"] = datetime.datetime.now().isoformat(timespec="seconds")
        state["date"] = today_est().isoformat()
        save_state(state)
    log.info("Halt flag set (reason: %s)", reason)
    # The daily flag above resets at the next ET trading day. The operator halt
    # persists until someone runs `python bot_control.py resume`.
    try:
        from bot_control import halt
        halt(f"kill_switch: {reason}")
    except Exception as e:
        log.error("Could not set the persistent operator halt: %s", e)


def flatten_all(reason: str = "manual", set_halt_flag: bool = True) -> dict:
    """
    The full kill sequence. Returns a summary dict.
    """
    log.warning("=== KILL SWITCH ENGAGED (%s) ===", reason)

    if MOCK_MODE:
        log.warning("MOCK_MODE — no live broker. Nothing to flatten; setting halt flag only.")
        if set_halt_flag:
            set_halt(reason)
        return {"mock": True, "orders_cancelled": 0, "positions": {"closed": 0, "failed": 0, "details": []}, "halted": set_halt_flag}

    # Halt BEFORE touching the book, so nothing opens while we flatten.
    if set_halt_flag:
        set_halt(reason)

    errors: list[str] = []
    try:
        cancelled = cancel_all_orders()
        log.info("Cancelled %d working order(s)", cancelled)
    except Exception as e:
        cancelled = 0
        errors.append(f"order list unreadable — nothing cancelled: {e}")
        log.error(errors[-1])

    try:
        result = close_all_positions()
        log.info("Closed %d position(s), %d partial, %d failed",
                 result["closed"], result["partial"], result["failed"])
    except Exception as e:
        result = {"closed": 0, "partial": 0, "failed": 0, "details": []}
        errors.append(f"positions unreadable — NOTHING was flattened: {e}")
        log.error(errors[-1])

    try:
        remaining = remaining_exposure()
    except Exception as e:
        remaining = None
        errors.append(f"could not verify the account is flat: {e}")
    if remaining and (remaining["positions"] or remaining["orders"]):
        log.error("STILL OPEN after flatten: %s", remaining)

    # Notify if a channel is configured.
    try:
        from event_notifier import _dispatch
        _dispatch(
            subject="KILL SWITCH engaged — flattened",
            lines=[
                f"Reason: {reason}",
                f"Orders cancelled: {cancelled}",
                f"Positions closed: {result['closed']} (partial: {result['partial']}, "
                f"failed: {result['failed']})",
                f"Still open: {remaining if remaining is not None else 'UNKNOWN (verify manually)'}",
                *[f"ERROR: {e}" for e in errors],
                "Halt flag set — no new trades until cleared." if set_halt_flag else "Halt NOT set.",
            ],
            severity="danger",
        )
    except Exception as e:
        log.warning("kill-switch notification failed: %s", e)

    return {
        "orders_cancelled": cancelled,
        "positions": result,
        "remaining": remaining,
        "errors": errors,
        "flat": remaining is not None and not remaining["positions"] and not remaining["orders"],
        "halted": set_halt_flag,
    }


def show_status() -> None:
    """Dry-run: print what would be flattened."""
    if MOCK_MODE:
        print("MOCK_MODE — no broker connected. Nothing to show.")
        return
    orders = get_open_orders()
    positions = [p for p in get_open_positions()
                 if len(p.get("symbol", "")) > 6 and float(p.get("quantity", 0) or 0) != 0]
    print(f"\nWorking orders that would be cancelled: {len(orders)}")
    for o in orders:
        print(f"  {o.get('id')}: {o.get('side')} {o.get('quantity')}x {o.get('option_symbol', o.get('symbol'))} ({o.get('status')})")
    print(f"\nOpen positions that would be closed: {len(positions)}")
    for p in positions:
        qty = float(p.get("quantity", 0) or 0)
        print(f"  {p.get('symbol')}: {'LONG' if qty > 0 else 'SHORT'} {abs(int(qty))}")
    print()


# ─── CLI ──────────────────────────────────────────────────────────────────────

def main() -> int:
    parser = argparse.ArgumentParser(description="Emergency flatten-all / kill switch.")
    parser.add_argument("--force", action="store_true", help="Skip the confirmation prompt.")
    parser.add_argument("--status", action="store_true", help="Show what would be flattened, then exit.")
    parser.add_argument("--no-halt", action="store_true", help="Flatten but do NOT set the halt flag.")
    parser.add_argument("--reason", default="manual CLI", help="Reason recorded in logs/notifications.")
    args = parser.parse_args()

    if args.status:
        show_status()
        return 0

    if not args.force:
        show_status()
        confirm = input("Type FLATTEN to cancel all orders and close all positions: ").strip()
        if confirm != "FLATTEN":
            print("Aborted — nothing was changed.")
            return 1

    summary = flatten_all(reason=args.reason, set_halt_flag=not args.no_halt)
    print("\n=== KILL SWITCH SUMMARY ===")
    print(f"  Orders cancelled: {summary.get('orders_cancelled', 0)}")
    pos = summary.get("positions", {})
    print(f"  Positions closed: {pos.get('closed', 0)} (partial: {pos.get('partial', 0)}, "
          f"failed: {pos.get('failed', 0)})")
    for d in pos.get("details", []):
        print(f"    {d}")
    for e in summary.get("errors", []):
        print(f"  ERROR: {e}")
    rem = summary.get("remaining")
    print(f"  Still open: {rem if rem is not None else 'UNKNOWN — verify at the broker'}")
    print(f"  Halt flag set: {summary.get('halted')}")
    return 0 if summary.get("flat") or summary.get("mock") else 2


if __name__ == "__main__":
    raise SystemExit(main())
