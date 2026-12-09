"""
pead_executor.py  —  Strategy 4: Post-Earnings / News-Drift Executor

Live execution loop for the PEAD / news-drift scanner. Trades the continuation
of a large news-driven gap with directional options (calls on up-drift, puts on
down-drift), held as a multi-day SWING (not flattened intraday).

Exits (checked every cycle):
    - Take profit: +80% on the option premium (let the drift run)
    - Stop loss:   -35% on the option premium
    - Drift fade:  underlying retraces through the pre-event price (gap fill)
    - DTE floor:   close when <= MIN_DTE_EXIT days to expiry
    - Max hold:    close after MAX_HOLD_DAYS (the drift edge decays)

Strategy tag: "pead" (a SWING strategy — see risk_manager.SWING_STRATEGIES).

Run:
    python pead_executor.py
    python pead_executor.py --show-positions
"""

import argparse
import datetime

from pead_scanner import run_pead_scan, MIN_SETUP_SCORE
from universe import scan_csv
import exit_manager
import position_book as _pb
from tradier_client import (
    get_options_expirations, get_options_chain, get_quote,
    get_open_positions, get_open_orders, MOCK_MODE,
)
from order_manager import place_and_confirm, recover_pending_orders
import data_quality
import single_leg_exec as sle
import orphan_reconciler
from monitor_scheduler import MonitorScheduler
from state_io import StateCorruption, abort_on_corruption
from risk_manager import pre_trade_check, size_contracts, record_trade, reconcile_from_broker
from position_manager import days_until_expiry
from decision_log import log_decision, ACTION_TRADED, ACTION_REJECTED
from logger import get_logger, log_trade
from heartbeat import beat
from utils import now_est, today_est, parse_isodt, spread_pct as _spread_pct, is_market_session_open

log = get_logger("pead_executor")


# ─── Execution Config ──────────────────────────────────────────────────────────

SCAN_INTERVAL_SEC   = 1800      # Re-scan every 30 min (daily-bar signal moves slowly)
CLOSED_SCAN_INTERVAL_SEC = 1800 # Same cadence when closed — daily signal is static
SCAN_UNIVERSE_LIMIT = 300       # Names scanned per cycle (rotates through the full market)
MIN_SCAN_SCORE      = MIN_SETUP_SCORE
MAX_TRADES_PER_SCAN = 2         # New swing positions opened per scan

# Exit rules — validated in backtest_pead.py (TP +80% / SL -35% / ~12 trading-day
# hold). Drift is convex on the option, so let winners run and cut losers.
TAKE_PROFIT_PCT     = 0.80
STOP_LOSS_PCT       = 0.35
MAX_HOLD_DAYS       = 16        # calendar days (~12 trading days in the backtest)
MIN_DTE_EXIT        = 3         # close when this few days to expiry remain

# Option selection: 14–35 DTE, target ~21 (matches the backtest's DTE_ENTRY).
PREFERRED_DTE_MIN   = 14
PREFERRED_DTE_MAX   = 35
PREFERRED_DTE_TARGET = 21
MIN_OPEN_INTEREST   = 50
MAX_SPREAD_PCT      = 0.18

# Conviction sizing: a clear earnings/major-news gap ("high") gets full size; a
# moderate gap ("relaxed") is sized down because its edge is weaker.
SIZE_FRAC_HIGH      = 1.0
SIZE_FRAC_RELAXED   = 0.5

# Order settings
USE_LIMIT           = True
LIMIT_BUFFER        = 0.05

# Market hours (ET)
MARKET_OPEN_H, MARKET_OPEN_M = 9, 35
MARKET_CLOSE_H, MARKET_CLOSE_M = 15, 55

PEAD_STATE_FILE     = "pead_positions.json"

# Positions are checked on their own clock, independent of the scan cadence.
MONITOR_INTERVAL_SEC = 60


# ─── Position State ────────────────────────────────────────────────────────────

# Single-leg book logic is shared across the 3 day/swing executors
# (see position_book.py); these wrappers bind it to this strategy's own file.
def _load_positions() -> list[dict]:
    return _pb.load(PEAD_STATE_FILE)


def _save_positions(positions: list[dict]) -> None:
    _pb.save(PEAD_STATE_FILE, positions)


def _add_position(position: dict) -> None:
    _pb.add(PEAD_STATE_FILE, position)


def _remove_position(option_symbol: str) -> None:
    _pb.remove(PEAD_STATE_FILE, option_symbol)


def _update_position(option_symbol: str, **fields) -> None:
    _pb.update(PEAD_STATE_FILE, option_symbol, **fields)


def reconcile_pead_positions() -> int:
    """
    Reduce/drop locally-tracked positions the broker no longer holds. The
    missing quantity is journaled closed_externally with an UNKNOWN exit price
    (it used to be journaled at the entry price — a fabricated breakeven).
    """
    local = _load_positions()
    if not local or MOCK_MODE:
        return 0
    try:
        # strict=True → a failed broker read raises instead of returning [],
        # so a transient outage can't make us journal every open position as
        # closed_externally and orphan it from exit management.
        broker_pos = get_open_positions(strict=True)
    except Exception as e:
        log.warning("reconcile_pead_positions: could not query broker: %s", e)
        return 0

    n = 0
    for pos in local:
        sym = pos.get("option_symbol", "")
        held = max(0, sle._broker_qty(broker_pos, sym))
        book = int(pos.get("quantity", 0) or 0)
        if held >= book:
            continue
        log.info("PEAD position %s: broker holds %d of %d — journaling the rest closed_externally",
                 sym, held, book)
        if held == 0:
            _remove_position(sym)
        else:
            _update_position(sym, quantity=held)
        sle.journal_outcome(pos, sle.CloseOutcome("closed_externally", external_qty=book - held),
                            "closed_externally", "pead", signals=_signals(pos),
                            contract_label=_contract_label(pos), log=log)
        n += 1
    return n


def _signals(pos: dict) -> dict:
    return {"direction": pos.get("direction"), "conviction": pos.get("conviction"),
            "event_move": pos.get("event_move")}


def _contract_label(pos: dict) -> str:
    opt = (pos.get("option_type", "") or "?")[0].upper()
    return f"${float(pos.get('strike', 0) or 0):.0f}{opt}"


# ─── Option Selection (directional, 14–35 DTE) ─────────────────────────────────

def select_drift_option(ticker: str, direction: str, budget: float) -> dict | None:
    """
    Pick a liquid, roughly-ATM option in the drift direction.

    direction: "bullish" -> call, "bearish" -> put.
    Returns the chosen contract dict (with _mid_price/_expiration/_dte/etc.)
    or None if nothing qualifies.
    """
    option_type = "call" if direction == "bullish" else "put"

    exps = get_options_expirations(ticker)
    if not exps:
        return None
    spot = get_quote(ticker)
    if spot <= 0:
        return None

    today = today_est()    # ET — anchor DTE math to the market's day, not the host's
    valid = []
    for exp in exps:
        try:
            dte = (datetime.date.fromisoformat(exp) - today).days
        except ValueError:
            continue
        if PREFERRED_DTE_MIN <= dte <= PREFERRED_DTE_MAX:
            valid.append((dte, exp))
    if not valid:
        return None

    # Expiry nearest the target DTE.
    valid.sort(key=lambda x: abs(x[0] - PREFERRED_DTE_TARGET))

    for dte, exp in valid:
        chain = get_options_chain(ticker, exp)
        legs = [
            c for c in chain
            if c.get("option_type") == option_type
            and float(c.get("bid", 0) or 0) > 0
            and float(c.get("ask", 0) or 0) > 0
            and int(c.get("open_interest", 0) or 0) >= MIN_OPEN_INTEREST
        ]
        if not legs:
            continue

        # Closest to ATM (strike nearest spot).
        legs.sort(key=lambda c: abs(float(c.get("strike", 0)) - spot))
        for contract in legs[:6]:
            bid = float(contract.get("bid", 0))
            ask = float(contract.get("ask", 0))
            if _spread_pct(bid, ask) > MAX_SPREAD_PCT:
                continue
            mid = round((bid + ask) / 2, 2)
            if mid <= 0 or mid * 100 > budget:
                continue
            contract["_mid_price"] = mid
            contract["_expiration"] = exp
            contract["_dte"] = dte
            contract["_option_type"] = option_type
            return contract

    log.warning("No qualifying %s contract for %s", option_type, ticker)
    return None


# ─── Position Monitor ──────────────────────────────────────────────────────────

def monitor_pead_positions():
    """
    Check each open position against the exit rules and close as needed.

    Order matters: a sticky exit already in progress, then the rules that need
    no option quote (DTE floor, max hold), then the quote-based ones. TP/SL are
    measured on the BID (what the option can be sold for), not the midpoint.
    """
    positions = _load_positions()
    if not positions:
        return

    to_close: list[tuple[dict, str]] = []
    to_scale: list[tuple[dict, int]] = []
    dirty = False
    for pos in positions:
        option_symbol = pos["option_symbol"]
        if pos.get("pending_exit"):
            to_close.append((pos, pos["pending_exit"]))
            continue

        # DTE floor
        dte = days_until_expiry(pos.get("expiration", ""))
        if dte <= MIN_DTE_EXIT:
            to_close.append((pos, "dte_exit"))
            continue

        # Max hold — tz-aware via parse_isodt so legacy naive entry_time records
        # still subtract cleanly against now_est(). An unparseable entry time
        # can't be aged, so it is closed rather than held open-ended.
        try:
            entry_dt = parse_isodt(pos["entry_time"])
            if (now_est() - entry_dt).days >= MAX_HOLD_DAYS:
                to_close.append((pos, "time_stop"))
                continue
        except Exception:
            to_close.append((pos, "time_stop_unknown_entry_time"))
            continue

        if MOCK_MODE:
            continue

        entry_price = float(pos.get("entry_price") or 0)

        # Drift fade: underlying retraced through the pre-event price (gap fill).
        prev_close = float(pos.get("prev_close", 0) or 0)
        if prev_close > 0:
            spot = get_quote(pos.get("underlying", ""))
            if spot > 0:
                if pos.get("direction") == "bullish" and spot <= prev_close:
                    to_close.append((pos, "drift_fade"))
                    continue
                if pos.get("direction") == "bearish" and spot >= prev_close:
                    to_close.append((pos, "drift_fade"))
                    continue

        if entry_price <= 0:
            continue                      # no confirmed entry price: time/DTE rules only

        # TP / SL on the option premium, at the executable (bid) price.
        chain = get_options_chain(pos.get("underlying", ""), pos.get("expiration", ""))
        contract = next((c for c in chain if c.get("symbol") == option_symbol), None)
        pnl_pct = sle.liquidation_pnl_frac(contract, entry_price)
        if pnl_pct is None:
            continue
        bid, ask = float(contract.get("bid", 0) or 0), float(contract.get("ask", 0) or 0)
        pos["last_mark"] = round((bid + ask) / 2, 4) if ask > 0 else bid

        # Trailing stop + scale-out on top of the fixed TP/SL.
        peak = exit_manager.update_peak(pos, pnl_pct)
        dirty = True
        scale_qty = exit_manager.scale_out_quantity(pos, pnl_pct, exit_manager.PEAD_EXIT)
        if scale_qty > 0:
            to_scale.append((pos, scale_qty))
            continue
        if exit_manager.trailing_stop_hit(pnl_pct, peak, exit_manager.PEAD_EXIT):
            to_close.append((pos, "trailing_stop"))
            continue
        if pnl_pct >= TAKE_PROFIT_PCT:
            to_close.append((pos, "take_profit"))
        elif pnl_pct <= -STOP_LOSS_PCT:
            to_close.append((pos, "stop_loss"))

    if dirty:
        _save_positions(positions)
    for pos, qty in to_scale:
        _close_position(pos, "scale_out", close_qty=qty)
    for pos, reason in to_close:
        _close_position(pos, reason)


def _close_position(pos: dict, reason: str, close_qty: int | None = None):
    """Sell-to-close a tracked position — fully, or `close_qty` contracts for a
    partial scale-out. Confirmed against the broker; see single_leg_exec."""
    log.info("Closing %s%s — reason: %s", pos["option_symbol"],
             f" x{close_qty} (scale-out)" if close_qty else "", reason)
    outcome = sle.close_position(
        PEAD_STATE_FILE, pos, reason, "pead", close_qty=close_qty,
        place_fn=place_and_confirm, positions_fn=get_open_positions,
        orders_fn=get_open_orders, mock=MOCK_MODE, timeout=30.0, log=log,
    )
    if outcome.status in ("deferred", "waiting", "failed"):
        log.error("Close of %s not completed (%s: %s) — exit stays pending, retrying",
                  pos["option_symbol"], outcome.status, outcome.reason)
    sle.journal_outcome(pos, outcome, reason, "pead", signals=_signals(pos),
                        contract_label=_contract_label(pos), log=log)
    return outcome


# ─── Live revalidation ────────────────────────────────────────────────────────
#
# A setup is computed from DAILY bars during a scan that can run for many
# minutes (or after hours, for tomorrow). Before an order goes out, the setup is
# re-checked against the live price:
#   * gap retention  — the move must still be at least ps.MIN_HOLD_FRAC held
#                      (the same floor the detector applies to the daily close);
#   * setup age      — sessions since the event, counted to TODAY, must still be
#                      within ps.EVENT_LOOKBACK_DAYS;
#   * extension      — the price must not have run more than
#                      MAX_EXTENSION_SINCE_SIGNAL of the event move beyond the
#                      price the signal was computed at. The backtest enters at
#                      the signal bar's close; chasing a further run is a
#                      different, unvalidated entry.
MAX_EXTENSION_SINCE_SIGNAL = 0.25


def _sessions_after(day: datetime.date, until: datetime.date) -> int:
    import market_calendar
    n, d = 0, day
    while d < until:
        d += datetime.timedelta(days=1)
        if market_calendar.session_for(d):
            n += 1
    return n


def revalidate_setup(setup: dict, spot: float, today: datetime.date | None = None) -> str | None:
    """Reason the setup is no longer valid at `spot`, or None."""
    import pead_scanner as ps
    today = today or today_est()
    prev_c = float(setup.get("prev_close") or 0)
    ev_c = float(setup.get("event_close") or 0)
    move = ev_c - prev_c
    if spot <= 0 or move == 0:
        return "cannot revalidate (no live price or event levels)"
    held = (spot - prev_c) / move
    if held < ps.MIN_HOLD_FRAC:
        return f"live price retains only {held:.0%} of the gap (need {ps.MIN_HOLD_FRAC:.0%})"
    try:
        bar_day = datetime.date.fromisoformat(str(setup.get("timestamp", ""))[:10])
        age = int(setup.get("days_since", 0)) + _sessions_after(bar_day, today)
    except ValueError:
        return "setup has no bar date — age unknown"
    if age > ps.EVENT_LOOKBACK_DAYS:
        return f"setup is {age} sessions old (limit {ps.EVENT_LOOKBACK_DAYS})"
    as_of = float(setup.get("as_of_close") or 0)
    if as_of > 0:
        ext = (spot - as_of) / move
        if ext > MAX_EXTENSION_SINCE_SIGNAL:
            return (f"price extended {ext:.0%} of the gap beyond the signal price "
                    f"(limit {MAX_EXTENSION_SINCE_SIGNAL:.0%})")
    return None


def _live_spot(ticker: str) -> tuple[float, str | None]:
    """(price, rejection) from a timestamped quote; no silent fallbacks."""
    from tradier_client import get_quote_record
    q = get_quote_record(ticker)
    if not q:
        return 0.0, "no live quote"
    a = data_quality.assess_quote(q, "entry")
    if not a["ok"]:
        return 0.0, f"underlying quote unusable: {a['reason']}"
    last = float(q.get("last") or 0)
    if last <= 0:
        bid, ask = float(q.get("bid") or 0), float(q.get("ask") or 0)
        last = (bid + ask) / 2 if bid > 0 and ask > 0 else 0.0
    return last, None if last > 0 else "no usable last/mid price"


# ─── Trade Entry ───────────────────────────────────────────────────────────────

def execute_pead_trade(setup: dict) -> bool:
    """Open one drift position for a qualifying setup. Returns True if placed."""
    ticker = setup["ticker"]
    direction = setup.get("direction", "bullish")
    score = setup.get("setup_score", 0)
    conviction = setup.get("conviction", "relaxed")

    if direction not in ("bullish", "bearish"):
        return False

    # Don't stack a second position on a name we already hold.
    if any(p.get("underlying") == ticker for p in _load_positions()):
        log.info("Already hold a PEAD position on %s — skipping", ticker)
        return False

    log.info("Processing %s | %s | score %d | %s", ticker, direction.upper(), score, conviction)

    # The setup came from daily bars, possibly many minutes (or a session) ago:
    # re-check it against a timestamped live price before committing risk.
    spot, why = _live_spot(ticker)
    why = why or revalidate_setup(setup, spot)
    if why:
        log.info("Skipping %s — setup no longer valid live: %s", ticker, why)
        log_decision(ticker=ticker, action=ACTION_REJECTED, strategy="pead",
                     reason=f"live revalidation: {why}", score=score,
                     extras={"direction": direction, "spot": spot,
                             "prev_close": setup.get("prev_close"),
                             "event_close": setup.get("event_close")})
        return False

    risk = pre_trade_check(ticker, strategy="pead")
    if not risk["approved"]:
        log.warning("Blocked %s — %s", ticker, risk["reason"])
        log_trade({"strategy": "pead", "ticker": ticker, "approved": False,
                   "reason": risk["reason"], "setup_score": score, "direction": direction})
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="pead",
            reason=f"risk: {risk['reason']}", score=score,
            extras={"direction": direction, "conviction": conviction,
                    "event_move": setup.get("event_move"),
                    "style_reason": setup.get("style_reason")},
        )
        return False

    # Size by conviction.
    size_frac = SIZE_FRAC_HIGH if conviction == "high" else SIZE_FRAC_RELAXED
    budget = risk["budget"] * size_frac

    contract = select_drift_option(ticker, direction, budget)
    if not contract:
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="pead",
            reason=f"no qualifying {PREFERRED_DTE_MIN}-{PREFERRED_DTE_MAX} DTE "
                   f"{direction} contract (liquidity/spread/OI/budget gates)", score=score,
            extras={"direction": direction, "conviction": conviction,
                    "budget": round(budget, 2)},
        )
        return False

    mid_price = contract["_mid_price"]
    option_symbol = contract.get("symbol", "")
    expiration = contract["_expiration"]
    dte = contract["_dte"]
    strike = float(contract.get("strike", 0))
    opt_type = contract["_option_type"]

    quantity = size_contracts(budget, mid_price, risk["equity"], strategy="pead", contract=contract)
    if quantity <= 0:
        log.warning("Budget $%.0f < 1 contract ($%.0f) for %s", budget, mid_price * 100, ticker)
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="pead",
            reason=f"budget ${budget:.0f} ({conviction} sizing) < cost "
                   f"${mid_price * 100:.0f} per contract", score=score,
            extras={"direction": direction, "option_symbol": option_symbol},
        )
        return False

    limit_price = round(mid_price * (1 + LIMIT_BUFFER), 2) if USE_LIMIT else None
    order_type = "limit" if USE_LIMIT else "market"

    log.info("Placing %s | %s $%.0f%s %s (%dDTE) x%d @ $%s", order_type, ticker, strike,
             opt_type[0].upper(), expiration, dte, quantity, limit_price or "mkt")

    def _book(fill, fresh):
        _add_position({
            "option_symbol": option_symbol, "underlying": ticker, "expiration": expiration,
            "strike": strike, "option_type": opt_type, "direction": direction,
            "entry_price": (float(fill.avg_fill_price)
                            if fill.price_source == "broker" and fill.avg_fill_price > 0 else None),
            "entry_price_source": fill.price_source, "quantity": int(fill.filled_qty),
            # ET-anchored, tz-aware so monitor_pead_positions can subtract directly.
            "entry_time": now_est().isoformat(), "setup_score": score,
            "conviction": conviction, "dte": dte, "prev_close": setup.get("prev_close"),
            "event_move": setup.get("event_move"), "order_id": fill.order_id,
            "provenance": {**data_quality.label(),
                           "entry_quote_age_sec": data_quality.quote_age_seconds(fresh)},
        })

    fill, why = sle.guarded_entry(
        ticker=ticker, strategy="pead", contract=contract, quantity=quantity,
        limit_price=limit_price, order_type=order_type, stop_loss_pct=STOP_LOSS_PCT,
        place_fn=place_and_confirm, chain_fn=get_options_chain, book_fn=_book,
        timeout=30.0, log=log,
    )
    if fill is None or not (fill.ok and fill.filled_qty > 0):
        status = fill.status if fill is not None else "not_submitted"
        log.error("Order did NOT fill for %s: %s", ticker, why)
        log_trade({"strategy": "pead", "ticker": ticker, "approved": False,
                   "reason": f"order_not_filled: {why}", "option_symbol": option_symbol})
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="pead",
            reason=f"order not filled ({status}): {why}", score=score,
            extras={"direction": direction, "option_symbol": option_symbol,
                    "limit_price": limit_price},
        )
        return False

    fill_price = float(fill.avg_fill_price or 0)
    filled_qty = int(fill.filled_qty)

    record_trade(ticker)
    log.info("Trade OPEN | %s $%.0f%s x%d @ $%.2f | %dDTE | %s",
             ticker, strike, opt_type[0].upper(), filled_qty, fill_price, dte, conviction)

    # Full audit entry: WHY this trade happened (gap, drift hold, conviction).
    log_decision(
        ticker=ticker, action=ACTION_TRADED, strategy="pead",
        reason=f"score {score} ≥ {MIN_SCAN_SCORE}, {conviction} conviction "
               f"{direction} drift ({setup.get('event_move', '?')}% gap, "
               f"held {setup.get('held_frac', '?')}), filled {filled_qty} @ ${fill_price:.2f}",
        score=score,
        extras={
            "direction":   direction,
            "conviction":  conviction,
            "event_move":  setup.get("event_move"),
            "move_z":      setup.get("move_z"),
            "held_frac":   setup.get("held_frac"),
            "days_since":  setup.get("days_since"),
            "trend":       setup.get("trend"),
            "option_symbol": option_symbol,
            "strike":      strike,
            "expiration":  expiration,
            "dte":         dte,
            "quantity":    filled_qty,
            "entry_price": round(fill_price, 4),
            "cost":        round(filled_qty * fill_price * 100, 2),
            "order_id":    fill.order_id,
        },
        force=True,
    )

    try:
        from event_notifier import notify_trade_filled
        notify_trade_filled(
            strategy="pead", ticker=ticker,
            contract=f"${strike:.0f}{opt_type[0].upper()} {expiration} ({dte}DTE)",
            qty=filled_qty, price=fill_price, cost=round(filled_qty * fill_price * 100, 2),
        )
    except Exception as e:
        log.warning("notify_trade_filled failed: %s", e)

    log_trade({"strategy": "pead", "ticker": ticker, "approved": True,
               "reason": "all_checks_passed", "setup_score": score, "direction": direction,
               "conviction": conviction, "option_symbol": option_symbol, "strike": strike,
               "expiration": expiration, "dte": dte, "entry_price": fill_price,
               "quantity": filled_qty, "order_id": fill.order_id,
               "cost_estimate": round(filled_qty * fill_price * 100, 2),
               "equity": risk["equity"], "budget": budget, "event_move": setup.get("event_move")})
    return True


# ─── Market Hours ──────────────────────────────────────────────────────────────

def _is_market_open() -> bool:
    # Weekday+window AND the broker clock (holidays / half-days). Fails open.
    return is_market_session_open(MARKET_OPEN_H, MARKET_OPEN_M, MARKET_CLOSE_H, MARKET_CLOSE_M)


# ─── Main Loop ─────────────────────────────────────────────────────────────────

def run():
    log.info("=" * 50)
    log.info("PEAD / NEWS-DRIFT BOT — Strategy 4 — STARTING")
    if MOCK_MODE:
        log.warning("MOCK_MODE — no real orders will be placed")
    log.info("TP +%.0f%% | SL -%.0f%% | max hold %dd | DTE %d-%d",
             TAKE_PROFIT_PCT * 100, STOP_LOSS_PCT * 100, MAX_HOLD_DAYS,
             PREFERRED_DTE_MIN, PREFERRED_DTE_MAX)
    log.info("=" * 50)

    try:
        n = sle.book_recovered_fills(recover_pending_orders(), "pead", PEAD_STATE_FILE, log=log)
        if n:
            log.warning("Booked %d PEAD fill(s) recovered from the previous session", n)
    except StateCorruption as e:
        # Must precede the catch-all: an unreadable pending ledger means we
        # cannot know what is in flight at the broker.
        abort_on_corruption(e, "pead_executor")
    except Exception as e:
        log.warning("Pending-order recovery failed (non-fatal): %s", e)

    try:
        n = reconcile_pead_positions()
        if n:
            log.info("Reconciled %d stale PEAD position(s)", n)
    except Exception as e:
        log.warning("PEAD reconciliation failed (non-fatal): %s", e)

    try:
        log.info("Orphan reconciliation: %s", orphan_reconciler.reconcile_cycle())
    except Exception as e:
        log.warning("Orphan reconciliation failed (non-fatal): %s", e)

    reconcile_from_broker()

    # Exits run on their own clock (every MONITOR_INTERVAL_SEC while the market
    # is open) — during scans and during the long sleep between scans — so a
    # stop never waits behind a universe scan plus a 30-minute sleep.
    def _monitor_if_open():
        if _is_market_open():
            monitor_pead_positions()
        try:
            orphan_reconciler.maybe_reconcile()
        except Exception as e:
            log.warning("orphan reconcile failed (non-fatal): %s", e)

    scheduler = MonitorScheduler(_monitor_if_open, MONITOR_INTERVAL_SEC,
                                 name="pead_monitor", logger=log)

    while True:
        market_open = _is_market_open()
        try:
            now_str = now_est().strftime("%H:%M:%S")

            # Scan EVERY cycle, even when the market is closed — PEAD runs on
            # daily bars, so after-hours/weekend scans surface the same drift
            # opportunities for review. Position management + order execution
            # stay gated to market hours (need live option prices).
            beat("pead_executor", status="scanning" if market_open else "scanning_closed")
            log.info("[%s] ── cycle start (%s) ──",
                     now_str, "open" if market_open else "market closed — scan only")

            # 1) manage open positions (only while the market is open)
            if market_open:
                scheduler.run_now()

            # 2) scan for new drift setups (rotates the liquid universe; own offset)
            setups = run_pead_scan(csv_path=scan_csv(),
                                   universe_limit=SCAN_UNIVERSE_LIMIT,
                                   min_score=MIN_SCAN_SCORE,
                                   rotation_key="pead",
                                   progress_cb=scheduler.tick)

            # Share with the dashboard setups card + alert subscribers
            # (swing candidates). Best-effort — never blocks trading.
            if setups:
                try:
                    from dashboard_state import _persist_or_restore_setups
                    _persist_or_restore_setups(setups)
                except Exception as e:
                    log.warning("could not persist setups for dashboard: %s", e)
                try:
                    from event_notifier import notify_trade_setups
                    notify_trade_setups(setups, style="swing", strategy="pead")
                except Exception as e:
                    log.warning("setup alert failed (non-fatal): %s", e)

            placed = 0
            if market_open:
                for setup in setups:
                    if placed >= MAX_TRADES_PER_SCAN:
                        break
                    if execute_pead_trade(setup):
                        placed += 1
            elif setups:
                log.info("[%s] %d setup(s) found but market closed — surfaced, not traded.",
                         now_str, len(setups))

            log.info("[%s] cycle done | new: %d | open: %d",
                     now_str, placed, len(_load_positions()))

        except KeyboardInterrupt:
            log.info("Stopped by user.")
            break
        except Exception as e:
            log.exception("Error in main loop: %s — retry in 60s", e)
            scheduler.sleep(60)
            continue

        scheduler.sleep(SCAN_INTERVAL_SEC if market_open else CLOSED_SCAN_INTERVAL_SEC)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="PEAD / news-drift executor — Strategy 4")
    parser.add_argument("--show-positions", action="store_true",
                        help="Print tracked PEAD positions and exit")
    args = parser.parse_args()

    if args.show_positions:
        positions = _load_positions()
        if not positions:
            print("No open PEAD positions tracked.")
        else:
            print(f"\n{len(positions)} open PEAD position(s):\n")
            for p in positions:
                print(f"  {p['option_symbol']} | {p['direction']} | "
                      f"Entry ${p['entry_price']:.2f} | x{p['quantity']} | {p.get('conviction')}")
    else:
        run()
