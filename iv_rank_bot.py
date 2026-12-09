"""
iv_rank_bot.py  -  Strategy 2: IV Rank Scanner & Executor

IV Rank measures where current Implied Volatility sits relative to its
own 52-week range:

    IV Rank = (IV_current - IV_52w_low) / (IV_52w_high - IV_52w_low) * 100

Interpretation:
    IVR >= 75  ->  IV is elevated  ->  SELL premium (credit spreads / iron condors)
    IVR <= 25  ->  IV is depressed ->  BUY premium (long straddles / pre-event)
    25-74      ->  neutral         ->  skip unless another catalyst present

WHAT THIS ACTUALLY MEASURES (read before trusting the name)
Tradier doesn't expose a historical IV series, so the traded signal is NOT a
true IV rank. It is `iv_vs_hv_range`: the current ATM IMPLIED vol positioned
within the trailing 52-week range of 30-day REALIZED vol (HV30). That is an
implied-vs-realized comparison. A true IV rank (current IV within the range of
the bot's own accumulated IV readings) is computed alongside and reported as
`iv_rank` once enough same-source history exists (see IV_SIGNAL_MODE).

Implied vol comes from the chain's greeks, else from a Black-Scholes inversion
of the ATM option's own quote (labelled model_bs_from_mid). It is never
replaced by realized vol — a ticker with no implied vol gets no signal.

For each ticker we:
    1. Download 1 year of daily prices via yfinance
    2. Compute a rolling 30-day HV from log-returns
    3. Pull the current ATM IV (nearest expiry in the target DTE window)
    4. Position it within the HV30 52-week range; compute true IV rank if possible
    5. Score and rank candidates

Run as a standalone scanner:
    python iv_rank_bot.py

Or import and call:
    from iv_rank_bot import run_iv_rank_scan, execute_iv_rank_trade
"""

import math
import datetime
import uuid

import numpy as np
import pandas as pd
import yfinance as yf

from universe import load_universe
from market_filter import filter_universe
from tradier_client import (
    get_options_expirations, get_options_chain, get_quote,
    get_open_positions, get_open_orders, working_order_symbols, get_option_mid, MOCK_MODE,
)
from order_manager import (
    place_and_confirm, place_multileg_and_confirm, lookup_multileg,
    recover_pending_orders, make_order_tag,
)
from risk_manager import (
    pre_trade_check,
    record_trade,
    reconcile_from_broker,
    cap_contracts_by_max_loss,
    max_trade_loss_dollars,
)
from trade_journal import record_closed_trade
from state_io import (file_lock, atomic_write_json, read_json,
                      StateCorruption, abort_on_corruption)
from utils import now_est, today_est, is_market_session_open
from heartbeat import beat
from monitor_scheduler import MonitorScheduler


# --- Strategy Config -----------------------------------------------------------

IVR_SELL_THRESHOLD  = 75    # IVR >= this -> sell premium candidate
IVR_BUY_THRESHOLD   = 25    # IVR <= this -> buy premium candidate
TARGET_DTE_MIN      = 20    # Minimum DTE for credit spread legs
TARGET_DTE_MAX      = 45    # Maximum DTE for credit spread legs
MIN_ATM_IV          = 0.20  # Skip if ATM IV < 20% (too cheap to sell)
MAX_ATM_IV          = 2.00  # Skip if ATM IV > 200% (meme stock / untradeable)
MIN_OI_PER_LEG      = 100   # Minimum open interest per contract leg
MAX_SPREAD_PCT      = 0.15  # Max bid/ask spread as % of mid
UNIVERSE_LIMIT      = 100   # Symbols per scan cycle
MIN_SETUP_SCORE     = 50    # Minimum score to execute
SCAN_INTERVAL_SEC   = 300   # Re-scan every 5 minutes


# --- Exit Config ---------------------------------------------------------------
# Credit spreads and long straddles need DIFFERENT exit rules than long calls.
# A credit spread is profitable when you can BUY IT BACK for less than the credit
# you received; a long straddle profits on a big move in either direction.

IVR_POSITIONS_FILE  = "iv_rank_positions.json"

# Credit spread (bull put): manage by % of the credit received.
SPREAD_TP_PCT       = 0.50   # Close after capturing 50% of the credit (buy back at 50% of entry credit)
# Stop when the spread costs SPREAD_SL_MULT x the credit to close.
#   1.5x  → we bail at a loss of 0.5x the credit (spread mid = 1.5x credit).
# This used to be 2.0x (bail at -1.0x credit). The problem: this is a SOFT stop —
# it only acts when the monitor loop next samples the spread mid, so a fast/gap
# move blows straight through it. A COHR bull-put once triggered at a sampled
# 6.05 but did not FILL until 9.70 (near the $10 max width) — the wider the gap
# between the stop level and max loss, the more room a gap has to run. Tightening
# to 1.5x shrinks that gap so a soft stop leaks less before it acts, and pairs
# with the per-trade max-loss size cap (risk_manager.MAX_TRADE_LOSS_PCT) that
# bounds the damage even on a full gap to max loss. NOTE: the fully robust fix is
# a RESTING stop order at the broker (an OTOCO/stop on the spread) so the exit
# is queued rather than polled; this tighter soft stop is the interim guard.
SPREAD_SL_MULT      = 1.5

# Long straddle: manage by % move on the debit paid.
STRADDLE_TP_PCT     = 0.50   # Close at +50% on the debit
STRADDLE_SL_PCT     = 0.50   # Close at -50% on the debit

# Both: never carry into the gamma/assignment danger zone near expiry.
IVR_MIN_DTE_EXIT    = 7      # Force-close any IV-rank position with <= this many DTE

# Sell-premium structure preference. An iron condor (sell an OTM put spread AND
# an OTM call spread) is delta-neutral and collects premium from both sides, so
# it's preferred over a one-sided bull-put spread when both wings are available.
# Falls back to a one-sided vertical automatically if the condor can't be built —
# and the FALLBACK DIRECTION is market-aware: a bull-put spread is a bullish
# position (it loses exactly on red days), so when the market is weak
# (market_regime.is_market_weak: bear regime OR SPY red intraday) the fallback
# is a BEAR-CALL spread above the market instead. If the bear-call can't be
# built on a weak day, we place NOTHING rather than the bullish bull-put.
PREFER_IRON_CONDOR  = True

# Bear-call credit spread (the bearish half of the condor, stand-alone).
# GO-LIVE GATE: stays False until backtest_iv_rank_directional.py validates the
# bear-call side on two independent samples (repo rule — see ARCHITECTURE §1).
# While False, a weak-market fallback simply skips rather than trade bullish.
# NOTE: the earlier rejected bear-call experiment (backtest_bear_call.py) tested
# this structure on the PEAD down-gap drift signal; this one rides the validated
# IV-rank premium-selling entry instead — a different edge, revalidated on its own.
ENABLE_BEAR_CALL      = False
BC_SHORT_DELTA_TARGET = 0.30          # pick the call nearest this |delta|...
BC_SHORT_DELTA_BAND   = (0.20, 0.35)  # ...within this band (≈65–80% POP short strike)
BC_SHORT_OTM_FALLBACK = 1.05          # no greeks on the chain → short ~5% OTM
BC_LONG_OTM           = 1.10          # protective long call ~10% OTM (defines risk)
BC_MIN_CREDIT_FRAC    = 0.20          # require credit ≥ 20% of width, else skip

# Bull-put credit-to-width floor. The bull-put is the account's DEFAULT premium
# seller (it fires in the healthy market that is the common case), so its risk/
# reward drives most of the strategy's P&L. Historically this path had NO
# credit/width floor at all — it would sell a spread no matter how thin the
# credit, i.e. risking (width - credit) to make a sliver. Requiring credit ≥ 1/3
# of width caps the worst-case risk:reward near 2:1 (risk ≈ 0.67x width to make
# ≈ 0.33x width) instead of the 2.5:1+ that a thin credit implies. The COHR
# bull-put that halted the day collected only 2.80 on a 10-wide spread (28% of
# width — risking 7.20 to make 2.80, ~2.6:1) and would be REJECTED by this floor.
# Deliberately stricter than the bear-call's 20%: the bear-call is a rarely-used,
# separately-gated red-day mirror, whereas the bull-put trades constantly and was
# the demonstrated bleed.
BULL_PUT_MIN_CREDIT_FRAC = 0.33       # require credit ≥ 1/3 of width, else skip

# Entry-leg limit price buffer. Legs used to be priced EXACTLY at mid, and in
# practice those orders sat unfilled for the whole 30s window and got cancelled
# (Jun 10 2026: five entry attempts in one session, zero fills). Crossing a few
# percent toward the far side of the spread trades a small amount of edge for
# actually getting filled: buys at mid*(1+x), sells at mid*(1-x).
LEG_FILL_BUFFER     = 0.04


# --- Position Book -------------------------------------------------------------
# IV-rank positions are multi-leg, so they can't live in open_positions.json
# (which is keyed by a single option symbol and exit-managed as a long call).
# We keep our own list-of-positions book, like the HFT strategy does.

def _load_iv_positions() -> list[dict]:
    data = read_json(IVR_POSITIONS_FILE, [])
    return data if isinstance(data, list) else []


def _save_iv_positions(positions: list[dict]) -> None:
    atomic_write_json(IVR_POSITIONS_FILE, positions)


def _add_iv_position(pos: dict) -> None:
    with file_lock(IVR_POSITIONS_FILE):
        positions = _load_iv_positions()
        positions.append(pos)
        _save_iv_positions(positions)
    print(f"[IVRank] Recorded position {pos['id']} | {pos['ticker']} {pos['strategy']} x{pos['quantity']}")


def _remove_iv_position(pos_id: str) -> None:
    with file_lock(IVR_POSITIONS_FILE):
        positions = [p for p in _load_iv_positions() if p.get("id") != pos_id]
        _save_iv_positions(positions)


# Live mid price for one option leg — shared with the other strategies.
_leg_mid = get_option_mid


def _dte_for(expiration: str) -> int:
    try:
        exp = datetime.datetime.strptime(expiration, "%Y-%m-%d").date()
        return (exp - now_est().date()).days
    except Exception:
        return 999


# --- HV / IV Rank Calculation --------------------------------------------------

def _download_prices(ticker: str, period: str = "1y") -> pd.Series:
    """Return daily close prices as a float Series."""
    df = yf.download(
        tickers=ticker,
        interval="1d",
        period=period,
        auto_adjust=True,
        progress=False,
        threads=False,
    )
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = [c[0] for c in df.columns]
    close = df.get("Close", pd.Series(dtype=float)).dropna().astype(float)
    return close


def compute_hv30(close: pd.Series) -> pd.Series:
    """
    Rolling 30-day Historical Volatility (annualised) from log-returns.
    Returns a Series of the same length as close (NaN for first 30 rows).
    """
    log_ret = np.log(close / close.shift(1))
    hv = log_ret.rolling(30).std() * math.sqrt(252)
    return hv


def _bs_price(S: float, K: float, T: float, sigma: float, is_call: bool) -> float:
    if T <= 0 or sigma <= 0:
        return max(0.0, (S - K) if is_call else (K - S))
    d1 = (math.log(S / K) + 0.5 * sigma ** 2 * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    n = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))  # noqa: E731
    return S * n(d1) - K * n(d2) if is_call else K * n(-d2) - S * n(-d1)


def implied_vol_from_price(price: float, S: float, K: float, T: float,
                           is_call: bool = True) -> float | None:
    """
    Black-Scholes implied volatility (r = 0, no dividends) by bisection.
    None when the price is outside the no-arbitrage bounds or inputs are bad.
    This IS implied volatility — backed out of an option price — not a
    realized-volatility stand-in; its provenance says it is model-derived.
    """
    if price <= 0 or S <= 0 or K <= 0 or T <= 0:
        return None
    intrinsic = max(0.0, (S - K) if is_call else (K - S))
    upper = S if is_call else K
    if not (intrinsic < price < upper):
        return None
    lo, hi = 1e-4, 5.0
    for _ in range(100):
        mid = (lo + hi) / 2
        if _bs_price(S, K, T, mid, is_call) > price:
            hi = mid
        else:
            lo = mid
        if hi - lo < 1e-6:
            break
    return (lo + hi) / 2


def get_atm_iv(ticker: str) -> dict | None:
    """
    ATM implied vol from the nearest expiry within the TARGET_DTE range, with
    provenance:
        {"iv", "source", "expiration", "strike", "data_quality", "quote_age_sec"}

    source = "broker_chain_mid_iv"   — the chain's greeks (ORATS via Tradier)
           | "model_bs_from_mid"     — Black-Scholes inversion of the ATM call's
                                       own bid/ask midpoint (sandbox chains often
                                       carry no greeks)
    Returns None when neither is available. It never falls back to realized
    volatility.
    """
    from data_quality import assess_quote
    exps = get_options_expirations(ticker)
    if not exps:
        return None

    stock_price = get_quote(ticker)
    if stock_price <= 0:
        return None

    today = today_est()    # ET — DTE math should rollover with the market
    target_exp, target_dte = None, None
    for exp in exps:
        dte = (datetime.date.fromisoformat(exp) - today).days
        if TARGET_DTE_MIN <= dte <= TARGET_DTE_MAX:
            target_exp, target_dte = exp, dte
            break
    if not target_exp:
        return None

    chain = get_options_chain(ticker, target_exp)
    calls = [c for c in chain or [] if c.get("option_type") == "call"]
    if not calls:
        return None
    atm = min(calls, key=lambda c: abs(float(c.get("strike", 0)) - stock_price))
    q = assess_quote(atm, "exit")            # label only; the value is still reported
    base = {"expiration": target_exp, "strike": float(atm.get("strike", 0)),
            "data_quality": q["data_quality"], "quote_age_sec": q["age_sec"]}

    greeks = atm.get("greeks") or {}
    try:
        iv = float(greeks.get("mid_iv") or greeks.get("smv_vol") or 0)
    except (TypeError, ValueError):
        iv = 0.0
    if iv > 0:
        return {**base, "iv": iv, "source": "broker_chain_mid_iv"}

    bid = float(atm.get("bid", 0) or 0)
    ask = float(atm.get("ask", 0) or 0)
    if bid > 0 and ask > bid:
        model = implied_vol_from_price((bid + ask) / 2, stock_price, float(atm.get("strike", 0)),
                                       target_dte / 365.0, is_call=True)
        if model:
            return {**base, "iv": model, "source": "model_bs_from_mid"}
    return None


# The metric the IV-rank strategy trades on. Named for what it is:
#   "iv_vs_hv_range" — current ATM IMPLIED vol positioned within the trailing
#                      52-week range of 30-day REALIZED vol, 0–100. This is what
#                      the bot has always traded under the label "IV Rank"; it is
#                      an implied-vs-realized comparison, NOT an IV rank.
#   "true_iv_rank"   — current IV within the trailing range of the bot's own
#                      accumulated daily IV readings (same source only). Needs
#                      TRUE_IV_RANK_MIN_READINGS readings spanning at least
#                      TRUE_IV_RANK_MIN_SPAN_DAYS; unavailable until then.
# Switching modes changes which trades are taken and has not been backtested
# (the saved backtest uses realized vol for BOTH sides) — it is a research
# decision, not a bug fix, so the default preserves the traded behaviour.
IV_SIGNAL_MODE = "iv_vs_hv_range"
TRUE_IV_RANK_MIN_READINGS = 200
TRUE_IV_RANK_MIN_SPAN_DAYS = 300


def _true_iv_rank(ticker: str, iv: float, source: str) -> tuple[float | None, str]:
    """(rank, status) from accumulated same-source IV history."""
    try:
        from iv_provider import _load_history, record_iv
        record_iv(ticker, iv, source=source)
        rows = [r for r in _load_history().get(ticker, [])
                if isinstance(r, dict) and r.get("source", "broker_chain_mid_iv") == source]
    except Exception as e:
        return None, f"iv history unavailable ({e})"
    vals = [float(r["iv"]) for r in rows if r.get("iv")]
    if len(vals) < TRUE_IV_RANK_MIN_READINGS:
        return None, f"insufficient IV history ({len(vals)}/{TRUE_IV_RANK_MIN_READINGS} readings)"
    try:
        span = (datetime.date.fromisoformat(rows[-1]["date"])
                - datetime.date.fromisoformat(rows[0]["date"])).days
    except (KeyError, ValueError):
        span = 0
    if span < TRUE_IV_RANK_MIN_SPAN_DAYS:
        return None, f"IV history spans only {span} days (need {TRUE_IV_RANK_MIN_SPAN_DAYS})"
    lo, hi = min(vals), max(vals)
    if hi <= lo:
        return None, "flat IV history"
    return round(max(0.0, min(100.0, (iv - lo) / (hi - lo) * 100)), 1), "ok"


def compute_iv_rank(ticker: str) -> dict:
    """
    Volatility metrics for one ticker, each with its provenance:

        atm_iv            current ATM implied vol (None if unavailable)
        iv_source         broker_chain_mid_iv | model_bs_from_mid | None
        iv_rank           TRUE IV rank from accumulated IV history, or None
        iv_rank_status    why it is None, if it is
        iv_vs_hv_range    implied vol within the 52w range of realized HV30 (0–100)
        iv_hv_ratio       atm_iv / hv30_current
        signal_metric     IV_SIGNAL_MODE; signal_value its value
        signal            sell_premium | buy_premium | neutral

    When implied vol is unavailable the result is an error, not a realized-
    volatility substitute presented as IV (which the old code did silently).
    """
    empty = {
        "ticker": ticker, "iv_rank": None, "iv_rank_status": None, "atm_iv": None,
        "iv_source": None, "iv_vs_hv_range": None, "iv_hv_ratio": None,
        "hv30_current": None, "hv30_52w_low": None, "hv30_52w_high": None,
        "signal_metric": IV_SIGNAL_MODE, "signal_value": None,
        "signal": "neutral", "error": None,
    }

    # 1. Download price history
    close = _download_prices(ticker)
    if len(close) < 60:
        return {**empty, "error": "insufficient price history"}

    # 2. Rolling HV30
    hv = compute_hv30(close).dropna()
    if hv.empty:
        return {**empty, "error": "could not compute HV30"}

    hv_52w = hv.tail(252)
    hv_low  = float(hv_52w.min())
    hv_high = float(hv_52w.max())
    hv_now  = float(hv.iloc[-1])
    hv_fields = {"hv30_current": round(hv_now, 4), "hv30_52w_low": round(hv_low, 4),
                 "hv30_52w_high": round(hv_high, 4)}

    # 3. ATM implied vol — broker greeks, else model-inverted from the quote.
    iv_info = get_atm_iv(ticker)
    if not iv_info:
        return {**empty, **hv_fields,
                "error": "implied volatility unavailable (no greeks and no usable ATM quote)"}
    atm_iv = float(iv_info["iv"])

    # Sanity bounds
    if atm_iv < MIN_ATM_IV or atm_iv > MAX_ATM_IV:
        return {**empty, **hv_fields, "atm_iv": round(atm_iv, 4), "iv_source": iv_info["source"],
                "error": f"ATM IV={atm_iv:.1%} outside tradeable range"}

    # 4a. Implied vs realized-range position (the metric the strategy trades).
    hv_range = hv_high - hv_low
    iv_vs_hv_range = 50.0 if hv_range < 0.01 else max(0.0, min(100.0, (atm_iv - hv_low) / hv_range * 100))
    # 4b. True IV rank, only from enough same-source IV history.
    true_rank, rank_status = _true_iv_rank(ticker, atm_iv, iv_info["source"])

    value = iv_vs_hv_range if IV_SIGNAL_MODE == "iv_vs_hv_range" else true_rank

    # 5. Signal
    if value is None:
        signal = "neutral"
    elif value >= IVR_SELL_THRESHOLD:
        signal = "sell_premium"
    elif value <= IVR_BUY_THRESHOLD:
        signal = "buy_premium"
    else:
        signal = "neutral"

    print(
        f"[IVRank] {ticker} | {IV_SIGNAL_MODE}: "
        f"{'n/a' if value is None else f'{value:.1f}'} | ATM IV: {atm_iv:.1%} "
        f"({iv_info['source']}, {iv_info['data_quality']}) | HV30: {hv_now:.1%} | "
        f"52W HV [{hv_low:.1%}-{hv_high:.1%}] | true IVR: "
        f"{true_rank if true_rank is not None else rank_status} | Signal: {signal}"
    )

    return {
        **empty, **hv_fields,
        "iv_rank":        true_rank,
        "iv_rank_status": rank_status,
        "atm_iv":         round(atm_iv, 4),
        "iv_source":      iv_info["source"],
        "iv_data_quality": iv_info["data_quality"],
        "iv_vs_hv_range": round(iv_vs_hv_range, 1),
        "iv_hv_ratio":    round(atm_iv / hv_now, 3) if hv_now > 0 else None,
        "signal_value":   None if value is None else round(value, 1),
        "signal":         signal,
        "error":          None if value is not None else f"signal metric unavailable: {rank_status}",
    }


# --- Setup Scoring -------------------------------------------------------------

def score_iv_setup(iv_rank: float, atm_iv: float, signal: str) -> int:
    """
    Composite score 0-100 for an IV Rank setup.

    Sell-premium setups score higher at very high IVR.
    Buy-premium setups score higher at very low IVR.
    """
    score = 0

    if signal == "sell_premium":
        # IVR extremity (up to 50 pts)
        if iv_rank >= 95:
            score += 50
        elif iv_rank >= 90:
            score += 40
        elif iv_rank >= 85:
            score += 30
        elif iv_rank >= 75:
            score += 20

        # Absolute IV level (up to 30 pts - prefer fat premium)
        if atm_iv >= 0.80:
            score += 30
        elif atm_iv >= 0.60:
            score += 25
        elif atm_iv >= 0.40:
            score += 20
        elif atm_iv >= 0.30:
            score += 10

        # DTE available within window (up to 20 pts - static bonus)
        score += 20

    elif signal == "buy_premium":
        # IVR extremity (up to 50 pts)
        if iv_rank <= 5:
            score += 50
        elif iv_rank <= 10:
            score += 40
        elif iv_rank <= 15:
            score += 30
        elif iv_rank <= 25:
            score += 20

        # Absolute IV cheap level (up to 30 pts)
        if atm_iv <= 0.15:
            score += 30
        elif atm_iv <= 0.20:
            score += 25
        elif atm_iv <= 0.25:
            score += 20
        elif atm_iv <= 0.30:
            score += 10

        score += 20   # Base bonus for being in range

    return min(score, 100)


# --- Option Leg Selector -------------------------------------------------------

def _spread_quality(bid: float, ask: float) -> float:
    mid = (bid + ask) / 2
    return (ask - bid) / mid if mid > 0 else 1.0


def select_credit_spread_legs(
    ticker: str,
    stock_price: float,
    signal: str,
) -> dict | None:
    """
    For SELL_PREMIUM: select a bull-put credit spread below the market.
    For BUY_PREMIUM:  select a long straddle (ATM call + ATM put).

    Returns a dict describing the legs, or None if nothing qualifies.
    """
    exps = get_options_expirations(ticker)
    if not exps:
        return None

    today = today_est()    # ET — match get_atm_iv's DTE window anchor
    target_exp = None
    for exp in exps:
        exp_date = datetime.date.fromisoformat(exp)
        dte = (exp_date - today).days
        if TARGET_DTE_MIN <= dte <= TARGET_DTE_MAX:
            target_exp = exp
            break

    if not target_exp:
        return None

    chain = get_options_chain(ticker, target_exp)
    if not chain:
        return None

    dte = (datetime.date.fromisoformat(target_exp) - today).days

    if signal == "sell_premium":
        if PREFER_IRON_CONDOR:
            condor = _select_iron_condor(chain, stock_price, target_exp, dte)
            if condor:
                return condor
            # else fall through to a one-sided vertical, direction chosen below
        if _market_is_weak():
            # Weak/red market: a bull-put is the WRONG one-sided position — it
            # loses exactly when the tape keeps falling. Sell the call side
            # instead (if validated+enabled), or stand aside entirely.
            if ENABLE_BEAR_CALL:
                return _select_bear_call_spread(chain, stock_price, target_exp, dte)
            print(f"[IVRank] {ticker}: market weak — skipping bull-put fallback "
                  f"(bear-call not enabled)")
            return None
        return _select_bull_put_spread(chain, stock_price, target_exp, dte)
    elif signal == "buy_premium":
        return _select_long_straddle(chain, stock_price, target_exp, dte)

    return None


def _market_is_weak() -> bool:
    """Fail-open wrapper around market_regime.is_market_weak() — a data problem
    must never block the (validated) default bull-put path, so errors → False."""
    try:
        from market_regime import is_market_weak
        return bool(is_market_weak())
    except Exception:
        return False


def _select_bull_put_spread(
    chain: list[dict],
    stock_price: float,
    expiration: str,
    dte: int,
) -> dict | None:
    """
    Bull-put credit spread: sell an OTM put, buy a lower put for protection.
    Sell strike ~ 5% below current price. Buy strike ~ 10% below.
    """
    puts = [c for c in chain if c.get("option_type") == "put"]
    if not puts:
        return None

    sell_target = stock_price * 0.95
    buy_target  = stock_price * 0.90

    def _best_put(target: float) -> dict | None:
        candidates = [
            p for p in puts
            if int(p.get("open_interest", 0) or 0) >= MIN_OI_PER_LEG
            and float(p.get("bid", 0) or 0) > 0
            and float(p.get("ask", 0) or 0) > 0
            and _spread_quality(
                float(p.get("bid", 0)), float(p.get("ask", 0))
            ) <= MAX_SPREAD_PCT
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda p: abs(float(p.get("strike", 0)) - target))

    sell_leg = _best_put(sell_target)
    buy_leg  = _best_put(buy_target)

    if not sell_leg or not buy_leg:
        return None

    sell_strike = float(sell_leg.get("strike", 0))
    buy_strike  = float(buy_leg.get("strike", 0))

    if sell_strike <= buy_strike:
        return None  # Spread is inverted

    sell_mid = (float(sell_leg.get("bid", 0)) + float(sell_leg.get("ask", 0))) / 2
    buy_mid  = (float(buy_leg.get("bid", 0))  + float(buy_leg.get("ask", 0)))  / 2
    net_credit = round(sell_mid - buy_mid, 2)

    if net_credit <= 0:
        return None

    width  = sell_strike - buy_strike

    # Credit-to-width floor: refuse spreads that don't pay enough for the risk.
    # Without this, the bull-put path would sell any positive credit, however
    # thin — an upside-down risk:reward (risk width-credit to make a sliver).
    if net_credit < width * BULL_PUT_MIN_CREDIT_FRAC:
        print(
            f"[IVRank] Bull-put skipped | credit ${net_credit:.2f} < "
            f"{BULL_PUT_MIN_CREDIT_FRAC:.0%} of ${width:.0f} width "
            f"(${width * BULL_PUT_MIN_CREDIT_FRAC:.2f}) — not paid enough for the risk"
        )
        return None

    max_risk = round((width - net_credit) * 100, 2)

    print(
        f"[IVRank] Bull-put spread | "
        f"Sell ${sell_strike}P / Buy ${buy_strike}P | "
        f"Exp: {expiration} | DTE: {dte} | "
        f"Credit: ${net_credit:.2f} | Max risk: ${max_risk:.2f}"
    )

    return {
        "strategy":      "bull_put_spread",
        "expiration":    expiration,
        "dte":           dte,
        "sell_leg":      sell_leg,
        "buy_leg":       buy_leg,
        "sell_strike":   sell_strike,
        "buy_strike":    buy_strike,
        "net_credit":    net_credit,
        "max_risk":      max_risk,
        "sell_symbol":   sell_leg.get("symbol"),
        "buy_symbol":    buy_leg.get("symbol"),
    }


def _select_bear_call_spread(
    chain: list[dict],
    stock_price: float,
    expiration: str,
    dte: int,
) -> dict | None:
    """
    Bear-call credit spread: sell an OTM call above the market, buy a higher
    call for protection. Profits if the stock stays flat or falls — the bearish
    mirror of the bull-put spread, for weak/red markets.

    Short strike by delta when the chain has greeks: the call nearest
    BC_SHORT_DELTA_TARGET inside BC_SHORT_DELTA_BAND (≈65–80% chance it expires
    worthless). Without greeks, ~5% OTM like the condor's call wing. Protection
    ~10% OTM. Skips unless credit ≥ BC_MIN_CREDIT_FRAC of the width.
    """
    calls = [c for c in chain if c.get("option_type") == "call"]
    if not calls:
        return None

    def _liquid(legs: list[dict]) -> list[dict]:
        return [
            c for c in legs
            if int(c.get("open_interest", 0) or 0) >= MIN_OI_PER_LEG
            and float(c.get("bid", 0) or 0) > 0
            and float(c.get("ask", 0) or 0) > 0
            and _spread_quality(float(c.get("bid", 0)), float(c.get("ask", 0))) <= MAX_SPREAD_PCT
        ]

    candidates = _liquid(calls)
    if not candidates:
        return None

    def _delta(leg: dict) -> float | None:
        g = leg.get("greeks") or {}
        try:
            d = float(g.get("delta"))
        except (TypeError, ValueError):
            return None
        return abs(d) if np.isfinite(d) else None

    lo, hi = BC_SHORT_DELTA_BAND
    in_band = [
        c for c in candidates
        if float(c.get("strike", 0)) > stock_price
        and (d := _delta(c)) is not None and lo <= d <= hi
    ]
    if in_band:
        sell_leg = min(in_band, key=lambda c: abs(_delta(c) - BC_SHORT_DELTA_TARGET))
    else:
        # No usable greeks (or nothing in the band) → %-OTM placement, same as
        # the condor's call wing.
        sell_leg = min(candidates,
                       key=lambda c: abs(float(c.get("strike", 0)) - stock_price * BC_SHORT_OTM_FALLBACK))

    buy_leg = min(candidates,
                  key=lambda c: abs(float(c.get("strike", 0)) - stock_price * BC_LONG_OTM))

    sell_strike = float(sell_leg.get("strike", 0))
    buy_strike  = float(buy_leg.get("strike", 0))
    if sell_strike >= buy_strike:
        return None  # inverted / same strike — no defined-risk spread

    sell_mid = (float(sell_leg.get("bid", 0)) + float(sell_leg.get("ask", 0))) / 2
    buy_mid  = (float(buy_leg.get("bid", 0))  + float(buy_leg.get("ask", 0)))  / 2
    net_credit = round(sell_mid - buy_mid, 2)
    if net_credit <= 0:
        return None

    width = buy_strike - sell_strike
    if net_credit < width * BC_MIN_CREDIT_FRAC:
        return None  # not being paid enough for the risk
    max_risk = round((width - net_credit) * 100, 2)
    if max_risk <= 0:
        return None  # credit ≥ width → bad/stale quotes

    print(
        f"[IVRank] Bear-call spread | "
        f"Sell ${sell_strike}C / Buy ${buy_strike}C | "
        f"Exp: {expiration} | DTE: {dte} | "
        f"Credit: ${net_credit:.2f} | Max risk: ${max_risk:.2f}"
    )

    return {
        "strategy":      "bear_call_spread",
        "expiration":    expiration,
        "dte":           dte,
        "sell_leg":      sell_leg,
        "buy_leg":       buy_leg,
        "sell_strike":   sell_strike,
        "buy_strike":    buy_strike,
        "net_credit":    net_credit,
        "max_risk":      max_risk,
        "sell_symbol":   sell_leg.get("symbol"),
        "buy_symbol":    buy_leg.get("symbol"),
    }


def _select_iron_condor(
    chain: list[dict],
    stock_price: float,
    expiration: str,
    dte: int,
) -> dict | None:
    """
    Iron condor: sell an OTM put spread AND an OTM call spread on the same
    expiry. Delta-neutral, defined-risk, collects premium from both sides.

    Strikes (symmetric, mirroring the bull-put spread's 5%/10% placement):
        short put  ≈ 5%  below spot   long put  ≈ 10% below spot
        short call ≈ 5%  above spot   long call ≈ 10% above spot

    Max profit (price expires between the short strikes) = net credit.
    Max loss = widest wing − net credit (defined).
    """
    puts  = [c for c in chain if c.get("option_type") == "put"]
    calls = [c for c in chain if c.get("option_type") == "call"]
    if not puts or not calls:
        return None

    def _best(legs: list[dict], target: float) -> dict | None:
        candidates = [
            c for c in legs
            if int(c.get("open_interest", 0) or 0) >= MIN_OI_PER_LEG
            and float(c.get("bid", 0) or 0) > 0
            and float(c.get("ask", 0) or 0) > 0
            and _spread_quality(float(c.get("bid", 0)), float(c.get("ask", 0))) <= MAX_SPREAD_PCT
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda c: abs(float(c.get("strike", 0)) - target))

    short_put  = _best(puts,  stock_price * 0.95)
    long_put   = _best(puts,  stock_price * 0.90)
    short_call = _best(calls, stock_price * 1.05)
    long_call  = _best(calls, stock_price * 1.10)
    if not all([short_put, long_put, short_call, long_call]):
        return None

    sp_k = float(short_put.get("strike", 0));  lp_k = float(long_put.get("strike", 0))
    sc_k = float(short_call.get("strike", 0)); lc_k = float(long_call.get("strike", 0))

    # Structure must be strictly ordered: long put < short put < short call < long call.
    # (Strict ordering also guarantees all four legs are distinct contracts.)
    if not (lp_k < sp_k < sc_k < lc_k):
        return None

    def _mid(leg: dict) -> float:
        return (float(leg.get("bid", 0)) + float(leg.get("ask", 0))) / 2

    net_credit = round((_mid(short_put) - _mid(long_put)) + (_mid(short_call) - _mid(long_call)), 2)
    if net_credit <= 0:
        return None

    put_width  = sp_k - lp_k
    call_width = lc_k - sc_k
    max_risk = round((max(put_width, call_width) - net_credit) * 100, 2)
    if max_risk <= 0:
        return None  # credit ≥ width → bad/stale quotes; skip

    print(
        f"[IVRank] Iron condor | "
        f"Put ${sp_k:.0f}/{lp_k:.0f} + Call ${sc_k:.0f}/{lc_k:.0f} | "
        f"Exp: {expiration} | DTE: {dte} | "
        f"Credit: ${net_credit:.2f} | Max risk: ${max_risk:.2f}"
    )

    return {
        "strategy":          "iron_condor",
        "expiration":        expiration,
        "dte":               dte,
        "short_put":         short_put,  "long_put":  long_put,
        "short_call":        short_call, "long_call": long_call,
        "short_put_strike":  sp_k, "long_put_strike":  lp_k,
        "short_call_strike": sc_k, "long_call_strike": lc_k,
        "net_credit":        net_credit,
        "max_risk":          max_risk,
        "short_put_symbol":  short_put.get("symbol"),
        "long_put_symbol":   long_put.get("symbol"),
        "short_call_symbol": short_call.get("symbol"),
        "long_call_symbol":  long_call.get("symbol"),
    }


def _select_long_straddle(
    chain: list[dict],
    stock_price: float,
    expiration: str,
    dte: int,
) -> dict | None:
    """
    Long straddle: buy ATM call + buy ATM put.
    Used when IV is low - pay cheap premium before expected vol expansion.
    """
    calls = [c for c in chain if c.get("option_type") == "call"]
    puts  = [c for c in chain if c.get("option_type") == "put"]

    def _best_atm(legs: list[dict]) -> dict | None:
        candidates = [
            c for c in legs
            if int(c.get("open_interest", 0) or 0) >= MIN_OI_PER_LEG
            and float(c.get("bid", 0) or 0) > 0
            and float(c.get("ask", 0) or 0) > 0
            and _spread_quality(
                float(c.get("bid", 0)), float(c.get("ask", 0))
            ) <= MAX_SPREAD_PCT
        ]
        if not candidates:
            return None
        return min(candidates, key=lambda c: abs(float(c.get("strike", 0)) - stock_price))

    call_leg = _best_atm(calls)
    put_leg  = _best_atm(puts)

    if not call_leg or not put_leg:
        return None

    call_mid  = (float(call_leg.get("bid", 0)) + float(call_leg.get("ask", 0))) / 2
    put_mid   = (float(put_leg.get("bid", 0))  + float(put_leg.get("ask", 0)))  / 2
    total_debit = round((call_mid + put_mid) * 100, 2)

    print(
        f"[IVRank] Long straddle | "
        f"ATM ${float(call_leg.get('strike', 0)):.0f} | "
        f"Exp: {expiration} | DTE: {dte} | "
        f"Total debit: ${total_debit:.2f}"
    )

    return {
        "strategy":      "long_straddle",
        "expiration":    expiration,
        "dte":           dte,
        "call_leg":      call_leg,
        "put_leg":       put_leg,
        "call_mid":      call_mid,
        "put_mid":       put_mid,
        "total_debit":   total_debit,
        "call_symbol":   call_leg.get("symbol"),
        "put_symbol":    put_leg.get("symbol"),
    }


# --- Trade Execution -----------------------------------------------------------
#
# CONSTRUCTION LIFECYCLE
# ----------------------
# A spread used to be built by sending each leg as its own order. When a later
# leg failed after an earlier one filled, the function returned before anything
# was recorded: BLDR bought nine protective puts, its next leg failed, and the
# nine puts ($2,880 of premium against a ~$1,302 spread budget) sat in no book
# until the orphan reconciler found them. WDC stopped after three of four
# condor legs the same way.
#
# Now every construction is a DURABLE RECORD in iv_rank_positions.json that is
# written BEFORE any order is sent and updated after every fill:
#
#   opening    → record written, order being submitted/worked
#   uncertain  → order outcome not confirmed (timeout, restart); fills unknown
#   open       → every leg filled the same quantity: a normal managed position
#   incomplete → legs filled unevenly; the residual is real exposure and is
#                managed per INCOMPLETE_CONSTRUCTION_POLICY
#   closing    → an exit was decided; stays closing (sticky) until the broker
#                confirms every leg flat, whatever the exit rule says later
#
# Each leg carries target_qty, filled_qty, entry_price (average of its actual
# fills, None if the broker never reported one), closed_qty and exit_price.
# Nothing is inferred from an order's status alone: fills come from the
# broker's per-leg exec quantities, and positions are cross-checked against the
# broker's position list every monitor cycle.
#
# Entries use ONE multileg order (Tradier class=multileg) so the broker works
# the whole package; USE_MULTILEG_ORDERS=False falls back to legging in, with
# the same per-fill bookkeeping.

USE_MULTILEG_ORDERS = True
ENTRY_ORDER_TIMEOUT = 30.0
EXIT_ORDER_TIMEOUT = 20.0

# What to do with a construction that filled unevenly. "unwind" closes the
# residual legs (shorts first) — the entry intent failed, so the bot removes
# the exposure it did not mean to hold instead of completing it with more risk.
# "alert_only" leaves it in place (still counted by every risk check) for an
# operator to decide.
INCOMPLETE_CONSTRUCTION_POLICY = "unwind"

# Commission estimate per contract per leg, used ONLY in worst-case and cost
# estimates (the same figure the backtests use). Actual fees are not reported
# by the order endpoints.
FEE_PER_CONTRACT_EST = 0.65

_OPEN_SIDE = {"long": "buy_to_open", "short": "sell_to_open"}
_CLOSE_SIDE = {"long": "sell_to_close", "short": "buy_to_close"}


def execute_iv_rank_trade(setup: dict) -> bool:
    """
    Execute a single IV Rank trade (credit spread / condor / straddle).
    Returns True only if a balanced position was opened.
    """
    ticker  = setup["ticker"]
    signal  = setup["signal"]
    score   = setup.get("setup_score", 0)

    print(f"\n[IVRank] --- Executing {ticker} | Signal: {signal} | Score: {score} ---")

    risk = pre_trade_check(ticker, strategy="iv_rank")
    if not risk["approved"]:
        print(f"[IVRank] {ticker} blocked: {risk['reason']}")
        return False

    budget  = risk["budget"]
    equity  = risk["equity"]

    stock_price = get_quote(ticker)
    if stock_price <= 0:
        print(f"[IVRank] Cannot get quote for {ticker}")
        return False

    legs = select_credit_spread_legs(ticker, stock_price, signal)
    if not legs:
        print(f"[IVRank] No qualifying legs found for {ticker}")
        return False
    legs["setup_score"] = score

    strategy = legs["strategy"]

    if strategy == "bull_put_spread":
        return _execute_bull_put(ticker, legs, budget, equity)
    elif strategy == "bear_call_spread":
        return _execute_bear_call(ticker, legs, budget, equity)
    elif strategy == "iron_condor":
        return _execute_iron_condor(ticker, legs, budget, equity)
    elif strategy == "long_straddle":
        return _execute_straddle(ticker, legs, budget, equity)

    return False


def _execute_bull_put(ticker: str, legs: dict, budget: float, equity: float) -> bool:
    """Open a bull-put credit spread as one construction."""
    return _execute_credit_vertical(ticker, legs, budget, equity, opt_type="put")


def _execute_bear_call(ticker: str, legs: dict, budget: float, equity: float) -> bool:
    """Open a bear-call credit spread as one construction."""
    return _execute_credit_vertical(ticker, legs, budget, equity, opt_type="call")


def _plan_leg(contract: dict, side: str, opt_type: str) -> dict:
    bid = float(contract.get("bid", 0) or 0)
    ask = float(contract.get("ask", 0) or 0)
    return {"symbol": contract.get("symbol"), "side": side,
            "strike": float(contract.get("strike", 0) or 0), "type": opt_type,
            "plan_bid": bid, "plan_ask": ask, "plan_mid": round((bid + ask) / 2, 4)}


def _execute_credit_vertical(
    ticker: str, legs: dict, budget: float, equity: float, opt_type: str
) -> bool:
    """A defined-risk credit vertical (bull-put or bear-call) as one package."""
    plan = [_plan_leg(legs["sell_leg"], "short", opt_type),
            _plan_leg(legs["buy_leg"], "long", opt_type)]
    return _execute_construction(ticker, legs["strategy"], legs["expiration"], plan,
                                 budget, equity, legs)


def _execute_iron_condor(ticker: str, legs: dict, budget: float, equity: float) -> bool:
    """A 4-leg iron condor as one package (all four legs or none)."""
    plan = [_plan_leg(legs["short_put"], "short", "put"),
            _plan_leg(legs["long_put"], "long", "put"),
            _plan_leg(legs["short_call"], "short", "call"),
            _plan_leg(legs["long_call"], "long", "call")]
    return _execute_construction(ticker, "iron_condor", legs["expiration"], plan,
                                 budget, equity, legs)


def _execute_straddle(ticker: str, legs: dict, budget: float, equity: float | None = None) -> bool:
    """A long straddle (call + put) as one debit package."""
    plan = [_plan_leg(legs["call_leg"], "long", "call"),
            _plan_leg(legs["put_leg"], "long", "put")]
    if equity is None:
        from tradier_client import get_account_balance
        equity = float(get_account_balance().get("total_equity", 0) or 0)
    return _execute_construction(ticker, "long_straddle", legs["expiration"], plan,
                                 budget, equity, legs)


# ── Pricing / sizing ─────────────────────────────────────────────────────────

def _limit_px(leg: dict) -> float:
    """Per-leg working price: cross LEG_FILL_BUFFER toward the far side."""
    m = leg["plan_mid"]
    return m * (1 + LEG_FILL_BUFFER) if leg["side"] == "long" else m * (1 - LEG_FILL_BUFFER)


def _net_limit(plan: list[dict]) -> tuple[str, float]:
    """(order_type, positive net price) for the package at working prices."""
    net = sum((_limit_px(l) if l["side"] == "short" else -_limit_px(l)) for l in plan)
    return ("credit", round(net, 2)) if net > 0 else ("debit", round(-net, 2))


def unit_worst_case(plan: list[dict], price_key: str = "limit") -> float | None:
    """Worst-case loss of ONE unit of the construction at its working prices,
    including estimated commissions on open and close."""
    from exposure import structure_worst_case
    legs = [{"type": l["type"], "strike": l["strike"],
             "qty": 1 if l["side"] == "long" else -1,
             "entry_price": _limit_px(l) if price_key == "limit" else l.get("entry_price")}
            for l in plan]
    wc, _exact = structure_worst_case(legs)
    if wc is None:
        return None
    return round(wc + FEE_PER_CONTRACT_EST * len(plan) * 2, 2)


def _size_construction(budget: float, equity: float, unit_wc: float) -> int:
    """
    Contracts such that BOTH the budget and the per-trade worst-case loss cap
    hold. No minimum of one: if a single unit does not fit, the answer is 0.
    """
    if not unit_wc or unit_wc <= 0:
        return 0
    qty = int(budget // unit_wc)
    return max(0, cap_contracts_by_max_loss(qty, unit_wc, equity))


def _requote(ticker: str, expiration: str, plan: list[dict]) -> str | None:
    """
    Re-read every leg's quote immediately before submission. Updates the plan's
    prices in place; returns a reason string if the construction is no longer
    tradeable (missing/stale/one-sided quote on any leg).
    """
    from data_quality import assess_quote
    chain = {c.get("symbol"): c for c in get_options_chain(ticker, expiration)}
    for leg in plan:
        c = chain.get(leg["symbol"])
        if not c:
            return f"leg {leg['symbol']} no longer quoted"
        q = assess_quote(c, "entry")
        if not q["ok"]:
            return f"leg {leg['symbol']}: {q['reason']}"
        bid, ask = float(c.get("bid", 0) or 0), float(c.get("ask", 0) or 0)
        if _spread_quality(bid, ask) > MAX_SPREAD_PCT:
            return f"leg {leg['symbol']} spread widened to {_spread_quality(bid, ask):.0%}"
        leg.update(plan_bid=bid, plan_ask=ask, plan_mid=round((bid + ask) / 2, 4),
                   quote_age_sec=q["age_sec"], data_quality=q["data_quality"])
    return None


def _revalidate_economics(strategy: str, plan: list[dict]) -> str | None:
    """Re-apply the selection floors to the refreshed quotes."""
    if strategy == "long_straddle":
        return None
    shorts = [l for l in plan if l["side"] == "short"]
    longs = [l for l in plan if l["side"] == "long"]
    credit = sum(l["plan_mid"] for l in shorts) - sum(l["plan_mid"] for l in longs)
    if credit <= 0:
        return f"net credit at refreshed mids is {credit:.2f}"
    widths = []
    for opt in ("put", "call"):
        s = [l for l in shorts if l["type"] == opt]
        g = [l for l in longs if l["type"] == opt]
        if s and g:
            widths.append(abs(s[0]["strike"] - g[0]["strike"]))
    width = max(widths) if widths else 0
    floor = {"bull_put_spread": BULL_PUT_MIN_CREDIT_FRAC,
             "bear_call_spread": BC_MIN_CREDIT_FRAC}.get(strategy, 0.0)
    if width and credit < width * floor:
        return f"refreshed credit {credit:.2f} below {floor:.0%} of {width:.2f} width"
    return None


# ── The construction record ──────────────────────────────────────────────────

def _new_record(ticker: str, strategy: str, expiration: str, plan: list[dict],
                qty: int, setup_score) -> dict:
    from data_quality import label
    return {
        "id":              uuid.uuid4().hex[:12],
        "ticker":          ticker,
        "strategy":        strategy,
        "expiration":      expiration,
        "status":          "opening",
        "quantity":        0,
        "target_quantity": int(qty),
        "entry_time":      now_est().isoformat(),
        "setup_score":     setup_score,
        "provenance":      label(),
        "legs": [{
            "symbol": l["symbol"], "side": l["side"], "strike": l["strike"], "type": l["type"],
            "target_qty": int(qty), "filled_qty": 0, "entry_price": None,
            "closed_qty": 0, "exit_price": None,
            "plan_price": round(_limit_px(l), 4),
            "quote_age_sec": l.get("quote_age_sec"), "data_quality": l.get("data_quality"),
        } for l in plan],
        "events": [],
    }


def _event(rec: dict, msg: str) -> None:
    rec.setdefault("events", []).append({"t": now_est().isoformat(timespec="seconds"), "msg": msg})
    rec["events"] = rec["events"][-40:]


def _merge_fill(prev_qty: int, prev_px, add_qty: int, add_px):
    """Weighted-average price after adding a fill. None if either price is unknown."""
    if add_qty <= 0:
        return prev_px
    if prev_qty <= 0:
        return add_px
    if prev_px is None or add_px is None:
        return None
    return round((prev_qty * prev_px + add_qty * add_px) / (prev_qty + add_qty), 4)


def _leg(rec: dict, symbol: str) -> dict | None:
    return next((l for l in rec["legs"] if l["symbol"] == symbol), None)


def _apply_entry_fill(rec: dict, symbol: str, qty: int, price) -> None:
    leg = _leg(rec, symbol)
    if leg is None or qty <= 0:
        return
    leg["entry_price"] = _merge_fill(leg["filled_qty"], leg["entry_price"], qty, price)
    leg["filled_qty"] += int(qty)


def _apply_exit_fill(rec: dict, symbol: str, qty: int, price) -> None:
    leg = _leg(rec, symbol)
    if leg is None or qty <= 0:
        return
    leg["exit_price"] = _merge_fill(leg["closed_qty"], leg["exit_price"], qty, price)
    leg["closed_qty"] += int(qty)


def _held(leg: dict) -> int:
    return max(0, int(leg.get("filled_qty", 0)) - int(leg.get("closed_qty", 0)))


def _classify_entry(rec: dict) -> str:
    """Status after the entry order resolved: void / open / incomplete."""
    filled = [int(l["filled_qty"]) for l in rec["legs"]]
    if all(f == 0 for f in filled):
        return "void"
    if len(set(filled)) == 1:
        return "open"
    return "incomplete"


def _finalize_entry_state(rec: dict) -> None:
    """Derive quantity / entry credit / max risk from ACTUAL fills."""
    from exposure import structure_worst_case
    status = _classify_entry(rec)
    rec["status"] = status
    if status == "open":
        rec["quantity"] = rec["legs"][0]["filled_qty"]
        prices = [l["entry_price"] for l in rec["legs"]]
        if all(p is not None for p in prices):
            net = sum((l["entry_price"] if l["side"] == "short" else -l["entry_price"])
                      for l in rec["legs"])
            if rec["strategy"] == "long_straddle":
                rec["entry_debit"] = round(-net, 4)
            else:
                rec["entry_credit"] = round(net, 4)
            unit = [{"type": l["type"], "strike": l["strike"],
                     "qty": 1 if l["side"] == "long" else -1, "entry_price": l["entry_price"]}
                    for l in rec["legs"]]
            wc, _ = structure_worst_case(unit)
            rec["max_risk"] = wc
        else:
            rec["pricing"] = "entry price missing on a leg — P&L will be reported unknown"
    elif status == "incomplete":
        rec["quantity"] = 0


def _add_or_replace(rec: dict) -> None:
    with file_lock(IVR_POSITIONS_FILE):
        positions = [p for p in _load_iv_positions() if p.get("id") != rec["id"]]
        positions.append(rec)
        _save_iv_positions(positions)


def _execute_construction(ticker: str, strategy: str, expiration: str, plan: list[dict],
                          budget: float, equity: float, legs_info: dict) -> bool:
    from risk_manager import authorize_entry, release_entry

    stale = _requote(ticker, expiration, plan)
    if stale:
        print(f"[IVRank] {ticker} {strategy} not submitted — {stale}")
        return False
    bad = _revalidate_economics(strategy, plan)
    if bad:
        print(f"[IVRank] {ticker} {strategy} not submitted — {bad}")
        return False

    unit_wc = unit_worst_case(plan)
    if unit_wc is None:
        print(f"[IVRank] {ticker} {strategy} has undefined worst-case risk — refusing")
        return False
    qty = _size_construction(budget, equity, unit_wc)
    if qty <= 0:
        print(f"[IVRank] {ticker} {strategy} skipped — one unit's worst case ${unit_wc:,.0f} "
              f"does not fit budget ${budget:,.0f} / per-trade cap "
              f"${max_trade_loss_dollars(equity):,.0f}")
        return False

    auth = authorize_entry(ticker, "iv_rank", unit_wc * qty)
    if not auth.get("approved"):
        print(f"[IVRank] {ticker} {strategy} not authorized — {auth.get('reason')}")
        return False

    rec = _new_record(ticker, strategy, expiration, plan, qty, legs_info.get("setup_score"))
    rec["worst_case_at_entry"] = round(unit_wc * qty, 2)
    try:
        _add_or_replace(rec)      # durable BEFORE any order leaves
    finally:
        release_entry(auth.get("key"))

    if USE_MULTILEG_ORDERS:
        _submit_multileg_entry(rec, plan)
    else:
        _submit_legged_entry(rec, plan)

    return _settle_entry(rec)


def _submit_multileg_entry(rec: dict, plan: list[dict]) -> None:
    order_type, net = _net_limit(plan)
    # The tag is generated and persisted BEFORE the order goes out, so a crash
    # at any point after this leaves a record recovery can look up.
    tag = make_order_tag("iv_rank", rec["ticker"])
    rec["entry_order"] = {"mode": "multileg", "type": order_type, "limit": net, "tag": tag,
                          "submitted_at": now_est().isoformat()}
    _add_or_replace(rec)
    res = place_multileg_and_confirm(
        tag=tag,
        symbol=rec["ticker"],
        legs=[{"option_symbol": l["symbol"], "side": _OPEN_SIDE[l["side"]],
               "quantity": rec["target_quantity"], "price_hint": _limit_px(l)} for l in plan],
        order_type=order_type, price=net, strategy="iv_rank", timeout=ENTRY_ORDER_TIMEOUT,
        meta={"construction_id": rec["id"], "worst_case_loss": rec["worst_case_at_entry"]},
    )
    rec["entry_order"].update(order_id=res.order_id, tag=res.tag, status=res.status,
                              resolved=res.resolved)
    for lf in res.legs:
        _apply_entry_fill(rec, lf.option_symbol, lf.filled_qty, lf.avg_fill_price)
    _event(rec, f"entry multileg {order_type} {net:.2f}: {res.reason}")
    if not res.resolved:
        rec["status"] = "uncertain"
    _add_or_replace(rec)


def _submit_legged_entry(rec: dict, plan: list[dict]) -> None:
    """Fallback: leg in one order at a time (longs first), booking every fill."""
    rec["entry_order"] = {"mode": "legged", "submitted_at": now_est().isoformat(), "legs": {}}
    _add_or_replace(rec)
    qty = rec["target_quantity"]
    for l in sorted(plan, key=lambda x: 0 if x["side"] == "long" else 1):
        if qty <= 0:
            break
        tag = make_order_tag("iv_rank", rec["ticker"])
        rec["entry_order"]["legs"][l["symbol"]] = {"tag": tag, "resolved": False}
        _add_or_replace(rec)
        fill = place_and_confirm(
            tag=tag,
            symbol=rec["ticker"], option_symbol=l["symbol"], side=_OPEN_SIDE[l["side"]],
            quantity=qty, order_type="limit", price=round(_limit_px(l), 2),
            strategy="iv_rank", timeout=ENTRY_ORDER_TIMEOUT,
            meta={"construction_id": rec["id"], "worst_case_loss": rec["worst_case_at_entry"]},
        )
        px = fill.avg_fill_price if fill.price_source == "broker" and fill.avg_fill_price > 0 else None
        _apply_entry_fill(rec, l["symbol"], int(fill.filled_qty), px)
        rec["entry_order"]["legs"][l["symbol"]] = {"order_id": fill.order_id, "tag": fill.tag,
                                                   "status": fill.status, "resolved": fill.resolved}
        _event(rec, f"entry leg {l['symbol']}: {fill.reason}")
        if not fill.resolved:
            rec["status"] = "uncertain"
            _add_or_replace(rec)
            return
        _add_or_replace(rec)
        # Later legs never exceed what the earlier legs actually filled.
        qty = min(qty, int(fill.filled_qty))


def _settle_entry(rec: dict) -> bool:
    ticker = rec["ticker"]
    if rec["status"] == "uncertain":
        print(f"[IVRank] WARNING: {ticker} {rec['strategy']} entry outcome unconfirmed — "
              f"recorded as UNCERTAIN; new risk is blocked until it is reconciled")
        _notify_construction(rec, "Construction outcome unconfirmed")
        return False
    _finalize_entry_state(rec)
    if rec["status"] == "void":
        with file_lock(IVR_POSITIONS_FILE):
            _save_iv_positions([p for p in _load_iv_positions() if p.get("id") != rec["id"]])
        print(f"[IVRank] {ticker} {rec['strategy']} did not fill — nothing held")
        return False
    _add_or_replace(rec)
    if rec["status"] == "incomplete":
        desc = ", ".join(f"{l['symbol']} {l['filled_qty']}/{l['target_qty']}" for l in rec["legs"])
        print(f"[IVRank] WARNING: {ticker} {rec['strategy']} filled UNEVENLY ({desc}) — "
              f"tracked as incomplete; policy={INCOMPLETE_CONSTRUCTION_POLICY}")
        _notify_construction(rec, "Incomplete construction")
        if INCOMPLETE_CONSTRUCTION_POLICY == "unwind":
            _close_iv_position(rec, "incomplete_construction_unwind")
        return False

    record_trade(ticker)
    credit = rec.get("entry_credit")
    debit = rec.get("entry_debit")
    px = (f"Credit: ${credit:.2f}" if credit is not None else
          f"Debit: ${debit:.2f}" if debit is not None else "entry price partly unknown")
    print(f"[IVRank] [OK] {rec['strategy']} opened | {ticker} | x{rec['quantity']} | {px}/contract")
    return True


def _notify_construction(rec: dict, subject: str) -> None:
    try:
        from event_notifier import _dispatch
        _dispatch(subject=f"{subject}: {rec['ticker']} {rec['strategy']}",
                  lines=[f"{l['side']} {l['symbol']} filled {l['filled_qty']}/{l['target_qty']}"
                         for l in rec["legs"]] + [f"status={rec['status']} id={rec['id']}"],
                  severity="warning")
    except Exception as e:
        print(f"[IVRank] notify failed: {e}")


# --- Position Monitoring & Exits -----------------------------------------------

def _update_iv_position(updated: dict) -> None:
    """Replace a position in the book by id (used to persist partial-close progress)."""
    with file_lock(IVR_POSITIONS_FILE):
        positions = _load_iv_positions()
        for i, p in enumerate(positions):
            if p.get("id") == updated.get("id"):
                positions[i] = updated
                break
        _save_iv_positions(positions)


def _normalize(pos: dict) -> dict:
    """
    Bring a legacy record (pre per-leg tracking) into the current shape
    without inventing anything: every leg is taken to have filled `quantity`,
    and legs listed in `closed_legs` are taken as closed at their recorded
    `exit_prices` (None if absent).
    """
    if pos.get("legs") and all("filled_qty" in l for l in pos["legs"]):
        pos.setdefault("status", "open")
        return pos
    qty = int(pos.get("quantity", 0) or 0)
    closed = set(pos.get("closed_legs", []) or [])
    exits = pos.get("exit_prices", {}) or {}
    for l in pos.get("legs", []):
        l.setdefault("target_qty", qty)
        l["filled_qty"] = qty
        px = l.get("entry_price")
        l["entry_price"] = float(px) if px not in (None, "") and float(px) > 0 else None
        l["closed_qty"] = qty if l["symbol"] in closed else 0
        l["exit_price"] = exits.get(l["symbol"]) if l["symbol"] in closed else None
    pos.setdefault("status", "closing" if closed else "open")
    pos.setdefault("target_quantity", qty)
    return pos


def _leg_quote(symbol: str, underlying: str, expiration: str) -> dict | None:
    """{bid, ask, mid, ...raw} for one contract from its chain, or None."""
    for c in get_options_chain(underlying, expiration):
        if c.get("symbol") == symbol:
            bid = float(c.get("bid", 0) or 0)
            ask = float(c.get("ask", 0) or 0)
            mid = (bid + ask) / 2 if bid > 0 and ask > 0 else (ask or bid or 0.0)
            return {**c, "bid": bid, "ask": ask, "mid": mid}
    return None


def _spread_cost_to_close(pos: dict) -> float | None:
    """
    EXECUTABLE net debit to buy back a credit structure now: Σ short ASKS −
    Σ long BIDS. The old midpoint mark understated what a stop actually costs
    by half of every leg's spread. Returns None if any short leg has no ask
    (it must be bought back, so we can't act without one).
    """
    cost = 0.0
    for leg in pos["legs"]:
        q = _leg_quote(leg["symbol"], pos["ticker"], pos["expiration"])
        if leg.get("side") == "short":
            if not q or q["ask"] <= 0:
                return None
            cost += q["ask"]
        else:
            cost -= max(q["bid"], 0.0) if q else 0.0
        if q and q.get("mid"):
            leg["last_mark"] = round(q["mid"], 4)
    return round(cost, 2)


def _straddle_value(pos: dict) -> float | None:
    """Executable (bid-side) value of a long straddle, None if unpriced."""
    total = 0.0
    seen = 0
    for leg in pos["legs"]:
        q = _leg_quote(leg["symbol"], pos["ticker"], pos["expiration"])
        if q and q["bid"] > 0:
            total += q["bid"]
            seen += 1
            leg["last_mark"] = round(q["mid"], 4)
    return round(total, 2) if seen else None


def _spread_exit_decision(pos: dict) -> tuple[bool, str]:
    credit = float(pos.get("entry_credit", 0) or 0)
    dte = _dte_for(pos["expiration"])
    if dte <= IVR_MIN_DTE_EXIT:
        return True, f"DTE {dte} ≤ {IVR_MIN_DTE_EXIT} — closing to avoid assignment/gamma"
    if credit <= 0:
        return False, ""
    cost = _spread_cost_to_close(pos)
    if cost is None:
        return False, ""
    if cost <= credit * (1 - SPREAD_TP_PCT):
        captured = (credit - cost) / credit * 100
        return True, f"Take profit — captured {captured:.0f}% of credit"
    if cost >= credit * SPREAD_SL_MULT:
        loss = (cost - credit) / credit * 100
        return True, f"Stop loss — spread at {cost:.2f} ≥ {SPREAD_SL_MULT}x credit ({loss:.0f}% of credit)"
    return False, ""


def _straddle_exit_decision(pos: dict) -> tuple[bool, str]:
    debit = float(pos.get("entry_debit", 0) or 0)
    dte = _dte_for(pos["expiration"])
    if dte <= IVR_MIN_DTE_EXIT:
        return True, f"DTE {dte} ≤ {IVR_MIN_DTE_EXIT} — closing before theta/expiry"
    if debit <= 0:
        return False, ""
    val = _straddle_value(pos)
    if val is None:
        return False, ""
    pct = (val - debit) / debit
    if pct >= STRADDLE_TP_PCT:
        return True, f"Take profit (+{pct*100:.0f}% on debit)"
    if pct <= -STRADDLE_SL_PCT:
        return True, f"Stop loss ({pct*100:.0f}% on debit)"
    return False, ""


def monitor_iv_rank_positions() -> None:
    """
    One management pass over every IV-rank record:
      1. reconcile records against the broker (fills, external closes);
      2. keep closing anything already `closing` (sticky exits);
      3. unwind `incomplete` constructions (per policy);
      4. evaluate exit rules on `open` positions.
    Runs regardless of whether new entries are allowed.
    """
    positions = [_normalize(p) for p in _load_iv_positions()]
    if not positions:
        return
    print(f"[IVRank] Monitoring {len(positions)} IV-rank record(s)...")
    try:
        reconcile_iv_positions()
    except Exception as e:
        print(f"[IVRank] reconcile error (continuing with exits): {e}")
    positions = [_normalize(p) for p in _load_iv_positions()]
    for pos in list(positions):
        try:
            status = pos.get("status", "open")
            if status in ("opening", "uncertain"):
                continue                       # reconcile_iv_positions owns these
            if status == "closing":
                _close_iv_position(pos, pos.get("exit_reason") or "resume_close")
                continue
            if status == "incomplete":
                if INCOMPLETE_CONSTRUCTION_POLICY == "unwind":
                    _close_iv_position(pos, "incomplete_construction_unwind")
                continue
            # Iron condors and bear-call spreads share the credit-based exit
            # logic with bull-put spreads (all are defined-risk credit
            # positions managed by % of the credit / DTE).
            if pos["strategy"] in ("bull_put_spread", "bear_call_spread", "iron_condor"):
                exit_now, reason = _spread_exit_decision(pos)
            elif pos["strategy"] == "long_straddle":
                exit_now, reason = _straddle_exit_decision(pos)
            else:
                continue
            if exit_now:
                print(f"[IVRank] Exiting {pos['ticker']} {pos['strategy']} — {reason}")
                _close_iv_position(pos, reason)
        except Exception as e:
            print(f"[IVRank] monitor error on {pos.get('id')}: {e}")


def _broker_signed_qty(broker_positions: list[dict]) -> dict[str, int]:
    out: dict[str, int] = {}
    for p in broker_positions or []:
        sym = p.get("symbol")
        if sym:
            out[str(sym)] = out.get(str(sym), 0) + int(float(p.get("quantity", 0) or 0))
    return out


def _sync_with_broker(pos: dict, broker_qty: dict[str, int]) -> bool:
    """
    Reduce legs the broker no longer holds (closed outside the bot, expired,
    assigned). The missing quantity is booked as closed with an UNKNOWN exit
    price — never with a guessed one. Returns True if anything changed.
    """
    changed = False
    for leg in pos["legs"]:
        held = _held(leg)
        if held <= 0:
            continue
        sign = 1 if leg["side"] == "long" else -1
        at_broker = broker_qty.get(leg["symbol"], 0) * sign
        at_broker = max(0, at_broker)
        if at_broker < held:
            gone = held - at_broker
            leg["exit_price"] = None       # part of the leg closed at an unknown price
            leg["closed_qty"] += gone
            leg["exit_price_status"] = "unknown_external"
            _event(pos, f"{leg['symbol']}: broker holds {at_broker}, book held {held} — "
                        f"{gone} closed outside the bot (exit price unknown)")
            changed = True
        elif at_broker > held and not pos.get("broker_excess_flagged"):
            pos["broker_excess_flagged"] = True
            _event(pos, f"{leg['symbol']}: broker holds {at_broker} > book {held} — "
                        f"excess is NOT managed by this record")
            changed = True
    return changed


def _all_closed(pos: dict) -> bool:
    return all(_held(l) == 0 for l in pos["legs"])


def _close_iv_position(pos: dict, reason: str) -> bool:
    """
    Close every held leg, persisting progress after EACH fill, and journal +
    remove the record only once the broker confirms every leg flat.

    * The exit is sticky: the record is marked `closing` with its reason, and
      later cycles keep closing it even if the exit rule no longer fires.
    * A leg counts as closed only for the quantity the broker actually filled
      (a partial fill used to mark the whole leg closed).
    * Before sending anything, the broker's positions and working orders are
      read strictly; a failed read means "try again next cycle", and a leg that
      already has a working order is not sent again (no duplicate closes).
    """
    pos = _normalize(pos)
    ticker = pos["ticker"]
    if pos.get("status") != "closing":
        pos["status"] = "closing"
        pos["exit_reason"] = reason
        pos["exit_decided_at"] = now_est().isoformat()
        _event(pos, f"exit decided: {reason}")
        _update_iv_position(pos)
    reason = pos.get("exit_reason") or reason

    if not MOCK_MODE:
        try:
            broker_positions = get_open_positions(strict=True)
            working = working_order_symbols(get_open_orders(strict=True))
        except Exception as e:
            print(f"[IVRank] {ticker}: broker state unreadable ({e}) — close deferred")
            return False
        if _sync_with_broker(pos, _broker_signed_qty(broker_positions)):
            _update_iv_position(pos)
        busy = [l["symbol"] for l in pos["legs"] if _held(l) > 0 and l["symbol"] in working]
        if busy:
            print(f"[IVRank] {ticker}: close order already working for {busy} — waiting")
            return False

    if not _all_closed(pos):
        held_qtys = {_held(l) for l in pos["legs"] if _held(l) > 0}
        held_legs = [l for l in pos["legs"] if _held(l) > 0]
        if USE_MULTILEG_ORDERS and len(held_legs) >= 2 and len(held_qtys) == 1:
            _close_multileg(pos, held_legs, held_qtys.pop())
        else:
            _close_legged(pos, held_legs)

    if not _all_closed(pos):
        remaining = ", ".join(f"{l['symbol']} {_held(l)}" for l in pos["legs"] if _held(l) > 0)
        print(f"[IVRank] {ticker}: still holding {remaining} — retrying next cycle")
        return False

    _finalize_close(pos, reason)
    return True


def _close_multileg(pos: dict, held_legs: list[dict], qty: int) -> None:
    res = place_multileg_and_confirm(
        symbol=pos["ticker"],
        legs=[{"option_symbol": l["symbol"], "side": _CLOSE_SIDE[l["side"]], "quantity": qty,
               "price_hint": l.get("last_mark") or l.get("entry_price") or 0} for l in held_legs],
        order_type="market", strategy="iv_rank", timeout=EXIT_ORDER_TIMEOUT,
        meta={"construction_id": pos["id"], "closing": True},
    )
    for lf in res.legs:
        _apply_exit_fill(pos, lf.option_symbol, lf.filled_qty, lf.avg_fill_price)
    _event(pos, f"close multileg: {res.reason}")
    _update_iv_position(pos)


def _close_legged(pos: dict, held_legs: list[dict]) -> None:
    for leg in sorted(held_legs, key=lambda l: 0 if l["side"] == "short" else 1):
        qty = _held(leg)
        if qty <= 0:
            continue
        fill = place_and_confirm(
            symbol=pos["ticker"], option_symbol=leg["symbol"], side=_CLOSE_SIDE[leg["side"]],
            quantity=qty, order_type="market", strategy="iv_rank",
            fallback_price=None, timeout=EXIT_ORDER_TIMEOUT,
            meta={"construction_id": pos["id"], "closing": True},
        )
        px = fill.avg_fill_price if fill.price_source == "broker" and fill.avg_fill_price > 0 else None
        _apply_exit_fill(pos, leg["symbol"], int(fill.filled_qty), px)
        _event(pos, f"close leg {leg['symbol']}: {fill.reason}")
        _update_iv_position(pos)          # persist after EVERY fill
        if not fill.ok or _held(leg) > 0:
            print(f"[IVRank] Could not fully close {leg['symbol']} ({fill.reason}) — "
                  f"{_held(leg)} left; retrying next cycle")
            return


def _position_pnl(pos: dict) -> tuple[float | None, float | None]:
    """
    Realized P&L from per-leg fills: Σ long (exit−entry) − Σ short (exit−entry),
    × closed qty × 100. None when any traded quantity lacks a confirmed price.
    Percent is relative to the entry credit/debit (or worst case at entry).
    """
    total = 0.0
    for l in pos["legs"]:
        q = int(l.get("closed_qty", 0))
        if q <= 0:
            continue
        if l.get("entry_price") is None or l.get("exit_price") is None:
            return None, None
        sign = 1 if l["side"] == "long" else -1
        total += sign * (float(l["exit_price"]) - float(l["entry_price"])) * q * 100
    base = None
    qty = int(pos.get("quantity", 0) or 0)
    if pos.get("entry_credit") and qty:
        base = float(pos["entry_credit"]) * 100 * qty
    elif pos.get("entry_debit") and qty:
        base = float(pos["entry_debit"]) * 100 * qty
    elif pos.get("worst_case_at_entry"):
        base = float(pos["worst_case_at_entry"])
    pct = round(total / base * 100, 2) if base else None
    return round(total, 2), pct


def _finalize_close(pos: dict, reason: str) -> None:
    ticker = pos["ticker"]
    pnl_dollar, pnl_pct = _position_pnl(pos)
    known = pnl_dollar is not None
    rep = next((l["symbol"] for l in pos["legs"] if l["side"] == "short"), pos["legs"][0]["symbol"])
    qty = max((int(l.get("closed_qty", 0)) for l in pos["legs"]), default=0)
    try:
        record_closed_trade(
            option_symbol=rep,
            underlying=ticker,
            entry_price=pos.get("entry_credit", pos.get("entry_debit")),
            exit_price=None,
            quantity=qty,
            expiration=pos["expiration"],
            entry_time=pos.get("entry_time"),
            exit_reason=reason,
            setup_score=pos.get("setup_score"),
            signals={"strategy_detail": pos["strategy"], "construction_status": pos.get("status"),
                     "legs": [{k: l.get(k) for k in ("symbol", "side", "filled_qty", "entry_price",
                                                      "closed_qty", "exit_price", "exit_price_status")}
                              for l in pos["legs"]]},
            strategy="iv_rank",
            pnl_dollar=pnl_dollar if known else None,
            pnl_pct=(pnl_pct if pnl_pct is not None else 0.0) if known else None,
            pnl_status="computed" if known else "unknown",
            provenance=pos.get("provenance"),
        )
    except Exception as e:
        print(f"[IVRank] Failed to journal IV-rank close for {pos['id']}: {e}")

    try:
        from event_notifier import notify_position_closed
        notify_position_closed(
            ticker=ticker,
            contract=f"{pos['strategy']} {pos['expiration']}",
            pnl_dollar=pnl_dollar if known else 0.0,
            pnl_pct=pnl_pct or 0.0,
            reason=reason + ("" if known else " (P&L unknown)"),
            strategy="iv_rank",
            entry_time=pos.get("entry_time"),
        )
    except Exception as e:
        print(f"[IVRank] notify failed: {e}")

    _remove_iv_position(pos["id"])
    txt = f"${pnl_dollar:+,.2f}" if known else "UNKNOWN"
    print(f"[IVRank] Closed {ticker} {pos['strategy']} | P&L: {txt} | {reason}")


def _compute_iv_pnl(pos: dict, exit_prices: dict) -> tuple[float, float, float, float, str]:
    """
    Return (pnl_dollar, pnl_pct, entry_ref, exit_ref, representative_symbol)
    for a fully-closed IV-rank position. P&L accounts for the spread/straddle
    structure (a credit spread profits when bought back below the credit).
    """
    qty = int(pos["quantity"])
    if pos["strategy"] in ("bull_put_spread", "bear_call_spread", "iron_condor"):
        credit = float(pos.get("entry_credit", 0) or 0)
        cost_to_close = sum(exit_prices.get(l["symbol"], 0.0) for l in pos["legs"] if l["side"] == "short") \
            - sum(exit_prices.get(l["symbol"], 0.0) for l in pos["legs"] if l["side"] == "long")
        cost_to_close = round(cost_to_close, 4)
        pnl_dollar = round((credit - cost_to_close) * 100 * qty, 2)
        pnl_pct = round((credit - cost_to_close) / credit * 100, 2) if credit > 0 else 0.0
        rep = next(l["symbol"] for l in pos["legs"] if l["side"] == "short")
        return pnl_dollar, pnl_pct, credit, cost_to_close, rep
    else:  # long_straddle
        debit = float(pos.get("entry_debit", 0) or 0)
        exit_value = round(sum(exit_prices.get(l["symbol"], 0.0) for l in pos["legs"]), 4)
        pnl_dollar = round((exit_value - debit) * 100 * qty, 2)
        pnl_pct = round((exit_value - debit) / debit * 100, 2) if debit > 0 else 0.0
        return pnl_dollar, pnl_pct, debit, round(exit_value, 4), pos["legs"][0]["symbol"]


def _resolve_uncertain(pos: dict) -> bool:
    """Try to confirm the entry fills of an opening/uncertain construction."""
    order = pos.get("entry_order") or {}
    if order.get("mode") == "multileg":
        oid = order.get("order_id")
        requested = [{"option_symbol": l["symbol"], "side": _OPEN_SIDE[l["side"]],
                      "quantity": l["target_qty"]} for l in pos["legs"]]
        if oid:
            res = lookup_multileg(oid, requested, order.get("tag", ""))
            if res is None or not res.resolved:
                return False
            for l in pos["legs"]:
                l["filled_qty"] = 0
                l["entry_price"] = None
            for lf in res.legs:
                _apply_entry_fill(pos, lf.option_symbol, lf.filled_qty, lf.avg_fill_price)
            _event(pos, f"entry confirmed on recovery: {res.reason}")
            return True
        # Crashed after writing the record, before the order id came back:
        # find it by tag. No order with the tag → it never reached the broker.
        tag = order.get("tag")
        if not tag:
            return False
        from tradier_client import find_orders_by_tag
        try:
            found = find_orders_by_tag(tag, strict=True)
        except Exception:
            return False
        if not found:
            _event(pos, "entry order never reached the broker")
            return True
        pos["entry_order"]["order_id"] = str(found[0].get("id", ""))
        return _resolve_uncertain(pos)
    # Legged entries: fills already applied are authoritative; only a leg
    # whose order never resolved needs looking up.
    from tradier_client import find_orders_by_tag
    from order_manager import _interpret
    for sym, info in (order.get("legs") or {}).items():
        if info.get("resolved"):
            continue
        tag = info.get("tag")
        if not tag:
            return False
        try:
            found = find_orders_by_tag(tag, strict=True)
        except Exception:
            return False
        if found:
            r = _interpret(found[0], tag, str(found[0].get("id", "")))
            if r is None:
                return False               # still working at the broker
            px = r.avg_fill_price if r.avg_fill_price > 0 else None
            _apply_entry_fill(pos, sym, int(r.filled_qty), px)
            _event(pos, f"entry leg {sym} confirmed on recovery: {r.reason}")
        info["resolved"] = True
    return True


def apply_recovered_fills(results: list) -> int:
    """Book fills that order_manager recovered for IV-rank constructions."""
    n = 0
    for r in results or []:
        meta = getattr(r, "meta", None) or {}
        cid = meta.get("construction_id")
        if not cid:
            continue
        pos = next((p for p in _load_iv_positions() if p.get("id") == cid), None)
        if not pos:
            continue
        pos = _normalize(pos)
        closing = bool(meta.get("closing"))
        apply = _apply_exit_fill if closing else _apply_entry_fill
        if hasattr(r, "legs"):
            for lf in r.legs:
                apply(pos, lf.option_symbol, lf.filled_qty, lf.avg_fill_price)
        elif getattr(r, "filled_qty", 0):
            px = r.avg_fill_price if r.price_source == "broker" and r.avg_fill_price > 0 else None
            apply(pos, meta.get("option_symbol"), int(r.filled_qty), px)
        _event(pos, f"recovered fill after restart: {getattr(r, 'reason', '')}")
        if not closing and pos.get("status") in ("opening", "uncertain"):
            pos["status"] = "uncertain_recovered"
        _update_iv_position(pos)
        n += 1
    return n


def reconcile_iv_positions() -> int:
    """
    Bring every IV-rank record in line with the broker. Runs at startup and at
    the top of every monitor pass.

      * opening / uncertain → confirm fills from the order; void if nothing
        filled, open / incomplete otherwise.
      * every held leg → reduced to what the broker actually holds; missing
        quantity is booked closed with an UNKNOWN exit price.
      * a record with nothing left held → journaled (P&L unknown if any exit
        price is unknown — never $0) and removed.

    A failed broker read changes nothing. Returns the number of records that
    were finalized.
    """
    positions = [_normalize(p) for p in _load_iv_positions()]
    if not positions or MOCK_MODE:
        return 0
    try:
        # strict=True → a failed broker read raises instead of returning [],
        # so a transient outage can't make us journal every open spread as
        # closed_externally and orphan it from exit management.
        broker_qty = _broker_signed_qty(get_open_positions(strict=True))
    except Exception as e:
        print(f"[IVRank] reconcile: could not query broker: {e}")
        return 0

    finalized = 0
    for pos in positions:
        status = pos.get("status", "open")
        if status in ("opening", "uncertain", "uncertain_recovered"):
            if status != "uncertain_recovered" and not _resolve_uncertain(pos):
                _update_iv_position(pos)
                continue
            _finalize_entry_state(pos)
            if pos["status"] == "void":
                _remove_iv_position(pos["id"])
                print(f"[IVRank] Construction {pos['id']} ({pos['ticker']}) confirmed unfilled — removed")
                continue
            _update_iv_position(pos)
            if pos["status"] == "incomplete":
                _notify_construction(pos, "Incomplete construction (recovered)")
        if _sync_with_broker(pos, broker_qty):
            _update_iv_position(pos)
        if _all_closed(pos) and any(int(l.get("filled_qty", 0)) > 0 for l in pos["legs"]):
            reason = pos.get("exit_reason") or "closed_externally"
            _finalize_close(pos, reason)
            finalized += 1
    return finalized


# --- Main Scanner --------------------------------------------------------------

def run_iv_rank_scan(
    csv_path: str | None = "sp500.csv",
    universe_limit: int = UNIVERSE_LIMIT,
    min_score: int = MIN_SETUP_SCORE,
    output_csv: bool = True,
    progress_cb=None,
) -> list[dict]:
    """
    Full IV Rank scan pipeline.

    1. Load + liquidity-filter universe
    2. Compute IV Rank for each ticker
    3. Score and rank setups
    4. Return sorted list

    Returns list of setup dicts sorted by score descending.
    """
    print("\n" + "=" * 60)
    print("  IV RANK SCANNER  -  Strategy 2")
    print(f"  {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 60 + "\n")

    symbols = load_universe(csv_path=csv_path, limit=universe_limit)
    print(f"[IVRank] Loaded {len(symbols)} symbols")

    liquid = filter_universe(
        symbols=symbols,
        min_price=10.0,
        min_avg_volume=1_000_000,
        min_avg_dollar_volume=20_000_000,
    )
    print(f"[IVRank] {len(liquid)} symbols passed liquidity filter\n")

    results = []

    for ticker in liquid:
        if progress_cb:
            progress_cb()
        ivr = compute_iv_rank(ticker)

        if ivr.get("error") or ivr.get("signal") == "neutral":
            continue

        value   = ivr["signal_value"]
        atm_iv  = ivr["atm_iv"]
        signal  = ivr["signal"]

        score = score_iv_setup(value, atm_iv, signal)
        if score < min_score:
            continue

        result = {
            "ticker":        ticker,
            "setup_score":   score,
            "signal":        signal,
            "signal_metric": ivr["signal_metric"],
            "signal_value":  value,
            "iv_rank":       ivr["iv_rank"],              # TRUE IV rank, None until history exists
            "iv_rank_status": ivr["iv_rank_status"],
            "iv_vs_hv_range": ivr["iv_vs_hv_range"],
            "iv_hv_ratio":   ivr["iv_hv_ratio"],
            "iv_source":     ivr["iv_source"],
            "iv_data_quality": ivr.get("iv_data_quality"),
            "atm_iv":        round(atm_iv * 100, 1),    # display as %
            "hv30_current":  round(ivr["hv30_current"] * 100, 1),
            "hv30_52w_low":  round(ivr["hv30_52w_low"] * 100, 1),
            "hv30_52w_high": round(ivr["hv30_52w_high"] * 100, 1),
        }
        results.append(result)
        print(
            f"[IVRank] [OK] {ticker} | Score: {score}/100 | "
            f"{ivr['signal_metric']}: {value:.1f} | Signal: {signal}"
        )

    results.sort(key=lambda x: x["setup_score"], reverse=True)

    print("\n" + "=" * 60)
    print(f"  TOP IV RANK SETUPS ({len(results)} found)")
    print("=" * 60)
    for i, r in enumerate(results, 1):
        arrow = "[!] SELL PREMIUM" if r["signal"] == "sell_premium" else "[+] BUY PREMIUM"
        print(
            f"\n#{i} {r['ticker']} | Score: {r['setup_score']}/100 | {arrow}"
            f"\n    {r['signal_metric']}: {r['signal_value']:.1f} | "
            f"true IVR: {r['iv_rank'] if r['iv_rank'] is not None else 'n/a'} | "
            f"ATM IV: {r['atm_iv']:.1f}% ({r['iv_source']}) | "
            f"HV30: {r['hv30_current']:.1f}% "
            f"[52W: {r['hv30_52w_low']:.1f}%-{r['hv30_52w_high']:.1f}%]"
        )

    if output_csv and results:
        df = pd.DataFrame(results)
        fname = f"iv_rank_{datetime.datetime.now().strftime('%Y%m%d_%H%M')}.csv"
        df.to_csv(fname, index=False)
        print(f"\n[IVRank] Results saved to {fname}")

    return results


# --- Bot Loop ------------------------------------------------------------------

MONITOR_INTERVAL_SEC = 60


def _manage_positions():
    """Exit management + orphan reconciliation, on their own clock. Runs
    whether or not new entries are allowed."""
    if is_market_session_open(9, 35, 15, 30):
        monitor_iv_rank_positions()
    try:
        import orphan_reconciler
        orphan_reconciler.maybe_reconcile()
    except Exception as e:
        print(f"[IVRank] orphan reconcile failed (non-fatal): {e}")


def run():
    """
    Standalone IV Rank bot loop.
    Scans, scores, and executes IV Rank trades on a repeating timer; positions
    are managed on an independent MONITOR_INTERVAL_SEC clock, including while
    the (slow, yfinance-backed) scan is running.
    """
    print("\n" + "=" * 60)
    print("  IV RANK BOT  -  Strategy 2  -  STARTING")
    print(f"  {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    if MOCK_MODE:
        print("  [!]  MOCK_MODE - no real orders will be placed")
    print("=" * 60)

    # Resolve any in-flight orders from a prior crash, and book fills that
    # belong to IV-rank constructions, before reconciling state.
    try:
        n = apply_recovered_fills(recover_pending_orders())
        if n:
            print(f"[IVRank] Applied {n} recovered fill(s) to construction records")
    except StateCorruption as e:
        # Must precede the catch-all: an unreadable pending ledger means we
        # cannot know what is in flight at the broker.
        abort_on_corruption(e, "iv_rank_bot")
    except Exception as e:
        print(f"[IVRank] Pending-order recovery failed (non-fatal): {e}")

    # Confirm uncertain constructions and drop what closed while we were down.
    try:
        n = reconcile_iv_positions()
        if n:
            print(f"[IVRank] Reconciled {n} IV-rank record(s) against broker")
    except Exception as e:
        print(f"[IVRank] IV position reconciliation failed (non-fatal): {e}")

    # Adopt / classify anything at the broker no book owns.
    try:
        import orphan_reconciler
        print(f"[IVRank] Orphan reconciliation: {orphan_reconciler.reconcile_cycle()}")
    except Exception as e:
        print(f"[IVRank] Orphan reconciliation failed (non-fatal): {e}")

    # Reconcile P&L and halt flag from broker in case of a prior crash today.
    reconcile_from_broker()

    scheduler = MonitorScheduler(_manage_positions, MONITOR_INTERVAL_SEC, name="iv_rank_monitor")
    while True:
        try:
            now = now_est()    # tz-aware, US/Eastern
            if now.weekday() >= 5:
                beat("iv_rank_bot", status="idle")
                scheduler.sleep(3600)
                continue

            # Weekday+window AND the broker clock (holidays / half-days).
            if not is_market_session_open(9, 35, 15, 30, now):
                beat("iv_rank_bot", status="idle")
                scheduler.sleep(60)
                continue

            beat("iv_rank_bot", status="scanning")

            # Manage exits on existing positions BEFORE opening new ones.
            scheduler.run_now()

            setups = run_iv_rank_scan(output_csv=False, progress_cb=scheduler.tick)
            trades = 0
            for setup in setups[:2]:   # Max 2 IV trades per cycle
                if execute_iv_rank_trade(setup):
                    trades += 1
                scheduler.tick()

            print(f"\n[IVRank] Cycle done | Trades: {trades} | "
                  f"Sleeping {SCAN_INTERVAL_SEC}s\n")

        except KeyboardInterrupt:
            print("\n[IVRank] Stopped by user.")
            break
        except Exception as e:
            print(f"[IVRank] Error: {e} - retrying in 60s")
            scheduler.sleep(60)
            continue

        scheduler.sleep(SCAN_INTERVAL_SEC)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="IV Rank Scanner - Strategy 2")
    parser.add_argument("--scan-only", action="store_true",
                        help="Run one scan cycle and print results, no execution")
    parser.add_argument("--limit",     type=int, default=UNIVERSE_LIMIT,
                        help=f"Universe size (default {UNIVERSE_LIMIT})")
    args = parser.parse_args()

    if args.scan_only:
        run_iv_rank_scan(universe_limit=args.limit)
    else:
        run()
