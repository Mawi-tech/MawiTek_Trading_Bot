"""
Regression tests for IV-rank construction tracking (incomplete spreads,
partial fills, partial closes, restart recovery).

Every broker interaction is mocked; each test runs in its own temp directory
(see conftest), so the real iv_rank_positions.json is never touched.

The scenarios mirror the audited failures:
  * BLDR — the protective long puts filled, the rest of the spread did not,
    and the function returned without recording the nine puts.
  * WDC  — three of four condor legs filled.
  * An exit that marked a leg closed after ANY positive partial fill.
"""

import time

import pytest

import iv_rank_bot as ivr
import risk_manager as rm
from order_manager import FillResult, LegFill, MultilegResult

EXP = "2026-10-16"


def _now_ms():
    return int(time.time() * 1000)


def _c(sym, opt_type, strike, bid, ask, oi=500):
    return {"symbol": sym, "option_type": opt_type, "strike": strike, "bid": bid, "ask": ask,
            "open_interest": oi, "bid_date": _now_ms(), "ask_date": _now_ms()}


CHAIN = [
    _c("BLDR261016P00070000", "put", 70.0, 3.10, 3.30),     # long put
    _c("BLDR261016P00075000", "put", 75.0, 5.00, 5.20),     # short put
    _c("BLDR261016C00085000", "call", 85.0, 4.90, 5.10),    # short call
    _c("BLDR261016C00090000", "call", 90.0, 3.00, 3.20),    # long call
]
SYM = {c["symbol"]: c for c in CHAIN}


def _condor_legs():
    by = {c["strike"]: c for c in CHAIN}
    return {
        "strategy": "iron_condor", "expiration": EXP, "dte": 23,
        "short_put": by[75.0], "long_put": by[70.0],
        "short_call": by[85.0], "long_call": by[90.0],
        "short_put_strike": 75.0, "long_put_strike": 70.0,
        "short_call_strike": 85.0, "long_call_strike": 90.0,
        "short_put_symbol": by[75.0]["symbol"], "long_put_symbol": by[70.0]["symbol"],
        "short_call_symbol": by[85.0]["symbol"], "long_call_symbol": by[90.0]["symbol"],
        "net_credit": 3.8, "max_risk": 120.0,
    }


@pytest.fixture
def broker(monkeypatch):
    """A fake broker: positions dict + recorded orders. MOCK_MODE off in ivr."""
    state = {"positions": {}, "working": [], "orders": [], "equity": 100_000.0}

    monkeypatch.setattr(ivr, "MOCK_MODE", False)
    monkeypatch.setattr(ivr, "get_options_chain", lambda t, e: [dict(c) for c in CHAIN])

    def positions(strict=False):
        return [{"symbol": s, "quantity": q, "cost_basis": 0.0}
                for s, q in state["positions"].items() if q]
    monkeypatch.setattr(ivr, "get_open_positions", positions)
    monkeypatch.setattr(rm, "get_open_positions", positions)
    monkeypatch.setattr(ivr, "get_open_orders", lambda strict=False: list(state["working"]))
    monkeypatch.setattr(rm, "get_account_balance",
                        lambda **k: {"total_equity": state["equity"]})
    # Journal and notifier side effects stay local.
    monkeypatch.setattr(ivr, "record_trade", lambda t: None)
    state["journal"] = []
    monkeypatch.setattr(ivr, "record_closed_trade", lambda **kw: state["journal"].append(kw))
    return state


def _apply_to_broker(state, symbol, side, qty):
    sign = 1 if side in ("buy_to_open", "buy_to_close") else -1
    state["positions"][symbol] = state["positions"].get(symbol, 0) + sign * qty


def _book():
    return ivr._load_iv_positions()


# ── Entry: the BLDR / WDC failures ───────────────────────────────────────────

def test_uneven_multileg_fill_is_recorded_and_unwound(broker, monkeypatch):
    """Only the long put filled (the BLDR shape). The residual must be in the
    book immediately, and the unwind policy must close exactly those puts."""
    sent = []

    def multileg(symbol, legs, order_type, price=None, strategy="", timeout=0,
                 meta=None, tag=None, **kw):
        sent.append((order_type, legs))
        fills = []
        for l in legs:
            got = l["quantity"] if l["option_symbol"].endswith("P00070000") else 0
            fills.append(LegFill(l["option_symbol"], l["side"], l["quantity"], got,
                                 3.20 if got else None))
            if got:
                _apply_to_broker(broker, l["option_symbol"], l["side"], got)
        return MultilegResult("canceled", "OID1", tag or "t", "partial", fills, True, meta)

    closes = []

    def single(symbol, option_symbol, side, quantity, **kw):
        closes.append((option_symbol, side, quantity))
        _apply_to_broker(broker, option_symbol, side, quantity)
        return FillResult(True, "filled", quantity, 2.95, "C1", "t", "filled")

    monkeypatch.setattr(ivr, "place_multileg_and_confirm", multileg)
    monkeypatch.setattr(ivr, "place_and_confirm", single)

    ok = ivr._execute_iron_condor("BLDR", _condor_legs(), budget=2_000.0, equity=100_000.0)
    assert ok is False
    # One package order, not four separate legs.
    assert len(sent) == 1 and len(sent[0][1]) == 4
    qty = sent[0][1][0]["quantity"]
    # The residual long puts were sold back — exactly the filled quantity.
    assert closes == [("BLDR261016P00070000", "sell_to_close", qty)]
    # Fully unwound → journaled with a KNOWN P&L from the actual fills, removed.
    assert _book() == []
    (j,) = broker["journal"]
    assert j["exit_reason"] == "incomplete_construction_unwind"
    assert j["pnl_status"] == "computed"
    assert j["pnl_dollar"] == pytest.approx((2.95 - 3.20) * qty * 100)


def test_uneven_fill_stays_booked_when_unwind_fails(broker, monkeypatch):
    """If the unwind can't complete, the residual stays in the book as
    `incomplete` — it never disappears — and is counted as exposure."""
    def multileg(symbol, legs, order_type, price=None, meta=None, tag=None, **kw):
        fills = [LegFill(l["option_symbol"], l["side"], l["quantity"],
                         l["quantity"] if "P00070000" in l["option_symbol"] else 0,
                         3.20 if "P00070000" in l["option_symbol"] else None) for l in legs]
        for f in fills:
            if f.filled_qty:
                _apply_to_broker(broker, f.option_symbol, f.side, f.filled_qty)
        return MultilegResult("canceled", "OID1", tag or "t", "partial", fills, True, meta)

    monkeypatch.setattr(ivr, "place_multileg_and_confirm", multileg)
    monkeypatch.setattr(ivr, "place_and_confirm",
                        lambda *a, **k: FillResult(False, "rejected", 0, 0.0, "", "t", "rejected"))

    ivr._execute_iron_condor("BLDR", _condor_legs(), budget=2_000.0, equity=100_000.0)
    (rec,) = _book()
    assert rec["status"] == "closing"
    lp = ivr._leg(rec, "BLDR261016P00070000")
    assert lp["filled_qty"] > 0 and lp["closed_qty"] == 0 and lp["entry_price"] == 3.20

    from exposure import snapshot
    snap = snapshot([])
    item = next(i for i in snap.items if i.strategy == "iv_rank")
    assert item.worst_case == pytest.approx(3.20 * lp["filled_qty"] * 100)


def test_legged_fallback_records_three_of_four_legs(broker, monkeypatch):
    """The WDC shape on the legging fallback: the 4th leg fails. All three
    filled legs are booked with their real fills."""
    monkeypatch.setattr(ivr, "USE_MULTILEG_ORDERS", False)
    monkeypatch.setattr(ivr, "INCOMPLETE_CONSTRUCTION_POLICY", "alert_only")
    calls = []

    def single(symbol, option_symbol, side, quantity, meta=None, tag=None, **kw):
        calls.append(option_symbol)
        if option_symbol == "BLDR261016C00085000":      # last leg (a short) fails
            return FillResult(False, "rejected", 0, 0.0, "X", tag or "t", "rejected")
        _apply_to_broker(broker, option_symbol, side, quantity)
        return FillResult(True, "filled", quantity, 1.0, "X", tag or "t", "filled")

    monkeypatch.setattr(ivr, "place_and_confirm", single)
    assert ivr._execute_iron_condor("BLDR", _condor_legs(), 2_000.0, 100_000.0) is False
    (rec,) = _book()
    assert rec["status"] == "incomplete"
    filled = {l["symbol"]: l["filled_qty"] for l in rec["legs"]}
    assert sum(1 for v in filled.values() if v > 0) == 3
    assert filled["BLDR261016C00085000"] == 0
    # Longs went first, so the residual has no naked short call.
    assert calls[:2] == ["BLDR261016P00070000", "BLDR261016C00090000"]


def test_complete_fill_books_actual_credit(broker, monkeypatch):
    prices = {"BLDR261016P00070000": 3.25, "BLDR261016P00075000": 5.05,
              "BLDR261016C00085000": 4.95, "BLDR261016C00090000": 3.15}

    def multileg(symbol, legs, order_type, price=None, meta=None, tag=None, **kw):
        fills = [LegFill(l["option_symbol"], l["side"], l["quantity"], l["quantity"],
                         prices[l["option_symbol"]]) for l in legs]
        return MultilegResult("filled", "OID", tag or "t", "filled", fills, True, meta)

    monkeypatch.setattr(ivr, "place_multileg_and_confirm", multileg)
    assert ivr._execute_iron_condor("BLDR", _condor_legs(), 2_000.0, 100_000.0) is True
    (rec,) = _book()
    assert rec["status"] == "open"
    assert rec["entry_credit"] == pytest.approx((5.05 + 4.95) - (3.25 + 3.15))
    assert rec["quantity"] == rec["target_quantity"] > 0


def test_zero_fill_leaves_no_record(broker, monkeypatch):
    def multileg(symbol, legs, order_type, price=None, meta=None, tag=None, **kw):
        return MultilegResult("rejected", "OID", tag or "t", "rejected",
                              [LegFill(l["option_symbol"], l["side"], l["quantity"], 0, None)
                               for l in legs], True, meta)
    monkeypatch.setattr(ivr, "place_multileg_and_confirm", multileg)
    assert ivr._execute_iron_condor("BLDR", _condor_legs(), 2_000.0, 100_000.0) is False
    assert _book() == []


def test_unconfirmed_outcome_is_kept_uncertain_and_blocks_new_risk(broker, monkeypatch):
    def multileg(symbol, legs, order_type, price=None, meta=None, tag=None, **kw):
        return MultilegResult("open", "OID9", tag or "t", "unresolved",
                              [LegFill(l["option_symbol"], l["side"], l["quantity"], 0, None)
                               for l in legs], False, meta)
    monkeypatch.setattr(ivr, "place_multileg_and_confirm", multileg)
    ivr._execute_iron_condor("BLDR", _condor_legs(), 2_000.0, 100_000.0)
    (rec,) = _book()
    assert rec["status"] == "uncertain"          # NOT removed, NOT assumed unfilled

    monkeypatch.setattr(rm, "check_daily_loss_limit", lambda eq: (False, 0.0))
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert not res["approved"] and "Unconfirmed exposure" in res["reason"]


def test_straddle_is_not_forced_to_one_contract(broker, monkeypatch):
    """Budget below one straddle's cost → no trade (no max(1, …) floor)."""
    legs = {"strategy": "long_straddle", "expiration": EXP, "dte": 23,
            "call_leg": SYM["BLDR261016C00085000"], "put_leg": SYM["BLDR261016P00075000"]}
    called = []
    monkeypatch.setattr(ivr, "place_multileg_and_confirm", lambda *a, **k: called.append(1))
    assert ivr._execute_straddle("BLDR", legs, budget=500.0, equity=100_000.0) is False
    assert called == []


def test_size_respects_per_trade_loss_cap_for_long_premium():
    plan = [ivr._plan_leg(SYM["BLDR261016C00085000"], "long", "call"),
            ivr._plan_leg(SYM["BLDR261016P00075000"], "long", "put")]
    unit = ivr.unit_worst_case(plan)
    # 1.5% of 50k = $750 cap < one straddle (~$1,060) → zero, even with budget.
    assert ivr._size_construction(budget=10_000.0, equity=50_000.0, unit_wc=unit) == 0


# ── Exits: partial fills, duplicates, external closes ────────────────────────

def _open_record(qty=5):
    rec = ivr._new_record("BLDR", "bull_put_spread", EXP, [
        ivr._plan_leg(SYM["BLDR261016P00075000"], "short", "put"),
        ivr._plan_leg(SYM["BLDR261016P00070000"], "long", "put")], qty, 70)
    for l in rec["legs"]:
        ivr._apply_entry_fill(rec, l["symbol"], qty, 5.10 if l["side"] == "short" else 3.20)
    ivr._finalize_entry_state(rec)
    ivr._add_or_replace(rec)
    return rec


def test_partial_close_fill_does_not_mark_leg_closed(broker, monkeypatch):
    monkeypatch.setattr(ivr, "USE_MULTILEG_ORDERS", False)
    rec = _open_record(qty=5)
    broker["positions"] = {"BLDR261016P00075000": -5, "BLDR261016P00070000": 5}
    fills = iter([3, 2, 5])           # short leg: 3 then 2; long leg: 5
    sent = []

    def single(symbol, option_symbol, side, quantity, **kw):
        q = min(quantity, next(fills))
        sent.append((option_symbol, quantity))
        _apply_to_broker(broker, option_symbol, side, q)
        return FillResult(True, "partially_filled" if q < quantity else "filled",
                          q, 4.00 if "75000" in option_symbol else 2.50, "O", "t", "x")

    monkeypatch.setattr(ivr, "place_and_confirm", single)

    assert ivr._close_iv_position(rec, "stop_loss") is False       # short only 3/5 closed
    (rec1,) = _book()
    short = ivr._leg(rec1, "BLDR261016P00075000")
    assert short["closed_qty"] == 3 and rec1["status"] == "closing"

    # Next cycle: the exit is sticky and sends only the REMAINING 2.
    assert ivr._close_iv_position(rec1, "whatever") is True
    assert sent == [("BLDR261016P00075000", 5), ("BLDR261016P00075000", 2),
                    ("BLDR261016P00070000", 5)]
    assert _book() == []
    (j,) = broker["journal"]
    assert j["exit_reason"] == "stop_loss"
    # (5.10 − 4.00) × 5 × 100  +  (2.50 − 3.20) × 5 × 100
    assert j["pnl_dollar"] == pytest.approx(550.0 - 350.0)


def test_no_duplicate_close_when_order_already_working(broker, monkeypatch):
    rec = _open_record()
    broker["positions"] = {"BLDR261016P00075000": -5, "BLDR261016P00070000": 5}
    broker["working"] = [{"option_symbol": "BLDR261016P00075000", "status": "open"}]
    monkeypatch.setattr(ivr, "place_and_confirm",
                        lambda *a, **k: pytest.fail("must not send a second close"))
    monkeypatch.setattr(ivr, "place_multileg_and_confirm",
                        lambda *a, **k: pytest.fail("must not send a second close"))
    assert ivr._close_iv_position(rec, "take_profit") is False
    assert _book()[0]["status"] == "closing"


def test_close_deferred_when_broker_unreadable(broker, monkeypatch):
    rec = _open_record()

    def boom(strict=False):
        raise RuntimeError("503")
    monkeypatch.setattr(ivr, "get_open_positions", boom)
    monkeypatch.setattr(ivr, "place_and_confirm", lambda *a, **k: pytest.fail("no blind orders"))
    assert ivr._close_iv_position(rec, "take_profit") is False
    assert _book()[0]["status"] == "closing"


def test_external_close_journals_unknown_pnl_not_zero(broker, monkeypatch):
    _open_record()
    broker["positions"] = {}                     # both legs gone at the broker
    assert ivr.reconcile_iv_positions() == 1
    assert _book() == []
    (j,) = broker["journal"]
    assert j["pnl_status"] == "unknown" and j["pnl_dollar"] is None
    assert j["exit_reason"] == "closed_externally"


def test_one_leg_closed_externally_keeps_the_other_managed(broker, monkeypatch):
    _open_record()
    broker["positions"] = {"BLDR261016P00070000": 5}   # short leg gone, long remains
    assert ivr.reconcile_iv_positions() == 0
    (rec,) = _book()
    assert ivr._held(ivr._leg(rec, "BLDR261016P00070000")) == 5
    assert ivr._held(ivr._leg(rec, "BLDR261016P00075000")) == 0


def test_legacy_record_with_closed_legs_resumes_without_reclosing(broker, monkeypatch):
    legacy = {"id": "old1", "ticker": "BLDR", "strategy": "bull_put_spread", "expiration": EXP,
              "quantity": 2, "entry_credit": 1.9, "max_risk": 310.0,
              "closed_legs": ["BLDR261016P00075000"],
              "exit_prices": {"BLDR261016P00075000": 1.0},
              "legs": [{"symbol": "BLDR261016P00075000", "side": "short", "strike": 75.0,
                        "type": "put", "entry_price": 5.1},
                       {"symbol": "BLDR261016P00070000", "side": "long", "strike": 70.0,
                        "type": "put", "entry_price": 3.2}]}
    from state_io import atomic_write_json
    atomic_write_json(ivr.IVR_POSITIONS_FILE, [legacy])
    broker["positions"] = {"BLDR261016P00070000": 2}
    sent = []

    def single(symbol, option_symbol, side, quantity, **kw):
        sent.append((option_symbol, side, quantity))
        _apply_to_broker(broker, option_symbol, side, quantity)
        return FillResult(True, "filled", quantity, 0.5, "O", "t", "x")
    monkeypatch.setattr(ivr, "place_and_confirm", single)

    ivr.monitor_iv_rank_positions()
    assert sent == [("BLDR261016P00070000", "sell_to_close", 2)]
    assert _book() == []


# ── Restart recovery ─────────────────────────────────────────────────────────

def test_restart_recovers_uncertain_multileg_fill(broker, monkeypatch):
    rec = ivr._new_record("BLDR", "iron_condor", EXP, [
        ivr._plan_leg(SYM[s], side, t) for s, side, t in [
            ("BLDR261016P00075000", "short", "put"), ("BLDR261016P00070000", "long", "put"),
            ("BLDR261016C00085000", "short", "call"), ("BLDR261016C00090000", "long", "call")]],
        3, 70)
    rec["status"] = "uncertain"
    rec["entry_order"] = {"mode": "multileg", "order_id": "OID5", "tag": "iv-x"}
    ivr._add_or_replace(rec)
    for l in rec["legs"]:
        _apply_to_broker(broker, l["symbol"], ivr._OPEN_SIDE[l["side"]], 3)

    def lookup(order_id, requested, tag=""):
        return MultilegResult("filled", order_id, tag, "filled",
                              [LegFill(r["option_symbol"], r["side"], r["quantity"], 3, 2.0)
                               for r in requested], True)
    monkeypatch.setattr(ivr, "lookup_multileg", lookup)
    ivr.reconcile_iv_positions()
    (rec2,) = _book()
    assert rec2["status"] == "open" and rec2["quantity"] == 3


def test_restart_voids_record_whose_order_never_reached_broker(broker, monkeypatch):
    rec = ivr._new_record("BLDR", "bull_put_spread", EXP, [
        ivr._plan_leg(SYM["BLDR261016P00075000"], "short", "put"),
        ivr._plan_leg(SYM["BLDR261016P00070000"], "long", "put")], 2, 70)
    rec["entry_order"] = {"mode": "multileg", "tag": "ivrankBLDR-deadbeef"}
    ivr._add_or_replace(rec)
    import tradier_client
    monkeypatch.setattr(tradier_client, "find_orders_by_tag", lambda tag, strict=False: [])
    ivr.reconcile_iv_positions()
    assert _book() == []


def test_restart_keeps_record_when_lookup_fails(broker, monkeypatch):
    rec = ivr._new_record("BLDR", "bull_put_spread", EXP, [
        ivr._plan_leg(SYM["BLDR261016P00075000"], "short", "put"),
        ivr._plan_leg(SYM["BLDR261016P00070000"], "long", "put")], 2, 70)
    rec["entry_order"] = {"mode": "multileg", "tag": "ivrankBLDR-deadbeef"}
    ivr._add_or_replace(rec)
    import tradier_client

    def fail(tag, strict=False):
        raise tradier_client.BrokerReadError("timeout")
    monkeypatch.setattr(tradier_client, "find_orders_by_tag", fail)
    ivr.reconcile_iv_positions()
    assert _book()[0]["status"] == "opening"      # unknown stays unknown
