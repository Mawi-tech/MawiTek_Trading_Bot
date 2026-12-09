"""
tradier_client.py

Tradier API wrapper for options trading.
Handles authentication, account data, options chain,
and order placement/management.

Includes a MOCK_MODE guard: when TRADIER_API_KEY or TRADIER_ACCOUNT_ID
is unset, account/order calls return safe empty/default values instead
of making (and failing with 401) HTTP requests. This lets the bot run
in scan-only mode without credentials.

To enable real Tradier access, set in .env:
  TRADIER_API_KEY=<your_key>
  TRADIER_ACCOUNT_ID=<your_account_id>
  TRADIER_SANDBOX=true   # false for live

Docs: https://documentation.tradier.com
"""

import os
import time
import requests
from datetime import datetime

# ─── Auto-load .env so any entry point gets credentials ────────────────────────
# We do this at import time, BEFORE reading any TRADIER_* vars, so every
# script that touches the broker (executor, hft_executor, dashboard_state,
# sandbox_validator) picks up the same credentials without having to call
# load_dotenv() themselves.
try:
    from dotenv import load_dotenv
    _env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if os.path.exists(_env_path):
        load_dotenv(_env_path, override=False)
except ImportError:
    pass   # python-dotenv not installed — fall back to OS env vars only


# ─── Config ────────────────────────────────────────────────────────────────────

TRADIER_API_KEY    = os.getenv("TRADIER_API_KEY", "")
TRADIER_ACCOUNT_ID = os.getenv("TRADIER_ACCOUNT_ID", "")

# Sandbox for testing, production for live
TRADIER_SANDBOX    = os.getenv("TRADIER_SANDBOX", "true").lower() == "true"

# If credentials are missing, run in MOCK_MODE — the rest of the bot
# can still scan, write dashboard state, and exercise its risk-management
# math against a dummy $10K equity.
MOCK_MODE = (not TRADIER_API_KEY) or (not TRADIER_ACCOUNT_ID)

if MOCK_MODE:
    print(
        "[Tradier] No API key/account configured — running in MOCK_MODE. "
        "Account & order calls will return safe defaults. "
        "Set TRADIER_API_KEY and TRADIER_ACCOUNT_ID in .env to enable live calls."
    )

BASE_URL = (
    "https://sandbox.tradier.com/v1"
    if TRADIER_SANDBOX
    else "https://api.tradier.com/v1"
)

HEADERS = {
    "Authorization": f"Bearer {TRADIER_API_KEY}",
    "Accept": "application/json",
}

# Default mock equity used for risk sizing when no broker is connected
MOCK_EQUITY = 10_000.0


class BrokerReadError(Exception):
    """
    A broker read genuinely FAILED (network / HTTP / parse / empty-where-
    impossible), as opposed to succeeding with a legitimately empty result.

    Most read helpers return a safe default ([] / 0) on error so display and
    counting callers degrade gracefully. But some callers MUST NOT act on a
    false "empty" — e.g. position reconciliation, which would journal every
    open position as "closed_externally" and stop managing it if a transient
    failure looked like "no positions". Those callers pass strict=True and
    catch this exception to bail out (no-op) instead. See the 2026-06 incident
    where a failed balance read poisoned the equity curve.
    """


# ─── Account ───────────────────────────────────────────────────────────────────

def get_account_balance(strict: bool = False) -> dict:
    """
    Returns account balances including total equity, cash, and option
    buying power. In MOCK_MODE returns a flat $10K account.

    strict=False (default): returns all-zeros on a failed read (back-compat;
      callers already guard equity <= 0 by failing closed).
    strict=True: raises BrokerReadError on a failed read OR a parsed-but-
      unusable response (total_equity <= 0). Use when a wrong equity number
      would corrupt persisted state (equity curve, daily-P&L baseline).
    """
    if MOCK_MODE:
        return {
            "total_equity":       MOCK_EQUITY,
            "option_buying_power": MOCK_EQUITY,
            "cash":               MOCK_EQUITY,
        }

    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/balances"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        r.raise_for_status()
        data = r.json()
        balances = data.get("balances", {})

        result = {
            "total_equity":       float(balances.get("total_equity", 0)),
            "option_buying_power": float(balances.get("option_short_value", 0)
                                         or balances.get("net_value", 0)),
            "cash":               float(balances.get("cash", {}).get("cash_available", 0)),
        }
    except Exception as e:
        print(f"[Tradier] Error fetching balance: {e}")
        if strict:
            raise BrokerReadError(f"balance read failed: {e}") from e
        return {"total_equity": 0, "option_buying_power": 0, "cash": 0}

    # A 200 that parses but reports no equity is still unusable (a partial /
    # malformed balances payload). Treat it as a failed read in strict mode.
    if strict and result["total_equity"] <= 0:
        raise BrokerReadError(
            f"balance read returned unusable total_equity={result['total_equity']}"
        )
    return result


def _safe_inner(container, outer_key: str, inner_key: str) -> list:
    """
    Tradier sometimes returns the literal string "null" (or null) when an
    inner collection is empty — e.g. `"orders": "null"` or `"orders": null`.
    Defensively unwrap to always return a list of dicts.
    """
    outer = container.get(outer_key, {})
    if not isinstance(outer, dict):
        return []
    inner = outer.get(inner_key, [])
    if inner in (None, "null", ""):
        return []
    if isinstance(inner, dict):
        return [inner]
    if isinstance(inner, list):
        return inner
    return []


def get_open_positions(strict: bool = False) -> list[dict]:
    """
    All current open positions. In MOCK_MODE returns [].

    strict=False (default): returns [] on a failed read (back-compat; safe for
      display / counting callers that self-correct on the next cycle).
    strict=True: raises BrokerReadError on a failed read, so reconciliation
      never mistakes a transient API failure for "no positions" and journals
      every still-open position as closed_externally. A genuinely-empty
      response (account really holds nothing) still returns [] — only a
      failure raises.
    """
    if MOCK_MODE:
        return []

    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/positions"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        r.raise_for_status()
        return _safe_inner(r.json(), "positions", "position")
    except Exception as e:
        print(f"[Tradier] Error fetching positions: {e}")
        if strict:
            raise BrokerReadError(f"positions read failed: {e}") from e
        return []


def get_orders_today() -> list[dict]:
    """Orders placed today. In MOCK_MODE returns []."""
    if MOCK_MODE:
        return []

    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/orders"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        r.raise_for_status()
        orders = _safe_inner(r.json(), "orders", "order")
        today  = datetime.now().strftime("%Y-%m-%d")
        return [
            o for o in orders
            if isinstance(o, dict) and str(o.get("transaction_date", "")).startswith(today)
        ]
    except Exception as e:
        print(f"[Tradier] Error fetching orders: {e}")
        return []


# Order statuses that mean the order is still working at the broker.
_WORKING_ORDER_STATUSES = {"open", "pending", "partially_filled", "submitted", "accepted", "calculated", "queued"}


def get_open_orders(strict: bool = False) -> list[dict]:
    """
    All currently working (cancelable) orders. MOCK_MODE returns [].

    strict=True raises BrokerReadError on a failed read. Callers that use the
    answer to decide whether it is safe to SEND an order (e.g. "is a close for
    this leg already working?") must pass strict, or a transient failure reads
    as "nothing working" and a duplicate order goes out.
    """
    if MOCK_MODE:
        return []

    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/orders"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        r.raise_for_status()
        orders = _safe_inner(r.json(), "orders", "order")
        return [
            o for o in orders
            if isinstance(o, dict) and str(o.get("status", "")).lower() in _WORKING_ORDER_STATUSES
        ]
    except Exception as e:
        print(f"[Tradier] Error fetching open orders: {e}")
        if strict:
            raise BrokerReadError(f"open-orders read failed: {e}") from e
        return []


def working_order_symbols(orders: list[dict]) -> set[str]:
    """Every option symbol with a working order, including multileg legs."""
    out: set[str] = set()
    for o in orders or []:
        if not isinstance(o, dict):
            continue
        if o.get("option_symbol"):
            out.add(str(o["option_symbol"]))
        legs = o.get("leg") or []
        if isinstance(legs, dict):
            legs = [legs]
        for leg in legs:
            if isinstance(leg, dict) and leg.get("option_symbol"):
                out.add(str(leg["option_symbol"]))
    return out


# ─── Options Chain ─────────────────────────────────────────────────────────────

def get_options_expirations(ticker: str) -> list[str]:
    """Available expiration dates for a ticker. MOCK_MODE returns []."""
    if MOCK_MODE:
        return []

    url = f"{BASE_URL}/markets/options/expirations"
    params = {"symbol": ticker, "includeAllRoots": "true"}
    try:
        r = requests.get(url, headers=HEADERS, params=params, timeout=10)
        r.raise_for_status()
        data = r.json()
        dates = data.get("expirations", {}).get("date", [])
        return dates if isinstance(dates, list) else [dates]
    except Exception as e:
        print(f"[Tradier] Error fetching expirations for {ticker}: {e}")
        return []


def get_options_chain(ticker: str, expiration: str) -> list[dict]:
    """Full options chain. MOCK_MODE returns []."""
    if MOCK_MODE:
        return []

    url = f"{BASE_URL}/markets/options/chains"
    params = {
        "symbol":     ticker,
        "expiration": expiration,
        "greeks":     "true",
    }
    try:
        r = requests.get(url, headers=HEADERS, params=params, timeout=10)
        r.raise_for_status()
        data = r.json()
        options = data.get("options", {}).get("option", [])
        return options if isinstance(options, list) else [options]
    except Exception as e:
        print(f"[Tradier] Error fetching chain for {ticker} {expiration}: {e}")
        return []


def get_option_mid(option_symbol: str, underlying: str, expiration: str) -> float:
    """
    Live mid price for one option contract, looked up from its chain.

    Returns (bid + ask) / 2 when both sides quote; falls back to whichever
    single side is available; 0.0 if the contract can't be priced. This is the
    one place option mid-pricing lives — position_manager, equity_tracker,
    dashboard_state and iv_rank_bot all use it.
    """
    try:
        for contract in get_options_chain(underlying, expiration):
            if contract.get("symbol") == option_symbol:
                bid = float(contract.get("bid", 0) or 0)
                ask = float(contract.get("ask", 0) or 0)
                if bid > 0 and ask > 0:
                    return (bid + ask) / 2
                return ask or bid or 0.0
    except Exception as e:
        print(f"[Tradier] Error pricing {option_symbol}: {e}")
    return 0.0


def get_quotes(symbols: list[str]) -> dict[str, float]:
    """
    Last price for MANY stocks in one call (Tradier /markets/quotes takes a
    comma-separated list). Returns {symbol: price}; symbols that can't be priced
    are omitted. MOCK_MODE returns {}. Chunked so a long list can't blow the URL.
    """
    out: dict[str, float] = {}
    if MOCK_MODE or not symbols:
        return out

    url = f"{BASE_URL}/markets/quotes"
    CHUNK = 100
    for i in range(0, len(symbols), CHUNK):
        batch = symbols[i:i + CHUNK]
        try:
            r = requests.get(url, headers=HEADERS,
                             params={"symbols": ",".join(batch)}, timeout=10)
            r.raise_for_status()
            quotes = r.json().get("quotes", {}).get("quote", [])
            if isinstance(quotes, dict):
                quotes = [quotes]
            for q in quotes:
                sym = q.get("symbol")
                if not sym:
                    continue
                for field in ("last", "close", "prevclose", "bid", "ask"):
                    val = q.get(field)
                    if val not in (None, "", 0, "0"):
                        try:
                            out[sym] = float(val)
                            break
                        except (TypeError, ValueError):
                            continue
        except Exception as e:
            print(f"[Tradier] Error fetching quotes batch: {e}")
    return out


def get_quote_details(symbols: list[str]) -> dict[str, dict]:
    """
    Rich quote info for MANY stocks in one call: company name, last price, $ and
    % change, volume, and 52-week range. Returns {symbol: {...}}; unpriceable
    symbols are omitted. MOCK_MODE returns {}. Chunked like get_quotes().

    Each value: {name, last, change, change_pct, volume, week_52_high, week_52_low}.
    """
    out: dict[str, dict] = {}
    if MOCK_MODE or not symbols:
        return out

    def _num(v):
        if v in (None, "", "0", 0):
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    url = f"{BASE_URL}/markets/quotes"
    CHUNK = 100
    for i in range(0, len(symbols), CHUNK):
        batch = symbols[i:i + CHUNK]
        try:
            r = requests.get(url, headers=HEADERS,
                             params={"symbols": ",".join(batch)}, timeout=10)
            r.raise_for_status()
            quotes = r.json().get("quotes", {}).get("quote", [])
            if isinstance(quotes, dict):
                quotes = [quotes]
            for q in quotes:
                sym = q.get("symbol")
                if not sym:
                    continue
                last = _num(q.get("last")) or _num(q.get("close")) or _num(q.get("prevclose"))
                out[sym] = {
                    "name":         q.get("description") or sym,
                    "last":         last,
                    "change":       _num(q.get("change")),
                    "change_pct":   _num(q.get("change_percentage")),
                    "volume":       _num(q.get("volume")),
                    "week_52_high": _num(q.get("week_52_high")),
                    "week_52_low":  _num(q.get("week_52_low")),
                }
        except Exception as e:
            print(f"[Tradier] Error fetching quote details batch: {e}")
    return out


# ─── Market clock (holiday / half-day awareness) ───────────────────────────────
# The executors' local market-hours guards only know weekday + time-of-day, so
# on an exchange holiday (or after a 1pm half-day close) they would keep
# scanning stale quotes and submitting orders into a closed market. The broker
# knows the real session state — one cached read per TTL for the whole process.

MARKET_CLOCK_TTL_SEC = 300   # one clock read per 5 min per process

_clock_cache: dict = {"ts": 0.0, "clock": None}


def get_market_clock() -> dict:
    """
    Tradier /markets/clock — the exchange's actual session state.

    Returns e.g. {"state": "open"|"closed"|"premarket"|"postmarket",
                  "date": ..., "description": ..., "next_change": ...}.
    Cached for MARKET_CLOCK_TTL_SEC. MOCK_MODE or any error returns {} (and
    does NOT poison the cache), so callers can fall back to their local check.
    """
    if MOCK_MODE:
        return {}
    now = time.time()
    if _clock_cache["clock"] is not None and now - _clock_cache["ts"] < MARKET_CLOCK_TTL_SEC:
        return _clock_cache["clock"]
    try:
        r = requests.get(f"{BASE_URL}/markets/clock", headers=HEADERS, timeout=10)
        r.raise_for_status()
        clock = r.json().get("clock", {}) or {}
        if clock.get("state"):
            _clock_cache.update({"ts": now, "clock": clock})
        return clock
    except Exception as e:
        print(f"[Tradier] Error fetching market clock: {e}")
        return {}


_calendar_cache: dict = {}   # (year, month) -> (fetched_ts, [day dicts])
MARKET_CALENDAR_TTL_SEC = 6 * 3600


def get_market_calendar(year: int, month: int) -> list[dict]:
    """
    Tradier /markets/calendar for one month: a list of
        {"date": "YYYY-MM-DD", "status": "open"|"closed",
         "open": {"start": "09:30", "end": "16:00"}, ...}
    This is where half-days show up (end "13:00"), which the clock alone
    only reveals once the session is already over.

    Cached per month. MOCK_MODE or any error returns [] (not cached), so
    callers fall back to their rule-based calendar.
    """
    if MOCK_MODE:
        return []
    key = (int(year), int(month))
    now = time.time()
    hit = _calendar_cache.get(key)
    if hit and now - hit[0] < MARKET_CALENDAR_TTL_SEC:
        return hit[1]
    try:
        r = requests.get(f"{BASE_URL}/markets/calendar", headers=HEADERS,
                         params={"month": f"{int(month):02d}", "year": str(int(year))},
                         timeout=10)
        r.raise_for_status()
        days = _safe_inner(r.json().get("calendar", {}) or {}, "days", "day")
        days = [d for d in days if isinstance(d, dict) and d.get("date")]
        if days:
            _calendar_cache[key] = (now, days)
        return days
    except Exception as e:
        print(f"[Tradier] Error fetching market calendar {year}-{month:02d}: {e}")
        return []


def market_open_now() -> bool | None:
    """
    Is the equity session actually open right now, per the broker?

    True/False from the clock; None when it can't be read (MOCK_MODE, network
    error) — callers must treat None as "unknown" and fall back to their local
    weekday+time guard, never as closed.
    """
    state = (get_market_clock().get("state") or "").strip().lower()
    if not state:
        return None
    return state == "open"


def get_chain_greeks(underlying: str, expiration: str) -> dict[str, dict]:
    """
    Per-contract greeks for a whole expiration, keyed by OCC option symbol.

    Tradier returns greeks (delta/gamma/theta/vega/rho + mid_iv, via ORATS) on
    each contract when the chain is requested with greeks=true — which
    get_options_chain already does. This fetches the chain ONCE and maps each
    symbol to its greeks, so the portfolio-greeks aggregation can price a whole
    underlying+expiry group with a single API call.

    Returns {symbol: {"delta","gamma","theta","vega","iv"}}. MOCK_MODE → {}.
    Contracts with no greeks block (illiquid / unpriced) are skipped.
    """
    out: dict[str, dict] = {}
    if MOCK_MODE:
        return out
    try:
        for contract in get_options_chain(underlying, expiration):
            sym = contract.get("symbol")
            g = contract.get("greeks") or {}
            if not sym or not g:
                continue
            out[sym] = {
                "delta": float(g.get("delta", 0) or 0),
                "gamma": float(g.get("gamma", 0) or 0),
                "theta": float(g.get("theta", 0) or 0),
                "vega":  float(g.get("vega", 0) or 0),
                "iv":    float(g.get("mid_iv", 0) or 0),
            }
    except Exception as e:
        print(f"[Tradier] Error fetching greeks for {underlying} {expiration}: {e}")
    return out


def get_quote_record(ticker: str) -> dict | None:
    """
    The raw /markets/quotes record for one symbol (bid, ask, last, and the
    bid_date / ask_date / trade_date timestamps), or None. Unlike get_quote,
    nothing is substituted: a caller that needs to know HOW OLD a price is
    reads it from here. MOCK_MODE returns None.
    """
    if MOCK_MODE:
        return None
    try:
        r = requests.get(f"{BASE_URL}/markets/quotes", headers=HEADERS,
                         params={"symbols": ticker}, timeout=10)
        r.raise_for_status()
        q = r.json().get("quotes", {}).get("quote", {})
        return q if isinstance(q, dict) and q else None
    except Exception as e:
        print(f"[Tradier] Error fetching quote record for {ticker}: {e}")
        return None


def get_quote(ticker: str) -> float:
    """
    Last price for a stock. MOCK_MODE returns 0.0.
    Tradier sometimes returns "last": null (no trade since open / closed market) —
    fall back to the prevclose so callers always get a usable number.
    """
    if MOCK_MODE:
        return 0.0

    url = f"{BASE_URL}/markets/quotes"
    params = {"symbols": ticker}
    try:
        r = requests.get(url, headers=HEADERS, params=params, timeout=10)
        r.raise_for_status()
        data = r.json()
        quote = data.get("quotes", {}).get("quote", {})
        if not isinstance(quote, dict):
            return 0.0
        for field in ("last", "close", "prevclose", "bid", "ask"):
            val = quote.get(field)
            if val not in (None, "", 0, "0"):
                try:
                    return float(val)
                except (TypeError, ValueError):
                    continue
        return 0.0
    except Exception as e:
        print(f"[Tradier] Error fetching quote for {ticker}: {e}")
        return 0.0


# ─── Order Placement ───────────────────────────────────────────────────────────

def place_option_order(
    symbol: str,
    option_symbol: str,
    side: str,
    quantity: int,
    order_type: str = "market",
    price: float | None = None,
    duration: str = "day",
    tag: str | None = None,
) -> dict:
    """
    Place an options order. In MOCK_MODE refuses politely.

    `tag` is an optional client-side identifier (alphanumeric, max 255 chars)
    echoed back by Tradier on the order record. Used for idempotency — the
    bot can scan open/recent orders for a tag to detect whether an order it
    tried to place actually went through after a crash.
    """
    if MOCK_MODE:
        msg = "MOCK_MODE: cannot place real orders without TRADIER_API_KEY"
        print(f"[Tradier] {msg} | Would have placed: {side} {quantity}x {option_symbol}")
        return {"status": "error", "error": msg}

    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/orders"

    payload = {
        "class":    "option",
        "symbol":   symbol,
        "option_symbol": option_symbol,
        "side":     side,
        "quantity": str(quantity),
        "type":     order_type,
        "duration": duration,
    }

    if order_type == "limit" and price:
        payload["price"] = str(round(price, 2))

    if tag:
        # Tradier only accepts [A-Za-z0-9-] in tags; sanitize defensively.
        clean = "".join(c for c in tag if c.isalnum() or c == "-")[:255]
        if clean:
            payload["tag"] = clean

    try:
        r = requests.post(url, headers=HEADERS, data=payload, timeout=10)
        r.raise_for_status()
        data = r.json()
        order = data.get("order", {})

        print(
            f"[Tradier] Order placed | {side} {quantity}x {option_symbol} | "
            f"Type: {order_type} | Status: {order.get('status')} | "
            f"ID: {order.get('id')}"
        )
        return order

    except requests.exceptions.HTTPError as e:
        print(f"[Tradier] HTTP error placing order: {e} | Response: {r.text}")
        return {"status": "error", "error": str(e)}
    except Exception as e:
        print(f"[Tradier] Error placing order: {e}")
        return {"status": "error", "error": str(e)}


MULTILEG_ORDER_TYPES = {"market", "debit", "credit", "even"}
MULTILEG_MAX_LEGS = 4   # the documented request schema defines legs [0]..[3]


def place_multileg_order(
    symbol: str,
    legs: list[dict],
    order_type: str = "market",
    price: float | None = None,
    duration: str = "day",
    tag: str | None = None,
) -> dict:
    """
    Place ONE multileg option order (spread / condor / straddle) so the broker
    executes the legs as a package instead of the bot legging in one order at a
    time. Legging is how a construction ends up half-built: a later leg fails
    after an earlier one filled.

    Request shape per the Tradier Place Order reference (MultilegOrderRequest,
    checked 2026-09-23 at docs.tradier.com/reference/brokerage-api-trading-place-order):
        class=multileg, symbol=<underlying>, type=market|debit|credit|even,
        duration=day|gtc|pre|post, price=<net limit> (required for debit/credit),
        option_symbol[i], side[i], quantity[i]  for i = 0..3, tag.

    `legs` = [{"option_symbol": str, "side": "buy_to_open"|..., "quantity": int}].
    Sandbox acceptance of multileg orders is NOT documented; a rejection comes
    back as a normal error/rejected order with zero fills, which is safe.
    """
    if MOCK_MODE:
        msg = "MOCK_MODE: cannot place real orders without TRADIER_API_KEY"
        print(f"[Tradier] {msg} | Would have placed multileg {symbol} x{len(legs)} legs")
        return {"status": "error", "error": msg}

    payload, err = _multileg_payload(symbol, legs, order_type, price, duration, tag)
    if err:
        return {"status": "error", "error": err}

    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/orders"
    try:
        r = requests.post(url, headers=HEADERS, data=payload, timeout=10)
        r.raise_for_status()
        order = r.json().get("order", {}) or {}
        print(f"[Tradier] Multileg order placed | {symbol} {len(legs)} legs | "
              f"type {order_type} | Status: {order.get('status')} | ID: {order.get('id')}")
        return order
    except requests.exceptions.HTTPError as e:
        print(f"[Tradier] HTTP error placing multileg order: {e} | Response: {r.text}")
        return {"status": "error", "error": str(e)}
    except Exception as e:
        print(f"[Tradier] Error placing multileg order: {e}")
        return {"status": "error", "error": str(e)}


def _multileg_payload(symbol: str, legs: list[dict], order_type: str, price: float | None,
                      duration: str, tag: str | None) -> tuple[dict, str | None]:
    """Validated form payload for a multileg order, or (None, error)."""
    if order_type not in MULTILEG_ORDER_TYPES:
        return None, f"invalid multileg type {order_type!r}"
    if not 2 <= len(legs) <= MULTILEG_MAX_LEGS:
        return None, f"multileg needs 2-{MULTILEG_MAX_LEGS} legs, got {len(legs)}"
    if order_type in ("debit", "credit") and not (price and price > 0):
        return None, f"{order_type} multileg order requires a positive price"
    payload = {"class": "multileg", "symbol": symbol, "type": order_type, "duration": duration}
    if order_type in ("debit", "credit"):
        payload["price"] = str(round(float(price), 2))
    for i, leg in enumerate(legs):
        payload[f"option_symbol[{i}]"] = leg["option_symbol"]
        payload[f"side[{i}]"] = leg["side"]
        payload[f"quantity[{i}]"] = str(int(leg["quantity"]))
    if tag:
        clean = "".join(c for c in tag if c.isalnum() or c == "-")[:255]
        if clean:
            payload["tag"] = clean
    return payload, None


def preview_multileg_order(symbol: str, legs: list[dict], order_type: str = "market",
                           price: float | None = None, duration: str = "day") -> dict:
    """
    Ask the broker to VALIDATE a multileg order without submitting it
    (Tradier: `preview=true` — "validates the order without submitting it";
    all validation rules and buying-power checks run and fees are returned).
    Nothing is placed. Used to check that the account/environment accepts the
    multileg orders iv_rank_bot sends. MOCK_MODE refuses.
    """
    if MOCK_MODE:
        return {"status": "error", "error": "MOCK_MODE: no broker to preview against"}
    payload, err = _multileg_payload(symbol, legs, order_type, price, duration, None)
    if err:
        return {"status": "error", "error": err}
    payload["preview"] = "true"
    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/orders"
    try:
        r = requests.post(url, headers=HEADERS, data=payload, timeout=10)
        body = r.json() if r.content else {}
        if r.status_code >= 400:
            return {"status": "error", "http_status": r.status_code, "response": body}
        return {"status": "ok", "response": body.get("order", body)}
    except Exception as e:
        return {"status": "error", "error": str(e)}


def get_order_status(order_id: str | int) -> dict:
    """
    Fetch the current state of a single order by ID.

    Returns the Tradier order dict, which includes:
        status            "open" | "filled" | "partially_filled" |
                          "pending" | "rejected" | "canceled" | "expired"
        avg_fill_price    average fill price across executions
        exec_quantity     contracts filled so far
        remaining_quantity contracts still working
        last_fill_price / last_fill_quantity

    On error or in MOCK_MODE returns {"status": "error", "error": ...}.
    """
    if MOCK_MODE:
        return {"status": "error", "error": "MOCK_MODE: no live orders"}

    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/orders/{order_id}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        r.raise_for_status()
        data = r.json()
        order = data.get("order", {})
        return order if isinstance(order, dict) else {"status": "error", "error": "unexpected response"}
    except Exception as e:
        print(f"[Tradier] Error fetching order {order_id}: {e}")
        return {"status": "error", "error": str(e)}


def find_orders_by_tag(tag: str, strict: bool = False) -> list[dict]:
    """
    Return all orders (open or historical for the session) carrying a given
    client tag. Used for idempotency — after a crash the bot can check
    whether the order it was about to place already exists at the broker.

    strict=True raises BrokerReadError when the lookup itself fails. Recovery
    must pass it: "lookup failed" and "no such order" are different answers,
    and treating the first as the second drops an order that may have filled.
    """
    if MOCK_MODE or not tag:
        return []

    clean = "".join(c for c in tag if c.isalnum() or c == "-")[:255]
    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/orders"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        r.raise_for_status()
        orders = _safe_inner(r.json(), "orders", "order")
        return [o for o in orders if isinstance(o, dict) and str(o.get("tag", "")) == clean]
    except Exception as e:
        print(f"[Tradier] Error searching orders by tag: {e}")
        if strict:
            raise BrokerReadError(f"order lookup by tag failed: {e}") from e
        return []


def cancel_order(order_id: str) -> bool:
    """Cancel an open order by ID. MOCK_MODE returns False."""
    if MOCK_MODE:
        return False

    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/orders/{order_id}"
    try:
        r = requests.delete(url, headers=HEADERS, timeout=10)
        r.raise_for_status()
        print(f"[Tradier] Cancelled order {order_id}")
        return True
    except Exception as e:
        print(f"[Tradier] Error cancelling order {order_id}: {e}")
        return False


# ─── Gain/Loss History ────────────────────────────────────────────────────────

def get_gainloss() -> list[dict]:
    """
    Fetch closed-position gain/loss records from the broker.
    Each item represents a closed lot with entry/exit data and P&L.
    Used to populate the Trade History tab when the local journal is empty.

    MOCK_MODE returns [].
    """
    if MOCK_MODE:
        return []

    url = f"{BASE_URL}/accounts/{TRADIER_ACCOUNT_ID}/gainloss"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        r.raise_for_status()
        return _safe_inner(r.json(), "gainloss", "closed_position")
    except Exception as e:
        print(f"[Tradier] Error fetching gain/loss: {e}")
        return []
