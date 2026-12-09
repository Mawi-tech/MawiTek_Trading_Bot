"""Kill switch: halt first, shorts first, strict reads, verified result.
Fake broker only — no network, no real orders."""

import pytest

import bot_control
import kill_switch as ks
from order_manager import FillResult


@pytest.fixture
def broker(monkeypatch):
    st = {"positions": {"X261016C00100000": 2, "X261016C00090000": -2, "SPY": 10},
          "orders": [{"id": 7, "status": "open"}], "calls": [], "halt_seen": []}
    monkeypatch.setattr(ks, "MOCK_MODE", False)
    monkeypatch.setattr(ks, "get_open_positions",
                        lambda strict=False: [{"symbol": s, "quantity": q}
                                              for s, q in st["positions"].items() if q])
    monkeypatch.setattr(ks, "get_open_orders", lambda strict=False: list(st["orders"]))

    def cancel(oid):
        st["orders"] = [o for o in st["orders"] if str(o["id"]) != oid]
        return True
    monkeypatch.setattr(ks, "cancel_order", cancel)

    def place(symbol, option_symbol, side, quantity, **kw):
        # Record whether the halt was already in force when each order went out.
        st["halt_seen"].append(bot_control.control_block_reason("pead") is not None)
        st["calls"].append((option_symbol, side, quantity))
        st["positions"][option_symbol] += quantity if side == "buy_to_close" else -quantity
        return FillResult(True, "filled", quantity, 1.0, "O", "t", "filled")
    monkeypatch.setattr(ks, "place_and_confirm", place)
    return st


def test_halts_first_closes_shorts_first_and_verifies(broker):
    out = ks.flatten_all("test")
    assert all(broker["halt_seen"])                          # halt in force before any close
    assert [c[1] for c in broker["calls"]] == ["buy_to_close", "sell_to_close"]
    assert out["orders_cancelled"] == 1
    # SPY stock is not an option: reported, not silently ignored, and still open.
    assert out["remaining"]["positions"] == ["SPY x10"] and not out["flat"]
    assert any("non-option" in d for d in out["positions"]["details"])
    # The operator halt persists beyond the trading day.
    assert bot_control.status()["manual_halt"] is True


def test_partial_fill_is_reported_as_partial(broker, monkeypatch):
    def place(symbol, option_symbol, side, quantity, **kw):
        return FillResult(True, "partially_filled", 1, 1.0, "O", "t", "partial")
    monkeypatch.setattr(ks, "place_and_confirm", place)
    out = ks.flatten_all("test")
    assert out["positions"]["partial"] == 2 and out["positions"]["closed"] == 0
    assert not out["flat"]


def test_unreadable_positions_are_an_error_not_an_empty_book(broker, monkeypatch):
    def boom(strict=False):
        raise RuntimeError("503")
    monkeypatch.setattr(ks, "get_open_positions", boom)
    out = ks.flatten_all("test")
    assert any("NOTHING was flattened" in e for e in out["errors"])
    assert out["remaining"] is None and not out["flat"]
    assert bot_control.status()["manual_halt"] is True      # halt still set

