"""
hft_executor.py  —  Strategy 3: Intraday Execution Engine

Fast-cycling execution loop for the HFT intraday scanner.
Scans every 60 seconds (configurable), enters on qualifying setups,
and exits on any of:
    - Take profit: +100% on option premium (let convex winners run)
    - Stop loss:   -20% on option premium (cut losers fast)
    - Time stop:   position held > MAX_HOLD_MINUTES
    - EOD flatten: all positions closed EOD_FLATTEN_BEFORE_CLOSE_MIN before
                   the session's ACTUAL close (15:15 on a normal day, 12:15 on
                   a 13:00 half-day), retried until the broker shows them flat

Uses 0-DTE or 1-DTE calls/puts (direction-matched to scanner signal).

Run:
    python hft_executor.py
"""

import time
import datetime

from hft_scanner import run_hft_scan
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
from logger import get_logger, log_trade
from decision_log import log_decision, ACTION_TRADED, ACTION_REJECTED
from heartbeat import beat
from utils import now_est, today_est, parse_isodt

log = get_logger("hft_executor")


# ─── Execution Config ──────────────────────────────────────────────────────────

SCAN_INTERVAL_SEC   = 60        # Re-scan every 60 seconds
SCAN_INTERVAL       = "5m"      # Bar interval for scanner
MIN_SETUP_SCORE     = 45        # Score floor (50→45 Jun 2026 trade-frequency push)
MAX_TRADES_PER_SCAN = 4         # Max new intraday positions per scan (was 2)
SCAN_UNIVERSE_LIMIT = 250       # Names per scan cycle (rotates through the full market)
                                # (was a stale hardcoded 75 that quietly shrank coverage)

# Exit rules — ASYMMETRIC by design (validated Jun 2026, see backtest_hft.py).
# Long options are convex: the strategy's signals are only ~36% directional, so
# a symmetric 30/25 TP/SL was a coin-flip that bled to costs (PF ~1.0, slightly
# negative). Cutting losers fast (-20%) and letting winners run (+100% or the
# time stop) gives a ~5:1 reward:risk that flips it to PF ~1.6 across two
# independent samples. Win rate FALLS (~45%→36%) but expectancy turns positive.
MAX_HOLD_MINUTES    = 60        # Time-stop: let winners develop (was 45)
TAKE_PROFIT_PCT     = 1.00      # Let winners run to +100% (was 0.30)
STOP_LOSS_PCT       = 0.20      # Cut losers fast at -20% (was 0.25)

# Position size as a fraction of equity, by conviction. "high" = the
# backtest-proven VWAP+ORB+spike trio (full intraday size); "relaxed" = a
# looser-confluence setup (sized DOWN, since its edge is unvalidated).
HFT_SIZE_PCT_HIGH    = 0.010    # 1.0% of equity
HFT_SIZE_PCT_RELAXED = 0.005    # 0.5% of equity

# DTE selection: 0-DTE first, fall back to 1-DTE, then widen out to
# MAX_FALLBACK_DTE for names without weekly options (e.g. PSX has only
# monthlies — on most days it has NO 0-2 DTE chain at all, which used to
# silently kill every setup on such names at contract selection).
# A 3-5 DTE option still scalps fine intraday: less gamma but also less
# theta bleed, and the 60-min time stop / EOD flatten keep it a day trade.
PREFERRED_DTE_MAX   = 1
PREFERRED_DTE_MIN   = 0
MAX_FALLBACK_DTE    = 5

# Order settings
USE_LIMIT           = True
LIMIT_BUFFER        = 0.05      # Cushion ABOVE the ask for a marketable entry limit


def _marketable_limit(ask: float, mid: float, buffer: float = LIMIT_BUFFER) -> float:
    """
    Buy-entry limit that actually FILLS on a fast 0-DTE mover.

    The old code priced at mid×(1+buffer). But the HFT selector allows spreads up
    to 30%, and for any spread wider than ~2×buffer that price sits BELOW the ask,
    so the limit rests unfilled and gets canceled (the day-trade "no fill" bug).
    Pricing off the ASK makes the limit marketable — it crosses the spread and
    fills at the ask (or better), with `buffer` as a small cushion so a tick-up
    between placement and execution still fills. It's a CAP, not the fill price.
    """
    base = ask if ask and ask > 0 else mid
    return round(base * (1 + buffer), 2)

# ─── Session timing (calendar-aware) ───────────────────────────────────────────
#
# All intraday cutoffs are OFFSETS FROM TODAY'S ACTUAL CLOSE (market_calendar),
# so a 13:00 half-day flattens at 12:15, not at a fixed 15:15 two hours after
# the options stopped trading. On a normal 16:00 close these reproduce the old
# clock times exactly (entries stop 15:00, flatten 15:15).
#
# The old loop treated "after 15:15" as "market closed" and `continue`d before
# reaching its flatten branch — a 0-DTE scalp with a 60-minute rule was held
# ~19 hours and closed down ~97% the next morning. Flatten and monitoring now
# run on their own branch whenever the session is open.

ENTRY_START_AFTER_OPEN_MIN        = 5     # 09:35 on a normal day
NEW_ENTRY_CUTOFF_BEFORE_CLOSE_MIN = 60    # 15:00 on a normal day
EOD_FLATTEN_BEFORE_CLOSE_MIN      = 45    # 15:15 on a normal day

# Positions are checked on their own clock, independent of scan duration.
MONITOR_INTERVAL_SEC = 15

# A setup is computed from the last completed bar; entering on it more than
# two bars later is trading on stale information.
SIGNAL_MAX_EXTRA_AGE_SEC = 2 * 5 * 60

# Kept for callers/tests that read the legacy constants.
MARKET_OPEN_H, MARKET_OPEN_M = 9, 35
CLOSE_SCAN_H, CLOSE_SCAN_M   = 15, 0
EOD_FLATTEN_H, EOD_FLATTEN_M = 15, 15

# State file for intraday position tracking
HFT_STATE_FILE      = "hft_positions.json"


def session_windows(now=None) -> dict | None:
    """
    Today's HFT windows, or None on a day the exchange is closed:
        {session, open, close, entry_start, entry_cutoff, flatten_at}
    """
    import market_calendar
    now = now or now_est()
    sess = market_calendar.current_session(now)
    if sess is None:
        return None
    return {
        "session": sess,
        "open": sess.open,
        "close": sess.close,
        "entry_start": sess.open + datetime.timedelta(minutes=ENTRY_START_AFTER_OPEN_MIN),
        "entry_cutoff": sess.close - datetime.timedelta(minutes=NEW_ENTRY_CUTOFF_BEFORE_CLOSE_MIN),
        "flatten_at": sess.close - datetime.timedelta(minutes=EOD_FLATTEN_BEFORE_CLOSE_MIN),
    }


def _broker_says_closed() -> bool:
    try:
        from tradier_client import market_open_now
        return market_open_now() is False
    except Exception:
        return False


# ─── Position State ────────────────────────────────────────────────────────────

# Single-leg book logic is shared across the 3 day/swing executors
# (see position_book.py); these wrappers bind it to this strategy's own file.
def _load_positions() -> list[dict]:
    return _pb.load(HFT_STATE_FILE)


def _save_positions(positions: list[dict]) -> None:
    _pb.save(HFT_STATE_FILE, positions)


def _add_position(position: dict) -> None:
    _pb.add(HFT_STATE_FILE, position)


def _remove_position(option_symbol: str) -> None:
    _pb.remove(HFT_STATE_FILE, option_symbol)


def _update_position(option_symbol: str, **fields) -> None:
    _pb.update(HFT_STATE_FILE, option_symbol, **fields)


def reconcile_hft_positions() -> int:
    """
    Verify each locally-tracked HFT position is still open at the broker.

    Any local position the broker no longer holds is journaled as
    closed_externally with an UNKNOWN exit price (it used to be journaled at
    the current mid, falling back to the entry price — a fabricated breakeven)
    and dropped from the local file.

    Returns the count of stale positions reconciled.
    """
    local = _load_positions()
    if not local:
        return 0

    # In MOCK_MODE the broker returns [] — don't nuke local state in that case.
    if MOCK_MODE:
        return 0

    try:
        # strict=True → a failed broker read raises instead of returning [],
        # so a transient outage can't make us journal every open position as
        # closed_externally and orphan it from exit management.
        broker_pos  = get_open_positions(strict=True)
    except Exception as e:
        log.warning("reconcile_hft_positions: could not query broker: %s", e)
        return 0

    n = 0
    for pos in local:
        held = sle._broker_qty(broker_pos, pos.get("option_symbol"))
        book = int(pos.get("quantity", 0) or 0)
        if held >= book:
            continue
        outcome = sle.CloseOutcome("closed_externally" if held <= 0 else "partial",
                                   remaining=max(0, held), external_qty=book - max(0, held))
        if held <= 0:
            _remove_position(pos["option_symbol"])
        else:
            _update_position(pos["option_symbol"], quantity=held)
        log.info("HFT position %s: broker holds %d of %d — %d closed outside the bot",
                 pos.get("option_symbol"), max(0, held), book, outcome.external_qty)
        sle.journal_outcome(pos, outcome, "closed_externally", "hft_intraday",
                            signals=_signals(pos), contract_label=_contract_label(pos), log=log)
        n += 1
    return n


def _signals(pos: dict) -> dict:
    return {"direction": pos.get("direction"), "option_type": pos.get("option_type"),
            "strike": pos.get("strike"), "dte": pos.get("dte")}


def _contract_label(pos: dict) -> str:
    opt = (pos.get("option_type", "") or "?")[0].upper()
    return f"${float(pos.get('strike', 0) or 0):.0f}{opt}"


# ─── Option Selection (0–1 DTE) ────────────────────────────────────────────────

def select_intraday_option(
    ticker: str,
    direction: str,
    budget: float,
) -> dict | None:
    """
    Pick the best contract matching the signal direction: 0-1 DTE preferred,
    widening to MAX_FALLBACK_DTE for names that only carry monthly options.

    direction: "bullish" → call, "bearish" → put.
    Returns best contract dict with _mid_price injected, or None.

    Liquidity gate: the cost of crossing the spread (buy at the ask, value at
    the bid) must fit inside half the stop. The old gate allowed spreads up to
    30% of the MIDPOINT against a nominal 20% stop: buying at 1.15 and marking
    at 0.85 is already −26% before any price move, so the stop was effectively
    triggered at entry.
    """
    exps = get_options_expirations(ticker)
    if not exps:
        return None

    stock_price = get_quote(ticker)
    if stock_price <= 0:
        return None

    today = today_est()    # ET — the date the broker thinks it is for expiry math
    valid_exps = []
    for exp in exps:
        exp_date = datetime.date.fromisoformat(exp)
        dte = (exp_date - today).days
        if PREFERRED_DTE_MIN <= dte <= PREFERRED_DTE_MAX:
            valid_exps.append((dte, exp))

    if not valid_exps:
        # No 0-1 DTE chain (name without weeklies) — widen out to the nearest
        # expiry within MAX_FALLBACK_DTE so the setup isn't silently dropped.
        for exp in exps:
            exp_date = datetime.date.fromisoformat(exp)
            dte = (exp_date - today).days
            if PREFERRED_DTE_MAX < dte <= MAX_FALLBACK_DTE:
                valid_exps.append((dte, exp))

    if not valid_exps:
        log.warning("No 0-%d DTE expirations for %s", MAX_FALLBACK_DTE, ticker)
        return None

    # Prefer nearest DTE
    valid_exps.sort(key=lambda x: x[0])
    option_type = "call" if direction == "bullish" else "put"
    max_cost = STOP_LOSS_PCT * sle.MAX_SPREAD_SHARE_OF_STOP

    for dte, exp in valid_exps:
        chain = get_options_chain(ticker, exp)
        if not chain:
            continue

        legs = [
            c for c in chain
            if c.get("option_type") == option_type
            and float(c.get("bid", 0) or 0) > 0
            and float(c.get("ask", 0) or 0) > 0
            # 0-DTE OI is often stale/low at open (settlement day); accept any
            # contract that has a live two-sided market (bid+ask already checked).
            # For 1-2 DTE keep a minimal floor so we're not trading phantom contracts.
            and (dte == 0 or int(c.get("open_interest", 0) or 0) >= 1)
        ]
        if not legs:
            continue

        # Prefer slightly OTM for more leverage
        if direction == "bullish":
            target = stock_price * 1.005
        else:
            target = stock_price * 0.995

        legs.sort(key=lambda c: abs(float(c.get("strike", 0)) - target))

        for contract in legs[:5]:
            bid = float(contract.get("bid", 0))
            ask = float(contract.get("ask", 0))
            if sle.entry_spread_cost_frac(bid, ask) > max_cost:
                continue
            mid = round((bid + ask) / 2, 2)
            contract["_mid_price"]   = mid
            contract["_expiration"]  = exp
            contract["_dte"]         = dte
            contract["_option_type"] = option_type
            return contract

    log.warning("No qualifying %s contract for %s (spread must be ≤ %.0f%% of the ask)",
                option_type, ticker, max_cost * 100)
    return None


# ─── Position Monitor ──────────────────────────────────────────────────────────

def monitor_hft_positions():
    """
    Check each tracked HFT position against exit rules:
    - Sticky exit (a close already decided keeps going until flat)
    - Time stop    (held > MAX_HOLD_MINUTES, currently 60m) — checked FIRST,
                   needs no quote
    - Take profit  (+TAKE_PROFIT_PCT) / stop loss (-STOP_LOSS_PCT) measured on
                   the BID — the price the position can actually be sold at —
                   not the midpoint
    """
    positions = _load_positions()
    if not positions:
        return

    now = now_est()    # tz-aware so it subtracts cleanly from tz-aware entry_time
    to_close = []
    to_scale = []      # (pos, qty) partial scale-outs
    dirty = False

    for pos in positions:
        option_symbol = pos["option_symbol"]
        if pos.get("pending_exit"):
            to_close.append((pos, pos["pending_exit"]))
            continue

        # Time stop — no quote needed. A missing entry_time is treated as
        # already expired (a position we can't age must not be held open-ended).
        try:
            hold_minutes = (now - parse_isodt(pos["entry_time"])).total_seconds() / 60
        except Exception:
            hold_minutes = float("inf")
        if hold_minutes >= MAX_HOLD_MINUTES:
            log.info("Time stop hit for %s (%.0fm held)", option_symbol, hold_minutes)
            to_close.append((pos, "time_stop"))
            continue

        # In MOCK_MODE we can't get live price — skip P&L check
        if MOCK_MODE:
            continue

        entry_price = float(pos.get("entry_price") or 0)
        underlying = pos.get("underlying", "")
        expiration = pos.get("expiration", "")
        if not underlying or not expiration or entry_price <= 0:
            continue

        chain = get_options_chain(underlying, expiration)
        current_contract = next(
            (c for c in chain if c.get("symbol") == option_symbol), None
        )
        pct_change = sle.liquidation_pnl_frac(current_contract, entry_price)
        if pct_change is None:
            log.warning("%s has no bid — stop can't be evaluated; time stop / flatten still apply",
                        option_symbol)
            continue
        bid = float(current_contract.get("bid", 0) or 0)
        ask = float(current_contract.get("ask", 0) or 0)
        pos["last_mark"] = round((bid + ask) / 2, 4) if ask > 0 else bid
        dirty = True

        # Trailing stop + scale-out, layered on top of the fixed TP/SL.
        peak = exit_manager.update_peak(pos, pct_change)

        scale_qty = exit_manager.scale_out_quantity(pos, pct_change, exit_manager.HFT_EXIT)
        if scale_qty > 0:
            log.info("Scale-out %s | +%.0f%% — banking %d of %d contracts",
                     option_symbol, pct_change * 100, scale_qty, pos["quantity"])
            to_scale.append((pos, scale_qty))
            continue

        if exit_manager.trailing_stop_hit(pct_change, peak, exit_manager.HFT_EXIT):
            log.info("Trailing stop %s | peak +%.0f%% -> now +%.0f%%",
                     option_symbol, peak * 100, pct_change * 100)
            to_close.append((pos, "trailing_stop"))
            continue

        if pct_change >= TAKE_PROFIT_PCT:
            log.info("TP hit %s | Entry $%.2f -> Bid $%.2f (+%.1f%%)",
                     option_symbol, entry_price, bid, pct_change * 100)
            to_close.append((pos, "take_profit"))

        elif pct_change <= -STOP_LOSS_PCT:
            log.info("SL hit %s | Entry $%.2f -> Bid $%.2f (%.1f%%)",
                     option_symbol, entry_price, bid, pct_change * 100)
            to_close.append((pos, "stop_loss"))

    # Persist marks / high-water marks before any close reloads the book.
    if dirty:
        _save_positions(positions)

    for pos, qty in to_scale:
        _close_position(pos, "scale_out", close_qty=qty)
    for pos, reason in to_close:
        _close_position(pos, reason)


def _close_position(pos: dict, reason: str, close_qty: int | None = None):
    """Sell-to-close a tracked HFT position — fully, or just `close_qty` contracts
    for a partial scale-out. Confirmed against the broker; see single_leg_exec."""
    log.info("Closing %s%s — reason: %s", pos["option_symbol"],
             f" x{close_qty} (scale-out)" if close_qty else "", reason)
    outcome = sle.close_position(
        HFT_STATE_FILE, pos, reason, "hft_intraday", close_qty=close_qty,
        place_fn=place_and_confirm, positions_fn=get_open_positions,
        orders_fn=get_open_orders, mock=MOCK_MODE, timeout=20.0, log=log,
    )
    if outcome.status in ("deferred", "waiting", "failed"):
        log.error("Close of %s not completed (%s: %s) — exit stays pending, retrying",
                  pos["option_symbol"], outcome.status, outcome.reason)
    pnl = sle.journal_outcome(pos, outcome, reason, "hft_intraday", signals=_signals(pos),
                              contract_label=_contract_label(pos), log=log)
    if outcome.filled_qty:
        log_trade({
            "strategy": "hft_intraday", "ticker": pos.get("underlying"), "approved": True,
            "action": "sell_to_close", "option_symbol": pos["option_symbol"],
            "exit_reason": reason, "entry_price": pos.get("entry_price"),
            "exit_price": outcome.exit_price, "quantity": outcome.filled_qty,
            "pnl_dollar": pnl, "remaining": outcome.remaining,
        })
    return outcome


def flatten_all_positions():
    """
    Force-close all HFT positions. Every position is marked with a sticky
    `eod_flatten` exit first, so a close that doesn't complete this pass is
    retried on every following pass until the broker shows it flat.
    """
    positions = _load_positions()
    if not positions:
        return
    log.info("EOD flatten — closing %d position(s)", len(positions))
    for pos in positions:
        if not pos.get("pending_exit"):
            _update_position(pos["option_symbol"], pending_exit="eod_flatten")
            pos["pending_exit"] = "eod_flatten"
        _close_position(pos, pos["pending_exit"])


# ─── Trade Entry ───────────────────────────────────────────────────────────────

def _signal_epoch(setup: dict) -> float | None:
    """Epoch seconds at which the setup's bar CLOSED (bar start + interval)."""
    ts = setup.get("timestamp")
    if not ts:
        return None
    try:
        start = parse_isodt(str(ts))
    except Exception:
        return None
    minutes = {"1m": 1, "2m": 2, "5m": 5, "15m": 15}.get(str(setup.get("interval", SCAN_INTERVAL)), 5)
    return (start + datetime.timedelta(minutes=minutes)).timestamp()


def execute_hft_trade(setup: dict) -> bool:
    """
    Open one intraday options position for a qualifying HFT setup.
    Returns True if a position was opened.
    """
    ticker    = setup["ticker"]
    direction = setup.get("direction", "bullish")
    score     = setup.get("setup_score", 0)

    if direction not in ("bullish", "bearish"):
        log.warning("%s — ambiguous direction '%s', skipping", ticker, direction)
        return False

    ok, why = data_quality.signal_age_ok(_signal_epoch(setup), SIGNAL_MAX_EXTRA_AGE_SEC)
    if not ok:
        log_decision(ticker=ticker, action=ACTION_REJECTED, strategy="hft_intraday",
                     reason=f"stale signal: {why}", score=score)
        return False

    log.info("Processing %s | %s | Score: %d", ticker, direction.upper(), score)

    risk = pre_trade_check(ticker, strategy="hft_intraday")
    if not risk["approved"]:
        log.warning("Blocked %s — %s", ticker, risk["reason"])
        log_trade({
            "strategy": "hft", "ticker": ticker, "approved": False,
            "reason": risk["reason"], "setup_score": score, "direction": direction,
            "equity": risk["equity"], "daily_pnl": risk["daily_pnl"],
        })
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="hft_intraday",
            reason=f"risk: {risk['reason']}", score=score,
            extras={"direction": direction, "signals": setup.get("active_signals", []),
                    "daily_pnl": risk.get("daily_pnl")},
        )
        return False

    # Size by conviction. The account-level risk budget from pre_trade_check
    # (drawdown / bear / red-day multipliers, allocation) is a CEILING: the
    # conviction fraction never sizes above it.
    conviction = setup.get("conviction", "relaxed")
    size_pct = HFT_SIZE_PCT_HIGH if conviction == "high" else HFT_SIZE_PCT_RELAXED
    budget = min(risk["equity"] * size_pct, risk["budget"])
    log.info("Sizing %s at %.1f%% (%s conviction), capped by risk budget -> $%.0f",
             ticker, size_pct * 100, conviction, budget)

    contract = select_intraday_option(ticker, direction, budget)
    if not contract:
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="hft_intraday",
            reason=f"no qualifying 0-{MAX_FALLBACK_DTE} DTE {direction} contract "
                   f"(liquidity/spread/OI gates)", score=score,
            extras={"direction": direction, "conviction": conviction,
                    "budget": round(budget, 2)},
        )
        return False

    mid_price     = contract["_mid_price"]
    option_symbol = contract.get("symbol", "")
    expiration    = contract["_expiration"]
    dte           = contract["_dte"]
    strike        = float(contract.get("strike", 0))
    opt_type      = contract["_option_type"]

    ask_price   = float(contract.get("ask", 0) or 0)
    limit_price = _marketable_limit(ask_price, mid_price) if USE_LIMIT else None
    order_type  = "limit" if USE_LIMIT else "market"
    # Size on what the order can actually cost (the limit), not the midpoint.
    quantity = size_contracts(budget, limit_price or ask_price or mid_price, risk["equity"],
                              strategy="hft_intraday", contract=contract)
    if quantity <= 0:
        log.warning("Budget $%.0f < cost of 1 contract ($%.0f)", budget, (limit_price or mid_price) * 100)
        log_trade({"strategy": "hft", "ticker": ticker, "approved": False,
                   "reason": "budget_too_small", "setup_score": score,
                   "budget": budget, "entry_price": mid_price})
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="hft_intraday",
            reason=f"budget ${budget:.0f} ({conviction} sizing) < cost "
                   f"${(limit_price or mid_price) * 100:.0f} per contract", score=score,
            extras={"direction": direction, "conviction": conviction,
                    "option_symbol": option_symbol, "mid_price": mid_price},
        )
        return False

    log.info(
        "Placing %s | %s $%.0f%s %s (%dDTE) | x%d @ $%s",
        order_type, ticker, strike, opt_type[0].upper(), expiration, dte,
        quantity, limit_price if limit_price else "mkt"
    )

    def _book(fill, fresh):
        _add_position({
            "option_symbol": option_symbol,
            "underlying":    ticker,
            "expiration":    expiration,
            "strike":        strike,
            "option_type":   opt_type,
            "direction":     direction,
            "entry_price":   (float(fill.avg_fill_price)
                              if fill.price_source == "broker" and fill.avg_fill_price > 0 else None),
            "entry_price_source": fill.price_source,
            "quantity":      int(fill.filled_qty),
            # ET-anchored, tz-aware so monitor_hft_positions can subtract directly.
            "entry_time":    now_est().isoformat(),
            "setup_score":   score,
            "dte":           dte,
            "order_id":      fill.order_id,
            "provenance":    {**data_quality.label(),
                              "entry_quote_age_sec": data_quality.quote_age_seconds(fresh)},
        })

    fill, why = sle.guarded_entry(
        ticker=ticker, strategy="hft_intraday", contract=contract, quantity=quantity,
        limit_price=limit_price, order_type=order_type, stop_loss_pct=STOP_LOSS_PCT,
        place_fn=place_and_confirm, chain_fn=get_options_chain, book_fn=_book,
        timeout=20.0, log=log,
    )

    if fill is None or not fill.ok or fill.filled_qty <= 0:
        status = fill.status if fill is not None else "not_submitted"
        log.error("Order did NOT fill for %s: %s", ticker, why)
        log_trade({"strategy": "hft", "ticker": ticker, "approved": False,
                   "reason": f"order_not_filled ({status}): {why}",
                   "option_symbol": option_symbol, "setup_score": score})
        log_decision(
            ticker=ticker, action=ACTION_REJECTED, strategy="hft_intraday",
            reason=f"order not filled ({status}): {why}", score=score,
            extras={"direction": direction, "option_symbol": option_symbol,
                    "limit_price": limit_price},
        )
        return False

    fill_price = float(fill.avg_fill_price or 0)
    filled_qty = int(fill.filled_qty)
    if fill.partially_filled:
        log.warning("Partial fill on %s: %d/%d contracts", ticker, filled_qty, quantity)

    record_trade(ticker)
    log.info(
        "Trade OPEN | %s $%.0f%s | x%d @ $%.2f | DTE: %d",
        ticker, strike, opt_type[0].upper(), filled_qty, fill_price, dte
    )

    # Full audit entry: WHY this trade happened (signals, conviction, sizing).
    log_decision(
        ticker=ticker, action=ACTION_TRADED, strategy="hft_intraday",
        reason=f"score {score} ≥ {MIN_SETUP_SCORE}, {conviction} conviction "
               f"{direction}, filled {filled_qty} @ ${fill_price:.2f}",
        score=score,
        extras={
            "direction":     direction,
            "conviction":    conviction,
            "signals":       setup.get("active_signals", []),
            "signal_details": setup.get("signal_details", {}),
            "option_symbol": option_symbol,
            "strike":        strike,
            "expiration":    expiration,
            "dte":           dte,
            "quantity":      filled_qty,
            "entry_price":   round(fill_price, 4),
            "entry_price_source": fill.price_source,
            "cost":          round(filled_qty * fill_price * 100, 2),
            "size_pct":      size_pct,
            "order_id":      fill.order_id,
            **data_quality.label(),
        },
        force=True,   # never collapse a real fill out of the audit log
    )

    # Push a fill notification (Telegram / email / Discord).
    try:
        from event_notifier import notify_trade_filled
        notify_trade_filled(
            strategy = "hft_intraday",
            ticker   = ticker,
            contract = f"${strike:.0f}{opt_type[0].upper()} {expiration} ({dte}DTE)",
            qty      = filled_qty,
            price    = fill_price,
            cost     = round(filled_qty * fill_price * 100, 2),
        )
    except Exception as e:
        log.warning("notify_trade_filled failed: %s", e)
    log_trade({
        "strategy":      "hft",
        "ticker":        ticker,
        "approved":      True,
        "reason":        "all_checks_passed",
        "setup_score":   score,
        "direction":     direction,
        "option_symbol": option_symbol,
        "strike":        strike,
        "expiration":    expiration,
        "dte":           dte,
        "entry_price":   fill_price,
        "quantity":      filled_qty,
        "order_type":    order_type,
        "limit_price":   limit_price,
        "order_id":      fill.order_id,
        "cost_estimate": round(filled_qty * fill_price * 100, 2),
        "equity":        risk["equity"],
        "budget":        budget,
        "daily_pnl":     risk["daily_pnl"],
        "signals":       setup.get("active_signals", []),
    })
    return True


# ─── Market Hours Helpers ──────────────────────────────────────────────────────

def _is_market_open(now=None) -> bool:
    """Is today's regular session open right now (calendar + broker clock)?"""
    now = now or now_est()
    w = session_windows(now)
    if w is None or not (w["open"] <= now <= w["close"]):
        return False
    try:
        from tradier_client import market_open_now
        return market_open_now() is not False
    except Exception:
        return True


def _is_new_trade_allowed(now=None) -> bool:
    now = now or now_est()
    w = session_windows(now)
    return bool(w) and w["entry_start"] <= now <= w["entry_cutoff"]


def _is_eod_flatten_time(now=None) -> bool:
    """From the flatten time until the close (inclusive)."""
    now = now or now_est()
    w = session_windows(now)
    return bool(w) and w["flatten_at"] <= now <= w["close"]


# ─── Main Loop ─────────────────────────────────────────────────────────────────

_overnight_alerted: set = set()


def _alert_carried_positions(now) -> None:
    """Positions still open outside the session can't be traded until the next
    open. Mark them for an immediate sticky exit and alert once per day."""
    positions = _load_positions()
    if not positions:
        return
    for p in positions:
        if not p.get("pending_exit"):
            _update_position(p["option_symbol"], pending_exit="overnight_carry")
    key = now.date().isoformat()
    if key in _overnight_alerted:
        return
    _overnight_alerted.add(key)
    log.error("%d HFT position(s) are open outside the session — they will be closed at "
              "the next open: %s", len(positions), [p["option_symbol"] for p in positions])
    try:
        from event_notifier import _dispatch
        _dispatch(subject="Intraday positions held outside the session",
                  lines=[f"{p['option_symbol']} x{p.get('quantity')}" for p in positions],
                  severity="warning")
    except Exception:
        pass


def _monitor_if_open():
    try:
        orphan_reconciler.maybe_reconcile()
    except Exception as e:
        log.warning("orphan reconcile failed (non-fatal): %s", e)
    now = now_est()
    w = session_windows(now)
    if w is None or not (w["open"] <= now <= w["close"]) or _broker_says_closed():
        return
    if now >= w["flatten_at"]:
        flatten_all_positions()
    else:
        monitor_hft_positions()


def run_cycle(now=None, scheduler: MonitorScheduler | None = None) -> str:
    """
    One pass of the HFT loop. Returns what it did:
      "closed"       — exchange closed today, or outside today's session
      "flatten"      — inside the flatten window: close everything (sticky)
      "monitor_only" — session open but outside the entry window
      "scanned"      — monitored, then scanned and (maybe) entered

    Exit management never depends on the entry window or on scan duration:
    the flatten branch is checked before anything else, and the monitor
    scheduler ticks between tickers while scanning.
    """
    now = now or now_est()
    w = session_windows(now)
    if w is None or not (w["open"] <= now <= w["close"]) or _broker_says_closed():
        _alert_carried_positions(now)
        return "closed"

    if now >= w["flatten_at"]:
        beat("hft_executor", status="eod_flatten")
        flatten_all_positions()
        return "flatten"

    if scheduler is not None:
        scheduler.run_now()
    else:
        monitor_hft_positions()

    if not (w["entry_start"] <= now <= w["entry_cutoff"]):
        return "monitor_only"

    beat("hft_executor", status="scanning")
    setups = run_hft_scan(
        csv_path=scan_csv(),
        interval=SCAN_INTERVAL,
        min_score=MIN_SETUP_SCORE,
        universe_limit=SCAN_UNIVERSE_LIMIT,
        rotation_key="hft",
        progress_cb=scheduler.tick if scheduler is not None else None,
    )

    # Surface day-trade candidates beyond this process: merge them into the
    # shared scanner-setups list (dashboard Overview card, tagged
    # trade_style="day") and alert subscribers (deduped per ticker per day).
    # Neither may ever block trading.
    if setups:
        try:
            from dashboard_state import _persist_or_restore_setups
            _persist_or_restore_setups(setups)
        except Exception as e:
            log.warning("could not persist day setups for dashboard: %s", e)
        try:
            from event_notifier import notify_trade_setups
            notify_trade_setups(setups, style="day", strategy="hft_intraday")
        except Exception as e:
            log.warning("setup alert failed (non-fatal): %s", e)

    trades_placed = 0
    for setup in setups:
        if trades_placed >= MAX_TRADES_PER_SCAN:
            break
        # The scan may have taken minutes: re-check the window per entry.
        if not _is_new_trade_allowed():
            log.info("Entry window closed during the scan — remaining setups skipped")
            break
        if execute_hft_trade(setup):
            trades_placed += 1
        if scheduler is not None:
            scheduler.tick()

    log.info("Cycle done | New trades: %d | Open positions: %d",
             trades_placed, len(_load_positions()))
    return "scanned"


def run():
    log.info("=" * 50)
    log.info("HFT INTRADAY BOT — Strategy 3 — STARTING")
    if MOCK_MODE:
        log.warning("MOCK_MODE — no real orders will be placed")
    log.info("TP: +%.0f%%  SL: -%.0f%%  Time stop: %dm | data: %s",
             TAKE_PROFIT_PCT * 100, STOP_LOSS_PCT * 100, MAX_HOLD_MINUTES,
             data_quality.DATA_PROVENANCE)
    log.info("=" * 50)

    # Resolve any in-flight orders from a prior crash before reconciling state,
    # and book entry fills that completed while this process was down.
    try:
        recovered = recover_pending_orders()
        n = sle.book_recovered_fills(recovered, "hft_intraday", HFT_STATE_FILE, log=log)
        if n:
            log.warning("Booked %d HFT fill(s) recovered from the previous session", n)
    except StateCorruption as e:
        # Must precede the catch-all: an unreadable pending ledger means we
        # cannot know what is in flight at the broker.
        abort_on_corruption(e, "hft_executor")
    except Exception as e:
        log.warning("Pending-order recovery failed (non-fatal): %s", e)

    # Drop any HFT positions that were closed at the broker while we were down,
    # so we don't keep monitoring phantom positions.
    try:
        n = reconcile_hft_positions()
        if n:
            log.info("Reconciled %d stale HFT position(s) against broker", n)
    except Exception as e:
        log.warning("HFT position reconciliation failed (non-fatal): %s", e)

    try:
        log.info("Orphan reconciliation: %s", orphan_reconciler.reconcile_cycle())
    except Exception as e:
        log.warning("Orphan reconciliation failed (non-fatal): %s", e)

    # Reconcile P&L and halt flag from broker in case of a prior crash today.
    reconcile_from_broker()

    scheduler = MonitorScheduler(_monitor_if_open, MONITOR_INTERVAL_SEC,
                                 name="hft_monitor", logger=log)
    while True:
        try:
            result = run_cycle(scheduler=scheduler)
            beat("hft_executor", status="idle" if result == "closed" else result)
            # Between cycles the scheduler keeps managing positions.
            scheduler.sleep(60 if result == "closed" else SCAN_INTERVAL_SEC)
        except KeyboardInterrupt:
            log.info("Stopped by user.")
            break
        except Exception as e:
            log.exception("Error in main loop: %s — retrying in 30s", e)
            time.sleep(30)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="HFT Intraday Executor — Strategy 3")
    parser.add_argument("--flatten", action="store_true",
                        help="Immediately flatten all open HFT positions and exit")
    parser.add_argument("--show-positions", action="store_true",
                        help="Print current tracked HFT positions and exit")
    args = parser.parse_args()

    if args.flatten:
        flatten_all_positions()
    elif args.show_positions:
        positions = _load_positions()
        if not positions:
            print("No open HFT positions tracked.")
        else:
            print(f"\n{len(positions)} open HFT position(s):\n")
            for p in positions:
                held = (now_est() - parse_isodt(p["entry_time"])).total_seconds() / 60
                print(
                    f"  {p['option_symbol']} | {p['direction']} | "
                    f"Entry: ${p['entry_price']:.2f} | "
                    f"x{p['quantity']} | Held: {held:.0f}m"
                )
    else:
        run()
