"""
Chronological portfolio simulation, backtest timing, schema and hold-out
evaluation. No network: price series are synthetic DataFrames.
"""

import datetime

import numpy as np
import pandas as pd
import pytest

import backtest_schema as bs
import walk_forward as wf
from portfolio_sim import Candidate, SimConfig, simulate, summarize, cost_sensitivity, concentration


def _c(ticker, sig, entry, exit_, gross, capital=300.0, worst=300.0, cost=0.0):
    return Candidate(ticker, sig, entry, exit_, capital, worst, gross, cost)


def test_future_pnl_is_not_available_before_its_exit():
    """A big winner that exits LATER must not fund an earlier-dated entry,
    even if it appears first in the input (the old per-ticker loop did)."""
    winner = _c("AAPL", "2026-01-01", "2026-01-02", "2026-03-01", gross=10_000.0)
    later_signal_earlier_exit = _c("MSFT", "2026-01-09", "2026-01-10", "2026-01-20", gross=0.0)
    res = simulate([winner, later_signal_earlier_exit],
                   SimConfig(starting_capital=10_000, risk_per_trade_pct=0.03))
    msft = next(t for t in res["trades"] if t["ticker"] == "MSFT")
    assert msft["budget"] == pytest.approx(300.0)          # 3% of 10k, not of 10k + 10k*qty


def test_realized_pnl_does_fund_later_entries():
    first = _c("AAPL", "2026-01-01", "2026-01-02", "2026-01-05", gross=1_000.0)
    second = _c("MSFT", "2026-01-06", "2026-01-07", "2026-01-09", gross=0.0)
    res = simulate([first, second], SimConfig(starting_capital=10_000, risk_per_trade_pct=0.03))
    msft = next(t for t in res["trades"] if t["ticker"] == "MSFT")
    assert msft["budget"] > 300.0


def test_no_forced_minimum_contract():
    pricey = _c("NVDA", "2026-01-01", "2026-01-02", "2026-01-05", gross=50.0, capital=900, worst=900)
    res = simulate([pricey], SimConfig(starting_capital=10_000, risk_per_trade_pct=0.02))
    assert res["trades"] == []
    assert res["skipped"] == {"unaffordable_one_contract_exceeds_budget": 1}


def test_concurrency_ticker_and_cash_limits():
    cands = [_c("A", "2026-01-01", "2026-01-02", "2026-02-01", 0),
             _c("A", "2026-01-03", "2026-01-04", "2026-02-02", 0),     # same ticker still open
             _c("B", "2026-01-03", "2026-01-04", "2026-02-03", 0),
             _c("C", "2026-01-03", "2026-01-04", "2026-02-04", 0)]     # over max_concurrent
    res = simulate(cands, SimConfig(starting_capital=10_000, risk_per_trade_pct=0.03, max_concurrent=2))
    assert res["taken"] == 2
    assert res["skipped"] == {"ticker_already_open": 1, "max_concurrent": 1}


def test_entry_before_signal_is_rejected():
    with pytest.raises(ValueError):
        simulate([_c("A", "2026-01-02", "2026-01-01", "2026-01-05", 0)],
                 SimConfig(starting_capital=10_000, risk_per_trade_pct=0.03))


def test_cost_sensitivity_and_concentration():
    cands = [_c(f"T{i}", f"2026-01-{i + 1:02d}", f"2026-01-{i + 2:02d}", f"2026-01-{i + 3:02d}",
                gross=g, cost=20.0) for i, g in enumerate([900, -100, -100, -100, 50])]
    cfg = SimConfig(starting_capital=100_000, risk_per_trade_pct=0.003)
    rows = cost_sensitivity(cands, cfg, multipliers=(0.0, 1.0, 3.0))
    assert rows[0]["net_pnl"] > rows[1]["net_pnl"] > rows[2]["net_pnl"]
    c = concentration([900, -100, -100, -100, 50], top_n=1)
    assert c["top1_winners"] == 900 and c["net_without_top1"] == -250 and c["top1_share_of_net"] > 1


# ── PEAD backtest timing / sizing on a synthetic series ─────────────────────

def _gap_series(n=160, gap_at=120):
    idx = pd.bdate_range("2025-01-01", periods=n)
    rng = np.random.default_rng(7)
    close = 100 * np.exp(np.cumsum(rng.normal(0.001, 0.01, n)))
    close[gap_at:] *= 1.10                                    # +10% gap that holds
    vol = np.full(n, 1_000_000.0)
    vol[gap_at] = 5_000_000.0
    df = pd.DataFrame({"Open": close * 0.999, "High": close * 1.01, "Low": close * 0.99,
                       "Close": close, "Volume": vol}, index=idx)
    return df


def test_pead_candidates_enter_after_the_signal_close():
    import backtest_pead as bp
    cands = bp.candidate_trades("TEST", _gap_series(), tp=0.8, sl=0.35, max_hold=12)
    assert cands, "the synthetic gap should produce a drift signal"
    for c in cands:
        assert c.signal_time[:10] < c.entry_time[:10]      # next session, never the signal bar
        assert c.entry_time < c.exit_time
        assert c.meta["option_pricing"] == "synthetic_bs_hv"
        assert c.unit_cost > 0


def test_pead_sizing_never_exceeds_budget():
    import backtest_pead as bp
    cands = bp.candidate_trades("TEST", _gap_series(), tp=0.8, sl=0.35, max_hold=12)
    res = simulate(cands, SimConfig(starting_capital=10_000, risk_per_trade_pct=0.02))
    for t in res["trades"]:
        c = next(x for x in cands if x.entry_time == t["entry_time"])
        assert t["contracts"] * c.unit_worst_case <= t["budget"] + 1e-6


# ── schema / walk-forward ────────────────────────────────────────────────────

def test_schema_validation_catches_bad_rows():
    good = {"strategy": "pead", "ticker": "A", "signal_time": "2026-01-01", "entry_time": "2026-01-02",
            "exit_time": "2026-01-05", "contracts": 1, "pnl_dollar": 1.0, "gross_pnl": 2.0,
            "costs": 1.0, "exit_reason": "tp"}
    assert bs.validate_trades([good]) == []
    bad = {**good, "entry_time": "2026-01-06", "contracts": 0}
    errs = bs.validate_trades([bad, {"ticker": "B"}])
    assert any("out of order" in e for e in errs) and any("missing" in e for e in errs)


def test_walk_forward_reads_legacy_backtest_rows():
    rows = [{"ticker": "A", "pnl": -50.0, "exit_date": "2026-01-05"},
            {"ticker": "B", "pnl": 80.0, "entry_date": "2026-01-02"}]         # no exit date
    out, problems = wf.prepare(rows)
    assert out[0]["pnl_dollar"] == -50.0 and out[0]["exit_time"] == "2026-01-05"
    assert any("no exit time" in p for p in problems)


def test_purged_split_excludes_overlapping_trades():
    trades = [{"entry_time": "2026-01-02", "exit_time": "2026-01-20"},   # train
              {"entry_time": "2026-01-25", "exit_time": "2026-02-10"},   # straddles split → purged
              {"entry_time": "2026-02-03", "exit_time": "2026-02-12"},   # inside embargo → purged
              {"entry_time": "2026-02-20", "exit_time": "2026-03-01"}]   # test
    train, test, purged = wf.purged_split(trades, "2026-02-01", embargo_days=5)
    assert len(train) == 1 and len(test) == 1 and len(purged) == 2


def test_run_metadata_labels_synthetic_pricing():
    m = bs.run_metadata("pead", {"a": 1}, {"option_pricing": "synthetic_bs_hv"})
    assert m["evidence_warning"] and len(m["config_hash"]) == 16
    assert bs.run_metadata("pead", {"a": 1}, {})["config_hash"] == m["config_hash"]


def test_iv_backtest_candidates_use_live_exit_rules_and_next_open_entry():
    import backtest_iv_rank as bi
    idx = pd.bdate_range("2024-01-01", periods=420)
    rng = np.random.default_rng(3)
    vol = np.where(np.arange(420) < 330, 0.008, 0.05)        # calm year, then a vol spike
    close = 100 * np.exp(np.cumsum(rng.normal(0, vol)))
    raw = pd.DataFrame({"Open": close, "Close": close}, index=idx)
    cands = bi.candidate_trades("TEST", raw, idx[300].date(), scan_interval=7, dte=30)
    assert cands
    for c in cands:
        assert c.signal_time[:10] < c.entry_time[:10] <= c.exit_time[:10]
        assert c.meta["exit_reason"] in {"take_profit", "stop_loss", "dte_exit", "expiry"}
        assert c.unit_worst_case > 0 and c.meta["option_pricing"] == "synthetic_bs_hv"
