"""
Account-level halts apply to every strategy, essential state fails CLOSED for
new risk, and authorize_entry bounds total open worst-case loss inside the
drawdown floor.
"""

import json

import pytest

import exposure
import order_manager as om
import risk_manager as rm
from state_io import atomic_write_json


@pytest.fixture
def stub(monkeypatch):
    st = {"equity": 100_000.0, "positions": []}
    monkeypatch.setattr(rm, "get_account_balance", lambda **k: {"total_equity": st["equity"]})
    monkeypatch.setattr(rm, "get_open_positions", lambda strict=False: list(st["positions"]))
    monkeypatch.setattr(rm, "check_daily_loss_limit", lambda eq: (False, 0.0))
    import market_regime as mr
    monkeypatch.setattr(mr, "is_bear_market", lambda: False)
    monkeypatch.setattr(mr, "intraday_market_status", lambda: {"state": "normal"})
    return st


def _hwm(value):
    atomic_write_json(rm.DRAWDOWN_STATE_FILE, {"hwm": value, "hwm_date": "2026-06-30"})


# ── universal halts ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("strategy", ["bounce", "pead", "iv_rank", "hft_intraday"])
def test_drawdown_halt_applies_to_every_strategy(stub, strategy):
    _hwm(98_699.65)
    stub["equity"] = 60_647.98                       # the audited -38.6% drawdown
    res = rm.pre_trade_check("AAPL", strategy=strategy)
    assert not res["approved"] and "Drawdown halt" in res["reason"]


def test_authorize_entry_rechecks_the_daily_halt(stub):
    _hwm(100_000.0)
    atomic_write_json(rm.STATE_FILE, {"date": rm.today_est().isoformat(), "halted": True,
                                      "realized_pnl": -6000.0, "trades_today": 3})
    res = rm.authorize_entry("AAPL", "bounce", 300.0)
    assert not res["approved"] and "Daily loss" in res["reason"]


# ── fail closed on essential state ───────────────────────────────────────────

def test_equity_read_failure_rejects(monkeypatch, stub):
    def boom(**k):
        raise RuntimeError("503")
    monkeypatch.setattr(rm, "get_account_balance", boom)
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert not res["approved"] and "equity" in res["reason"]


def test_broker_positions_read_failure_rejects(monkeypatch, stub):
    def boom(strict=False):
        raise RuntimeError("timeout")
    monkeypatch.setattr(rm, "get_open_positions", boom)
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert not res["approved"] and "could not be determined" in res["reason"]


def test_corrupt_position_book_rejects(stub):
    with open("pead_positions.json", "w") as f:
        f.write("[{\"option_symbol\": ")               # truncated write
    res = rm.pre_trade_check("AAPL", strategy="hft_intraday")
    assert not res["approved"]


def test_corrupt_pending_ledger_rejects(stub):
    with open(om.PENDING_FILE, "w") as f:
        f.write("{not json")
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert not res["approved"] and "could not be determined" in res["reason"]


def test_corrupt_drawdown_state_rejects(stub):
    with open(rm.DRAWDOWN_STATE_FILE, "w") as f:
        f.write('{"hwm": ')
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert not res["approved"] and "unavailable" in res["reason"]


def test_in_flight_order_without_worst_case_rejects(stub):
    om._record_pending("t1", {"option_symbol": "X261016C00100000", "side": "buy_to_open",
                              "strategy": "pead", "symbol": "X"})
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert not res["approved"] and "Unconfirmed exposure" in res["reason"]


def test_in_flight_order_with_worst_case_is_counted(stub):
    om._record_pending("t1", {"option_symbol": "X261016C00100000", "side": "buy_to_open",
                              "strategy": "pead", "symbol": "X", "worst_case_loss": 420.0})
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert res["approved"] and res["open_worst_case"] == pytest.approx(420.0)
    res = rm.pre_trade_check("X", strategy="pead")          # same underlying in flight
    assert not res["approved"] and "Already in position" in res["reason"]


# ── authorize_entry: per-trade cap and loss budget ───────────────────────────

def test_per_trade_cap_applies_to_long_premium(stub):
    _hwm(100_000.0)
    # 1.5% of $100k = $1,500. A $1,600 debit is refused even though it's "long only".
    res = rm.authorize_entry("AAPL", "hft_intraday", 1_600.0)
    assert not res["approved"] and "per-trade cap" in res["reason"]
    assert rm.authorize_entry("AAPL", "hft_intraday", 1_400.0)["approved"]


def test_loss_budget_bounds_total_open_worst_case(stub):
    """At 88k with a 100k peak the floor is 87k: only $1,000 of worst-case
    loss may be open in total, whatever the per-trade cap allows."""
    _hwm(100_000.0)
    stub["equity"] = 88_000.0
    atomic_write_json("pead_positions.json", [{
        "option_symbol": "MSFT261016C00400000", "underlying": "MSFT", "quantity": 2,
        "entry_price": 3.00, "option_type": "call", "strike": 400.0}])       # $600 at risk
    res = rm.authorize_entry("AAPL", "pead", 500.0)
    assert not res["approved"] and "drawdown floor" in res["reason"]
    assert rm.authorize_entry("AAPL", "pead", 390.0)["approved"]


def test_reservations_prevent_double_spending_the_budget(stub):
    _hwm(100_000.0)
    stub["equity"] = 88_000.0                        # $1,000 of budget left
    first = rm.authorize_entry("AAPL", "pead", 700.0)
    assert first["approved"]
    second = rm.authorize_entry("MSFT", "hft_intraday", 700.0)   # another process, same moment
    assert not second["approved"]
    rm.release_entry(first["key"])
    assert rm.authorize_entry("MSFT", "hft_intraday", 700.0)["approved"]


def test_non_positive_worst_case_is_refused(stub):
    _hwm(100_000.0)
    assert not rm.authorize_entry("AAPL", "pead", 0)["approved"]
    assert not rm.authorize_entry("AAPL", "pead", float("nan"))["approved"]


# ── worst-case math ──────────────────────────────────────────────────────────

def _leg(t, k, q, px):
    return {"type": t, "strike": k, "qty": q, "entry_price": px}


def test_worst_case_credit_vertical_is_width_minus_credit():
    wc, exact = exposure.structure_worst_case([_leg("put", 75, -1, 5.0), _leg("put", 70, 1, 3.0)])
    assert exact and wc == pytest.approx((5 - 2) * 100)


def test_worst_case_condor_is_widest_wing_minus_credit():
    legs = [_leg("put", 75, -1, 2.0), _leg("put", 70, 1, 1.0),
            _leg("call", 85, -1, 2.0), _leg("call", 95, 1, 0.5)]
    wc, _ = exposure.structure_worst_case(legs)
    assert wc == pytest.approx((10 - 2.5) * 100)


def test_worst_case_long_straddle_is_the_debit():
    wc, _ = exposure.structure_worst_case([_leg("call", 80, 3, 4.0), _leg("put", 80, 3, 3.0)])
    assert wc == pytest.approx(7.0 * 3 * 100)


def test_naked_short_call_is_undefined():
    wc, exact = exposure.structure_worst_case([_leg("call", 85, -1, 2.0)])
    assert wc is None and not exact


def test_residual_short_put_is_bounded_by_strike():
    wc, _ = exposure.structure_worst_case([_leg("put", 75, -2, 5.0)])
    assert wc == pytest.approx((75 - 5) * 2 * 100)


def test_mark_raises_worst_case_after_a_favourable_move():
    # A long call bought at 1.00 now marked at 3.00 can still lose 3.00.
    wc, _ = exposure.structure_worst_case(
        [{"type": "call", "strike": 100, "qty": 1, "entry_price": 1.0, "last_mark": 3.0}])
    assert wc == pytest.approx(300.0)
