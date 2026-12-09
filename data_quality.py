"""
data_quality.py — provenance, age and availability of the market data a
decision is based on.

WHY THIS EXISTS
---------------
Every price the bot used was treated as "now" and as production-grade. Neither
is true in this deployment:

  * The Tradier SANDBOX serves DELAYED market data (documented by Tradier), so a
    0-DTE quote can be ~15 minutes old when an entry or stop is evaluated.
  * Sandbox option chains do not reliably carry greeks / implied volatility.
  * A chain row with no timestamp was indistinguishable from a fresh one.

This module makes those facts explicit. Each quote is assessed for age against
the feed's DECLARED delay, and every decision can carry a `data_quality` label
so results produced on delayed/modelled data are never mixed with, or presented
as, production-quality evidence.

POLICY
------
  * Entries: a quote must have a timestamp and be no older than the feed's
    declared delay + ENTRY_MAX_EXTRA_AGE_SEC. Otherwise the entry is refused.
  * Exits: never blocked by data quality — a stale quote is still better than
    holding unmanaged risk — but the exit record carries the label.
  * Nothing substitutes one kind of data for another silently: callers that
    fall back (e.g. a model-derived IV) must say so in their provenance field.

Tradier quote timestamps (`bid_date`, `ask_date`, `trade_date`) are epoch
milliseconds.
"""

from __future__ import annotations

import time

try:
    from tradier_client import TRADIER_SANDBOX, MOCK_MODE
except Exception:          # pragma: no cover - import guard for tooling
    TRADIER_SANDBOX, MOCK_MODE = True, True

# What the feed promises. Sandbox market data is delayed (Tradier documents
# sandbox data as delayed; 15 minutes is the standard delayed-data interval).
SANDBOX_DECLARED_DELAY_SEC = 15 * 60
DECLARED_DELAY_SEC = SANDBOX_DECLARED_DELAY_SEC if TRADIER_SANDBOX else 0

DATA_PROVENANCE = ("mock" if MOCK_MODE else
                   "tradier_sandbox_delayed" if TRADIER_SANDBOX else "tradier_production")

# How much OLDER than the declared delay a quote may be for an entry decision.
# Two minutes covers polling cadence and clock skew; anything older means the
# quote stopped updating (halted, illiquid, or a dead feed).
ENTRY_MAX_EXTRA_AGE_SEC = 120


def is_production_quality() -> bool:
    """True only for a real-time production feed."""
    return DATA_PROVENANCE == "tradier_production"


def quote_timestamp(q: dict) -> float | None:
    """Most recent of bid/ask/trade timestamps, as epoch SECONDS, or None."""
    best = None
    for k in ("bid_date", "ask_date", "trade_date"):
        v = q.get(k) if isinstance(q, dict) else None
        try:
            ts = float(v)
        except (TypeError, ValueError):
            continue
        if ts <= 0:
            continue
        if ts > 1e11:              # epoch milliseconds
            ts /= 1000.0
        best = ts if best is None else max(best, ts)
    return best


def quote_age_seconds(q: dict, now: float | None = None) -> float | None:
    ts = quote_timestamp(q)
    if ts is None:
        return None
    return max(0.0, (now or time.time()) - ts)


def assess_quote(q: dict, purpose: str = "entry", now: float | None = None) -> dict:
    """
    {ok, age_sec, data_quality, provenance, reason}

    data_quality: "realtime" | "delayed" | "stale" | "unknown_age" | "no_market"
    ok is False for an entry on a stale/undated/one-sided quote. For purpose
    "exit", ok is always True (labelled, never blocking).
    """
    bid = _f(q.get("bid")) if isinstance(q, dict) else 0.0
    ask = _f(q.get("ask")) if isinstance(q, dict) else 0.0
    age = quote_age_seconds(q, now)
    if bid <= 0 or ask <= 0 or ask < bid:
        dq, reason = "no_market", f"no two-sided market (bid {bid}, ask {ask})"
    elif age is None:
        dq, reason = "unknown_age", "quote carries no timestamp"
    elif age > DECLARED_DELAY_SEC + ENTRY_MAX_EXTRA_AGE_SEC:
        dq, reason = "stale", f"quote is {age:.0f}s old (feed delay {DECLARED_DELAY_SEC}s)"
    else:
        dq = "delayed" if DECLARED_DELAY_SEC > 0 else "realtime"
        reason = ""
    ok = True if purpose == "exit" else dq in ("realtime", "delayed")
    return {"ok": ok, "age_sec": None if age is None else round(age, 1),
            "data_quality": dq, "provenance": DATA_PROVENANCE, "reason": reason}


def label() -> dict:
    """Provenance stamp for any record produced from current market data."""
    return {"data_provenance": DATA_PROVENANCE,
            "declared_delay_sec": DECLARED_DELAY_SEC,
            "production_quality": is_production_quality()}


def signal_age_ok(signal_ts: float | None, max_extra_sec: float, now: float | None = None) -> tuple[bool, str]:
    """Is a signal computed from bars ending at `signal_ts` still actionable?"""
    if signal_ts is None:
        return False, "signal has no timestamp"
    age = (now or time.time()) - float(signal_ts)
    limit = DECLARED_DELAY_SEC + max_extra_sec
    if age > limit:
        return False, f"signal is {age / 60:.1f} min old (limit {limit / 60:.1f} min)"
    return True, ""


def _f(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0
