"""Tests for the bear-market risk throttle in risk_manager."""

import risk_manager as rm
import market_regime as mr


# ── _bear_throttle unit ──────────────────────────────────────────────────────

def test_throttle_noop_in_bull(monkeypatch):
    monkeypatch.setattr(mr, "is_bear_market", lambda: False)
    assert rm._bear_throttle("pead") == (1.0, 1.0, None)


def test_throttle_derisks_in_bear(monkeypatch):
    # equity 100k → standard tier, whose bear_pause_longs is False.
    monkeypatch.setattr(mr, "is_bear_market", lambda: True)
    monkeypatch.setattr(rm, "BEAR_PAUSE_LONGS", False)
    size, cap, reject = rm._bear_throttle("pead", equity=100_000)
    assert size == rm.BEAR_SIZE_MULT
    assert cap == rm.BEAR_POSITION_MULT
    assert reject is None          # de-risked, not paused


def test_throttle_pauses_only_long_directional_when_configured(monkeypatch):
    monkeypatch.setattr(mr, "is_bear_market", lambda: True)
    monkeypatch.setattr(rm, "BEAR_PAUSE_LONGS", True)
    eq = 100_000
    assert rm._bear_throttle("pead", equity=eq)[2] is not None                 # long → paused
    assert rm._bear_throttle("catalyst_long_call", equity=eq)[2] is not None   # long → paused
    assert rm._bear_throttle("iv_rank", equity=eq)[2] is None                  # premium-sell → only de-risked
    assert rm._bear_throttle("hft_intraday", equity=eq)[2] is None             # intraday → only de-risked


def test_throttle_small_tier_pauses_longs_by_default(monkeypatch):
    # small/micro tiers set bear_pause_longs=True in their presets, so new
    # long-directional entries pause in a bear regime even with the module
    # constant False; standard stays de-risk-only.
    monkeypatch.setattr(mr, "is_bear_market", lambda: True)
    monkeypatch.setattr(rm, "BEAR_PAUSE_LONGS", False)
    assert rm._bear_throttle("pead", equity=10_000)[2] is not None    # small → paused
    assert rm._bear_throttle("pead", equity=2_000)[2] is not None     # micro → paused
    assert rm._bear_throttle("pead", equity=100_000)[2] is None       # standard → de-risked
    assert rm._bear_throttle("iv_rank", equity=10_000)[2] is None     # never pauses premium-sell


def test_throttle_master_switch_off(monkeypatch):
    monkeypatch.setattr(rm, "BEAR_REGIME_THROTTLE", False)
    monkeypatch.setattr(mr, "is_bear_market", lambda: True)
    assert rm._bear_throttle("pead") == (1.0, 1.0, None)


def test_throttle_fails_open_on_regime_error(monkeypatch):
    def boom():
        raise RuntimeError("SPY data unavailable")
    monkeypatch.setattr(mr, "is_bear_market", boom)
    assert rm._bear_throttle("pead") == (1.0, 1.0, None)   # never blocks trading


# ── pre_trade_check integration ──────────────────────────────────────────────

def _stub_checks(monkeypatch, positions=0):
    monkeypatch.setattr(rm, "get_account_balance", lambda **k: {"total_equity": 100_000})
    monkeypatch.setattr(rm, "check_daily_loss_limit", lambda eq: (False, 0.0))
    monkeypatch.setattr(rm, "is_already_in_position", lambda t, *a, **k: False)
    monkeypatch.setattr(rm, "concentration_reject", lambda t, **k: None)
    monkeypatch.setattr(rm, "_strategy_budget", lambda strat, eq, b: (b, None))
    monkeypatch.setattr(rm, "count_positions_by_type", lambda tt: positions)
    # Isolate the drawdown governor — these tests exercise the bear throttle, and
    # the real governor would otherwise persist drawdown_state.json into the cwd.
    monkeypatch.setattr(rm, "drawdown_governor", lambda eq: (1.0, None))
    # Isolate IV-aware sizing. pre_trade_check multiplies the budget by
    # _iv_size_mult(), which reads iv_provider.iv_context() -> the machine-local
    # iv_cache.json in the cwd. On a developer box that has run the bot, a
    # cached IV-rich reading applies an extra x0.4 and these budget assertions
    # fail; on a clean checkout or in CI the cache is empty and they pass. The
    # cache is also keyed per ET day, so the failure comes and goes with the
    # date. Pin it to 1.0 so these tests measure the throttle they are named
    # for, and nothing else. IV sizing has its own coverage in test_iv_sizing.py.
    monkeypatch.setattr(rm, "_iv_size_mult", lambda strategy, ticker: 1.0)


def test_pre_trade_check_bear_halves_budget(monkeypatch):
    _stub_checks(monkeypatch, positions=0)
    monkeypatch.setattr(mr, "is_bear_market", lambda: True)
    monkeypatch.setattr(rm, "BEAR_PAUSE_LONGS", False)
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert res["approved"]
    assert res["budget"] == rm.get_position_size(100_000) * rm.BEAR_SIZE_MULT


def test_pre_trade_check_bear_tightens_position_cap(monkeypatch):
    # Swing cap 15 → int(15*0.6)=9 in a bear regime, so 9 open positions is full.
    _stub_checks(monkeypatch, positions=9)
    monkeypatch.setattr(mr, "is_bear_market", lambda: True)
    monkeypatch.setattr(rm, "BEAR_PAUSE_LONGS", False)
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert not res["approved"]
    assert "9/9" in res["reason"]


def test_pre_trade_check_bull_keeps_full_cap(monkeypatch):
    # Same 4 positions are fine in a bull regime (cap stays 15).
    _stub_checks(monkeypatch, positions=4)
    monkeypatch.setattr(mr, "is_bear_market", lambda: False)
    res = rm.pre_trade_check("AAPL", strategy="pead")
    assert res["approved"]
    assert res["budget"] == rm.get_position_size(100_000)   # not throttled
