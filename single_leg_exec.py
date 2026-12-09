"""
single_leg_exec.py — confirmed-fill exits and guarded entries for the
single-leg strategies (HFT, PEAD, bounce, VWAP fade).

WHY THIS EXISTS
---------------
The four single-leg executors each had their own `_close_position`, and all
four shared the same weaknesses:

  * An exit fired only while its rule held: a stop that partially filled and
    then saw the price bounce left the remainder unmanaged.
  * The broker's position quantity was never checked, so a close could be
    re-sent while a previous one was still working, or journaled when the
    contracts had already gone (manual close, expiry).
  * A fill with no reported price was journaled at the ENTRY price — a
    fabricated breakeven.

Exits here are STICKY (the reason is persisted on the position and the close
is retried every monitor pass until the broker confirms the quantity is gone),
VERIFIED (strict broker reads before and after; no order while one is working)
and HONEST (unknown prices stay unknown in the journal).

Entries go through `guarded_entry`, which re-quotes the contract immediately
before submission, checks freshness and liquidation cost, and passes the
trade's worst-case loss to risk_manager.authorize_entry.
"""

from __future__ import annotations

from dataclasses import dataclass

import position_book as _pb


@dataclass
class CloseOutcome:
    status: str            # closed | partial | deferred | waiting | failed | closed_externally
    filled_qty: int = 0
    exit_price: float | None = None
    remaining: int = 0
    external_qty: int = 0
    reason: str = ""


def _broker_qty(positions: list[dict], symbol: str) -> int:
    return sum(int(float(p.get("quantity", 0) or 0)) for p in positions or []
               if p.get("symbol") == symbol)


def _working_symbols(orders: list[dict]) -> set[str]:
    from tradier_client import working_order_symbols
    return working_order_symbols(orders)


def close_position(book_file: str, pos: dict, reason: str, strategy: str, *,
                   close_qty: int | None = None, place_fn, positions_fn, orders_fn,
                   mock: bool, timeout: float = 20.0, log=None) -> CloseOutcome:
    """
    Close `close_qty` (default: all) of a long single-option position.

    Order of operations:
      1. Persist the exit as sticky (`pending_exit`) unless this is a partial
         scale-out.
      2. Strictly read broker positions and working orders. A failed read
         defers the close (no blind order). Quantity the broker no longer
         holds is reported back as `external_qty` (closed at an unknown
         price) and removed from the book.
      3. If an order for this contract is already working, wait.
      4. Send the close; book only the quantity the broker reports filled.
      5. Re-read the broker; if contracts remain, keep them booked and the
         exit sticky so the next pass finishes the job.
    """
    sym = pos["option_symbol"]
    underlying = pos.get("underlying", "")
    book_qty = int(pos.get("quantity", 0) or 0)
    scale_out = close_qty is not None and int(close_qty) < book_qty

    if not scale_out and pos.get("pending_exit") != reason and not pos.get("pending_exit"):
        _pb.update(book_file, sym, pending_exit=reason)
        pos["pending_exit"] = reason

    external = 0
    if not mock:
        try:
            broker_positions = positions_fn(strict=True)
            working = _working_symbols(orders_fn(strict=True))
        except Exception as e:
            if log:
                log.warning("Close of %s deferred — broker state unreadable: %s", sym, e)
            return CloseOutcome("deferred", remaining=book_qty, reason=str(e))

        held = max(0, _broker_qty(broker_positions, sym))
        if held < book_qty:
            external = book_qty - held
            book_qty = held
            if held == 0:
                _pb.remove(book_file, sym)
                return CloseOutcome("closed_externally", external_qty=external,
                                    reason="broker no longer holds the position")
            _pb.update(book_file, sym, quantity=held)
            pos["quantity"] = held
        if sym in working:
            return CloseOutcome("waiting", remaining=book_qty, external_qty=external,
                                reason="a close order is already working")

    qty = book_qty if close_qty is None else max(1, min(int(close_qty), book_qty))
    if qty <= 0:
        _pb.remove(book_file, sym)
        return CloseOutcome("closed", external_qty=external)

    fill = place_fn(
        symbol=underlying, option_symbol=sym, side="sell_to_close",
        quantity=qty, order_type="market", strategy=strategy,
        fallback_price=None, timeout=timeout,
    )
    if not getattr(fill, "resolved", True):
        # Outcome unknown — change nothing; the next pass's broker read decides.
        return CloseOutcome("deferred", remaining=book_qty, external_qty=external,
                            reason=fill.reason)
    filled = int(fill.filled_qty or 0)
    if filled <= 0:
        return CloseOutcome("failed", remaining=book_qty, external_qty=external,
                            reason=fill.reason)

    price = (float(fill.avg_fill_price)
             if getattr(fill, "price_source", "broker") == "broker" and fill.avg_fill_price > 0
             else None)
    remaining = book_qty - filled

    if not mock and remaining <= 0:
        # Verify: the broker, not the order report, has the final word.
        try:
            still = max(0, _broker_qty(positions_fn(strict=True), sym))
        except Exception:
            still = 0          # can't verify; trust the confirmed fill report
        if still > 0:
            remaining = still

    if remaining > 0:
        fields = {"quantity": remaining}
        if scale_out:
            fields["scaled_out"] = True
        _pb.update(book_file, sym, **fields)
        pos["quantity"] = remaining
        return CloseOutcome("partial", filled, price, remaining, external, fill.reason)

    _pb.remove(book_file, sym)
    return CloseOutcome("closed", filled, price, 0, external, fill.reason)


def journal_outcome(pos: dict, outcome: CloseOutcome, reason: str, strategy: str, *,
                    signals: dict, contract_label: str, log=None) -> float | None:
    """
    Journal what actually happened: the filled slice at its broker price (or
    UNKNOWN), and any quantity that vanished at the broker as a separate
    closed_externally record with UNKNOWN P&L. Returns the known P&L dollars
    of the filled slice (None if unknown or nothing filled).
    """
    from trade_journal import record_closed_trade
    from decision_log import log_decision, ACTION_EXITED
    underlying = pos.get("underlying", "")
    sym = pos["option_symbol"]
    entry = float(pos.get("entry_price", 0) or 0)
    pnl_dollar = None

    if outcome.filled_qty > 0:
        known = outcome.exit_price is not None and entry > 0
        if known:
            pnl_dollar = round((outcome.exit_price - entry) * outcome.filled_qty * 100, 2)
            pnl_pct = round((outcome.exit_price - entry) / entry * 100, 2)
        try:
            record_closed_trade(
                option_symbol=sym, underlying=underlying, entry_price=entry,
                exit_price=outcome.exit_price, quantity=outcome.filled_qty,
                expiration=pos.get("expiration", ""), entry_time=pos.get("entry_time"),
                exit_reason=reason, setup_score=pos.get("setup_score"), signals=signals,
                strategy=strategy,
                pnl_dollar=pnl_dollar if known else None,
                pnl_pct=pnl_pct if known else None,
                pnl_status="computed" if known else "unknown",
                provenance={"exit_price_source": "broker" if outcome.exit_price is not None
                            else "unreported", **(pos.get("provenance") or {})},
            )
        except Exception as e:
            if log:
                log.error("Failed to journal %s close for %s: %s", strategy, sym, e)
        log_decision(ticker=underlying, action=ACTION_EXITED, strategy=strategy, reason=reason,
                     extras={"option_symbol": sym, "entry_price": entry,
                             "exit_price": outcome.exit_price, "filled_qty": outcome.filled_qty,
                             "remaining": outcome.remaining, "pnl_dollar": pnl_dollar},
                     force=True)
        try:
            from event_notifier import notify_position_closed
            notify_position_closed(
                ticker=underlying, contract=contract_label,
                pnl_dollar=pnl_dollar if pnl_dollar is not None else 0.0,
                pnl_pct=((outcome.exit_price - entry) / entry * 100) if pnl_dollar is not None else 0.0,
                reason=reason + ("" if pnl_dollar is not None else " (fill price unreported)"),
                strategy=strategy, entry_time=pos.get("entry_time"),
            )
        except Exception as e:
            if log:
                log.warning("notify_position_closed failed: %s", e)

    if outcome.external_qty > 0:
        try:
            record_closed_trade(
                option_symbol=sym, underlying=underlying, entry_price=entry, exit_price=None,
                quantity=outcome.external_qty, expiration=pos.get("expiration", ""),
                entry_time=pos.get("entry_time"), exit_reason="closed_externally",
                setup_score=pos.get("setup_score"), signals=signals, strategy=strategy,
                pnl_status="unknown",
                provenance={"exit_price_source": "none — quantity left the broker outside the bot"},
            )
        except Exception as e:
            if log:
                log.error("Failed to journal external close for %s: %s", sym, e)
    return pnl_dollar


def liquidation_pnl_frac(contract: dict | None, entry_price: float) -> float | None:
    """
    P&L fraction if the long option were sold NOW at the bid (the executable
    price), not the midpoint. None when there is no bid.
    """
    if not contract or entry_price <= 0:
        return None
    bid = float(contract.get("bid", 0) or 0)
    if bid <= 0:
        return None
    return (bid - entry_price) / entry_price


def entry_spread_cost_frac(bid: float, ask: float) -> float:
    """Immediate loss from buying at the ask and selling back at the bid, as a
    fraction of the ask (what a stop measured from the fill price sees at t=0)."""
    if ask <= 0 or bid <= 0 or bid > ask:
        return 1.0
    return (ask - bid) / ask


# ─── Guarded entry ────────────────────────────────────────────────────────────

FEE_PER_CONTRACT_EST = 0.65          # same estimate the backtests use

# An entry is refused when simply crossing the spread (buy at the ask, mark at
# the bid) would already consume more than this share of the stop distance —
# otherwise the stop fires on the spread alone. With a 20% stop this caps the
# entry spread cost at 10% of the ask.
MAX_SPREAD_SHARE_OF_STOP = 0.5


def requote_contract(ticker: str, expiration: str, symbol: str, chain_fn) -> dict | None:
    for c in chain_fn(ticker, expiration) or []:
        if c.get("symbol") == symbol:
            return c
    return None


def entry_rejection(contract: dict | None, stop_loss_pct: float | None) -> str | None:
    """Why this contract must not be bought right now, or None."""
    from data_quality import assess_quote
    if not contract:
        return "contract no longer quoted"
    q = assess_quote(contract, "entry")
    if not q["ok"]:
        return f"quote unusable for entry: {q['reason']}"
    bid = float(contract.get("bid", 0) or 0)
    ask = float(contract.get("ask", 0) or 0)
    if stop_loss_pct:
        cost = entry_spread_cost_frac(bid, ask)
        limit = stop_loss_pct * MAX_SPREAD_SHARE_OF_STOP
        if cost > limit:
            return (f"spread costs {cost:.1%} of the ask to cross — more than "
                    f"{MAX_SPREAD_SHARE_OF_STOP:.0%} of the {stop_loss_pct:.0%} stop")
    return None


def guarded_entry(*, ticker: str, strategy: str, contract: dict, quantity: int,
                  limit_price: float | None, order_type: str, stop_loss_pct: float | None,
                  place_fn, chain_fn, book_fn, timeout: float, log=None):
    """
    Revalidate and submit a long single-option entry.

    1. Re-read the contract's quote now; refuse stale/undated/one-sided quotes
       and spreads the stop cannot absorb.
    2. Authorize the worst-case loss (premium at the limit + fees) through
       risk_manager.authorize_entry — account halts, per-trade cap, loss
       budget to the drawdown floor, cross-process reservation.
    3. Submit with the worst case recorded in the pending ledger; on a fill,
       book the position (book_fn) BEFORE releasing the ledger entry and the
       reservation, so exposure is never invisible in between.

    Returns (fill_or_None, reason). reason is "" on a fill.
    """
    from risk_manager import authorize_entry, release_entry
    from order_manager import release_pending

    fresh = requote_contract(ticker, contract.get("_expiration") or contract.get("expiration_date", ""),
                             contract.get("symbol", ""), chain_fn) if chain_fn else contract
    why = entry_rejection(fresh, stop_loss_pct)
    if why:
        return None, why
    ask = float(fresh.get("ask", 0) or 0)
    px = limit_price if (order_type == "limit" and limit_price) else ask
    if order_type == "limit" and limit_price and ask > limit_price:
        return None, f"ask moved to {ask:.2f}, above the {limit_price:.2f} limit"
    worst = round(px * quantity * 100 + FEE_PER_CONTRACT_EST * quantity * 2, 2)

    auth = authorize_entry(ticker, strategy, worst)
    if not auth.get("approved"):
        return None, f"not authorized: {auth.get('reason')}"

    try:
        fill = place_fn(
            symbol=ticker, option_symbol=fresh.get("symbol"), side="buy_to_open",
            quantity=quantity, order_type=order_type, price=limit_price, strategy=strategy,
            fallback_price=None, timeout=timeout,
            meta={"worst_case_loss": worst}, clear_pending=False,
        )
        if fill.ok and fill.filled_qty > 0:
            try:
                book_fn(fill, fresh)
            finally:
                release_pending(fill.tag)
        return fill, "" if (fill.ok and fill.filled_qty > 0) else fill.reason
    finally:
        release_entry(auth.get("key"))


def book_recovered_fills(results: list, strategy: str, book_file: str, log=None) -> int:
    """
    Book opening fills that completed while this strategy's process was down.
    The pending ledger kept what the order was for and when it was sent
    (`recorded_at`), which is used as the entry time so time-based exits
    still apply. Fills already in the book are skipped.
    """
    import datetime
    from utils import EASTERN
    booked = 0
    held = {p.get("option_symbol") for p in _pb.load(book_file)}
    for r in results or []:
        meta = getattr(r, "meta", None) or {}
        if meta.get("strategy") != strategy or not str(meta.get("side", "")).endswith("_to_open"):
            continue
        if not (getattr(r, "ok", False) and int(getattr(r, "filled_qty", 0) or 0) > 0):
            continue
        sym = meta.get("option_symbol")
        if not sym or sym in held:
            continue
        from orphan_reconciler import parse_occ
        parsed = parse_occ(sym) or {}
        ts = float(meta.get("recorded_at") or 0)
        entry_time = (datetime.datetime.fromtimestamp(ts, EASTERN).isoformat() if ts else None)
        px = r.avg_fill_price if getattr(r, "price_source", "broker") == "broker" and r.avg_fill_price > 0 else None
        _pb.add(book_file, {
            "option_symbol": sym, "underlying": meta.get("symbol") or parsed.get("underlying"),
            "expiration": parsed.get("expiration"), "strike": parsed.get("strike"),
            "option_type": parsed.get("option_type"),
            "direction": "bullish" if parsed.get("option_type") == "call" else "bearish",
            "entry_price": px, "quantity": int(r.filled_qty), "entry_time": entry_time,
            "order_id": r.order_id, "recovered_after_restart": True,
        })
        booked += 1
        if log:
            log.warning("Booked %dx %s filled while %s was down (entry %s)",
                        int(r.filled_qty), sym, strategy, px if px is not None else "price unknown")
    return booked
