"""
risk_manager.py — central risk controls shared by all five strategies.

Every entry path runs through pre_trade_check(), which enforces:

    1. Account equity sanity                                     (>0)
    2. Daily-loss halt                                           (DAILY_LOSS_LIMIT_PCT)
    3. Bear-regime throttle: shrink budget + slot caps           (BEAR_REGIME_THROTTLE)
    4. Per-trade-type position cap: swing vs day, independent    (MAX_SWING_POSITIONS / MAX_DAY_POSITIONS)
    5. Duplicate-position guard                                  (one option per underlying)
    6. Correlation-cluster cap                                   (MAX_POSITIONS_PER_GROUP)
    7. Per-trade position size                                   (RISK_PER_TRADE_PCT, capped at MAX_POSITION_SIZE_PCT)
    8. Per-strategy capital allocation                           (STRATEGY_ALLOCATION_PCT)

State is persisted to risk_state.json (daily P&L, halt flag) and
halt_events.json (audit log of every halt). All writes go through
state_io's atomic_write_json + cross-process file_lock so the five
strategy processes never corrupt or lose-update each other's writes.

Day vs swing classification:
    classify_trade_type(strategy, dte) — a ≤DAY_TRADE_MAX_DTE contract is
    always a DAY trade regardless of strategy; everything else maps via
    SWING_STRATEGIES / DAY_STRATEGIES.

Daily P&L (calculate_daily_pnl):
    True mark-to-market: current live equity minus the most recent equity
    snapshot from before today (equity_tracker). Falls back to realized P&L
    only on day-one when no prior snapshot exists. This is the right number;
    an older version subtracted every buy and added every sell from the day's
    order tape, which booked every opening debit as a loss and could false-
    trip the halt mid-session.
"""

import datetime
import json
import os
from tradier_client import get_account_balance, get_open_positions
from utils import now_est, today_est
from state_io import atomic_write_json, file_lock, read_json, StateCorruption


# ─── Risk Config ───────────────────────────────────────────────────────────────

RISK_PER_TRADE_PCT    = 0.03    # Risk 3% of account per trade
DAILY_LOSS_LIMIT_PCT  = 0.05    # Halt if down 5% on the day
MAX_POSITION_SIZE_PCT = 0.05    # No single position > 5% of account

# ── Per-trade worst-case loss cap (decoupled from the daily halt) ────────────────
# The budget above (RISK_PER_TRADE_PCT) sizes how much CAPITAL a trade deploys,
# but for a DEFINED-RISK options structure the amount that can actually be LOST is
# a separate, larger number: a credit spread's max loss is (width - credit), and a
# gap can realise ALL of it in one move (the stop never gets a chance to work).
#
# Historically that max loss was allowed to reach ~RISK_PER_TRADE_PCT (3%) of the
# account, which is more than half of the 5% daily-loss halt — so a SINGLE bad
# spread could gap to its max loss and, by itself, trip the halt and freeze the
# bot for the rest of the day (this is exactly what one COHR bull-put did:
# ~-$2,760 on a ~$78k account, ~3.6%, which latched the daily halt and blocked
# every other setup that session).
#
# MAX_TRADE_LOSS_PCT caps the WORST-CASE loss of any one trade well below the
# daily limit, so it now takes SEVERAL independent losers to halt the day rather
# than one. It is intentionally distinct from RISK_PER_TRADE_PCT (deployment) and
# from DAILY_LOSS_LIMIT_PCT (the day's circuit breaker): keep it comfortably under
# the daily limit so the two can never be consumed by a single position.
MAX_TRADE_LOSS_PCT    = 0.015   # No single trade may risk more than 1.5% of equity

# ── Bear-market risk throttle ───────────────────────────────────────────────────
# When the broad market is in a confirmed downtrend (SPY < 200-day SMA), the
# bot's long-biased edge weakens, so every NEW trade is automatically de-risked:
# a smaller budget, fewer concurrent slots, and (optionally) no new long-
# directional entries at all. The regime comes from market_regime, which caches
# it per ET day — so this adds NO per-trade network cost (one SPY fetch/day for
# the whole process). Set BEAR_REGIME_THROTTLE=False to disable entirely.
BEAR_REGIME_THROTTLE = True     # master switch
BEAR_SIZE_MULT       = 0.5      # bear regime: halve the per-trade budget
BEAR_POSITION_MULT   = 0.6      # bear regime: ~40% fewer slots (swing 15->9, day 10->6)
BEAR_PAUSE_LONGS     = False    # if True, refuse NEW long-directional entries outright
# Strategies whose entries are outright long bets (the ones paused when
# BEAR_PAUSE_LONGS is on). Premium-selling (iv_rank) and intraday (hft) are only
# de-risked, never hard-paused — they can still work in a downtrend.
LONG_DIRECTIONAL_STRATEGIES = {"catalyst_long_call", "pead"}
# Strategies exempt from the bear-regime SIZE throttle (a market-regime sizing
# rule, not an account halt). The capitulation bounce is designed for bear tape.
# NOTE: this exemption does NOT extend to account-level halts — the daily-loss
# halt, the drawdown governor and the operator halt apply to every strategy.
BEAR_THROTTLE_EXEMPT = {"bounce"}

# ── Intraday red-day gate ───────────────────────────────────────────────────────
# The bear throttle above reads a once-a-day regime (SPY vs 200d SMA), so a sharp
# red session INSIDE a bull regime gets zero protection — the long-biased
# strategies keep buying at full size into a falling tape all day. This gate reads
# SPY's live intraday % change (market_regime.intraday_market_status, TTL-cached,
# ~one quote per 10 min) and de-risks NEW long entries while the day is red:
#   "weak" (SPY <= -0.75%) → halve the per-trade budget
#   "red"  (SPY <= -1.50%) → refuse new entries from the gated strategies
# Hysteresis in the detector keeps the gate from flapping; a genuine recovery
# (above -0.40%) un-gates the rest of the day. Fails OPEN like the bear throttle.
# hft_intraday is gated too: it runs long-only in production (bidirectional
# signals are disabled), so on a red day its momentum longs bleed the same way.
RED_DAY_GATE             = True    # master switch
RED_DAY_SIZE_MULT        = 0.5     # "weak" tape: halve the per-trade budget
RED_DAY_GATED_STRATEGIES = LONG_DIRECTIONAL_STRATEGIES | {"hft_intraday"}

# ── Drawdown governor (protect profits from a slow bleed) ───────────────────────
# The daily-loss halt (above) resets every midnight, so a grind of small daily
# losses walks straight through it — e.g. the account fell ~17% over a month with
# no single -5% day. The governor instead measures loss from the HIGH-WATER MARK
# (peak equity, ratcheted up and persisted) and over a rolling week, de-risking
# NEW entries gradually before halting them entirely. It never touches existing
# positions — those ride to their own TP/SL exits. Fails OPEN (a data hiccup
# never blocks trading). The high-water mark anchors at current equity on first
# run (re-baseline to "now"); delete drawdown_state.json to re-anchor later.
DRAWDOWN_GOVERNOR     = True     # master switch
DD_DERISK_HALF_PCT    = 0.06     # >= 6% off peak  → half-size new entries
DD_DERISK_QUARTER_PCT = 0.10     # >= 10% off peak → quarter-size new entries
DD_HALT_PCT           = 0.13     # >= 13% off peak → stop opening new positions
WEEKLY_LOSS_LIMIT_PCT = 0.08     # rolling N-day loss → stop opening new positions
WEEKLY_LOOKBACK_DAYS  = 5        # trading days in the rolling window
DRAWDOWN_STATE_FILE   = "drawdown_state.json"

# ── Swing vs Day position budgets ──────────────────────────────────────────────
# Swing and day trades get SEPARATE position caps so a full swing book (multi-day
# catalyst calls / IV-rank spreads) can never use up the slots the intraday
# day-trading strategy needs — and vice versa. Each is counted and capped on its
# own. Tune these independently.
MAX_SWING_POSITIONS = 15        # catalyst + iv_rank + pead + bounce (multi-day holds)
MAX_DAY_POSITIONS   = 10        # hft_intraday (0-DTE, flat by EOD)
MAX_OPEN_POSITIONS  = MAX_SWING_POSITIONS + MAX_DAY_POSITIONS   # combined (dashboard/back-compat)

# Which strategies count as which book.
SWING_STRATEGIES = {"catalyst_long_call", "iv_rank", "pead", "bounce"}
DAY_STRATEGIES   = {"hft_intraday", "vwap_fade"}

# A trade with this DTE or less is a DAY trade regardless of strategy — it
# expires (almost) today, so it's an intraday play, not an overnight hold.
DAY_TRADE_MAX_DTE = 1

# ── Correlation / concentration cap ────────────────────────────────────────────
# The position-count caps above treat every slot as independent, but 5 day-trade
# longs in SPY/QQQ/AAPL/MSFT/NVDA is NOT five independent bets — it's one
# leveraged wager on large-cap tech beta. This cap limits how many concurrent
# positions may sit in the same correlation cluster (across ALL strategies, since
# correlation risk is portfolio-wide). A ticker maps to the FIRST group that
# contains it; tickers in no group are unconstrained. Coarse but effective as a
# first-line guard — it is NOT a full covariance model. Keep the lists current.
MAX_POSITIONS_PER_GROUP = 3

CORRELATION_GROUPS: dict[str, set[str]] = {
    # The dominant index drivers — they move together and with SPY/QQQ.
    "megacap_growth": {"AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "GOOG",
                       "TSLA", "AVGO", "NFLX"},
    "index":          {"SPY", "QQQ", "IWM", "DIA", "VOO", "VTI", "MDY", "RSP"},
    "semis":          {"AMD", "MU", "INTC", "QCOM", "TXN", "AMAT", "KLAC", "LRCX",
                       "MRVL", "ARM", "SMCI", "ON", "MCHP", "ADI", "NXPI", "TSM", "ASML"},
    "software":       {"CRM", "ADBE", "ORCL", "NOW", "PLTR", "SNOW", "NET", "DDOG",
                       "ZS", "CRWD", "PANW", "SHOP", "MDB", "TEAM", "INTU", "ANET"},
    "crypto":         {"MSTR", "COIN", "HOOD", "MARA", "RIOT", "CLSK"},
    "financials":     {"JPM", "BAC", "GS", "WFC", "C", "MS", "SCHW", "AXP", "BLK",
                       "COF", "V", "MA", "PYPL", "SPGI"},
    "energy":         {"XOM", "CVX", "COP", "SLB", "EOG", "MPC", "PSX", "OXY",
                       "DVN", "FANG"},
    "healthcare":     {"LLY", "UNH", "JNJ", "PFE", "MRK", "ABBV", "TMO", "ABT",
                       "DHR", "AMGN", "GILD", "MRNA", "BMY"},
    "consumer":       {"WMT", "COST", "HD", "NKE", "MCD", "SBUX", "LOW", "TGT",
                       "PG", "KO", "PEP", "MDLZ", "ABNB", "UBER"},
}


# ── Portfolio vega limit ────────────────────────────────────────────────────────
# An options book's biggest hidden risk is net VEGA — its P&L sensitivity to a
# shift in implied volatility. The position-count and concentration caps don't
# see it: a stack of long calls (catalyst/pead/bounce/hft) is heavily LONG vol
# and bleeds in an IV crush, while iv_rank premium-selling is SHORT vol and
# bleeds in an IV spike. This caps how lopsided the book may get.
#
# net_vega is $ P&L per +1 implied-vol POINT. The cap is a fraction of equity:
# at 1% of a $100k account, a +1 vol-point move can't swing the book more than
# ~$1,000. Once |net_vega| is past the cap, NEW trades that would push vol
# exposure further in the SAME direction are refused (you can still trade the
# other side, which de-risks). Coarse, portfolio-wide, and FAILS OPEN when
# greeks are unavailable (never blocks trading on missing data).
PORTFOLIO_VEGA_LIMIT  = True
MAX_PORTFOLIO_VEGA_PCT = 0.01   # |net vega| cap = 1% of equity per vol point

# Which side of vol each strategy adds when it opens a position.
LONG_VEGA_STRATEGIES  = {"catalyst_long_call", "pead", "bounce", "hft_intraday", "vwap_fade"}  # buy options
SHORT_VEGA_STRATEGIES = {"iv_rank"}                                              # sell premium

# ── IV-aware sizing ─────────────────────────────────────────────────────────────
# Buying long premium when implied vol is RICH means overpaying and eating an IV
# crush — the exact mechanism that made the catalyst long-call backtest negative.
# So the MULTI-DAY long-premium buyers trade SMALLER when a name's IV is rich
# (full size otherwise). This sizes-down, it does NOT block trades, so trade
# frequency is unchanged. iv_rank (Strategy 2) is excluded — it has its OWN IV-rank
# logic. HFT is excluded — it's an intraday gamma play, insensitive to the 30-DTE
# IV level. Fails OPEN when IV is unavailable. IV context comes from iv_provider
# (day-cached). Tuning the multipliers would benefit from a backtest.
IV_AWARE_SIZING     = True
IV_SIZED_STRATEGIES = {"catalyst_long_call", "pead", "bounce"}
IV_RICH_MULT        = 0.6    # rich IV → 60% size
IV_VERY_RICH_MULT   = 0.4    # extreme IV → 40% size
IV_VERY_RICH_RANK   = 85.0   # "very rich" if IV rank >= this ...
IV_VERY_RICH_RATIO  = 1.6    # ... or IV/HV ratio >= this


def classify_trade_type(strategy: str | None, dte: int | None = None) -> str:
    """
    Determine whether a trade is a DAY trade or a SWING trade from its actual
    structure, not just which strategy opened it.

        DAY   — opened and (intended to be) closed within the same session.
                0-1 DTE options, intraday triggers, flat by EOD.
        SWING — held overnight to days/weeks. 7-45 DTE, catalyst/technical
                setups managed by TP/SL/DTE over multiple days.

    Rule: a very-short-DTE contract (<= DAY_TRADE_MAX_DTE) is always a day
    trade — it can't be held meaningfully overnight. Otherwise we fall back to
    the strategy's intent (hft = day; catalyst / iv-rank = swing).
    """
    if dte is not None and dte <= DAY_TRADE_MAX_DTE:
        return "day"
    if strategy in DAY_STRATEGIES:
        return "day"
    return "swing"

# Per-strategy capital allocation — the max fraction of account equity each
# strategy may have DEPLOYED (sum of open-position cost basis) at once. Keeps
# one strategy from hogging buying power so the others can't trade. A strategy
# not listed here is uncapped (only the global checks apply). Total can exceed
# 1.0 since not every strategy is fully deployed simultaneously.
# NOTE: catalyst_long_call is RETIRED (see RETIRED_STRATEGIES below) — its old
# 40% was reallocated, favoring PEAD (its positive-EV post-earnings successor).
STRATEGY_ALLOCATION_PCT = {
    "iv_rank":            0.35,   # premium / spreads (most robust backtest)
    "hft_intraday":       0.25,   # intraday 0-DTE
    "pead":               0.35,   # post-earnings / news drift (swing) — best validated (+158%)
    "bounce":             0.15,   # bear-regime capitulation bounce (only deploys in bear)
    "vwap_fade":          0.15,   # intraday VWAP mean-reversion fade (new; dark until backtested)
}

# Strategies the bot will NOT open NEW positions in, regardless of tier/config.
# It still MONITORS and EXITS any open positions (retiring ≠ orphaning). This is
# the bot's own verdict made authoritative: buying long calls into earnings is
# negative-EV by construction (you pay for IV crush) — the catalyst backtest is
# ~32% win / negative total P&L across 2yr, and its better-EV variants already
# exist as live strategies (PEAD harvests the post-earnings drift; iv_rank sells
# the crush). Enforced even when the tier config is unavailable.
RETIRED_STRATEGIES = {"catalyst_long_call"}

# Strategies PAUSED pending revalidation — like retired (no new entries; exits
# still run), but TEMPORARY and reversible. hft_intraday was paused 2026-06-30,
# then RE-ENABLED after the theta-honest backtest validated the tighter 3/50
# config on two independent samples (mega +$747 / broad +$238).
# vwap_fade (Strategy 6) is paused pending its INITIAL validation — it ships dark
# until backtest_vwap_fade.py passes on two independent samples. This is the
# runtime guard; the scanner's ENABLE_VWAP_FADE flag is the belt-and-suspenders.
# At go-live: remove it here, flip ENABLE_VWAP_FADE, and add it to the tier
# enabled_strategies lists — all together.
PAUSED_STRATEGIES: set[str] = {"vwap_fade"}

# State file to persist daily P&L across restarts
STATE_FILE      = "risk_state.json"
HALT_EVENTS_FILE = "halt_events.json"   # NEW: persistent log of every halt event


# ─── State Management ──────────────────────────────────────────────────────────

def load_state() -> dict:
    """Load today's risk state, or a fresh one if the file is missing/stale.

    Reads strictly: an unparseable risk_state.json raises StateCorruption
    rather than silently degrading to the default. The default has halted=False
    and realized_pnl=0.0, so swallowing a parse error here is precisely how a
    live daily-loss halt disappears and the bot resumes trading into a losing
    session. A stopped bot is recoverable; that is not.
    """
    # "Today" must be the US/Eastern trading day, not the host's local day.
    # Otherwise a server in UTC rolls over hours before the NYSE close and
    # zeros out an active halt or P&L.
    today = today_est().isoformat()
    default = {
        "date": today,
        "realized_pnl": 0.0,
        "trades_today": 0,
        "halted": False,
    }
    state = read_json(STATE_FILE, default, strict=True)
    if not isinstance(state, dict):
        raise StateCorruption(f"{STATE_FILE} is valid JSON but not an object: {type(state).__name__}")
    # Reset if it's a new trading day
    if state.get("date") != today:
        return default
    return state


def save_state(state: dict):
    # Atomic write so a concurrent reader in another strategy process never
    # sees a half-written file (a corrupt risk_state could disable the halt).
    atomic_write_json(STATE_FILE, state)


def _log_halt_event(equity: float, pnl: float, limit: float) -> None:
    """Append a halt event for the dashboard's Risk tab."""
    event = {
        "timestamp": now_est().isoformat(timespec="seconds"),
        "date":      today_est().isoformat(),
        "equity":    round(equity, 2),
        "pnl":       round(pnl, 2),
        "limit":     round(limit, 2),
        "pnl_pct":   round((pnl / equity * 100) if equity > 0 else 0, 2),
    }
    try:
        existing: list = []
        if os.path.exists(HALT_EVENTS_FILE):
            with open(HALT_EVENTS_FILE, "r") as f:
                data = json.load(f)
                if isinstance(data, list):
                    existing = data
        existing.append(event)
        with open(HALT_EVENTS_FILE, "w") as f:
            json.dump(existing, f, indent=2)
    except Exception as e:
        print(f"[RiskManager] Could not persist halt event: {e}")


# ─── Core Risk Checks ──────────────────────────────────────────────────────────

def active_config(equity: float) -> dict | None:
    """
    The effective, account-size-aware risk config for this equity (tiers +
    user overrides from the dashboard). Returns None — so every caller falls
    back to the module-level constants below — whenever user_config is
    unavailable or errors. The "standard" tier equals these constants exactly,
    so a normal account behaves identically with or without this layer.
    """
    try:
        from user_config import effective_config
        return effective_config(equity)
    except Exception:
        return None


def get_position_size(equity: float) -> float:
    """
    Returns max $ to allocate per trade based on account equity.
    Caps at the per-position ceiling. Both percentages come from the active
    tier config (falling back to RISK_PER_TRADE_PCT / MAX_POSITION_SIZE_PCT).
    """
    cfg = active_config(equity)
    risk_pct = cfg["risk_per_trade_pct"]    if cfg else RISK_PER_TRADE_PCT
    max_pct  = cfg["max_position_size_pct"] if cfg else MAX_POSITION_SIZE_PCT
    risk_amount  = equity * risk_pct
    max_position = equity * max_pct
    return min(risk_amount, max_position)


def max_trade_loss_dollars(equity: float) -> float:
    """
    Hard ceiling, in dollars, on the WORST-CASE loss of any single trade.

    This is deliberately separate from get_position_size() (which caps the
    capital a trade DEPLOYS): for a defined-risk spread the max loss is
    (width - credit) * 100 * qty, and a gap can realise all of it at once. The
    cap keeps that number well under the daily-loss halt so one position can
    never consume the whole day's budget (see MAX_TRADE_LOSS_PCT).

    The percentage can be overridden per tier via user_config's
    'max_trade_loss_pct'; absent that, it falls back to the module constant.
    """
    cfg = active_config(equity)
    pct = cfg.get("max_trade_loss_pct", MAX_TRADE_LOSS_PCT) if cfg else MAX_TRADE_LOSS_PCT
    return abs(equity) * float(pct)


def cap_contracts_by_max_loss(
    desired_qty: int, max_loss_per_contract: float, equity: float
) -> int:
    """
    Clamp a contract count so the position's WORST-CASE loss stays within
    max_trade_loss_dollars(equity).

    `max_loss_per_contract` is the dollar loss ONE contract suffers in its worst
    case — for a credit vertical that is (width - credit) * 100, i.e. legs["max_risk"].

    Returns the largest quantity whose total worst-case loss is within the cap,
    never more than `desired_qty`. Returns 0 when even a single contract already
    breaches the cap — the caller must then SKIP the trade rather than knowingly
    open a position that can blow past the per-trade loss limit. Fails open only
    when the per-contract risk is unknown (<= 0), leaving `desired_qty` untouched.
    """
    if max_loss_per_contract <= 0:
        return desired_qty  # unknown/undefined risk — nothing to cap against
    cap = max_trade_loss_dollars(equity)
    max_contracts = int(cap // max_loss_per_contract)
    return max(0, min(desired_qty, max_contracts))


def calculate_contracts(budget: float, mid_price: float) -> int:
    """
    How many contracts can we buy with our budget?
    Each contract = 100 shares of premium.
    Always rounds down — never oversize.
    """
    if mid_price <= 0:
        return 0
    cost_per_contract = mid_price * 100
    contracts = int(budget // cost_per_contract)
    return max(0, contracts)


# ── Liquidity / order-size cap ──────────────────────────────────────────────────
# Budget-based sizing says how many contracts we can AFFORD; it says nothing about
# how many the MARKET can absorb. Sending an order that's a large fraction of an
# option's open interest / daily volume means walking the book — you don't get the
# quoted mid the backtests assume, and the edge bleeds into slippage. This is
# invisible at 1-3 contracts and dominant at scale, so it grows exactly as the
# account grows. The cap limits an order to a fraction of the contract's available
# liquidity. FAILS OPEN: with no OI/volume data (e.g. a 0-DTE on expiration day,
# when OI is stale/zero) it does not cap, so it never blocks a trade on missing
# data. One lot is ALWAYS allowed (a single contract fills even in a thin option) —
# the cap only restrains SIZE. These are market-structure limits, not account-size
# ones, so they live here as globals rather than in the per-account tier config.
LIQUIDITY_CAP_ENABLED    = True
MAX_PCT_OF_OPEN_INTEREST = 0.05    # an order may be at most 5% of open interest
MAX_PCT_OF_VOLUME        = 0.10    # ...or 10% of today's volume (whichever is bigger)
MAX_CONTRACTS_ABS        = 500     # absolute backstop, even for very liquid names


def _as_int(v) -> int:
    """Coerce a possibly-str/None quote field to int; 0 on anything unparseable."""
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


def liquidity_cap(contract: dict | None) -> int | None:
    """
    Max contracts this option's liquidity can absorb near the quoted mid, or None
    when there's no liquidity data to judge by (→ no cap; fail open).

    Uses the LARGER of a %-of-open-interest and a %-of-volume allowance — whichever
    signal is present and bigger. (A freshly-listed weekly has ~0 OI but real
    volume; a 0-DTE on expiration day has stale OI but real volume — so neither
    signal alone is reliable, and the more-liquid reading wins.) Floored at 1 (a
    single lot always fills) and backstopped by MAX_CONTRACTS_ABS.
    """
    if not LIQUIDITY_CAP_ENABLED or not contract:
        return None
    oi  = _as_int(contract.get("open_interest"))
    vol = _as_int(contract.get("volume"))
    caps: list[int] = []
    if oi > 0:
        caps.append(int(oi * MAX_PCT_OF_OPEN_INTEREST))
    if vol > 0:
        caps.append(int(vol * MAX_PCT_OF_VOLUME))
    if not caps:
        return None                                    # no data → don't cap
    return max(1, min(max(caps), MAX_CONTRACTS_ABS))


def size_contracts(budget: float, mid_price: float, equity: float,
                   strategy: str | None = None, contract: dict | None = None) -> int:
    """
    Contracts to trade for a long-option entry — affordability, the small-account
    floor, AND market liquidity, in one place.

    1. Affordability: calculate_contracts() — budget // cost, rounded DOWN.
    2. Min-one floor: when the budget rounds to 0 but the active tier enables
       `min_one_contract`, round UP to ONE — PROVIDED one contract fits the
       per-position ceiling (max_position_size_pct × equity), so the override can
       never breach the per-trade risk cap (else 0, logged).
    3. Liquidity cap: never send more than `liquidity_cap(contract)` — a fraction
       of the contract's OI/volume — so a large order can't walk the book past the
       mid. One lot is always allowed; only larger orders are restrained.

    With min_one_contract OFF and no `contract` passed, this is identical to
    calculate_contracts — large accounts behave exactly as before.
    """
    qty = calculate_contracts(budget, mid_price)

    # 2. Min-one floor (small accounts).
    if qty < 1 and mid_price > 0 and equity > 0:
        cfg = active_config(equity)
        if cfg and cfg.get("min_one_contract"):
            cost = mid_price * 100
            ceiling = equity * cfg.get("max_position_size_pct", MAX_POSITION_SIZE_PCT)
            if cost <= ceiling:
                print(
                    f"[RiskManager] min-one-contract: budget ${budget:,.0f} < ${cost:,.0f}/contract, "
                    f"but 1 contract fits the {cfg.get('tier')} ceiling ${ceiling:,.0f} — taking 1"
                    + (f" ({strategy})" if strategy else "")
                )
                qty = 1
            else:
                print(
                    f"[RiskManager] {strategy or 'trade'} skipped: 1 contract ${cost:,.0f} exceeds "
                    f"per-position ceiling ${ceiling:,.0f} (account too small for this contract)"
                )

    # 3. Liquidity cap (matters as size grows). One lot is always allowed.
    if qty > 1:
        cap = liquidity_cap(contract)
        if cap is not None and qty > cap:
            print(
                f"[RiskManager] {strategy or 'trade'} size capped {qty}->{cap} by liquidity "
                f"(OI={_as_int(contract.get('open_interest'))}, vol={_as_int(contract.get('volume'))}, "
                f"<={MAX_PCT_OF_OPEN_INTEREST:.0%} OI / <={MAX_PCT_OF_VOLUME:.0%} vol)"
            )
            qty = cap

    return qty


def _underlying_of(symbol: str) -> str:
    """Underlying of an OCC option symbol, or the symbol itself for equities."""
    from orphan_reconciler import parse_occ
    parsed = parse_occ(symbol or "")
    return parsed["underlying"] if parsed else str(symbol or "").upper()


def is_already_in_position(ticker: str, positions: list[dict] | None = None) -> bool:
    """
    Does the broker hold anything on this underlying?

    Matches the PARSED underlying exactly ("BLD" no longer matches a "BLDR"
    option). Reads the broker strictly when `positions` isn't supplied, so a
    failed read raises instead of reporting "not in position" (fail closed).
    """
    if positions is None:
        positions = get_open_positions(strict=True)
    t = (ticker or "").upper()
    return any(_underlying_of(p.get("symbol", "")) == t
               for p in positions if float(p.get("quantity", 0) or 0) != 0)


def count_open_option_positions() -> int:
    """
    Count current open LONG option positions.

    Short legs (quantity < 0) are spread hedges placed by the IV-rank bot
    and should not consume a position slot — only long legs do.
    """
    positions = get_open_positions()
    return sum(
        1 for p in positions
        if len(p.get("symbol", "")) > 6          # option symbol
        and float(p.get("quantity", 0)) > 0      # long only
    )


def trade_type_for(strategy: str | None) -> str:
    """Map a strategy name to its position book: 'day' or 'swing' (default)."""
    return "day" if strategy in DAY_STRATEGIES else "swing"


def _count_book(path: str, is_list: bool) -> int:
    """
    Count entries in a local position book (a multi-leg position = 1).

    Missing book → 0. An UNREADABLE book raises StateCorruption: counting it
    as zero would loosen the position cap exactly when state is damaged.
    """
    data = read_json(path, [] if is_list else {}, strict=True)
    if is_list:
        return len(data) if isinstance(data, list) else 0
    return len(data) if isinstance(data, dict) else 0


def correlation_group(ticker: str | None) -> str | None:
    """Return the correlation cluster a ticker belongs to, or None if untracked."""
    if not ticker:
        return None
    t = ticker.upper()
    for group, members in CORRELATION_GROUPS.items():
        if t in members:
            return group
    return None


def _book_underlyings(path: str) -> list[str]:
    """Underlyings from one local position book. Handles both the dict-keyed
    catalyst book and the list-based hft/iv_rank books, and both the
    'underlying' (catalyst/hft) and 'ticker' (iv_rank) field names."""
    out: list[str] = []
    try:
        if not os.path.exists(path):
            return out
        with open(path, "r") as f:
            data = json.load(f)
        if isinstance(data, dict):
            entries = data.values()
        elif isinstance(data, list):
            entries = data
        else:
            return out
        for e in entries:
            if not isinstance(e, dict):
                continue
            u = e.get("underlying") or e.get("ticker")
            if u:
                out.append(str(u).upper())
    except Exception:
        pass
    return out


def _open_underlyings() -> list[str]:
    """Every open position's underlying, across all strategy books."""
    return (_book_underlyings("open_positions.json")
            + _book_underlyings("hft_positions.json")
            + _book_underlyings("vwap_fade_positions.json")
            + _book_underlyings("iv_rank_positions.json")
            + _book_underlyings("pead_positions.json")
            + _book_underlyings("bounce_positions.json"))


def concentration_reject(ticker: str, extra_underlyings: list[str] | None = None) -> str | None:
    """Reject reason if opening `ticker` would exceed MAX_POSITIONS_PER_GROUP in
    its correlation cluster, else None. Tickers in no cluster are never capped.

    `extra_underlyings` (from the exposure snapshot) adds adopted, in-flight
    and broker-only positions; each underlying is counted once."""
    group = correlation_group(ticker)
    if not group:
        return None
    unds = list(_open_underlyings())
    if extra_underlyings:
        unds = list(set(unds) | {u.upper() for u in extra_underlyings if u})
    count = sum(1 for u in unds if correlation_group(u) == group)
    if count >= MAX_POSITIONS_PER_GROUP:
        return (f"Correlation cap for '{group}' "
                f"({count}/{MAX_POSITIONS_PER_GROUP} correlated positions already open)")
    return None


def _vega_reject(strategy: str | None, equity: float) -> str | None:
    """
    Reject reason if the book's net vega is already past the cap AND this trade
    would push vol exposure further the same way, else None.

    Reads the cached net vega (computed each dashboard cycle) so this stays cheap
    in the pre-trade hot path. FAILS OPEN — returns None whenever greeks are
    unavailable, the limit is off, equity is unknown, or the strategy's vol side
    is unclassified — so a missing greek read never blocks a trade.
    """
    if not PORTFOLIO_VEGA_LIMIT or equity <= 0:
        return None
    try:
        from portfolio_greeks import cached_net_vega
        net_vega = cached_net_vega()
    except Exception:
        return None
    if net_vega is None:
        return None

    cap = equity * MAX_PORTFOLIO_VEGA_PCT
    # Long-vol book already over cap → block more long-vol (option-buying) trades.
    if net_vega > cap and strategy in LONG_VEGA_STRATEGIES:
        return (f"Portfolio vega +${net_vega:,.0f} over long-vol cap "
                f"(${cap:,.0f}) — no new long-volatility trades")
    # Short-vol book already over cap → block more short-vol (premium-selling) trades.
    if net_vega < -cap and strategy in SHORT_VEGA_STRATEGIES:
        return (f"Portfolio vega -${abs(net_vega):,.0f} over short-vol cap "
                f"(${cap:,.0f}) — no new short-volatility trades")
    return None


def count_positions_by_type(trade_type: str) -> int:
    """
    Count the bot's MANAGED positions of a given trade type from its own local
    books. A multi-leg position (spread / condor / straddle) counts as ONE.

        day   = hft_positions.json                 (intraday 0-DTE)
        swing = open_positions.json (catalyst)     +
                iv_rank_positions.json (iv-rank)    +
                pead_positions.json (drift)         (multi-day holds)

    This is what the swing/day caps are enforced against, so the two strategy
    families can fill their slots independently.
    """
    if trade_type == "day":
        return (_count_book("hft_positions.json", is_list=True)
                + _count_book("vwap_fade_positions.json", is_list=True))
    return (_count_book("open_positions.json", is_list=False)
            + _count_book("iv_rank_positions.json", is_list=True)
            + _count_book("pead_positions.json", is_list=True)
            + _count_book("bounce_positions.json", is_list=True))


MARKET_OPEN_HOUR   = 9     # 09:30 ET — before this, option marks are unreliable
MARKET_OPEN_MINUTE = 30


def _previous_trading_day(day) -> "datetime.date":
    """The weekday before `day` (Sat/Sun skipped). Holidays are NOT modeled —
    after a Monday holiday this returns Monday, which makes the stale-baseline
    guard below conservatively fall back to realized-only for one day."""
    prev = day - datetime.timedelta(days=1)
    while prev.weekday() >= 5:
        prev -= datetime.timedelta(days=1)
    return prev


def calculate_daily_pnl(equity: float | None = None) -> float:
    """
    True daily P&L = current mark-to-market equity − baseline equity for today.

    Baseline = the most recent equity snapshot from a date BEFORE today
    (i.e. yesterday's close, or whenever the bot last ran).

    Falls back to the REALIZED portion only (trades actually closed today,
    from the journal — no open-position marks) in three cases:

      1. No prior snapshot (first day of operation).
      2. PRE-OPEN / weekend: before 09:30 ET options don't trade, so the
         broker's marks on open spreads are stale or bid-skewed. Measured
         against yesterday's mid-marked snapshot that reads as a phantom
         "loss" — it once showed a third of the daily limit consumed before
         the market even opened, and a big enough phantom would latch the
         daily halt for the whole session.
      3. STALE baseline: if the last snapshot is older than the previous
         trading day (bot was off, snapshots stopped), equity-minus-baseline
         is a MULTI-day move — presenting it as "today's" P&L overstates the
         loss and can false-trip the halt.

    Realized-only is conservative in the right direction: genuine realized
    losses still count toward the halt, while unverifiable marks don't.
    """
    # Lazy import: equity_tracker imports position_manager which can cause
    # a cycle if imported at module load. Local import is safe.
    from equity_tracker import get_live_equity, get_baseline_snapshot_for_today
    from trade_journal import get_realized_pnl_today

    now = now_est()
    pre_open = (now.hour, now.minute) < (MARKET_OPEN_HOUR, MARKET_OPEN_MINUTE)
    if now.weekday() >= 5 or pre_open:
        return get_realized_pnl_today()

    snapshot = get_baseline_snapshot_for_today()
    baseline = float(snapshot.get("equity", 0) or 0) if snapshot else 0.0
    if baseline <= 0:
        # No prior baseline → fall back to realized-only (won't see open-position swings)
        return get_realized_pnl_today()

    try:
        baseline_date = datetime.date.fromisoformat(snapshot.get("date", ""))
        if baseline_date < _previous_trading_day(today_est()):
            return get_realized_pnl_today()
    except ValueError:
        return get_realized_pnl_today()   # unparseable date → don't trust the snapshot

    # Use the caller's strictly-read equity when given; get_live_equity falls
    # back to the last snapshot on a failed read, which is stale by design.
    current = float(equity) if equity and equity > 0 else get_live_equity()
    return current - baseline


def check_daily_loss_limit(equity: float) -> tuple[bool, float]:
    """
    Check if daily loss limit has been breached.

    Returns:
        (is_halted: bool, current_pnl: float)
    """
    state = load_state()

    # If already halted today, stay halted
    if state.get("halted"):
        return True, state.get("realized_pnl", 0.0)

    pnl = calculate_daily_pnl(equity)                 # network I/O — outside the lock
    cfg = active_config(equity)
    loss_pct = cfg["daily_loss_limit_pct"] if cfg else DAILY_LOSS_LIMIT_PCT
    limit = -abs(equity * loss_pct)
    halt_now = pnl <= limit

    # Persist under a cross-process lock so we re-read the latest state and
    # don't clobber a halt another strategy process set while we were computing.
    with file_lock(STATE_FILE):
        s = load_state()
        if s.get("halted"):
            # Someone else hit the limit first — respect it, don't un-halt.
            return True, s.get("realized_pnl", pnl)
        s["realized_pnl"] = pnl
        if halt_now:
            s["halted"] = True
        save_state(s)

    if halt_now:
        _log_halt_event(equity, pnl, limit)
        # Push to Telegram / email / Discord. Lazy import to keep notifier
        # optional — if event_notifier has a config error the halt itself
        # must still register.
        try:
            from event_notifier import notify_halt_triggered
            notify_halt_triggered(equity, pnl, limit)
        except Exception as e:
            print(f"[RiskManager] notify_halt_triggered failed: {e}")
        print(
            f"[RiskManager] ⛔ DAILY LOSS LIMIT HIT | "
            f"P&L: ${pnl:,.2f} | Limit: ${limit:,.2f} | Trading HALTED"
        )
        return True, pnl

    return False, pnl


# ─── Per-Strategy Capital Allocation ───────────────────────────────────────────

def deployed_capital_by_strategy() -> dict[str, float]:
    """
    Sum the cost basis of currently-open positions, grouped by strategy.

    Reads every local strategy book:
        open_positions.json        (catalyst long options)
        hft_positions.json         (intraday 0-DTE)
        vwap_fade_positions.json   (intraday VWAP fade)
        pead_positions.json        (post-earnings / news drift)
        bounce_positions.json      (capitulation bounce)
        iv_rank_positions.json     (defined-risk credit spreads)

    Long-option books use entry_price × |quantity| × 100 (the debit paid).
    IV-Rank sells net-credit spreads, so it uses max_risk × |quantity| (the
    collateral / max loss). Returns {strategy: dollars_deployed}. Strategies
    whose positions aren't tracked locally (e.g. broker-only legs) won't be
    fully counted — the cap is best-effort for those.
    """
    from collections import defaultdict
    out: dict[str, float] = defaultdict(float)

    try:
        from position_manager import load_positions
        for _sym, d in load_positions().items():
            strat = d.get("strategy", "unknown")
            px  = float(d.get("entry_price", 0) or 0)
            qty = abs(int(d.get("quantity", 0) or 0))
            out[strat] += px * qty * 100
    except Exception as e:
        print(f"[RiskManager] deployed_capital: could not read open_positions: {e}")

    try:
        if os.path.exists("hft_positions.json"):
            with open("hft_positions.json", "r") as f:
                hft = json.load(f)
            for p in (hft if isinstance(hft, list) else []):
                px  = float(p.get("entry_price", 0) or 0)
                qty = abs(int(p.get("quantity", 0) or 0))
                out["hft_intraday"] += px * qty * 100
    except Exception as e:
        print(f"[RiskManager] deployed_capital: could not read hft_positions: {e}")

    try:
        if os.path.exists("vwap_fade_positions.json"):
            with open("vwap_fade_positions.json", "r") as f:
                fade = json.load(f)
            for p in (fade if isinstance(fade, list) else []):
                px  = float(p.get("entry_price", 0) or 0)
                qty = abs(int(p.get("quantity", 0) or 0))
                out["vwap_fade"] += px * qty * 100
    except Exception as e:
        print(f"[RiskManager] deployed_capital: could not read vwap_fade_positions: {e}")

    try:
        if os.path.exists("pead_positions.json"):
            with open("pead_positions.json", "r") as f:
                pead = json.load(f)
            for p in (pead if isinstance(pead, list) else []):
                px  = float(p.get("entry_price", 0) or 0)
                qty = abs(int(p.get("quantity", 0) or 0))
                out["pead"] += px * qty * 100
    except Exception as e:
        print(f"[RiskManager] deployed_capital: could not read pead_positions: {e}")

    try:
        if os.path.exists("bounce_positions.json"):
            with open("bounce_positions.json", "r") as f:
                bounce = json.load(f)
            for p in (bounce if isinstance(bounce, list) else []):
                px  = float(p.get("entry_price", 0) or 0)
                qty = abs(int(p.get("quantity", 0) or 0))
                out["bounce"] += px * qty * 100
    except Exception as e:
        print(f"[RiskManager] deployed_capital: could not read bounce_positions: {e}")

    # IV-Rank sells DEFINED-RISK spreads (bull-put / bear-call / iron condor),
    # so the capital tied up isn't a debit paid — it's the collateral / max loss
    # (width − credit), stored per-contract as `max_risk`. entry_price × qty would
    # be meaningless for a net-credit structure, which is why iv_rank must be read
    # here explicitly rather than lumped in with the long-option books above.
    # Without this block iv_rank always reported $0 deployed even while holding
    # open spreads.
    try:
        if os.path.exists("iv_rank_positions.json"):
            with open("iv_rank_positions.json", "r") as f:
                ivr = json.load(f)
            for p in (ivr if isinstance(ivr, list) else []):
                qty      = abs(int(p.get("quantity", 0) or 0))
                max_risk = float(p.get("max_risk", 0) or 0)   # per-contract $ collateral
                if max_risk > 0:
                    out["iv_rank"] += max_risk * qty
                else:
                    # Legacy record without max_risk: fall back to the debit paid
                    # on the long legs. Under-counts a credit spread but beats $0.
                    long_debit = sum(float(l.get("entry_price", 0) or 0)
                                     for l in p.get("legs", [])
                                     if l.get("side") == "long")
                    out["iv_rank"] += long_debit * qty * 100
    except Exception as e:
        print(f"[RiskManager] deployed_capital: could not read iv_rank_positions: {e}")

    return dict(out)


def _strategy_budget(strategy: str | None, equity: float, base_budget: float) -> tuple[float, str | None]:
    """
    Clamp base_budget to the strategy's remaining capital allocation.

    Returns (allowed_budget, reject_reason). reject_reason is None when the
    strategy still has room; otherwise allowed_budget is 0 and reject_reason
    explains why.
    """
    alloc = (active_config(equity) or {}).get("strategy_allocation_pct") or STRATEGY_ALLOCATION_PCT
    if not strategy or strategy not in alloc:
        return base_budget, None

    cap = equity * alloc[strategy]
    deployed = deployed_capital_by_strategy().get(strategy, 0.0)
    remaining = cap - deployed

    if remaining <= 0:
        return 0.0, (f"{strategy} capital allocation full "
                     f"(${deployed:,.0f} deployed / ${cap:,.0f} cap)")

    return min(base_budget, remaining), None


def _bear_throttle(strategy: str | None, equity: float = 0.0) -> tuple[float, float, str | None]:
    """
    Risk adjustments for the current market regime.

    Returns (size_mult, cap_mult, reject_reason):
      • bull / unknown regime (or throttle off) → (1.0, 1.0, None) — a no-op.
      • bear regime → shrink the per-trade budget and the position cap, and (when
        BEAR_PAUSE_LONGS is set) reject new long-directional entries outright.

    BEAR_REGIME_THROTTLE is the global master switch; the active tier config can
    ADDITIONALLY disable the throttle for a given account size. Fails OPEN — if
    the regime can't be read it returns the no-op, so a transient data hiccup
    never blocks trading. The regime read is cached per day, so this is
    effectively free to call on every trade.
    """
    cfg = active_config(equity)
    tier_throttle = cfg["bear_regime_throttle"] if cfg else True
    if not BEAR_REGIME_THROTTLE or not tier_throttle or strategy in BEAR_THROTTLE_EXEMPT:
        return 1.0, 1.0, None
    try:
        from market_regime import is_bear_market
        if not is_bear_market():
            return 1.0, 1.0, None
    except Exception:
        return 1.0, 1.0, None

    reject = None
    # Pause new longs if configured globally (module constant) OR by the active
    # tier — small/micro tiers pause outright (they can't absorb even half-size
    # bleed) while standard keeps the de-risk-only default.
    pause_longs = BEAR_PAUSE_LONGS or bool(cfg and cfg.get("bear_pause_longs"))
    if pause_longs and strategy in LONG_DIRECTIONAL_STRATEGIES:
        reject = "Bear regime — new long-directional entries paused (SPY < 200d SMA)"
    return BEAR_SIZE_MULT, BEAR_POSITION_MULT, reject


def _red_day_throttle(strategy: str | None) -> tuple[float, str | None]:
    """
    Intraday red-day adjustment for NEW long entries.

    Returns (size_mult, reject_reason):
      • normal / unknown tape, gate off, or an ungated strategy → (1.0, None).
      • "weak" tape → (RED_DAY_SIZE_MULT, None) — halve the budget.
      • "red" tape  → (0.0, reject) — no new entries from the gated strategies
        until SPY recovers (hysteresis lives in market_regime.classify_red_day).

    Only RED_DAY_GATED_STRATEGIES are affected: iv_rank picks its own spread
    direction from the same signal (weak → bear-call, not bull-put), and bounce
    is the bear offense — a red day is exactly when it hunts. Fails OPEN, and the
    status read is TTL-cached, so this costs ~one SPY quote per 10 minutes.
    """
    if (not RED_DAY_GATE or strategy not in RED_DAY_GATED_STRATEGIES
            or strategy in BEAR_THROTTLE_EXEMPT):
        return 1.0, None
    try:
        from market_regime import intraday_market_status
        status = intraday_market_status()
    except Exception:
        return 1.0, None

    state = status.get("state")
    if state == "red":
        chg = status.get("spy_chg_pct")
        chg_txt = f"SPY {chg:+.2f}%" if chg is not None else "SPY deeply red"
        return 0.0, f"Red day — {chg_txt} intraday, new long entries paused until recovery"
    if state == "weak":
        return RED_DAY_SIZE_MULT, None
    return 1.0, None


# ─── Drawdown governor ───────────────────────────────────────────────────────────
#
# HIGH-WATER MARK PROVENANCE
# --------------------------
# drawdown_state.json records where its HWM came from ("hwm_source") and any
# external cash flows the operator has recorded ("cash_flows"). The rules:
#
#   * The file is read STRICTLY. A corrupt file used to read as {} — and the
#     next write re-anchored the HWM at current equity, silently erasing the
#     drawdown the governor exists to measure. Now it raises, and new entries
#     are refused until an operator repairs it.
#   * A MISSING file anchors at the highest equity already on record in
#     equity_curve.json (source "equity_curve_max"), and only at current equity
#     when there is no history at all (source "first_run_current_equity").
#   * Deposits and withdrawals move equity without being performance. The
#     broker's account-history endpoint is unavailable for sandbox accounts,
#     so they can't be detected automatically: the operator records them with
#     `python risk_manager.py record-cash-flow`. The effective HWM is the peak
#     plus the net flows recorded after the peak date.

def load_drawdown_state(strict: bool = True) -> dict:
    """The persisted drawdown state. strict (default) raises StateCorruption
    when the file exists but can't be parsed."""
    d = read_json(DRAWDOWN_STATE_FILE, {}, strict=strict)
    if not isinstance(d, dict):
        if strict:
            raise StateCorruption(f"{DRAWDOWN_STATE_FILE} is valid JSON but not an object")
        return {}
    return d


def _history_peak() -> tuple[float, str | None]:
    """Highest recorded equity in equity_curve.json and its date (0, None if none)."""
    try:
        from equity_tracker import load_equity_curve
        curve = load_equity_curve()
    except Exception:
        return 0.0, None
    best, best_date = 0.0, None
    for r in curve or []:
        try:
            e = float(r.get("equity", 0) or 0)
        except (TypeError, ValueError):
            continue
        if e > best:
            best, best_date = e, r.get("date")
    return best, best_date


def net_cash_flows_since(st: dict, since: str | None) -> float:
    """Sum of recorded external cash flows dated after `since` (ISO date)."""
    total = 0.0
    for cf in st.get("cash_flows", []) or []:
        try:
            if since is None or str(cf.get("date", "")) > str(since):
                total += float(cf.get("amount", 0) or 0)
        except (TypeError, ValueError):
            continue
    return total


def effective_hwm(st: dict) -> float:
    """Peak equity adjusted for deposits/withdrawals recorded after the peak."""
    hwm = float(st.get("hwm", 0) or 0)
    if hwm <= 0:
        return 0.0
    return hwm + net_cash_flows_since(st, st.get("hwm_date"))


def update_high_water_mark(equity: float) -> float:
    """
    Ratchet the persisted high-water mark and return the EFFECTIVE HWM (peak
    plus recorded cash flows since the peak).

    Raises StateCorruption if drawdown_state.json is unreadable — callers must
    treat that as "drawdown unknown", never as "no drawdown".
    """
    if equity <= 0:
        return effective_hwm(load_drawdown_state())
    with file_lock(DRAWDOWN_STATE_FILE):
        st = load_drawdown_state()
        if not st:
            peak, peak_date = _history_peak()
            if peak > equity:
                st = {"hwm": round(peak, 2), "hwm_date": peak_date or today_est().isoformat(),
                      "anchored_at": today_est().isoformat(), "hwm_source": "equity_curve_max"}
            else:
                st = {"hwm": round(equity, 2), "hwm_date": today_est().isoformat(),
                      "anchored_at": today_est().isoformat(),
                      "hwm_source": "first_run_current_equity"}
            atomic_write_json(DRAWDOWN_STATE_FILE, st)
        # Compare against the flow-adjusted peak: a deposit must not register
        # as a new performance high by itself.
        if equity > effective_hwm(st):
            flows = net_cash_flows_since(st, st.get("hwm_date"))
            st["hwm"] = round(equity - flows, 2) if flows else round(equity, 2)
            st["hwm_date"] = today_est().isoformat()
            st.setdefault("anchored_at", today_est().isoformat())
            st["hwm_source"] = st.get("hwm_source") or "ratchet"
            atomic_write_json(DRAWDOWN_STATE_FILE, st)
        return effective_hwm(st)


def record_cash_flow(amount: float, date: str, note: str) -> dict:
    """
    Record an external deposit (+) or withdrawal (-) so the drawdown governor
    does not mistake it for trading performance. Append-only; nothing is reset.
    """
    datetime.date.fromisoformat(date)          # validate
    if not note or not str(note).strip():
        raise ValueError("a note describing the cash flow is required")
    with file_lock(DRAWDOWN_STATE_FILE):
        st = load_drawdown_state()
        st.setdefault("cash_flows", []).append({
            "date": date, "amount": round(float(amount), 2), "note": str(note)[:200],
            "recorded_at": now_est().isoformat(timespec="seconds"),
        })
        atomic_write_json(DRAWDOWN_STATE_FILE, st)
    return st


def _rolling_pnl_pct(days: int = WEEKLY_LOOKBACK_DAYS) -> float | None:
    """
    Trailing P&L over the last `days` trading days as a fraction (e.g. -0.08),
    using each day's CLOSING equity (last snapshot of the day). None if there
    isn't enough history. Lazy import avoids an equity_tracker import cycle.
    Recorded cash flows inside the window are removed from the change.
    """
    try:
        from equity_tracker import load_equity_curve
        curve = load_equity_curve()
    except Exception:
        return None
    closes: dict[str, float] = {}
    for r in curve:
        d = r.get("date")
        e = float(r.get("equity", 0) or 0)
        if d and e > 0:
            closes[d] = e                      # last snapshot of each day wins
    dates = sorted(closes)
    if len(dates) < days + 1:
        return None
    past_date = dates[-(days + 1)]
    past = closes[past_date]
    if past <= 0:
        return None
    try:
        flows = net_cash_flows_since(load_drawdown_state(strict=False), past_date)
    except Exception:
        flows = 0.0
    return (closes[dates[-1]] - flows - past) / past


def drawdown_governor(equity: float) -> tuple[float, str | None]:
    """
    Profit-protection layer. Returns (size_mult, reject_reason):
      • size_mult < 1.0   → de-risk new entries (graduated)
      • reject_reason set  → stop opening new positions entirely

    Applies to EVERY strategy — an account-level halt has no exemptions.
    FAILS CLOSED: if the drawdown can't be measured (unreadable state, bad
    equity), new entries are refused. Exits are never routed through here.
    """
    if not DRAWDOWN_GOVERNOR:
        return 1.0, None
    if equity <= 0:
        return 0.0, "Drawdown governor: account equity unavailable — new entries blocked"
    try:
        hwm = update_high_water_mark(equity)
        if hwm <= 0:
            return 0.0, "Drawdown governor: no usable high-water mark — new entries blocked"
        dd = (equity - hwm) / hwm              # <= 0

        # Hard stops first.
        if dd <= -DD_HALT_PCT:
            return 0.0, (f"Drawdown halt — down {abs(dd) * 100:.1f}% from peak "
                         f"${hwm:,.0f} (limit {DD_HALT_PCT * 100:.0f}%)")
        weekly = _rolling_pnl_pct()
        if weekly is not None and weekly <= -WEEKLY_LOSS_LIMIT_PCT:
            return 0.0, (f"Weekly loss limit — down {abs(weekly) * 100:.1f}% over "
                         f"{WEEKLY_LOOKBACK_DAYS} trading days "
                         f"(limit {WEEKLY_LOSS_LIMIT_PCT * 100:.0f}%)")

        # Graduated de-risk.
        if dd <= -DD_DERISK_QUARTER_PCT:
            return 0.25, None
        if dd <= -DD_DERISK_HALF_PCT:
            return 0.50, None
        return 1.0, None
    except Exception as e:
        return 0.0, f"Drawdown governor unavailable ({e}) — new entries blocked"


def drawdown_loss_budget(equity: float) -> float | None:
    """
    Dollars of FURTHER loss the account can take before it reaches the
    DD_HALT_PCT floor below the effective high-water mark. None if unknown.

    The drawdown halt only stops NEW entries; what bounds the account's total
    loss is keeping the worst case of everything already open inside this
    budget (see authorize_entry).
    """
    try:
        hwm = effective_hwm(load_drawdown_state())
    except Exception:
        return None
    if hwm <= 0 or equity <= 0:
        return None
    floor = hwm * (1 - DD_HALT_PCT)
    return round(equity - floor, 2)


def drawdown_status(equity: float) -> dict:
    """Snapshot of the governor state for the dashboard / logs.

    Runs the governor FIRST so the high-water mark is anchored/ratcheted before
    we read it back (otherwise the very first call would report hwm=0).
    """
    mult, reject = drawdown_governor(equity)
    try:
        st = load_drawdown_state()
    except Exception:
        st = {}
    hwm    = effective_hwm(st)
    dd_pct = round((equity - hwm) / hwm * 100, 2) if hwm > 0 and equity > 0 else 0.0
    weekly = _rolling_pnl_pct()
    return {
        "hwm":          round(hwm, 2),
        "hwm_raw":      round(float(st.get("hwm", 0) or 0), 2),
        "hwm_date":     st.get("hwm_date"),
        "hwm_source":   st.get("hwm_source", "unrecorded (pre-provenance)"),
        "cash_flows_recorded": len(st.get("cash_flows", []) or []),
        "drawdown_pct": dd_pct,
        "weekly_pct":   round(weekly * 100, 2) if weekly is not None else None,
        "size_mult":    mult,
        "halted":       reject is not None,
        "reason":       reject,
        "loss_budget_to_floor": drawdown_loss_budget(equity),
    }


def _iv_mult_from_ctx(strategy: str | None, ctx: dict | None) -> float:
    """
    PURE: IV-aware size multiplier for a long-premium buyer given its IV context.
    1.0 (no change) unless the strategy is an IV-sized buyer AND options are rich.
    """
    if not IV_AWARE_SIZING or strategy not in IV_SIZED_STRATEGIES or not ctx:
        return 1.0
    if ctx.get("regime") != "rich":
        return 1.0
    rank  = ctx.get("iv_rank")
    ratio = ctx.get("iv_hv_ratio")
    very = ((rank is not None and rank >= IV_VERY_RICH_RANK) or
            (ratio is not None and ratio >= IV_VERY_RICH_RATIO))
    return IV_VERY_RICH_MULT if very else IV_RICH_MULT


def _iv_size_mult(strategy: str | None, ticker: str) -> float:
    """IV-aware size multiplier (1.0 = unchanged). FAILS OPEN if IV unavailable."""
    if not IV_AWARE_SIZING or strategy not in IV_SIZED_STRATEGIES:
        return 1.0
    try:
        from iv_provider import iv_context
        ctx = iv_context(ticker)
    except Exception:
        return 1.0
    return _iv_mult_from_ctx(strategy, ctx)


# ─── Full Pre-Trade Check ──────────────────────────────────────────────────────

def _read_equity_strict() -> float:
    """Account equity from a STRICT broker read (raises on failure)."""
    balances = get_account_balance(strict=True)
    return float(balances.get("total_equity", 0) or 0)


def _exposure_snapshot(broker_positions: list[dict]):
    from exposure import snapshot
    return snapshot(broker_positions)


def _account_halt_reason(equity: float, strategy: str | None) -> str | None:
    """
    Account-level reasons no NEW position may open, for ANY strategy:
    operator halt, daily-loss halt, drawdown/weekly halt. No exemptions — these
    protect the account, not a strategy's edge. Exits never consult this.
    """
    try:
        from bot_control import control_block_reason
        control_reject = control_block_reason(strategy)
    except Exception as e:
        control_reject = f"Operator control check failed ({e}) — new entries blocked"
    if control_reject:
        return control_reject
    try:
        if load_state().get("halted"):
            return "Daily loss limit halt is active"
    except Exception as e:
        return f"Risk state unreadable ({e}) — new entries blocked"
    dd_mult, dd_reject = drawdown_governor(equity)
    return dd_reject


def _exposure_reject(snap) -> str | None:
    """Reject reason when open exposure makes any new risk unsafe."""
    if snap.undefined:
        desc = ", ".join(f"{i.underlying} {'/'.join(s for s in i.symbols if s)} ({i.source})"
                         for i in snap.undefined[:4])
        return (f"Undefined-risk exposure open ({desc}) — no new risk until it is "
                f"closed or covered")
    if snap.uncertain:
        desc = ", ".join(f"{i.underlying} ({i.source}: {i.detail})" for i in snap.uncertain[:4])
        return f"Unconfirmed exposure ({desc}) — no new risk until it is reconciled"
    return None


def pre_trade_check(ticker: str, strategy: str | None = None) -> dict:
    """
    Run all risk checks before selecting a contract for a new trade.

    `strategy` (optional) enables the per-strategy capital cap: the returned
    budget is clamped to that strategy's remaining allocation, and the trade
    is rejected outright if the strategy is already fully deployed.

    FAILS CLOSED on essential state: if equity, the broker's positions, the
    local books, the pending-order ledger, the operator control file or the
    drawdown state can't be read, the trade is rejected. Regime, red-day, vega
    and IV-sizing inputs are advisory market data and still fail open.

    This is the SCREEN. The final gate — with the trade's actual worst-case
    loss — is authorize_entry(), called immediately before the order is sent.

    Returns:
        {
            "approved": bool,
            "reason": str,
            "equity": float,
            "budget": float,        # Max $ for this trade
            "daily_pnl": float,
            "max_trade_loss": float,  # Worst-case per-trade loss ceiling ($)
        }
    """
    try:
        equity = _read_equity_strict()
    except Exception as e:
        return _reject(f"Could not fetch account equity ({e})", equity=0, budget=0, pnl=0)

    if equity <= 0:
        return _reject("Could not fetch account equity", equity=0, budget=0, pnl=0)

    # Operator control (bot_control / external Discord bot): a MANUAL halt or a
    # paused strategy blocks new entries immediately. Cheap (local file) and
    # checked first. An unreadable control file BLOCKS (see bot_control).
    try:
        from bot_control import control_block_reason
        control_reject = control_block_reason(strategy)
    except Exception as e:
        control_reject = f"Operator control check failed ({e}) — new entries blocked"
    if control_reject:
        return _reject(control_reject, equity=equity, budget=0, pnl=0)

    # Retired strategy — no NEW entries (exits still run via the monitor loops).
    # Enforced here so it holds even when the tier config can't be read.
    if strategy in RETIRED_STRATEGIES:
        return _reject(
            f"{strategy} is retired (negative-EV) — new entries disabled",
            equity=equity, budget=0, pnl=0,
        )

    # Paused strategy — temporarily disabled pending revalidation (exits run).
    if strategy in PAUSED_STRATEGIES:
        return _reject(
            f"{strategy} is paused pending revalidation — new entries disabled",
            equity=equity, budget=0, pnl=0,
        )

    # Account-size-aware tier config (tiers + dashboard overrides). None → the
    # module-constant fallback path, which behaves exactly like the standard tier.
    cfg = active_config(equity)

    # Strategy enabled for this tier? The small/micro tiers disable intraday
    # day-trading (PDT rule under $25k) and the negative-EV catalyst engine.
    # A disabled strategy may still MONITOR and exit its open positions — it
    # just can't OPEN new ones, so nothing gets stranded unmanaged.
    if cfg and strategy and strategy not in cfg["enabled_strategies"]:
        return _reject(
            f"{strategy} disabled for '{cfg['tier']}' tier (account ${equity:,.0f})",
            equity=equity, budget=0, pnl=0,
        )

    # Daily loss limit
    try:
        halted, daily_pnl = check_daily_loss_limit(equity)
    except Exception as e:
        return _reject(f"Daily-loss state unavailable ({e}) — new entries blocked",
                       equity=equity, budget=0, pnl=0)
    if halted:
        return _reject(
            f"Daily loss limit hit (P&L: ${daily_pnl:,.2f})",
            equity=equity, budget=0, pnl=daily_pnl
        )

    # Drawdown governor — account-level, so it applies to EVERY strategy (the
    # bounce strategy used to be exempt and kept opening risk through a 35%
    # drawdown). Fails closed when the drawdown can't be measured.
    dd_mult, dd_reject = drawdown_governor(equity)
    if dd_reject:
        return _reject(dd_reject, equity=equity, budget=0, pnl=daily_pnl)

    # Bear-market throttle — de-risk (and optionally pause longs) in a downtrend.
    size_mult, cap_mult, regime_reject = _bear_throttle(strategy, equity)
    if regime_reject:
        return _reject(regime_reject, equity=equity, budget=0, pnl=daily_pnl)

    # Intraday red-day gate — the acute version of the bear throttle: throttle or
    # pause new long entries while SPY is meaningfully red RIGHT NOW. Composed
    # with min(), not a product: both gates measure the same phenomenon (broad-
    # market weakness) at two timescales, so multiplying would double-count it.
    red_mult, red_reject = _red_day_throttle(strategy)
    if red_reject:
        return _reject(red_reject, equity=equity, budget=0, pnl=daily_pnl)
    size_mult = min(size_mult, red_mult)

    # Everything currently open, in flight, adopted, or held at the broker with
    # no local owner — read strictly.
    try:
        broker_positions = get_open_positions(strict=True)
        snap = _exposure_snapshot(broker_positions)
    except Exception as e:
        return _reject(f"Open exposure could not be determined ({e}) — new entries blocked",
                       equity=equity, budget=0, pnl=daily_pnl)
    exposure_reject = _exposure_reject(snap)
    if exposure_reject:
        return _reject(exposure_reject, equity=equity, budget=0, pnl=daily_pnl)

    # Max open positions — enforced PER TRADE TYPE so swing and day trades have
    # independent budgets (a full swing book doesn't block intraday day trades).
    # Caps come from the active tier (smaller accounts hold fewer positions) and
    # are further shrunk in a bear regime (cap_mult < 1). Adopted/unclaimed
    # broker positions occupy slots too.
    trade_type = trade_type_for(strategy)
    if cfg:
        base_cap = cfg["max_day_positions"] if trade_type == "day" else cfg["max_swing_positions"]
    else:
        base_cap = MAX_DAY_POSITIONS if trade_type == "day" else MAX_SWING_POSITIONS
    type_cap   = max(1, int(base_cap * cap_mult))
    try:
        type_count = max(count_positions_by_type(trade_type), snap.count(trade_type))
    except Exception as e:
        return _reject(f"Position books unreadable ({e}) — new entries blocked",
                       equity=equity, budget=0, pnl=daily_pnl)
    if type_count >= type_cap:
        return _reject(
            f"Max {trade_type} positions reached ({type_count}/{type_cap})",
            equity=equity, budget=0, pnl=daily_pnl
        )

    # Duplicate position guard — broker holdings, plus anything open, adopted,
    # reserved or in flight on this underlying in any local record.
    try:
        dup = (is_already_in_position(ticker, broker_positions)
               or ticker.upper() in set(snap.underlyings())
               or any(i.underlying == ticker.upper() for i in snap.items if i.source == "reservation"))
    except Exception as e:
        return _reject(f"Duplicate-position check failed ({e})",
                       equity=equity, budget=0, pnl=daily_pnl)
    if dup:
        return _reject(
            f"Already in position on {ticker}",
            equity=equity, budget=0, pnl=daily_pnl
        )

    # Correlation / concentration guard — don't stack the book into one cluster.
    concentration = concentration_reject(ticker, extra_underlyings=snap.underlyings())
    if concentration:
        return _reject(concentration, equity=equity, budget=0, pnl=daily_pnl)

    # Portfolio vega guard — don't pile more volatility exposure on the same side
    # once the book is already lopsided (fails open if greeks unavailable).
    vega = _vega_reject(strategy, equity)
    if vega:
        return _reject(vega, equity=equity, budget=0, pnl=daily_pnl)

    # Calculate budget, then clamp to the strategy's capital allocation.
    budget = get_position_size(equity)
    budget, alloc_reject = _strategy_budget(strategy, equity, budget)
    if alloc_reject:
        return _reject(alloc_reject, equity=equity, budget=0, pnl=daily_pnl)
    budget *= size_mult   # bear-regime throttle shrinks the final budget
    budget *= dd_mult     # drawdown governor de-risk (graduated)

    # IV-aware sizing — long-premium buyers trade smaller when options are rich.
    iv_mult = _iv_size_mult(strategy, ticker)
    budget *= iv_mult

    print(
        f"[RiskManager] ✅ {ticker} approved | "
        f"Equity: ${equity:,.2f} | Budget: ${budget:,.2f} | "
        f"Daily P&L: ${daily_pnl:,.2f} | {trade_type.capitalize()} positions: {type_count}/{type_cap}"
        + (f" | Strategy: {strategy}" if strategy else "")
        + (" | ⚠ RED-day throttle" if red_mult < 1.0 else (" | ⚠ BEAR throttle" if size_mult < 1.0 else ""))
        + (f" | ⚠ drawdown ×{dd_mult:.2f}" if dd_mult < 1.0 else "")
        + (f" | ⚠ IV-rich size ×{iv_mult:.1f}" if iv_mult < 1.0 else "")
    )

    return {
        "approved": True,
        "reason":   "All checks passed",
        "equity":   equity,
        "budget":   budget,
        "daily_pnl": daily_pnl,
        # Worst-case per-trade loss ceiling (dollars). Sizing for EVERY structure
        # (spreads AND long premium) clamps against this.
        "max_trade_loss": round(max_trade_loss_dollars(equity), 2),
        "open_worst_case": snap.total_worst_case,
    }


RISK_GATE_FILE = "risk_gate"     # lock name only — serializes final entry authorizations


def authorize_entry(ticker: str, strategy: str, worst_case_loss: float,
                    key: str | None = None) -> dict:
    """
    FINAL gate, called immediately before an opening order is sent, with the
    trade's actual worst-case loss (long premium: debit × qty × 100 plus fees;
    defined-risk spread: max loss × qty).

    Re-checks the account-level halts (they may have tripped since the screen),
    the per-trade loss cap, and the loss budget to the drawdown floor:

        open worst case + this trade's worst case  <=  equity − HWM × (1 − DD_HALT_PCT)

    That last check is what makes the 13% drawdown limit a bound on account
    LOSS rather than only a switch that stops new entries: the drawdown halt
    stops entries, but positions opened before it trips can keep losing. With
    every structure's worst case inside the remaining budget, the positions
    open at any time cannot jointly take the account below the floor (fees,
    assignment and exercise mechanics aside).

    Runs under a cross-process lock and records a reservation, so two strategy
    processes can't both spend the same budget. The caller must call
    release_entry(key) once the resulting position is in its book (or the
    order resolved with no fill). Reservations also expire on their own.
    """
    import uuid as _uuid
    from exposure import add_reservation
    key = key or f"{strategy}-{ticker}-{_uuid.uuid4().hex[:8]}"
    try:
        wc = float(worst_case_loss)
    except (TypeError, ValueError):
        wc = -1.0
    if not (wc > 0) or wc != wc:
        return _reject(f"Worst-case loss for {ticker} not computable ({worst_case_loss!r})",
                       equity=0, budget=0, pnl=0)
    try:
        equity = _read_equity_strict()
    except Exception as e:
        return _reject(f"Could not fetch account equity ({e})", equity=0, budget=0, pnl=0)
    if equity <= 0:
        return _reject("Could not fetch account equity", equity=0, budget=0, pnl=0)

    halt = _account_halt_reason(equity, strategy)
    if halt:
        return _reject(halt, equity=equity, budget=0, pnl=0)
    if strategy in RETIRED_STRATEGIES or strategy in PAUSED_STRATEGIES:
        return _reject(f"{strategy} is not accepting new entries", equity=equity, budget=0, pnl=0)

    cap = max_trade_loss_dollars(equity)
    if wc > cap:
        return _reject(f"Worst-case loss ${wc:,.0f} exceeds per-trade cap ${cap:,.0f}",
                       equity=equity, budget=0, pnl=0)

    try:
        broker_positions = get_open_positions(strict=True)
    except Exception as e:
        return _reject(f"Broker positions unreadable ({e})", equity=equity, budget=0, pnl=0)

    try:
        with file_lock(RISK_GATE_FILE):
            snap = _exposure_snapshot(broker_positions)
            reason = _exposure_reject(snap)
            if reason:
                return _reject(reason, equity=equity, budget=0, pnl=0)
            if DRAWDOWN_GOVERNOR:
                budget_left = drawdown_loss_budget(equity)
                if budget_left is None:
                    return _reject("Loss budget to the drawdown floor is unknown",
                                   equity=equity, budget=0, pnl=0)
                if snap.total_worst_case + wc > budget_left:
                    return _reject(
                        f"Worst case of open positions ${snap.total_worst_case:,.0f} + this trade "
                        f"${wc:,.0f} exceeds the ${max(budget_left, 0):,.0f} left before the "
                        f"{DD_HALT_PCT:.0%} drawdown floor",
                        equity=equity, budget=0, pnl=0)
            add_reservation(key, strategy, ticker, wc, trade_type_for(strategy))
    except Exception as e:
        return _reject(f"Entry authorization failed ({e})", equity=equity, budget=0, pnl=0)

    return {"approved": True, "reason": "authorized", "key": key, "equity": equity,
            "worst_case": round(wc, 2), "budget": 0, "daily_pnl": 0}


def release_entry(key: str | None) -> None:
    """Drop an authorize_entry reservation. Safe to call twice / with None."""
    if not key:
        return
    try:
        from exposure import release_reservation
        release_reservation(key)
    except Exception as e:
        print(f"[RiskManager] could not release reservation {key}: {e}")


def record_trade(ticker: str):
    """Record that a trade was placed today.

    Wrapped in a cross-process lock so two strategies placing trades at the
    same time can't both read trades_today=N and both write N+1 (lost update).
    """
    with file_lock(STATE_FILE):
        state = load_state()
        state["trades_today"] = state.get("trades_today", 0) + 1
        save_state(state)
    print(f"[RiskManager] Trade recorded for {ticker} | Total today: {state['trades_today']}")


def reconcile_positions_from_broker() -> int:
    """
    Walk local open_positions.json and verify each one is still open at
    the broker. Anything in the local file but missing from the broker
    was closed outside the bot (manual close, expiry assignment, broker
    auto-close) — we journal it as closed_externally and drop it from
    the local file so the bot doesn't think it still owns it.

    Returns the count of stale positions reconciled (mostly for logging).
    """
    # Local imports to avoid cycles at module load.
    from position_manager import load_positions, remove_position

    try:
        # strict=True → a failed broker read raises instead of returning [],
        # so a transient outage can't make us journal every open position as
        # closed_externally and orphan it from exit management.
        broker_pos    = get_open_positions(strict=True)
        broker_syms   = {p.get("symbol") for p in broker_pos if p.get("symbol")}
        local_pos     = load_positions()
    except Exception as e:
        print(f"[RiskManager] reconcile_positions_from_broker: could not query broker: {e}")
        return 0

    stale = [sym for sym in local_pos if sym not in broker_syms]
    for sym in stale:
        print(f"[RiskManager] Stale local position {sym} not at broker — journaling as closed_externally")
        try:
            # remove_position resolves an exit price from the chain when None
            # is passed, journals the close, and deletes from open_positions.
            remove_position(sym, exit_price=None, exit_reason="closed_externally")
        except Exception as e:
            print(f"[RiskManager]   reconcile of {sym} failed: {e}")

    # Untracked broker positions (interesting but non-fatal — show them on the
    # dashboard via build_positions_data's "broker" fallback path).
    untracked = [s for s in broker_syms if s and s not in local_pos and len(s) > 6]
    if untracked:
        print(f"[RiskManager] {len(untracked)} broker position(s) not in local file (shown as 'broker' on dashboard)")

    return len(stale)


def reconcile_from_broker() -> None:
    """
    Called once at startup to sync risk state with the broker.

    Two things happen:
      1. Position reconciliation — any locally-tracked positions that have
         been closed at the broker (manual close, expiry, etc.) are
         journaled and removed locally, so the bot doesn't double-count
         them as open or skip re-entry on the underlying.
      2. Halt-state reconciliation — re-runs the daily loss check against
         live equity, restoring the halt flag if the limit was already
         breached today.
    """
    # Position reconciliation first so the equity snapshot below reflects
    # any unrealized-→-realized conversion the closed_externally journal
    # entries are about to cause.
    n_stale = reconcile_positions_from_broker()
    if n_stale:
        print(f"[RiskManager] Reconciled {n_stale} stale local position(s)")

    balances = get_account_balance()
    equity = balances.get("total_equity", 0)
    if equity <= 0:
        print("[RiskManager] reconcile_from_broker: could not fetch equity — skipping halt check")
        return
    halted, pnl = check_daily_loss_limit(equity)
    status = "HALTED" if halted else "OK"
    print(
        f"[RiskManager] Reconciled | Equity: ${equity:,.2f} | "
        f"Daily P&L: ${pnl:,.2f} | Status: {status}"
    )


def _reject(reason: str, equity: float, budget: float, pnl: float) -> dict:
    print(f"[RiskManager] ❌ Trade rejected: {reason}")
    return {
        "approved":  False,
        "reason":    reason,
        "equity":    equity,
        "budget":    budget,
        "daily_pnl": pnl,
    }


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Risk-manager operator utilities")
    sub = ap.add_subparsers(dest="cmd")
    cf = sub.add_parser("record-cash-flow",
                        help="Record an external deposit (+) or withdrawal (-) so the drawdown "
                             "governor does not treat it as trading performance")
    cf.add_argument("--amount", type=float, required=True)
    cf.add_argument("--date", required=True, help="YYYY-MM-DD the cash moved")
    cf.add_argument("--note", required=True)
    sub.add_parser("drawdown-status", help="Print the drawdown governor state (needs broker equity)")
    a = ap.parse_args()
    if a.cmd == "record-cash-flow":
        st = record_cash_flow(a.amount, a.date, a.note)
        print(json.dumps({"hwm": st.get("hwm"), "hwm_date": st.get("hwm_date"),
                          "effective_hwm": effective_hwm(st),
                          "cash_flows": st.get("cash_flows")}, indent=2))
    elif a.cmd == "drawdown-status":
        print(json.dumps(drawdown_status(_read_equity_strict()), indent=2, default=str))
    else:
        ap.print_help()
