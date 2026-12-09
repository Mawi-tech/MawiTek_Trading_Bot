"""
portfolio_sim.py — chronological portfolio simulation for backtests.

WHY THIS EXISTS
---------------
The strategy backtests simulated each ticker's history on its own and sized
every trade either from fixed starting capital or from an equity figure that
already included the P&L of trades that had not yet exited (the IV-rank
backtest looped ticker by ticker and did `equity += pnl` immediately, so AAPL's
2026 results funded MSFT's 2024 position size). The PEAD backtest forced at
least one contract (`max(1, ...)`), so 96 of 97 entries in a saved run
exceeded the stated $200 budget.

Here a strategy backtest only produces CANDIDATE trades, priced per ONE
contract (unit), and this module decides — strictly in time order — which of
them the account could actually have taken, and at what size:

  * a candidate becomes available at its signal time and is entered at its
    entry time (the backtest must set entry after the signal, e.g. next open);
  * exits are processed before entries on the same timestamp, and a trade's
    P&L reaches cash ONLY at its exit;
  * size = floor(risk budget / unit worst-case loss) — never a forced minimum;
    the budget is a fraction of REALIZED equity at entry time;
  * the position must be affordable from free cash (premium paid, or the
    margin a defined-risk spread ties up);
  * caps: concurrent positions, one position per ticker, open worst-case
    exposure as a fraction of equity.

Skipped candidates are counted by reason so it is visible how much of a
strategy's paper edge the account could not actually have captured.

Costs: each candidate carries gross P&L per unit and round-trip cost per unit
separately, so the same candidate set can be re-run at different cost
multipliers (cost sensitivity).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass
class Candidate:
    ticker: str
    signal_time: str          # ISO date/time the signal was knowable
    entry_time: str           # ISO date/time the trade can actually be entered (> signal)
    exit_time: str            # ISO date/time it exits
    unit_capital: float       # cash a unit ties up (premium paid / spread margin), $
    unit_worst_case: float    # max loss of one unit incl. costs, $
    unit_gross_pnl: float     # P&L of one unit before costs, $
    unit_cost: float          # round-trip costs of one unit (commissions + spread), $
    meta: dict = field(default_factory=dict)


@dataclass
class SimConfig:
    starting_capital: float
    risk_per_trade_pct: float          # budget = pct × realized equity
    max_concurrent: int = 10
    one_per_ticker: bool = True
    max_open_worst_case_pct: float = 1.0   # of realized equity
    cost_multiplier: float = 1.0


def simulate(candidates: list[Candidate], cfg: SimConfig) -> dict:
    """Run the candidates through the account in time order."""
    for c in candidates:
        if not (c.signal_time <= c.entry_time):
            raise ValueError(f"{c.ticker}: entry {c.entry_time} precedes its signal {c.signal_time}")
        if not (c.entry_time < c.exit_time):
            raise ValueError(f"{c.ticker}: exit {c.exit_time} is not after entry {c.entry_time}")

    events = []
    for i, c in enumerate(candidates):
        events.append((c.entry_time, 1, i))       # exits (0) sort before entries (1)
    events.sort()

    cash = cfg.starting_capital
    realized = cfg.starting_capital
    open_pos: dict[int, dict] = {}
    exits_pending: list[tuple[str, int]] = []
    trades, skipped = [], {}
    curve = [{"time": min((c.signal_time for c in candidates), default=""), "equity": realized}]

    def _skip(reason):
        skipped[reason] = skipped.get(reason, 0) + 1

    def _close_until(t: str):
        nonlocal cash, realized
        exits_pending.sort()
        while exits_pending and exits_pending[0][0] <= t:
            et, idx = exits_pending.pop(0)
            p = open_pos.pop(idx)
            c = candidates[idx]
            net_unit = c.unit_gross_pnl - c.unit_cost * cfg.cost_multiplier
            pnl = round(net_unit * p["qty"], 2)
            cash += p["capital"] + pnl
            realized += pnl
            trades.append({**p["row"], "exit_time": c.exit_time, "pnl_dollar": pnl,
                           "gross_pnl": round(c.unit_gross_pnl * p["qty"], 2),
                           "costs": round(c.unit_cost * cfg.cost_multiplier * p["qty"], 2),
                           "equity_after": round(realized, 2)})
            curve.append({"time": et, "equity": round(realized, 2)})

    for t, _kind, idx in events:
        _close_until(t)
        c = candidates[idx]
        if len(open_pos) >= cfg.max_concurrent:
            _skip("max_concurrent")
            continue
        if cfg.one_per_ticker and any(candidates[j].ticker == c.ticker for j in open_pos):
            _skip("ticker_already_open")
            continue
        worst = c.unit_worst_case + c.unit_cost * (cfg.cost_multiplier - 1)
        if worst <= 0 or c.unit_capital <= 0:
            _skip("invalid_unit_economics")
            continue
        budget = realized * cfg.risk_per_trade_pct
        qty = int(math.floor(budget / worst))
        if qty <= 0:
            _skip("unaffordable_one_contract_exceeds_budget")
            continue
        open_worst = sum(p["worst"] for p in open_pos.values())
        room = realized * cfg.max_open_worst_case_pct - open_worst
        qty = min(qty, int(math.floor(room / worst)) if room > 0 else 0)
        if qty <= 0:
            _skip("open_exposure_cap")
            continue
        qty = min(qty, int(math.floor(cash / c.unit_capital)))
        if qty <= 0:
            _skip("insufficient_cash")
            continue
        capital = c.unit_capital * qty
        cash -= capital
        open_pos[idx] = {"qty": qty, "capital": capital, "worst": worst * qty,
                         "row": {"ticker": c.ticker, "signal_time": c.signal_time,
                                 "entry_time": c.entry_time, "contracts": qty,
                                 "budget": round(budget, 2), **c.meta}}
        exits_pending.append((c.exit_time, idx))

    _close_until("9999-12-31")
    trades.sort(key=lambda r: (r["exit_time"], r["entry_time"]))
    return {"trades": trades, "skipped": skipped, "equity_curve": curve,
            "final_equity": round(realized, 2),
            "candidates": len(candidates), "taken": len(trades)}


# ─── Reporting helpers ────────────────────────────────────────────────────────

def summarize(result: dict, starting_capital: float) -> dict:
    pnls = [t["pnl_dollar"] for t in result["trades"]]
    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p < 0]
    peak, mdd = starting_capital, 0.0
    for pt in result["equity_curve"]:
        peak = max(peak, pt["equity"])
        mdd = max(mdd, (peak - pt["equity"]) / peak if peak > 0 else 0.0)
    return {
        "candidates": result["candidates"], "taken": result["taken"],
        "skipped": result["skipped"],
        "trades": len(pnls), "wins": len(wins), "losses": len(losses),
        "breakeven": sum(1 for p in pnls if p == 0),
        "win_rate": round(len(wins) / len(pnls) * 100, 1) if pnls else 0.0,
        "net_pnl": round(sum(pnls), 2),
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses else None,
        "return_pct": round((result["final_equity"] - starting_capital) / starting_capital * 100, 2),
        "max_drawdown_pct": round(mdd * 100, 2),
        "concentration": concentration(pnls),
    }


def concentration(pnls: list[float], top_n: int = 3) -> dict:
    """How much of the net result the best few trades account for. If the top
    winners exceed the whole net profit, the rest of the book lost money."""
    net = sum(pnls)
    top = sorted(pnls, reverse=True)[:top_n]
    return {
        f"top{top_n}_winners": round(sum(top), 2),
        "net": round(net, 2),
        f"net_without_top{top_n}": round(net - sum(top), 2),
        f"top{top_n}_share_of_net": round(sum(top) / net, 2) if net > 0 else None,
    }


def cost_sensitivity(candidates: list[Candidate], cfg: SimConfig,
                     multipliers=(0.0, 1.0, 1.5, 2.0, 3.0)) -> list[dict]:
    """Re-run the SAME candidates at several cost multipliers."""
    out = []
    for m in multipliers:
        c2 = SimConfig(**{**cfg.__dict__, "cost_multiplier": m})
        s = summarize(simulate(candidates, c2), cfg.starting_capital)
        out.append({"cost_multiplier": m, "net_pnl": s["net_pnl"], "trades": s["trades"],
                    "profit_factor": s["profit_factor"], "return_pct": s["return_pct"]})
    return out
