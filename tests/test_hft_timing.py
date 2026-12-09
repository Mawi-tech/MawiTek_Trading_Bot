"""
HFT exit timing and monitoring regressions.

The audited failure: HFT's "market open" window ended at 15:15, the loop
`continue`d on "closed" before reaching its flatten branch, and a 0-DTE
position with a 60-minute rule (BUD) was held ~19 hours and closed down ~97%.
These tests drive the real loop body (run_cycle) with a fake clock, fake
broker and fake scanner — no network, no real files.
"""

import datetime
import time

import pytest

import hft_executor as hx
import market_calendar as mc
import position_book as pb
from monitor_scheduler import MonitorScheduler
from order_manager import FillResult
from utils import EASTERN

NORMAL_DAY = datetime.date(2026, 9, 22)      # Tuesday
HALF_DAY = datetime.date(2026, 11, 27)       # day after Thanksgiving (13:00 close)


def _at(day, h, m):
    return datetime.datetime.combine(day, datetime.time(h, m), tzinfo=EASTERN)


@pytest.fixture
def env(monkeypatch):
    """Fake broker + clock; the rule-based calendar (broker calendar returns [])."""
    st = {"positions": {}, "working": [], "closes": [], "scans": 0, "fail_close": False}
    monkeypatch.setattr(hx, "MOCK_MODE", False)
    monkeypatch.setattr(hx, "_broker_says_closed", lambda: False)
    monkeypatch.setattr(hx, "beat", lambda *a, **k: None)
    import tradier_client
    monkeypatch.setattr(tradier_client, "get_market_calendar", lambda y, m: [])

    def positions(strict=False):
        return [{"symbol": s, "quantity": q} for s, q in st["positions"].items() if q]
    monkeypatch.setattr(hx, "get_open_positions", positions)
    monkeypatch.setattr(hx, "get_open_orders", lambda strict=False: list(st["working"]))

    def place(symbol, option_symbol, side, quantity, **kw):
        if st["fail_close"]:
            return FillResult(False, "rejected", 0, 0.0, "X", "t", "rejected")
        st["closes"].append((option_symbol, quantity))
        st["positions"][option_symbol] = st["positions"].get(option_symbol, 0) - quantity
        return FillResult(True, "filled", quantity, 0.40, "X", "t", "filled")
    monkeypatch.setattr(hx, "place_and_confirm", place)

    def scan(**kw):
        st["scans"] += 1
        return []
    monkeypatch.setattr(hx, "run_hft_scan", scan)
    monkeypatch.setattr(hx, "get_options_chain", lambda u, e: [])
    return st


def _hold(st, sym="BUD260922C00090000", qty=3, entry_time=None):
    pb.add(hx.HFT_STATE_FILE, {
        "option_symbol": sym, "underlying": "BUD", "expiration": "2026-09-22",
        "strike": 90.0, "option_type": "call", "direction": "bullish",
        "entry_price": 1.00, "quantity": qty,
        "entry_time": (entry_time or _at(NORMAL_DAY, 14, 50)).isoformat(),
    })
    st["positions"][sym] = qty


def test_after_1515_flattens_instead_of_skipping(env, monkeypatch):
    _hold(env)
    now = _at(NORMAL_DAY, 15, 20)
    monkeypatch.setattr(hx, "now_est", lambda: now)
    assert hx.run_cycle(now) == "flatten"
    assert env["closes"] == [("BUD260922C00090000", 3)]
    assert pb.load(hx.HFT_STATE_FILE) == []
    assert env["scans"] == 0


def test_half_day_flattens_at_1215(env, monkeypatch):
    sess = mc.session_for(HALF_DAY)
    assert sess.close.time() == datetime.time(13, 0)
    _hold(env, entry_time=_at(HALF_DAY, 12, 5))
    now = _at(HALF_DAY, 12, 16)
    monkeypatch.setattr(hx, "now_est", lambda: now)
    assert hx.run_cycle(now) == "flatten"
    assert env["closes"]


def test_normal_day_windows_match_the_old_clock_times():
    w = hx.session_windows(_at(NORMAL_DAY, 12, 0))
    assert w["entry_start"].time() == datetime.time(9, 35)
    assert w["entry_cutoff"].time() == datetime.time(15, 0)
    assert w["flatten_at"].time() == datetime.time(15, 15)


def test_between_cutoff_and_flatten_monitors_but_does_not_scan(env, monkeypatch):
    _hold(env, entry_time=_at(NORMAL_DAY, 14, 58))
    now = _at(NORMAL_DAY, 15, 5)
    monkeypatch.setattr(hx, "now_est", lambda: now)
    assert hx.run_cycle(now) == "monitor_only"
    assert env["scans"] == 0
    assert env["closes"] == []                 # 7 minutes held: nothing due yet


def test_flatten_retries_until_broker_is_flat(env, monkeypatch):
    _hold(env)
    now = _at(NORMAL_DAY, 15, 20)
    monkeypatch.setattr(hx, "now_est", lambda: now)
    env["fail_close"] = True
    hx.run_cycle(now)
    (p,) = pb.load(hx.HFT_STATE_FILE)
    assert p["pending_exit"] == "eod_flatten"          # sticky
    env["fail_close"] = False
    hx.run_cycle(now)
    assert pb.load(hx.HFT_STATE_FILE) == []


def test_position_carried_overnight_is_closed_at_next_open(env, monkeypatch):
    _hold(env, entry_time=_at(NORMAL_DAY, 14, 50))
    evening = _at(NORMAL_DAY, 18, 0)
    monkeypatch.setattr(hx, "now_est", lambda: evening)
    assert hx.run_cycle(evening) == "closed"
    assert pb.load(hx.HFT_STATE_FILE)[0]["pending_exit"] == "overnight_carry"

    next_open = _at(NORMAL_DAY + datetime.timedelta(days=1), 9, 31)
    monkeypatch.setattr(hx, "now_est", lambda: next_open)
    hx.run_cycle(next_open)
    assert pb.load(hx.HFT_STATE_FILE) == []


def test_monitor_runs_during_a_slow_scan(env, monkeypatch):
    """The scanner calls progress_cb per ticker; the scheduler must run the
    monitor mid-scan once its interval has elapsed."""
    clock = {"t": 0.0}
    runs = []
    sched = MonitorScheduler(lambda: runs.append(clock["t"]), interval_sec=15,
                             clock=lambda: clock["t"], sleeper=lambda s: None)

    def slow_scan(progress_cb=None, **kw):
        for _ in range(10):                  # 10 tickers × 10 s each
            clock["t"] += 10
            progress_cb()
        return []
    monkeypatch.setattr(hx, "run_hft_scan", slow_scan)
    now = _at(NORMAL_DAY, 11, 0)
    monkeypatch.setattr(hx, "now_est", lambda: now)
    hx.run_cycle(now, scheduler=sched)
    # Initial run + at least every ~15 s of a 100 s scan.
    assert len(runs) >= 6


def test_scheduler_sleep_keeps_monitoring():
    clock = {"t": 0.0}
    runs = []

    def sleeper(s):
        clock["t"] += s
    sched = MonitorScheduler(lambda: runs.append(clock["t"]), 60, clock=lambda: clock["t"],
                             sleeper=sleeper)
    sched.sleep(1800)                          # the old PEAD/bounce 30-min sleep
    assert len(runs) >= 30


def test_monitor_error_does_not_kill_the_loop():
    calls = []

    def bad():
        calls.append(1)
        raise RuntimeError("boom")
    sched = MonitorScheduler(bad, 0, clock=time.monotonic, sleeper=lambda s: None)
    sched.tick()
    sched.tick()
    assert len(calls) == 2 and sched.errors == 2


# ── Executable pricing and entry liquidity ───────────────────────────────────

def test_stop_uses_bid_not_midpoint(env, monkeypatch):
    _hold(env, entry_time=_at(NORMAL_DAY, 11, 0))
    now = _at(NORMAL_DAY, 11, 10)
    monkeypatch.setattr(hx, "now_est", lambda: now)
    # Mid 0.845 would be −15.5% (no stop); the executable bid 0.79 is −21%.
    monkeypatch.setattr(hx, "get_options_chain", lambda u, e: [
        {"symbol": "BUD260922C00090000", "bid": 0.79, "ask": 0.90}])
    hx.monitor_hft_positions()
    assert env["closes"] == [("BUD260922C00090000", 3)]


def test_wide_spread_contract_is_not_selectable(monkeypatch):
    """Bid 0.85 / ask 1.15 costs 26% to cross — more than half of a 20% stop."""
    today = datetime.date.today().isoformat()
    monkeypatch.setattr(hx, "get_options_expirations", lambda t: [today])
    monkeypatch.setattr(hx, "get_quote", lambda t: 100.0)
    monkeypatch.setattr(hx, "today_est", lambda: datetime.date.today())
    monkeypatch.setattr(hx, "get_options_chain", lambda t, e: [
        {"symbol": "X", "option_type": "call", "strike": 100.5, "bid": 0.85, "ask": 1.15,
         "open_interest": 10}])
    assert hx.select_intraday_option("X", "bullish", 1000) is None


def test_tight_spread_contract_is_selectable(monkeypatch):
    today = datetime.date.today().isoformat()
    monkeypatch.setattr(hx, "get_options_expirations", lambda t: [today])
    monkeypatch.setattr(hx, "get_quote", lambda t: 100.0)
    monkeypatch.setattr(hx, "today_est", lambda: datetime.date.today())
    monkeypatch.setattr(hx, "get_options_chain", lambda t, e: [
        {"symbol": "X", "option_type": "call", "strike": 100.5, "bid": 1.00, "ask": 1.05,
         "open_interest": 10}])
    assert hx.select_intraday_option("X", "bullish", 1000)["symbol"] == "X"


def test_stale_signal_is_rejected_before_any_risk_or_order(monkeypatch):
    monkeypatch.setattr(hx, "pre_trade_check", lambda *a, **k: pytest.fail("must not reach risk"))
    old_bar = (datetime.datetime.now(EASTERN) - datetime.timedelta(hours=2)).replace(tzinfo=None)
    setup = {"ticker": "X", "direction": "bullish", "setup_score": 80,
             "timestamp": old_bar.isoformat(), "interval": "5m"}
    assert hx.execute_hft_trade(setup) is False


def test_close_journals_unknown_when_broker_already_flat(env, monkeypatch):
    journal = []
    import trade_journal
    monkeypatch.setattr(trade_journal, "record_closed_trade", lambda **kw: journal.append(kw))
    _hold(env)
    env["positions"] = {}                       # gone at the broker
    (p,) = pb.load(hx.HFT_STATE_FILE)
    out = hx._close_position(p, "time_stop")
    assert out.status == "closed_externally"
    assert env["closes"] == []                  # no order sent for nothing
    (j,) = journal
    assert j["pnl_status"] == "unknown" and j["exit_reason"] == "closed_externally"


def test_no_second_close_while_one_is_working(env, monkeypatch):
    _hold(env)
    env["working"] = [{"option_symbol": "BUD260922C00090000", "status": "open"}]
    (p,) = pb.load(hx.HFT_STATE_FILE)
    out = hx._close_position(p, "time_stop")
    assert out.status == "waiting" and env["closes"] == []
