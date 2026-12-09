"""
bounce_scanner.py  —  Strategy 5: Capitulation-Bounce signal.

The bot's bear-market offense. It reuses the EXACT oversold down-gap that the
failed PEAD short used (pead_scanner.detect_drift's "bearish" setup), but:

  1. only fires in a BEAR regime (SPY < 200-day SMA), and
  2. frames it as a LONG opportunity — in a bear market that gap is capitulation
     that snaps back, so we BUY the bounce instead of shorting a drift that
     doesn't happen.

Hard-gated to bear regimes because the identical setup LOSES in a bull market
(there a down-gap is genuine bad news that keeps falling). The saved
backtest_bounce.py result (~54% win, PF ~3 in bear regimes over 4 years) was
produced with synthetic Black-Scholes option prices, per-ticker sequential
simulation and a forced minimum of one contract; it is NOT evidence of an
executable edge (see docs/REPAIR_REPORT_2026-09.md).

WHAT THE LIVE RULE ACTUALLY DOES — READ THIS
--------------------------------------------
detect_drift only returns a "bearish" setup when the down-gap has HELD (at
least MIN_HOLD_FRAC of the move still in place at the latest close) and,
with REQUIRE_TREND_ALIGNMENT, when the 50-day trend is ALSO down. Those are
the conditions of a bearish CONTINUATION. This scanner takes exactly that
setup and flips it into a bullish trade (long calls). Nothing in the rule
requires evidence that a reversal has started: no up-close, no reclaim of the
prior day's high, no oversold reading. The trade is a bet that a move which is
still holding, in a falling trend, will snap back.

That may or may not be an edge; the point is that the rule does not look for
the thing its name describes. Alternatives that DO require reversal evidence
are implemented below behind research flags that are OFF by default. They
change which trades are taken and are unvalidated — enable them only in
backtest_bounce.py (--require-reversal / --require-up-close) and promote one
only with out-of-sample evidence.
"""

from logger import get_logger
from market_regime import is_bear_market
import pead_scanner as ps

log = get_logger("bounce_scanner")

# Reuse PEAD's quality floor — same detector, same threshold.
MIN_SETUP_SCORE = ps.MIN_SETUP_SCORE

# ── Research flags (OFF — unvalidated alternatives, see module docstring) ─────
# Require the latest close to exceed the PRIOR session's high (a reclaim).
RESEARCH_REQUIRE_REVERSAL_CONFIRMATION = False
# Require the latest session to close UP versus the prior close.
RESEARCH_REQUIRE_UP_CLOSE = False


def reversal_confirmed(df, as_of: int | None = None, *, require_reclaim: bool = False,
                       require_up_close: bool = False) -> bool:
    """
    PURE: does bar `as_of` show the reversal evidence the research flags ask
    for? True when no evidence is required. Used identically by the live scan
    and backtest_bounce.py so a research run tests the exact live rule.
    """
    if not (require_reclaim or require_up_close):
        return True
    if df is None or len(df) < 2:
        return False
    t = (len(df) - 1) if as_of is None else as_of
    if t < 1:
        return False
    close_t = float(df["Close"].iloc[t])
    if require_up_close and not close_t > float(df["Close"].iloc[t - 1]):
        return False
    if require_reclaim and not close_t > float(df["High"].iloc[t - 1]):
        return False
    return True


def scan_ticker(ticker: str) -> dict | None:
    """
    A bear-regime oversold down-gap, returned as a LONG bounce setup, or None.

    Reuses pead_scanner.scan_ticker (with the daily-bar cache and detect_drift),
    passing bearish_allowed=True so the oversold down-gap is surfaced — then
    re-frames it as a long bounce. The caller only invokes this in a bear regime.
    """
    setup = ps.scan_ticker(ticker, bearish_allowed=True)
    if not setup or setup.get("direction") != "bearish":
        return None
    if RESEARCH_REQUIRE_REVERSAL_CONFIRMATION or RESEARCH_REQUIRE_UP_CLOSE:
        df = ps._fetch_daily_cached(ticker, ps.DAILY_LOOKBACK_DAYS)
        if not reversal_confirmed(df, require_reclaim=RESEARCH_REQUIRE_REVERSAL_CONFIRMATION,
                                  require_up_close=RESEARCH_REQUIRE_UP_CLOSE):
            return None
    # The setup is a bearish CONTINUATION (the gap held, the trend is down);
    # it is traded as a bounce WITHOUT reversal confirmation unless a research
    # flag above is enabled. Recorded so every trade says which rule it used.
    setup["entry_rule"] = ("continuation_flip" if not (RESEARCH_REQUIRE_REVERSAL_CONFIRMATION
                                                       or RESEARCH_REQUIRE_UP_CLOSE)
                           else "research_reversal_confirmed")
    # Re-frame the bearish down-gap as a long bounce (we buy calls on the rebound).
    # Overwrite `direction` (not just add `trade_direction`) — alert/dashboard code
    # reads `direction` directly, and a stale "bearish" here made a long-call setup
    # display as a sell signal.
    setup["signal"] = "capitulation_bounce"
    setup["direction"] = "bullish"
    setup["trade_direction"] = "bullish"
    setup["trade_style"] = "swing"      # days-long bounce hold
    setup["style_reason"] = (f"swing: bear-regime capitulation bounce — oversold "
                             f"{setup['event_move']:+.1f}% gap {setup['days_since']}d ago, "
                             f"buying the snapback ({setup['conviction']} conviction)")
    return setup


def run_bounce_scan(csv_path: str | None = "sp500.csv",
                    universe_limit: int = 120,
                    min_score: int = MIN_SETUP_SCORE,
                    rotation_key: str | None = None,
                    progress_cb=None) -> list[dict]:
    """
    Scan for bounce setups — but ONLY in a bear regime (returns [] otherwise, so
    the strategy is dormant in bull markets where this trade loses).
    """
    if not is_bear_market():
        log.info("Bull/neutral regime — bounce scanner idle (this trade only wins in bear markets).")
        return []

    from universe import load_universe
    from market_filter import filter_universe

    symbols = load_universe(csv_path=csv_path, limit=universe_limit, rotation_key=rotation_key)
    liquid  = filter_universe(symbols, min_price=5.0,
                              min_avg_volume=1_000_000,
                              min_avg_dollar_volume=20_000_000)
    print(f"[Bounce Scanner] BEAR regime — scanning {len(liquid)} liquid symbols for capitulation\n")

    results = []
    for ticker in liquid:
        if progress_cb:
            progress_cb()
        s = scan_ticker(ticker)
        if s and s["setup_score"] >= min_score:
            results.append(s)
            print(f"[Bounce Scanner] ✅ {ticker} | bounce | score {s['setup_score']} | "
                  f"gap {s['event_move']:+.1f}% {s['days_since']}d ago | {s['conviction']}")

    results.sort(key=lambda s: s["setup_score"], reverse=True)
    print(f"\n[Bounce Scanner] {len(results)} capitulation-bounce setups\n")
    return results


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Capitulation-bounce scanner — Strategy 5")
    parser.add_argument("--limit", type=int, default=120)
    parser.add_argument("--min-score", type=int, default=MIN_SETUP_SCORE)
    args = parser.parse_args()
    run_bounce_scan(universe_limit=args.limit, min_score=args.min_score)
