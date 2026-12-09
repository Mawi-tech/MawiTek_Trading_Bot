"""
backtest_pead.py  —  Strategy 4: Post-Earnings / News-Drift Backtest

Validates the pead_scanner drift signal over years of daily history using
yfinance data (no Tradier — the free tier lacks multi-year history) and a
Black-Scholes option model so the multi-day hold pays realistic theta.

Methodology:
  1. Download daily OHLCV per ticker (yfinance).
  2. Walk forward day by day; at each day run the LIVE detector
     pead_scanner.detect_drift(df, as_of=t) — so the backtest validates the
     exact production signal.
  3. A signal (known after the close of day t) becomes a ONE-contract
     candidate entered at the next session's OPEN: an ATM option in the drift
     direction priced with Black-Scholes using historical vol (SYNTHETIC — no
     option quotes are used anywhere).
  4. Each candidate is repriced on later closes and exits on take-profit /
     stop-loss / drift-fade / min-DTE / max-hold. Costs (commission + an
     assumed half-spread per side) are carried separately.
  5. portfolio_sim then takes candidates IN TIME ORDER against one account:
     sizing from realized equity at entry, no forced minimum contract,
     concurrency / one-per-ticker / exposure / cash limits, P&L credited only
     at exit. Output includes skipped-candidate reasons, concentration, cost
     sensitivity, optional purged hold-out split, and run metadata.

  The saved 2026-07 PEAD CSVs predate this: they forced >=1 contract (96 of 97
  entries exceeded the $200 budget) and entered at the signal bar's close.

Run:
    python backtest_pead.py
    python backtest_pead.py --days 1095 --tickers AAPL NVDA TSLA
    python backtest_pead.py --tp 0.6 --sl 0.35 --max-hold 10 --show-trades
"""

import argparse
import datetime
import math

import numpy as np
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv

import pead_scanner as ps
from pead_scanner import detect_drift
from portfolio_sim import Candidate, SimConfig, simulate, summarize, cost_sensitivity
from backtest_schema import run_metadata, write_outputs

load_dotenv()


# ─── Config ──────────────────────────────────────────────────────────────────

STARTING_CAPITAL   = 10_000.0
RISK_PER_TRADE_PCT = 0.02      # 2% of equity per trade (swing sizing)
LOOKBACK_DAYS      = 730       # ~2 years of daily history

DTE_ENTRY          = 21        # calendar days to expiry at entry
TAKE_PROFIT_PCT    = 0.80      # exit at +80% on the option (validated)
STOP_LOSS_PCT      = 0.35      # exit at -35% on the option
MAX_HOLD_DAYS      = 12        # trading-day time stop
MIN_DTE_EXIT       = 3         # bail when this few calendar days remain
COOLDOWN_DAYS      = 5         # don't re-enter the same name for N trading days

COMMISSION_PER_CONTRACT = 0.65
MAX_CONCURRENT          = 8     # mirrors risk_manager.MAX_SWING_POSITIONS (shared with iv_rank etc. live)

DEFAULT_UNIVERSE = [
    "AAPL", "MSFT", "NVDA", "AMD", "TSLA", "META", "AMZN", "GOOGL",
    "NFLX", "MU", "AVGO", "PLTR", "QCOM", "ADBE", "CRM", "PYPL",
    "UBER", "SHOP", "PANW", "CRWD", "SNOW", "MRVL", "ANET", "COIN",
    "NET", "DDOG", "TTD", "RBLX", "HOOD", "ABNB",
]


# ─── Black-Scholes (ATM call/put) ────────────────────────────────────────────

def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_price(S: float, K: float, T: float, iv: float, is_call: bool) -> float:
    """Black-Scholes price (r=0). Intrinsic value at/after expiry."""
    if T <= 0 or iv <= 0:
        return max(0.0, (S - K) if is_call else (K - S))
    sqrt_t = math.sqrt(T)
    d1 = (math.log(S / K) + 0.5 * iv ** 2 * T) / (iv * sqrt_t)
    d2 = d1 - iv * sqrt_t
    if is_call:
        return S * _norm_cdf(d1) - K * _norm_cdf(d2)
    return K * _norm_cdf(-d2) - S * _norm_cdf(-d1)


def _hist_vol(close: pd.Series, end_idx: int, window: int = 20) -> float:
    """Annualised historical volatility from daily returns before end_idx."""
    rets = close.pct_change(fill_method=None).iloc[max(0, end_idx - window):end_idx]
    if len(rets) < 5:
        return 0.40
    daily = float(rets.std())
    return max(0.10, daily * math.sqrt(252))


# ─── Candidate generation (per ticker, per ONE contract) ─────────────────────
#
# Timing: detect_drift(df, as_of=t) uses bar t's CLOSE, so the signal is only
# knowable after the close of day t. The trade is entered at the NEXT
# session's OPEN (day t+1), priced there; exits are checked on each later
# close. (The previous version entered at the signal bar's own close.)
#
# Costs per contract, per side: commission + half the bid/ask spread. The
# spread is an ASSUMPTION (synthetic options have no quotes); the cost
# sensitivity table reruns the same candidates at 0×–3× these costs.
SYNTHETIC_HALF_SPREAD_PCT = 0.03      # of premium, per side


def candidate_trades(ticker: str, df: pd.DataFrame, tp: float, sl: float,
                     max_hold: int, spy_bear: dict | None = None) -> list[Candidate]:
    """Every tradable drift signal for one ticker, as a one-contract candidate."""
    if df.empty or len(df) < ps.VOL_BASELINE_DAYS + 30:
        return []
    if ticker.upper() in ps.INVERSE_ETF_LIST:
        return []

    close = df["Close"]
    opens = df["Open"] if "Open" in df else close
    out: list[Candidate] = []
    last_signal = -COOLDOWN_DAYS - 1

    for t in range(ps.VOL_BASELINE_DAYS + 2, len(df) - 2):
        if t - last_signal < COOLDOWN_DAYS:
            continue
        bearish_allowed = bool(spy_bear.get(df.index[t].date(), False)) if spy_bear else False
        setup = detect_drift(df, as_of=t, bearish_allowed=bearish_allowed)
        if not setup:
            continue
        last_signal = t

        e = t + 1                                   # entry session
        is_call = setup["direction"] == "bullish"
        spot = float(opens.iloc[e])
        if not np.isfinite(spot) or spot <= 0:
            continue
        strike = spot                               # ATM at entry
        iv = _hist_vol(close, t + 1)                # vol known at the signal close
        entry_date = df.index[e].date()
        expiry_date = entry_date + datetime.timedelta(days=DTE_ENTRY)
        entry_prem = _bs_price(spot, strike, DTE_ENTRY / 365.0, iv, is_call)
        if entry_prem <= 0.05:
            continue

        exit_prem, exit_reason, exit_idx = entry_prem, "time", e
        prev_close_level = setup["prev_close"]
        last = min(e + max_hold - 1, len(df) - 1)
        for k in range(e, last + 1):
            s_k = float(close.iloc[k])
            if not np.isfinite(s_k) or s_k <= 0:
                break
            days_left = (expiry_date - df.index[k].date()).days
            val = _bs_price(s_k, strike, max(0.0, days_left / 365.0), iv, is_call)
            exit_prem, exit_idx = val, k
            pnl_pct = (val - entry_prem) / entry_prem
            if pnl_pct >= tp:
                exit_reason = "take_profit"; break
            if pnl_pct <= -sl:
                exit_reason = "stop_loss"; break
            if (is_call and s_k <= prev_close_level) or ((not is_call) and s_k >= prev_close_level):
                exit_reason = "drift_fade"; break
            if days_left <= MIN_DTE_EXIT:
                exit_reason = "dte"; break
        if exit_idx == e and exit_reason == "time":
            exit_idx = min(e + 1, len(df) - 1)      # a hold must end after it starts

        unit_cost = (COMMISSION_PER_CONTRACT * 2
                     + (entry_prem + exit_prem) * 100 * SYNTHETIC_HALF_SPREAD_PCT)
        out.append(Candidate(
            ticker=ticker,
            signal_time=df.index[t].date().isoformat() + "T16:00",
            entry_time=entry_date.isoformat() + "T09:30",
            exit_time=df.index[exit_idx].date().isoformat() + "T16:00",
            unit_capital=entry_prem * 100 + COMMISSION_PER_CONTRACT,
            unit_worst_case=entry_prem * 100 + unit_cost,
            unit_gross_pnl=(exit_prem - entry_prem) * 100,
            unit_cost=unit_cost,
            meta={"strategy": "pead", "direction": setup["direction"],
                  "conviction": setup["conviction"], "score": setup["setup_score"],
                  "event_move": setup["event_move"], "move_z": setup["move_z"],
                  "held_frac": setup["held_frac"], "exit_reason": exit_reason,
                  "entry_price": round(entry_prem, 4), "exit_price": round(exit_prem, 4),
                  "option_pricing": "synthetic_bs_hv"},
        ))
    return out


# ─── Market-Regime Series (gates the bearish side) ───────────────────────────

def _load_spy_regime(days: int) -> dict:
    """
    Map date -> True when SPY closed below its 200-day SMA (a bear regime).

    Pulls SPY with extra history so the 200-day SMA is valid from the start of
    the backtest window. Returns {} (treated as all-bull / long-only) on failure.
    """
    start = (datetime.date.today() - datetime.timedelta(days=days + 320)).isoformat()
    try:
        spy = yf.download(ps.REGIME_TICKER, start=start, progress=False, auto_adjust=True)
        if spy.empty:
            return {}
        if isinstance(spy.columns, pd.MultiIndex):
            spy.columns = spy.columns.get_level_values(0)
        close = spy["Close"]
        sma = close.rolling(ps.REGIME_SMA_DAYS).mean()
        bear = close < sma          # NaN SMA (first 200 bars) compares False
        return {idx.date(): bool(v) for idx, v in bear.items()}
    except Exception as e:
        print(f"  SPY regime download failed ({e}) — backtest will be long-only")
        return {}


# ─── Multi-Ticker Backtest (chronological portfolio) ─────────────────────────

def run_backtest(tickers: list[str], days: int, tp: float, sl: float,
                 max_hold: int, show_trades: bool = False,
                 holdout_start: str | None = None, embargo_days: int = 0,
                 write: bool = True) -> dict:
    print("\n" + "=" * 72)
    print("  PEAD / NEWS-DRIFT BACKTEST  —  Strategy 4  (chronological portfolio)")
    print(f"  Tickers: {len(tickers)}  |  Lookback: {days}d  |  "
          f"DTE: {DTE_ENTRY}  |  TP +{tp:.0%} / SL -{sl:.0%} / hold {max_hold}d")
    print("  Option prices: SYNTHETIC (Black-Scholes on historical vol) — not an executable-edge test")
    spy_bear = _load_spy_regime(days) if ps.BEARISH_REGIME_FILTER else {}
    print("=" * 72)

    start = (datetime.date.today() - datetime.timedelta(days=days)).isoformat()
    candidates: list[Candidate] = []
    data_rows = {}
    for idx, ticker in enumerate(tickers, 1):
        try:
            df = yf.download(ticker, start=start, progress=False, auto_adjust=True)
            if df.empty:
                continue
            if isinstance(df.columns, pd.MultiIndex):
                df.columns = df.columns.get_level_values(0)
            df = df.rename(columns=str.title)[["Open", "High", "Low", "Close", "Volume"]]
        except Exception as e:
            print(f"  [{idx}/{len(tickers)}] {ticker}: download failed ({e})")
            continue
        c = candidate_trades(ticker, df, tp, sl, max_hold, spy_bear=spy_bear)
        candidates.extend(c)
        data_rows[ticker] = {"bars": len(df), "first": str(df.index[0].date()),
                             "last": str(df.index[-1].date())}
        print(f"  [{idx}/{len(tickers)}] {ticker:6s} — {len(c)} candidates")

    cfg = SimConfig(starting_capital=STARTING_CAPITAL, risk_per_trade_pct=RISK_PER_TRADE_PCT,
                    max_concurrent=MAX_CONCURRENT)
    result = simulate(candidates, cfg)
    for t in result["trades"]:
        t.setdefault("strategy", "pead")
    summary = summarize(result, STARTING_CAPITAL)
    summary["cost_sensitivity"] = cost_sensitivity(candidates, cfg)
    if holdout_start:
        from walk_forward import purged_split
        train, test, purged = purged_split(result["trades"], holdout_start, embargo_days)
        from analytics_metrics import trade_metrics
        summary["holdout"] = {"split": holdout_start, "embargo_days": embargo_days,
                              "purged_overlapping": len(purged),
                              "in_sample": trade_metrics(train), "out_of_sample": trade_metrics(test)}
    _summary(summary)
    if show_trades:
        for t in result["trades"]:
            print(f"  {t['ticker']:6s} {t['entry_time'][:10]} x{t['contracts']:<3d} "
                  f"{t['exit_reason']:12s} {t['pnl_dollar']:+9.2f}")
    if write:
        meta = run_metadata("pead", {
            "tickers": tickers, "days": days, "tp": tp, "sl": sl, "max_hold": max_hold,
            "dte_entry": DTE_ENTRY, "starting_capital": STARTING_CAPITAL,
            "risk_per_trade_pct": RISK_PER_TRADE_PCT, "max_concurrent": MAX_CONCURRENT,
            "commission": COMMISSION_PER_CONTRACT, "half_spread_pct": SYNTHETIC_HALF_SPREAD_PCT,
            "bearish_regime_filter": ps.BEARISH_REGIME_FILTER, "holdout_start": holdout_start,
        }, {"source": "yfinance daily OHLCV (auto_adjust)", "tickers": data_rows,
            "option_pricing": "synthetic_bs_hv",
            "entry_timing": "signal at close t, entry at open t+1"})
        path = write_outputs("pead", result["trades"], summary, meta)
        print(f"  Saved -> {path}")
    return {"summary": summary, "trades": result["trades"]}


def _summary(s: dict) -> None:
    print("\n" + "=" * 72)
    print("  PEAD BACKTEST SUMMARY (portfolio-constrained, synthetic option prices)")
    print("=" * 72)
    print(f"  Candidates: {s['candidates']}  |  Taken: {s['taken']}  |  Skipped: {s['skipped']}")
    print(f"  Trades: {s['trades']}  |  Win rate: {s['win_rate']:.1f}%  |  PF: {s['profit_factor']}  |  "
          f"Net: ${s['net_pnl']:+,.2f}  |  Return: {s['return_pct']:+.1f}%  |  "
          f"MaxDD: {s['max_drawdown_pct']:.1f}%")
    print(f"  Concentration: {s['concentration']}")
    print("  Cost sensitivity:")
    for row in s.get("cost_sensitivity", []):
        print(f"    costs ×{row['cost_multiplier']:<3} net ${row['net_pnl']:+,.2f}  PF {row['profit_factor']}")
    if "holdout" in s:
        h = s["holdout"]
        print(f"  Held-out from {h['split']} (purged {h['purged_overlapping']} overlapping): "
              f"in-sample exp ${h['in_sample']['expectancy']} vs out-of-sample exp "
              f"${h['out_of_sample']['expectancy']}")
    print("=" * 72 + "\n")


# ─── CLI ─────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="PEAD / news-drift backtest — Strategy 4")
    parser.add_argument("--tickers", nargs="+", default=DEFAULT_UNIVERSE)
    parser.add_argument("--days", type=int, default=LOOKBACK_DAYS)
    parser.add_argument("--tp", type=float, default=TAKE_PROFIT_PCT)
    parser.add_argument("--sl", type=float, default=STOP_LOSS_PCT)
    parser.add_argument("--max-hold", type=int, default=MAX_HOLD_DAYS)
    parser.add_argument("--show-trades", action="store_true")
    parser.add_argument("--holdout-start", help="YYYY-MM-DD: report in/out-of-sample split here")
    parser.add_argument("--embargo-days", type=int, default=MAX_HOLD_DAYS)
    parser.add_argument("--long-only", action="store_true",
                        help="Disable the regime-gated bearish side (A/B baseline)")
    args = parser.parse_args()

    if args.long_only:
        ps.BEARISH_REGIME_FILTER = False

    run_backtest(args.tickers, args.days, args.tp, args.sl, args.max_hold,
                 show_trades=args.show_trades, holdout_start=args.holdout_start,
                 embargo_days=args.embargo_days)
