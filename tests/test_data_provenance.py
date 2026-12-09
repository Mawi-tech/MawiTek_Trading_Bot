"""
Data freshness/provenance and the IV-rank signal's honesty about its inputs.
"""

import datetime
import math
import time

import numpy as np
import pandas as pd
import pytest

import data_quality as dq
import iv_rank_bot as ivr


# ── quote freshness ──────────────────────────────────────────────────────────

def test_quote_without_timestamp_cannot_open_a_trade():
    a = dq.assess_quote({"bid": 1.0, "ask": 1.1}, "entry")
    assert not a["ok"] and a["data_quality"] == "unknown_age"


def test_stale_quote_is_refused_for_entry_but_labelled_for_exit():
    old = (time.time() - dq.DECLARED_DELAY_SEC - dq.ENTRY_MAX_EXTRA_AGE_SEC - 60) * 1000
    q = {"bid": 1.0, "ask": 1.1, "bid_date": old, "ask_date": old}
    assert not dq.assess_quote(q, "entry")["ok"]
    exit_view = dq.assess_quote(q, "exit")
    assert exit_view["ok"] and exit_view["data_quality"] == "stale"


def test_sandbox_quotes_are_labelled_delayed_not_realtime():
    now_ms = time.time() * 1000
    a = dq.assess_quote({"bid": 1.0, "ask": 1.1, "bid_date": now_ms, "ask_date": now_ms}, "entry")
    assert a["ok"]
    assert a["data_quality"] == ("delayed" if dq.DECLARED_DELAY_SEC else "realtime")
    assert dq.label()["production_quality"] is dq.is_production_quality()


def test_one_sided_quote_is_not_a_market():
    now_ms = time.time() * 1000
    a = dq.assess_quote({"bid": 0, "ask": 1.1, "ask_date": now_ms}, "entry")
    assert not a["ok"] and a["data_quality"] == "no_market"


def test_signal_age():
    ok, _ = dq.signal_age_ok(time.time() - 60, max_extra_sec=600)
    assert ok
    ok, why = dq.signal_age_ok(time.time() - dq.DECLARED_DELAY_SEC - 3600, max_extra_sec=600)
    assert not ok and "old" in why
    assert dq.signal_age_ok(None, 600)[0] is False


# ── implied volatility: never substituted by realized volatility ─────────────

def test_bs_inversion_recovers_sigma():
    price = ivr._bs_price(100.0, 100.0, 30 / 365, 0.42, True)
    assert ivr.implied_vol_from_price(price, 100.0, 100.0, 30 / 365, True) == pytest.approx(0.42, abs=1e-4)
    assert ivr.implied_vol_from_price(0.0, 100, 100, 0.1) is None
    assert ivr.implied_vol_from_price(150.0, 100, 100, 0.1) is None      # above no-arb bound


def _prices(n=300, vol=0.3, seed=1):
    rng = np.random.default_rng(seed)
    r = rng.normal(0, vol / math.sqrt(252), n)
    return pd.Series(100 * np.exp(np.cumsum(r)))


def test_missing_implied_vol_is_an_error_not_hv(monkeypatch):
    monkeypatch.setattr(ivr, "_download_prices", lambda t: _prices())
    monkeypatch.setattr(ivr, "get_atm_iv", lambda t: None)
    out = ivr.compute_iv_rank("X")
    assert out["atm_iv"] is None and out["signal"] == "neutral"
    assert "implied volatility unavailable" in out["error"]


def test_metrics_are_separated_and_labelled(monkeypatch):
    monkeypatch.setattr(ivr, "_download_prices", lambda t: _prices())
    monkeypatch.setattr(ivr, "get_atm_iv", lambda t: {
        "iv": 0.60, "source": "model_bs_from_mid", "expiration": "2026-10-16",
        "strike": 100.0, "data_quality": "delayed", "quote_age_sec": 900.0})
    out = ivr.compute_iv_rank("X")
    assert out["iv_source"] == "model_bs_from_mid" and out["iv_data_quality"] == "delayed"
    assert out["iv_rank"] is None and "insufficient IV history" in out["iv_rank_status"]
    assert out["signal_metric"] == "iv_vs_hv_range"
    assert out["signal_value"] == out["iv_vs_hv_range"]
    assert out["iv_hv_ratio"] == pytest.approx(0.60 / out["hv30_current"], rel=1e-2)


def test_true_iv_rank_only_from_same_source_history(monkeypatch):
    from state_io import atomic_write_json
    start = datetime.date(2025, 9, 1)
    rows = [{"date": (start + datetime.timedelta(days=i)).isoformat(),
             "iv": 0.2 + 0.4 * (i % 50) / 50, "source": "broker_chain_mid_iv"} for i in range(210)]
    rows += [{"date": "2026-09-01", "iv": 3.0, "source": "model_bs_from_mid"}]   # must be ignored
    atomic_write_json("iv_history.json", {"X": rows})
    rank, status = ivr._true_iv_rank("X", 0.40, "broker_chain_mid_iv")
    assert status == "ok" and 0 < rank < 100


def test_get_atm_iv_falls_back_to_model_inversion_with_label(monkeypatch):
    exp = (datetime.date.today() + datetime.timedelta(days=30)).isoformat()
    monkeypatch.setattr(ivr, "get_options_expirations", lambda t: [exp])
    monkeypatch.setattr(ivr, "get_quote", lambda t: 100.0)
    monkeypatch.setattr(ivr, "today_est", lambda: datetime.date.today())
    px = ivr._bs_price(100.0, 100.0, 30 / 365, 0.35, True)
    monkeypatch.setattr(ivr, "get_options_chain", lambda t, e: [
        {"option_type": "call", "strike": 100.0, "bid": px - 0.05, "ask": px + 0.05, "greeks": None}])
    info = ivr.get_atm_iv("X")
    assert info["source"] == "model_bs_from_mid"
    assert info["iv"] == pytest.approx(0.35, abs=0.01)
