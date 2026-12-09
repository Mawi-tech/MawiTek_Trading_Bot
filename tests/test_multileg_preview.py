"""Multileg payload/preview: preview=true is always set on previews, and the
preview path can never be used to place an order. HTTP layer is faked."""

import pytest

import multileg_preview
import tradier_client as tc

LEGS = [{"option_symbol": "SPY261016P00600000", "side": "sell_to_open", "quantity": 1},
        {"option_symbol": "SPY261016P00570000", "side": "buy_to_open", "quantity": 1}]


class _Resp:
    status_code = 200
    content = b"{}"

    def json(self):
        return {"order": {"status": "ok", "commission": 1.3}}


def test_payload_matches_documented_schema():
    payload, err = tc._multileg_payload("SPY", LEGS, "credit", 1.234, "day", "tag_x!")
    assert err is None
    assert payload["class"] == "multileg" and payload["type"] == "credit"
    assert payload["price"] == "1.23"
    assert payload["option_symbol[1]"] == "SPY261016P00570000" and payload["side[0]"] == "sell_to_open"
    assert payload["tag"] == "tagx"
    assert tc._multileg_payload("SPY", LEGS, "credit", None, "day", None)[1]    # price required
    assert tc._multileg_payload("SPY", LEGS * 3, "market", None, "day", None)[1]  # > 4 legs


def test_preview_sets_preview_true(monkeypatch):
    sent = {}
    monkeypatch.setattr(tc, "MOCK_MODE", False)

    def post(url, headers=None, data=None, timeout=None):
        sent.update(data)
        return _Resp()
    monkeypatch.setattr(tc.requests, "post", post)
    res = tc.preview_multileg_order("SPY", LEGS, "credit", 1.2)
    assert res["status"] == "ok" and sent["preview"] == "true"


def test_preview_script_refuses_without_explicit_flag(monkeypatch):
    monkeypatch.setattr(tc.requests, "post", lambda *a, **k: pytest.fail("no broker call"))
    assert multileg_preview.main(["--symbol", "SPY"]) == 2
