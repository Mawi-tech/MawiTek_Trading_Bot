"""
Runtime orphan reconciliation: attribution, ownership classes, stale adopted
records, and how adopted/unclaimed exposure restricts new risk.
"""

import pytest

import orphan_reconciler as orc
import order_manager as om
import risk_manager as rm
from state_io import atomic_write_json, read_json
from order_manager import FillResult

BLDR = "BLDR260821P00070000"
AMAT = "AMAT260821P00400000"


def _pos(sym, qty, cost):
    return {"symbol": sym, "quantity": qty, "cost_basis": cost}


def _journal(monkeypatch):
    rows = []
    import trade_journal
    monkeypatch.setattr(trade_journal, "record_closed_trade", lambda **kw: rows.append(kw))
    return rows


def test_bot_origin_residual_is_attributed_not_invented(monkeypatch):
    # The bot's own order record says iv_rank bought these puts.
    om._record_attribution([BLDR], {"strategy": "iv_rank", "tag": "t1", "side": "buy_to_open",
                                    "construction_id": "c1"})
    res = orc.reconcile_cycle([_pos(BLDR, 9, 2880.0), _pos(AMAT, 1, 2180.0)], notify=False)
    assert res["adopted"] == 2
    book = {r["option_symbol"]: r for r in read_json(orc.ORPHAN_BOOK, [])}
    assert book[BLDR]["attributed_strategy"] == "iv_rank"
    assert book[BLDR]["construction_id"] == "c1"
    assert "attributed_strategy" not in book[AMAT]            # unknown stays unknown

    cls, label = orc.management_status(BLDR)
    assert cls == "adopted" and "bot-origin (iv_rank)" in label and "NO exit manager" in label
    cls, label = orc.management_status(AMAT)
    assert cls == "adopted" and "origin unknown" in label


def test_managed_position_is_labelled_with_its_strategy():
    atomic_write_json("hft_positions.json", [{"option_symbol": BLDR, "quantity": 1}])
    assert orc.management_status(BLDR) == ("managed", "Managed — hft_intraday exit rules")
    assert orc.management_status(AMAT)[0] == "unclaimed"


def test_stale_adopted_records_close_with_unknown_pnl(monkeypatch):
    """The eight August adoptions expired; they must not linger or be counted
    as $0 trades."""
    rows = _journal(monkeypatch)
    orc.reconcile_cycle([_pos(BLDR, 9, 2880.0)], notify=False)
    res = orc.reconcile_cycle([], notify=False)                # gone at the broker
    assert res["gone"] == 1
    (rec,) = read_json(orc.ORPHAN_BOOK, [])
    assert rec["status"] == "gone_from_broker"
    (j,) = rows
    assert j["pnl_status"] == "unknown" and j["exit_price"] is None
    from exposure import adopted_items
    assert adopted_items() == []
    # And it isn't re-journaled on the next pass.
    orc.reconcile_cycle([], notify=False)
    assert len(rows) == 1


def test_quantity_change_marks_uncertain_and_blocks_new_risk(monkeypatch):
    orc.reconcile_cycle([_pos(BLDR, 9, 2880.0)], notify=False)
    orc.reconcile_cycle([_pos(BLDR, 5, 1600.0)], notify=False)
    (rec,) = read_json(orc.ORPHAN_BOOK, [])
    assert rec["status"] == "uncertain" and rec["broker_quantity"] == 5

    monkeypatch.setattr(rm, "get_account_balance", lambda **k: {"total_equity": 100_000})
    monkeypatch.setattr(rm, "get_open_positions", lambda strict=False: [_pos(BLDR, 5, 1600.0)])
    monkeypatch.setattr(rm, "check_daily_loss_limit", lambda eq: (False, 0.0))
    res = rm.pre_trade_check("MSFT", strategy="pead")
    assert not res["approved"] and "Unconfirmed exposure" in res["reason"]


def test_in_flight_order_is_not_adopted():
    om._record_pending("tag-x", {"option_symbol": BLDR, "side": "buy_to_open",
                                 "strategy": "pead", "quantity": 9})
    assert orc.find_orphans([_pos(BLDR, 9, 2880.0)]) == []


def test_adopted_record_retires_when_a_book_claims_it(monkeypatch):
    orc.reconcile_cycle([_pos(BLDR, 9, 2880.0)], notify=False)
    atomic_write_json("pead_positions.json", [{"option_symbol": BLDR, "quantity": 9}])
    orc.reconcile_cycle([_pos(BLDR, 9, 2880.0)], notify=False)
    (rec,) = read_json(orc.ORPHAN_BOOK, [])
    assert rec["status"] == "claimed_by_book" and rec["claimed_by"] == "pead"


def test_broker_read_failure_changes_nothing(monkeypatch):
    import tradier_client
    monkeypatch.setattr(tradier_client, "MOCK_MODE", False)

    def boom(strict=False):
        raise tradier_client.BrokerReadError("503")
    monkeypatch.setattr(tradier_client, "get_open_positions", boom)
    assert orc.reconcile_cycle()["status"] == "broker_unreadable"
    assert read_json(orc.ORPHAN_BOOK, None) is None


def test_auto_exit_off_places_nothing(monkeypatch):
    orc.reconcile_cycle([_pos(BLDR, 9, 2880.0)], notify=False)
    assert orc.manage_adopted_exits([_pos(BLDR, 9, 2880.0)],
                                    place_fn=lambda **k: pytest.fail("no orders")) == []


def test_auto_exit_dte_floor_closes_with_confirmed_fill(monkeypatch):
    rows = _journal(monkeypatch)
    monkeypatch.setattr(orc, "ENABLE_ORPHAN_AUTO_EXIT", True)
    monkeypatch.setattr(orc, "dte_for", lambda e, as_of=None: 1)
    sent = []

    def place(**kw):
        sent.append(kw)
        return FillResult(True, "filled", 9, 4.10, "O", "t", "filled")
    out = orc.reconcile_cycle([_pos(BLDR, 9, 2880.0)], notify=False, place_fn=place)["exits"]
    assert out and sent[0]["side"] == "sell_to_close" and sent[0]["quantity"] == 9
    assert read_json(orc.ORPHAN_BOOK, [])[0]["status"] == "closed"
    (j,) = rows
    assert j["pnl_status"] == "computed"
    assert j["pnl_dollar"] == pytest.approx((4.10 - 3.20) * 9 * 100)


def test_maybe_reconcile_is_throttled(monkeypatch):
    calls = []
    monkeypatch.setattr(orc, "reconcile_cycle", lambda **k: calls.append(1) or {"status": "ok"})
    orc.maybe_reconcile()
    orc.maybe_reconcile()
    assert len(calls) == 1


# ── adopted / unclaimed exposure restricts new risk ─────────────────────────

def _stub_risk(monkeypatch, positions):
    monkeypatch.setattr(rm, "get_account_balance", lambda **k: {"total_equity": 100_000})
    monkeypatch.setattr(rm, "get_open_positions", lambda strict=False: positions)
    monkeypatch.setattr(rm, "check_daily_loss_limit", lambda eq: (False, 0.0))
    import market_regime as mr
    monkeypatch.setattr(mr, "is_bear_market", lambda: False)


def test_adopted_positions_occupy_slots_and_concentration(monkeypatch):
    # Three adopted semis puts fill the 'semis' cluster (cap 3).
    syms = ["AMAT260821P00400000", "AMD260821P00150000", "MU260821P00100000"]
    positions = [_pos(s, 1, 500.0) for s in syms]
    orc.reconcile_cycle(positions, notify=False)
    _stub_risk(monkeypatch, positions)
    res = rm.pre_trade_check("NVDA", strategy="pead")            # megacap, different cluster
    assert res["approved"], res["reason"]
    res = rm.pre_trade_check("QCOM", strategy="pead")            # semis — cluster full
    assert not res["approved"] and "semis" in res["reason"]
    res = rm.pre_trade_check("AMD", strategy="pead")             # same underlying
    assert not res["approved"] and "Already in position" in res["reason"]


def test_unclaimed_naked_short_call_blocks_all_new_risk(monkeypatch):
    _stub_risk(monkeypatch, [_pos("TSLA261016C00300000", -2, -1500.0)])
    res = rm.pre_trade_check("AAPL", strategy="iv_rank")
    assert not res["approved"] and "Undefined-risk" in res["reason"]


def test_unclaimed_long_is_counted_but_does_not_block(monkeypatch):
    _stub_risk(monkeypatch, [_pos("TSLA261016C00300000", 2, 1500.0)])
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert res["approved"]
    assert res["open_worst_case"] == pytest.approx(1500.0)
