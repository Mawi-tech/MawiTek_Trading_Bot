"""
backtest_iv_rank.py  -  Strategy 2: IV Rank Backtest

Backtests the HV-rank premium selling/buying strategy over a configurable
lookback window using only yfinance daily data (no Tradier required).

Methodology (rebuilt 2026-09):
  1. Download daily prices per ticker (yfinance)
  2. Compute rolling HV30 and its 52-week rank (an HV-rank PROXY — the live
     signal compares implied vol to that range; no historical IV exists here)
  3. Weekly scan with the LIVE thresholds / score floor / credit floor
  4. Signal at close t → entry at open t+1; legs priced with Black-Scholes on
     HV30 (synthetic), repriced on each close
  5. LIVE exit rules (TP / SL / DTE floor), not hold-to-expiry
  6. portfolio_sim takes candidates in time order: sizing from realized equity
     at entry, no forced minimum, concurrency/cash limits, P&L only at exit
     (the old loop added every trade's P&L to equity immediately while walking
     ticker by ticker, so later sizing used future results)

Run:
    python backtest_iv_rank.py
    python backtest_iv_rank.py --days 365
    python backtest_iv_rank.py --tickers AAPL NVDA MSFT --dte 21
"""

import argparse
import datetime
import json
import math

import numpy as np
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv

from portfolio_sim import Candidate, SimConfig, simulate, summarize, cost_sensitivity
from backtest_schema import run_metadata, write_outputs

load_dotenv()

# --- Config -------------------------------------------------------------------

STARTING_CAPITAL   = 50_000
RISK_PER_TRADE_PCT = 0.02       # 2% per trade (matches live bot)
LOOKBACK_DAYS      = 730        # 2 years
SCAN_INTERVAL_DAYS = 7          # Weekly scan cadence
DTE_TARGET         = 30         # Hold period in calendar days

IVR_SELL_THRESHOLD   = 75       # IVR >= 75: sell premium (put spread)
IVR_BUY_THRESHOLD   = 15        # IVR <= 15: buy premium (straddle) — tighter than before
MIN_SETUP_SCORE      = 50
MIN_HV               = 0.15     # Skip near-zero-vol environments
MIN_HV_FOR_STRADDLE  = 0.25    # Straddle only when HV >= 25% (stock must move enough to cover premium)

# Bull-put spread: sell put 5% OTM, buy put 10% OTM
SELL_PUT_OTM = 0.95
BUY_PUT_OTM  = 0.90

UNIVERSE = [
    "AAPL", "MSFT", "NVDA", "AMD", "TSLA", "META", "AMZN", "GOOGL",
    "NFLX", "MU", "AVGO", "PLTR", "QCOM", "ADBE", "CRM", "PYPL",
    "UBER", "SHOP", "PANW", "CRWD", "SNOW", "MRVL", "ANET", "COIN",
    "NET", "DDOG", "TTD", "RBLX", "HOOD", "ABNB",
]


# --- Black-Scholes -----------------------------------------------------------

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_put(S: float, K: float, T: float, iv: float) -> float:
    if T <= 0 or iv <= 0:
        return max(0.0, K - S)
    sqrtT = math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * iv ** 2 * T) / (iv * sqrtT)
    d2 = d1 - iv * sqrtT
    return K * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def _bs_call(S: float, K: float, T: float, iv: float) -> float:
    if T <= 0 or iv <= 0:
        return max(0.0, S - K)
    sqrtT = math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * iv ** 2 * T) / (iv * sqrtT)
    d2 = d1 - iv * sqrtT
    return S * _norm_cdf(d1) - K * _norm_cdf(d2)


# --- IV Rank (HV30 proxy) ----------------------------------------------------

def _compute_hv_rank_series(close: pd.Series) -> tuple[pd.Series, pd.Series]:
    """
    Returns (hv30_series, iv_rank_series) aligned to the close index.
    HV rank = where today's HV30 sits in the 52-week rolling HV range.
    Mirrors compute_iv_rank() in iv_rank_bot.py but vectorised.
    """
    log_ret = np.log(close / close.shift(1))
    hv30    = log_ret.rolling(30).std() * math.sqrt(252)

    hv_52w_low  = hv30.rolling(252).min()
    hv_52w_high = hv30.rolling(252).max()
    iv_range    = hv_52w_high - hv_52w_low

    rank = (hv30 - hv_52w_low) / iv_range.replace(0.0, np.nan) * 100.0
    rank = rank.clip(0.0, 100.0)

    return hv30, rank


def _score(iv_rank: float, hv: float, signal: str) -> int:
    """Port of iv_rank_bot.score_iv_setup() using HV as IV proxy."""
    score = 0
    if signal == "sell_premium":
        if iv_rank >= 95:   score += 50
        elif iv_rank >= 90: score += 40
        elif iv_rank >= 85: score += 30
        else:               score += 20   # >= 75

        if hv >= 0.80:      score += 30
        elif hv >= 0.60:    score += 25
        elif hv >= 0.40:    score += 20
        elif hv >= 0.30:    score += 10

        score += 20   # static DTE-availability bonus

    elif signal == "buy_premium":
        if iv_rank <= 5:    score += 50
        elif iv_rank <= 10: score += 40
        elif iv_rank <= 15: score += 30
        else:               score += 20   # <= 25

        if hv <= 0.15:      score += 30
        elif hv <= 0.20:    score += 25
        elif hv <= 0.25:    score += 20
        elif hv <= 0.30:    score += 10

        score += 20

    return min(score, 100)


# --- Candidate generation (per ticker, ONE unit) ------------------------------
#
# Shared with the live bot (iv_rank_bot): signal thresholds, score floor, the
# bull-put credit/width floor, and the EXIT rules (take profit at SPREAD_TP_PCT
# of credit, stop at SPREAD_SL_MULT × credit, forced exit at IVR_MIN_DTE_EXIT;
# straddle ±STRADDLE_TP/SL_PCT). The old version held every trade to expiry,
# which is not what the live bot does.
#
# NOT shared, and stated plainly:
#   * the signal: live compares IMPLIED vol to the realized-vol range; this
#     backtest has no historical implied vol, so it ranks REALIZED HV30 within
#     its own 52-week range (an HV-rank proxy);
#   * structure: live prefers iron condors; this simulates the bull-put
#     fallback and the long straddle only;
#   * option prices are Black-Scholes on HV30 (synthetic), repriced on closes.

import iv_rank_bot as live

SYNTHETIC_HALF_SPREAD_PCT = 0.03      # of each leg's premium, per side (assumption)
COMMISSION_PER_CONTRACT   = 0.65      # per leg, per side
MAX_CONCURRENT            = 8


def _spread_value(S, sell_k, buy_k, T, iv):
    return _bs_put(S, sell_k, T, iv) - _bs_put(S, buy_k, T, iv)


def candidate_trades(ticker: str, raw: pd.DataFrame, cutoff: datetime.date,
                     scan_interval: int, dte: int) -> list[Candidate]:
    close = raw["Close"].dropna().astype(float)
    opens = raw["Open"].reindex(close.index).astype(float) if "Open" in raw else close
    if len(close) < 300:
        return []
    hv30, rank = _compute_hv_rank_series(close)
    dates = [ts.date() for ts in close.index]
    out: list[Candidate] = []
    i = next((k for k, d in enumerate(dates) if d >= cutoff), None)
    if i is None:
        return []

    while i < len(dates) - 2:
        hv_val, ivr_val = hv30.iloc[i], rank.iloc[i]
        step = scan_interval
        if not (np.isnan(hv_val) or np.isnan(ivr_val)) and live.MIN_ATM_IV <= hv_val <= live.MAX_ATM_IV:
            if ivr_val >= live.IVR_SELL_THRESHOLD:
                signal = "sell_premium"
            elif ivr_val <= live.IVR_BUY_THRESHOLD:
                signal = "buy_premium"
            else:
                signal = None
            if signal and live.score_iv_setup(float(ivr_val), float(hv_val), signal) >= live.MIN_SETUP_SCORE:
                c = _one_candidate(ticker, signal, i, dates, close, opens, float(hv_val), float(ivr_val), dte)
                if c:
                    out.append(c)
                    # no overlapping entries on the same ticker
                    exit_day = datetime.date.fromisoformat(c.exit_time[:10])
                    while i < len(dates) and dates[i] <= exit_day:
                        i += 1
                    continue
        # advance by calendar step
        target = dates[i] + datetime.timedelta(days=step)
        while i < len(dates) and dates[i] < target:
            i += 1
    return out


def _one_candidate(ticker, signal, t, dates, close, opens, hv, ivr_val, dte) -> Candidate | None:
    e = t + 1                                          # enter next session's open
    S0 = float(opens.iloc[e])
    if not np.isfinite(S0) or S0 <= 0:
        return None
    expiry = dates[e] + datetime.timedelta(days=dte)
    T0 = dte / 365.0

    if signal == "sell_premium":
        sell_k, buy_k = S0 * SELL_PUT_OTM, S0 * BUY_PUT_OTM
        sell_px, buy_px = _bs_put(S0, sell_k, T0, hv), _bs_put(S0, buy_k, T0, hv)
        credit = sell_px - buy_px
        width = sell_k - buy_k
        if credit <= 0 or credit < width * live.BULL_PUT_MIN_CREDIT_FRAC:
            return None
        exit_val, reason, k_exit = None, "expiry", None
        for k in range(e, len(dates)):
            days_left = (expiry - dates[k]).days
            S = float(close.iloc[k])
            cost = _spread_value(S, sell_k, buy_k, max(days_left, 0) / 365.0, hv)
            k_exit, exit_val = k, cost
            if cost <= credit * (1 - live.SPREAD_TP_PCT):
                reason = "take_profit"; break
            if cost >= credit * live.SPREAD_SL_MULT:
                reason = "stop_loss"; break
            if days_left <= live.IVR_MIN_DTE_EXIT:
                reason = "dte_exit"; break
        if k_exit is None or k_exit == e and reason == "expiry":
            return None
        legs_prem = sell_px + buy_px + exit_val
        unit_cost = COMMISSION_PER_CONTRACT * 4 + max(legs_prem, 0) * 100 * SYNTHETIC_HALF_SPREAD_PCT
        return Candidate(
            ticker=ticker, signal_time=dates[t].isoformat() + "T16:00",
            entry_time=dates[e].isoformat() + "T09:30",
            exit_time=dates[k_exit].isoformat() + "T16:00",
            unit_capital=width * 100,                       # spread margin
            unit_worst_case=(width - credit) * 100 + unit_cost,
            unit_gross_pnl=(credit - exit_val) * 100, unit_cost=unit_cost,
            meta={"strategy": "iv_rank", "signal": signal, "structure": "bull_put_spread",
                  "hv_rank_proxy": round(ivr_val, 1), "hv30": round(hv, 4),
                  "credit": round(credit, 4), "exit_value": round(exit_val, 4),
                  "exit_reason": reason, "option_pricing": "synthetic_bs_hv"})

    # buy_premium → long ATM straddle
    debit = _bs_call(S0, S0, T0, hv) + _bs_put(S0, S0, T0, hv)
    if debit <= 0:
        return None
    exit_val, reason, k_exit = None, "expiry", None
    for k in range(e, len(dates)):
        days_left = (expiry - dates[k]).days
        S = float(close.iloc[k])
        Tk = max(days_left, 0) / 365.0
        val = _bs_call(S, S0, Tk, hv) + _bs_put(S, S0, Tk, hv)
        k_exit, exit_val = k, val
        pct = (val - debit) / debit
        if pct >= live.STRADDLE_TP_PCT:
            reason = "take_profit"; break
        if pct <= -live.STRADDLE_SL_PCT:
            reason = "stop_loss"; break
        if days_left <= live.IVR_MIN_DTE_EXIT:
            reason = "dte_exit"; break
    if k_exit is None or k_exit == e and reason == "expiry":
        return None
    unit_cost = COMMISSION_PER_CONTRACT * 4 + (debit + exit_val) * 100 * SYNTHETIC_HALF_SPREAD_PCT
    return Candidate(
        ticker=ticker, signal_time=dates[t].isoformat() + "T16:00",
        entry_time=dates[e].isoformat() + "T09:30",
        exit_time=dates[k_exit].isoformat() + "T16:00",
        unit_capital=debit * 100, unit_worst_case=debit * 100 + unit_cost,
        unit_gross_pnl=(exit_val - debit) * 100, unit_cost=unit_cost,
        meta={"strategy": "iv_rank", "signal": signal, "structure": "long_straddle",
              "hv_rank_proxy": round(ivr_val, 1), "hv30": round(hv, 4),
              "debit": round(debit, 4), "exit_value": round(exit_val, 4),
              "exit_reason": reason, "option_pricing": "synthetic_bs_hv"})


# --- Main backtest -----------------------------------------------------------

def run_backtest(
    tickers: list[str] = UNIVERSE,
    lookback_days: int  = LOOKBACK_DAYS,
    scan_interval: int  = SCAN_INTERVAL_DAYS,
    dte: int            = DTE_TARGET,
    starting_capital: float = STARTING_CAPITAL,
    holdout_start: str | None = None,
    embargo_days: int = 0,
) -> dict:
    print("\n" + "=" * 62)
    print("  IV RANK BACKTEST  -  Strategy 2  (chronological portfolio)")
    print(f"  Universe: {len(tickers)} stocks | Lookback: {lookback_days}d | DTE: {dte}")
    print("  Signal: HV-rank PROXY (no historical implied vol); option prices SYNTHETIC")
    print("=" * 62 + "\n")

    today  = datetime.date.today()
    cutoff = today - datetime.timedelta(days=lookback_days)
    dl_start = cutoff - datetime.timedelta(days=400)
    candidates: list[Candidate] = []
    data_rows = {}
    for ticker in tickers:
        try:
            raw = yf.download(ticker, start=dl_start.strftime("%Y-%m-%d"),
                              end=today.strftime("%Y-%m-%d"), interval="1d",
                              progress=False, auto_adjust=True)
            if isinstance(raw.columns, pd.MultiIndex):
                raw.columns = [c[0] for c in raw.columns]
        except Exception as e:
            print(f"[{ticker}] download error: {e}")
            continue
        c = candidate_trades(ticker, raw, cutoff, scan_interval, dte)
        candidates.extend(c)
        if len(raw):
            data_rows[ticker] = {"bars": len(raw), "first": str(raw.index[0].date()),
                                 "last": str(raw.index[-1].date())}
        print(f"[{ticker}] {len(c)} candidates")

    cfg = SimConfig(starting_capital=starting_capital, risk_per_trade_pct=RISK_PER_TRADE_PCT,
                    max_concurrent=MAX_CONCURRENT)
    result = simulate(candidates, cfg)
    for t in result["trades"]:
        t.setdefault("strategy", "iv_rank")
    summary = summarize(result, starting_capital)
    summary["cost_sensitivity"] = cost_sensitivity(candidates, cfg)
    if holdout_start:
        from walk_forward import purged_split
        from analytics_metrics import trade_metrics
        train, test, purged = purged_split(result["trades"], holdout_start, embargo_days)
        summary["holdout"] = {"split": holdout_start, "embargo_days": embargo_days,
                              "purged_overlapping": len(purged),
                              "in_sample": trade_metrics(train), "out_of_sample": trade_metrics(test)}

    print(json.dumps({k: v for k, v in summary.items() if k != "skipped"}, indent=2, default=str))
    print(f"Skipped candidates: {summary['skipped']}")

    meta = run_metadata("iv_rank", {
        "tickers": tickers, "lookback_days": lookback_days, "scan_interval": scan_interval,
        "dte": dte, "starting_capital": starting_capital, "risk_per_trade_pct": RISK_PER_TRADE_PCT,
        "max_concurrent": MAX_CONCURRENT, "sell_threshold": live.IVR_SELL_THRESHOLD,
        "buy_threshold": live.IVR_BUY_THRESHOLD, "tp": live.SPREAD_TP_PCT,
        "sl_mult": live.SPREAD_SL_MULT, "min_dte_exit": live.IVR_MIN_DTE_EXIT,
        "credit_floor": live.BULL_PUT_MIN_CREDIT_FRAC, "half_spread_pct": SYNTHETIC_HALF_SPREAD_PCT,
        "holdout_start": holdout_start,
    }, {"source": "yfinance daily OHLCV (auto_adjust)", "tickers": data_rows,
        "signal": "HV30 rank within its own 52-week range (proxy; live uses implied vol)",
        "option_pricing": "synthetic_bs_hv", "entry_timing": "signal at close t, entry at open t+1"})
    path = write_outputs("iv_rank", result["trades"], summary, meta)
    print(f"[Backtest] Saved -> {path}")
    with open("backtest_iv_rank.json", "w") as f:
        json.dump({"metadata": meta, "summary": summary,
                   "equity_curve": result["equity_curve"], "trades": result["trades"]},
                  f, indent=2, default=str)
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="IV Rank Strategy 2 Backtest")
    parser.add_argument("--tickers", nargs="+", default=UNIVERSE)
    parser.add_argument("--days",    type=int, default=LOOKBACK_DAYS,
                        help=f"Lookback in calendar days (default {LOOKBACK_DAYS})")
    parser.add_argument("--dte",     type=int, default=DTE_TARGET,
                        help=f"Days to expiry at entry (default {DTE_TARGET})")
    parser.add_argument("--holdout-start")
    parser.add_argument("--embargo-days", type=int, default=DTE_TARGET)
    args = parser.parse_args()

    run_backtest(tickers=args.tickers, lookback_days=args.days, dte=args.dte,
                 holdout_start=args.holdout_start, embargo_days=args.embargo_days)
