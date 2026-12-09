"""Derived reconciliation report and outcome classification."""

import json
import os

import analytics_metrics as am
import reconciliation_report as rr


def test_outcomes_are_counted_separately():
    trades = [
        {"pnl_dollar": 100}, {"pnl_dollar": -50}, {"pnl_dollar": 0.0},
        {"pnl_dollar": None, "pnl_status": "unknown"},
        {"pnl_dollar": 0.0, "exit_reason": "closed_externally"},        # legacy placeholder
        {"pnl_dollar": -12.0, "exit_reason": "closed_externally"},      # legacy mid estimate
        {"pnl_dollar": 25.0, "exit_reason": "closed_externally", "pnl_status": "computed"},
    ]
    m = am.trade_metrics(trades)
    assert (m["wins"], m["losses"], m["breakeven"], m["unknown"]) == (2, 1, 1, 3)
    assert m["count"] == 7 and m["known_count"] == 4
    assert m["win_rate"] == 50.0                    # 2 of 4 KNOWN, breakeven is not a win
    assert m["expectancy"] == round((100 - 50 + 0 + 25) / 4, 2)


def test_report_reproduces_the_audited_residual_without_touching_inputs(tmp_path):
    curve = [{"date": "2026-05-27", "timestamp": "2026-05-27T11:50:55", "equity": 98699.65},
             {"date": "2026-09-22", "timestamp": "2026-09-22T15:26:59", "equity": 60647.98}]
    trades = [{"strategy": "hft_intraday", "pnl_dollar": -16222.50,
               "exit_time": "2026-07-01T10:00:00", "exit_reason": "stop_loss"},
              {"strategy": "iv_rank", "pnl_dollar": 0.0, "exit_time": "2026-08-18T10:00:00",
               "exit_reason": "closed_externally"}]
    for name, data in (("equity_curve.json", curve), ("closed_trades.json", trades),
                       ("drawdown_state.json", {"hwm": 98699.65}), ("adopted_positions.json", [])):
        (tmp_path / name).write_text(json.dumps(data))
    before = {p: os.path.getmtime(tmp_path / p) for p in os.listdir(tmp_path)}

    r = rr.run(base=str(tmp_path))
    assert r["equity"]["change"] == -38051.67
    assert r["attributed_realized_pnl"] == -16222.50
    assert r["unattributed_residual"] == -21829.17
    assert r["outcomes"]["unknown"] == 1
    assert r["provenance"]["closed_trades"]["present"]
    assert {p: os.path.getmtime(tmp_path / p) for p in os.listdir(tmp_path)} == before


def test_recorded_cash_flow_is_removed_from_the_residual(tmp_path):
    curve = [{"date": "2026-06-01", "equity": 100000.0}, {"date": "2026-07-01", "equity": 90000.0}]
    ds = {"hwm": 100000.0, "cash_flows": [{"date": "2026-06-15", "amount": -8000.0, "note": "w/d"}]}
    r = rr.build_report(curve, [], ds, [])
    assert r["cash_flows"]["recorded_net"] == -8000.0
    assert r["unattributed_residual"] == -2000.0
