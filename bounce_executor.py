"""
bounce_executor.py  —  Strategy 5: Capitulation-Bounce Executor

The bot's bear-market OFFENSE. In a bear regime (SPY < 200-day SMA), an oversold
down-gap is capitulation that snaps back, so we buy a short-dated call and ride
the rebound (validated in backtest_bounce.py: ~54% win, PF ~3). Dormant in bull
markets — the scanner returns nothing there, where this trade loses.

Exits (checked every cycle):
    - Take profit: +60% on the call (the bounce is sharp; bank it)
    - Stop loss:   -35%
    - Time stop:   held > MAX_HOLD_DAYS (exit before the downtrend resumes)
    - DTE floor:   close when <= MIN_DTE_EXIT days to expiry

Strategy tag: "bounce" (a SWING strategy, but short-held). It is exempt from the
bear-market SIZE throttle (see risk_manager.BEAR_THROTTLE_EXEMPT) but NOT from
the account-level halts: the daily-loss halt, the drawdown governor and the
operator halt apply to it like every other strategy. (It used to bypass the
drawdown governor and could keep opening risk through a deep drawdown.)

Run:
    python bounce_executor.py
    python bounce_executor.py --show-positions
"""

import argparse
import datetime

from bounce_scanner import run_bounce_scan, MIN_SETUP_SCORE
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

log = get_logger("bounce_executor")


# ─── Execution Config ──────────────────────────────────────────────────────────

SCAN_INTERVAL_SEC   = 1800      # Re-scan every 30 min (daily-bar signal)
CLOSED_SCAN_INTERVAL_SEC = 1800 # Same cadence when closed — daily signal is static
SCAN_UNIVERSE_LIMIT = 300       # Names scanned per cycle (rotates through the full market)
MIN_SCAN_SCORE      = MIN_SETUP_SCORE
MAX_TRADES_PER_SCAN = 2

# Exit rules — validated in backtest_bounce.py (+60% TP / -35% SL / short hold).
TAKE_PROFIT_PCT     = 0.60
STOP_LOSS_PCT       = 0.35
MAX_HOLD_DAYS       = 9         # calendar days (~6 trading days in the backtest)
MIN_DTE_EXIT        = 2

# Short-dated calls — a bounce is a days-long move.
PREFERRED_DTE_MIN   = 10
PREFERRED_DTE_MAX   = 21
PREFERRED_DTE_TARGET = 14
MIN_OPEN_INTEREST   = 50
MAX_SPREAD_PCT      = 0.18

# Conviction sizing (high = clear capitulation gap → full; relaxed → half).
SIZE_FRAC_HIGH      = 1.0
SIZE_FRAC_RELAXED   = 0.5

USE_LIMIT           = True
LIMIT_BUFFER        = 0.05

MARKET_OPEN_H, MARKET_OPEN_M   = 9, 35
MARKET_CLOSE_H, MARKET_CLOSE_M = 15, 55

BOUNCE_STATE_FILE   = "bounce_positions.json"

# Positions are checked on their own clock, independent of the scan cadence.
MONITOR_INTERVAL_SEC = 60


# ─── Position State ────────────────────────────────────────────────────────────

# Single-leg book logic is shared across the 3 day/swing executors
# (see position_book.py); these wrappers bind it to this strategy's own file.
def _load_positions() -> list[dict]:
    return _pb.load(BOUNCE_STATE_FILE)


def _save_positions(positions: list[dict]) -> None:
    _pb.save(BOUNCE_STATE_FILE, positions)


def _add_position(position: dict) -> None:
    _pb.add(BOUNCE_STATE_FILE, position)


def _remove_position(option_symbol: str) -> None:
    _pb.remove(BOUNCE_STATE_FILE, option_symbol)


def _update_position(option_symbol: str, **fields) -> None:
    _pb.update(BOUNCE_STATE_FILE, option_symbol, **fields)


def reconcile_bounce_positions() -> int:
    """
    Reduce/drop locally-tracked positions the broker no longer holds; the
    missing quantity is journaled closed_externally with an UNKNOWN exit price.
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
        log.warning("reconcile_bounce_positions: could not query broker: %s", e)
        return 0

    n = 0
    for pos in local:
        sym = pos.get("option_symbol", "")
        held = max(0, sle._broker_qty(broker_pos, sym))
        book = int(pos.get("quantity", 0) or 0)
        if held >= book:
            continue
        log.info("Bounce position %s: broker holds %d of %d — journaling the rest closed_externally",
                 sym, held, book)
        if held == 0:
            _remove_position(sym)
        else:
            _update_position(sym, quantity=held)
        sle.journal_outcome(pos, sle.CloseOutcome("closed_externally", external_qty=book - held),
                            "closed_externally", "bounce", signals=_signals(pos),
                            contract_label=_contract_label(pos), log=log)
        n += 1
    return n


def _signals(pos: dict) -> dict:
    return {"signal": "capitulation_bounce", "conviction": pos.get("conviction"),
            "event_move": pos.get("event_move")}


def _contract_label(pos: dict) -> str:
    return f"${float(pos.get('strike', 0) or 0):.0f}C"


# ─── Option Selection (short-dated ATM calls) ──────────────────────────────────

def select_bounce_call(ticker: str, budget: float) -> dict | None:
    """Pick a liquid, roughly-ATM CALL (10-21 DTE) to ride the bounce."""
    exps = get_options_expirations(ticker)
    if not exps:
        return None
    spot = get_quote(ticker)
    if spot <= 0:
        return None

    today = today_est()    # ET — anchor DTE math to the market's day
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
    valid.sort(key=lambda x: abs(x[0] - PREFERRED_DTE_TARGET))

    for dte, exp in valid:
        chain = get_options_chain(ticker, exp)
        calls = [
            c for c in chain
            if c.get("option_type") == "call"
            and float(c.get("bid", 0) or 0) > 0
            and float(c.get("ask", 0) or 0) > 0
            and int(c.get("open_interest", 0) or 0) >= MIN_OPEN_INTEREST
        ]
        if not calls:
            continue
        calls.sort(key=lambda c: abs(float(c.get("strike", 0)) - spot))
        for contract in calls[:6]:
            bid, ask = float(contract.get("bid", 0)), float(contract.get("ask", 0))
            if _spread_pct(bid, ask) > MAX_SPREAD_PCT:
                continue
            mid = round((bid + ask) / 2, 2)
            if mid <= 0 or mid * 100 > budget:
                continue
            contract["_mid_price"] = mid
            contract["_expiration"] = exp
            contract["_dte"] = dte
            return contract

    log.warning("No qualifying call for %s", ticker)
    return None


# ─── Position Monitor ──────────────────────────────────────────────────────────

def monitor_bounce_positions():
    """
    Check each open bounce against a sticky exit, then DTE / time (no quote
    needed), then TP / SL measured at the BID — and close as needed.
    """
    positions = _load_positions()
    if not positions:
        return

    to_close: list[tuple[dict, str]] = []
    to_scale: list[tuple[dict, int]] = []
    dirty = False
    for pos in positions:
        if pos.get("pending_exit"):
            to_close.append((pos, pos["pending_exit"]))
            continue
        if days_until_expiry(pos.get("expiration", "")) <= MIN_DTE_EXIT:
            to_close.append((pos, "dte_exit"))
            continue
        try:
            # parse_isodt tolerates legacy naive entry_time records.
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
        if entry_price <= 0:
            continue                      # no confirmed entry price: time/DTE rules only
        chain = get_options_chain(pos.get("underlying", ""), pos.get("expiration", ""))
        contract = next((c for c in chain if c.get("symbol") == pos["option_symbol"]), None)
        pnl_pct = sle.liquidation_pnl_frac(contract, entry_price)
        if pnl_pct is None:
            continue
        bid, ask = float(contract.get("bid", 0) or 0), float(contract.get("ask", 0) or 0)
        pos["last_mark"] = round((bid + ask) / 2, 4) if ask > 0 else bid

        # Trailing stop + scale-out on top of the fixed TP/SL.
        peak = exit_manager.update_peak(pos, pnl_pct)
        dirty = True
        scale_qty = exit_manager.scale_out_quantity(pos, pnl_pct, exit_manager.BOUNCE_EXIT)
        if scale_qty > 0:
            to_scale.append((pos, scale_qty))
            continue
        if exit_manager.trailing_stop_hit(pnl_pct, peak, exit_manager.BOUNCE_EXIT):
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
    log.info("Closing %s%s — reason: %s", pos["option_symbol"],
             f" x{close_qty} (scale-out)" if close_qty else "", reason)
    outcome = sle.close_position(
        BOUNCE_STATE_FILE, pos, reason, "bounce", close_qty=close_qty,
        place_fn=place_and_confirm, positions_fn=get_open_positions,
        orders_fn=get_open_orders, mock=MOCK_MODE, timeout=30.0, log=log,
    )
    if outcome.status in ("deferred", "waiting", "failed"):
        log.error("Close of %s not completed (%s: %s) — exit stays pending, retrying",
                  pos["option_symbol"], outcome.status, outcome.reason)
    sle.journal_outcome(pos, outcome, reason, "bounce", signals=_signals(pos),
                        contract_label=_contract_label(pos), log=log)
    return outcome


# ─── Trade Entry ───────────────────────────────────────────────────────────────

def execute_bounce_trade(setup: dict) -> bool:
    """Open one bounce (long call) for a qualifying setup. Returns True if placed."""
    ticker = setup["ticker"]
    score  = setup.get("setup_score", 0)
    conviction = setup.get("conviction", "relaxed")

    if any(p.get("underlying") == ticker for p in _load_positions()):
        log.info("Already hold a bounce on %s — skipping", ticker)
        return False

    log.info("Processing %s | BOUNCE | score %d | %s", ticker, score, conviction)

    risk = pre_trade_check(ticker, strategy="bounce")
    if not risk["approved"]:
        log.warning("Blocked %s — %s", ticker, risk["reason"])
        log_trade({"strategy": "bounce", "ticker": ticker, "approved": False,
                   "reason": risk["reason"], "setup_score": score})
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="bounce",
            reason=f"risk: {risk['reason']}", score=score,
            extras={"conviction": conviction, "event_move": setup.get("event_move"),
                    "style_reason": setup.get("style_reason")},
        )
        return False

    size_frac = SIZE_FRAC_HIGH if conviction == "high" else SIZE_FRAC_RELAXED
    budget = risk["budget"] * size_frac

    contract = select_bounce_call(ticker, budget)
    if not contract:
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="bounce",
            reason=f"no qualifying {PREFERRED_DTE_MIN}-{PREFERRED_DTE_MAX} DTE call "
                   f"(liquidity/spread/OI/budget gates)", score=score,
            extras={"conviction": conviction, "budget": round(budget, 2)},
        )
        return False

    mid_price     = contract["_mid_price"]
    option_symbol = contract.get("symbol", "")
    expiration    = contract["_expiration"]
    dte           = contract["_dte"]
    strike        = float(contract.get("strike", 0))

    quantity = size_contracts(budget, mid_price, risk["equity"], strategy="bounce", contract=contract)
    if quantity <= 0:
        log.warning("Budget $%.0f < 1 contract ($%.0f) for %s", budget, mid_price * 100, ticker)
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="bounce",
            reason=f"budget ${budget:.0f} ({conviction} sizing) < cost "
                   f"${mid_price * 100:.0f} per contract", score=score,
            extras={"option_symbol": option_symbol},
        )
        return False

    limit_price = round(mid_price * (1 + LIMIT_BUFFER), 2) if USE_LIMIT else None
    order_type = "limit" if USE_LIMIT else "market"

    log.info("Placing %s | %s $%.0fC %s (%dDTE) x%d @ $%s", order_type, ticker, strike,
             expiration, dte, quantity, limit_price or "mkt")

    def _book(fill, fresh):
        _add_position({
            "option_symbol": option_symbol, "underlying": ticker, "expiration": expiration,
            "strike": strike, "option_type": "call", "direction": "bullish",
            "entry_price": (float(fill.avg_fill_price)
                            if fill.price_source == "broker" and fill.avg_fill_price > 0 else None),
            "entry_price_source": fill.price_source, "quantity": int(fill.filled_qty),
            # ET-anchored, tz-aware so monitor_bounce_positions can subtract directly.
            "entry_time": now_est().isoformat(), "setup_score": score,
            "conviction": conviction, "dte": dte, "event_move": setup.get("event_move"),
            "order_id": fill.order_id,
            "provenance": {**data_quality.label(),
                           "entry_quote_age_sec": data_quality.quote_age_seconds(fresh)},
        })

    fill, why = sle.guarded_entry(
        ticker=ticker, strategy="bounce", contract=contract, quantity=quantity,
        limit_price=limit_price, order_type=order_type, stop_loss_pct=STOP_LOSS_PCT,
        place_fn=place_and_confirm, chain_fn=get_options_chain, book_fn=_book,
        timeout=30.0, log=log,
    )
    if fill is None or not (fill.ok and fill.filled_qty > 0):
        status = fill.status if fill is not None else "not_submitted"
        log.error("Order did NOT fill for %s: %s", ticker, why)
        log_trade({"strategy": "bounce", "ticker": ticker, "approved": False,
                   "reason": f"order_not_filled: {why}", "option_symbol": option_symbol})
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="bounce",
            reason=f"order not filled ({status}): {why}", score=score,
            extras={"option_symbol": option_symbol, "limit_price": limit_price},
        )
        return False

    fill_price = float(fill.avg_fill_price or 0)
    filled_qty = int(fill.filled_qty)
    record_trade(ticker)
    log.info("Bounce OPEN | %s $%.0fC x%d @ $%.2f | %dDTE | %s",
             ticker, strike, filled_qty, fill_price, dte, conviction)

    # Full audit entry: WHY this trade happened (capitulation gap + regime).
    log_decision(
        ticker=ticker, action=ACTION_TRADED, strategy="bounce",
        reason=f"score {score} ≥ {MIN_SCAN_SCORE}, bear-regime capitulation bounce "
               f"({setup.get('event_move', '?')}% gap), {conviction} conviction, "
               f"filled {filled_qty} @ ${fill_price:.2f}",
        score=score,
        extras={
            "conviction":  conviction,
            "event_move":  setup.get("event_move"),
            "move_z":      setup.get("move_z"),
            "days_since":  setup.get("days_since"),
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
            strategy="bounce", ticker=ticker,
            contract=f"${strike:.0f}C {expiration} ({dte}DTE)",
            qty=filled_qty, price=fill_price, cost=round(filled_qty * fill_price * 100, 2),
        )
    except Exception as e:
        log.warning("notify_trade_filled failed: %s", e)

    log_trade({"strategy": "bounce", "ticker": ticker, "approved": True,
               "reason": "all_checks_passed", "setup_score": score, "conviction": conviction,
               "option_symbol": option_symbol, "strike": strike, "expiration": expiration,
               "dte": dte, "entry_price": fill_price, "quantity": filled_qty,
               "order_id": fill.order_id, "cost_estimate": round(filled_qty * fill_price * 100, 2),
               "equity": risk["equity"], "budget": budget, "event_move": setup.get("event_move")})
    return True


# ─── Market Hours ──────────────────────────────────────────────────────────────

def _is_market_open() -> bool:
    # Weekday+window AND the broker clock (holidays / half-days). Fails open.
    return is_market_session_open(MARKET_OPEN_H, MARKET_OPEN_M, MARKET_CLOSE_H, MARKET_CLOSE_M)


# ─── Main Loop ─────────────────────────────────────────────────────────────────

def run():
    log.info("=" * 50)
    log.info("CAPITULATION-BOUNCE BOT — Strategy 5 — STARTING")
    if MOCK_MODE:
        log.warning("MOCK_MODE — no real orders will be placed")
    log.info("TP +%.0f%% | SL -%.0f%% | max hold %dd | DTE %d-%d | BEAR-regime only",
             TAKE_PROFIT_PCT * 100, STOP_LOSS_PCT * 100, MAX_HOLD_DAYS,
             PREFERRED_DTE_MIN, PREFERRED_DTE_MAX)
    log.info("=" * 50)

    try:
        n = sle.book_recovered_fills(recover_pending_orders(), "bounce", BOUNCE_STATE_FILE, log=log)
        if n:
            log.warning("Booked %d bounce fill(s) recovered from the previous session", n)
    except StateCorruption as e:
        # Must precede the catch-all: an unreadable pending ledger means we
        # cannot know what is in flight at the broker.
        abort_on_corruption(e, "bounce_executor")
    except Exception as e:
        log.warning("Pending-order recovery failed (non-fatal): %s", e)

    try:
        n = reconcile_bounce_positions()
        if n:
            log.info("Reconciled %d stale bounce position(s)", n)
    except Exception as e:
        log.warning("Bounce reconciliation failed (non-fatal): %s", e)

    try:
        log.info("Orphan reconciliation: %s", orphan_reconciler.reconcile_cycle())
    except Exception as e:
        log.warning("Orphan reconciliation failed (non-fatal): %s", e)

    reconcile_from_broker()

    # Exits run on their own clock while the market is open — during scans and
    # during the long sleep between scans.
    def _monitor_if_open():
        if _is_market_open():
            monitor_bounce_positions()
        try:
            orphan_reconciler.maybe_reconcile()
        except Exception as e:
            log.warning("orphan reconcile failed (non-fatal): %s", e)

    scheduler = MonitorScheduler(_monitor_if_open, MONITOR_INTERVAL_SEC,
                                 name="bounce_monitor", logger=log)

    while True:
        market_open = _is_market_open()
        try:
            now_str = now_est().strftime("%H:%M:%S")

            # Scan EVERY cycle, even when closed — the bounce signal is a daily
            # gap, so after-hours/weekend scans surface the same setups for
            # review (still bear-regime-gated inside run_bounce_scan). Position
            # management + order execution stay gated to market hours.
            beat("bounce_executor", status="scanning" if market_open else "scanning_closed")
            log.info("[%s] ── cycle start (%s) ──",
                     now_str, "open" if market_open else "market closed — scan only")

            # 1) manage open positions (only while the market is open)
            if market_open:
                scheduler.run_now()

            # 2) scan for new bounces (returns [] unless bear regime; rotates the
            # liquid universe with its own offset)
            setups = run_bounce_scan(csv_path=scan_csv(),
                                     universe_limit=SCAN_UNIVERSE_LIMIT,
                                     min_score=MIN_SCAN_SCORE,
                                     rotation_key="bounce",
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
                    notify_trade_setups(setups, style="swing", strategy="bounce")
                except Exception as e:
                    log.warning("setup alert failed (non-fatal): %s", e)

            placed = 0
            if market_open:
                for setup in setups:
                    if placed >= MAX_TRADES_PER_SCAN:
                        break
                    if execute_bounce_trade(setup):
                        placed += 1
            elif setups:
                log.info("[%s] %d bounce setup(s) found but market closed — surfaced, not traded.",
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
    parser = argparse.ArgumentParser(description="Capitulation-bounce executor — Strategy 5")
    parser.add_argument("--show-positions", action="store_true")
    args = parser.parse_args()

    if args.show_positions:
        positions = _load_positions()
        if not positions:
            print("No open bounce positions tracked.")
        else:
            print(f"\n{len(positions)} open bounce position(s):\n")
            for p in positions:
                print(f"  {p['option_symbol']} | ${p.get('strike',0):.0f}C | "
                      f"Entry ${p['entry_price']:.2f} | x{p['quantity']} | {p.get('conviction')}")
    else:
        run()
