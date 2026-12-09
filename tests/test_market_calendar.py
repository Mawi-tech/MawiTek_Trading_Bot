"""Rule-based NYSE calendar fallback and broker-calendar parsing."""

import datetime

import market_calendar as mc
import tradier_client

D = datetime.date


def test_2026_full_holidays(monkeypatch):
    monkeypatch.setattr(tradier_client, "get_market_calendar", lambda y, m: [])
    for d in (D(2026, 1, 1), D(2026, 1, 19), D(2026, 2, 16), D(2026, 4, 3),   # Good Friday
              D(2026, 5, 25), D(2026, 6, 19), D(2026, 7, 3),                  # July 4 is a Saturday
              D(2026, 9, 7), D(2026, 11, 26), D(2026, 12, 25)):
        assert mc.session_for(d) is None, d


def test_2026_early_closes(monkeypatch):
    monkeypatch.setattr(tradier_client, "get_market_calendar", lambda y, m: [])
    for d in (D(2026, 11, 27), D(2026, 12, 24)):
        s = mc.session_for(d)
        assert s and s.close.time() == datetime.time(13, 0) and s.is_early_close


def test_normal_day_and_weekend(monkeypatch):
    monkeypatch.setattr(tradier_client, "get_market_calendar", lambda y, m: [])
    s = mc.session_for(D(2026, 9, 22))
    assert s.open.time() == datetime.time(9, 30) and s.close.time() == datetime.time(16, 0)
    assert mc.session_for(D(2026, 9, 26)) is None      # Saturday


def test_broker_calendar_takes_precedence(monkeypatch):
    days = [{"date": "2026-09-22", "status": "open", "open": {"start": "09:30", "end": "13:00"}},
            {"date": "2026-09-23", "status": "closed"}]
    monkeypatch.setattr(tradier_client, "get_market_calendar", lambda y, m: days)
    assert mc.session_for(D(2026, 9, 22)).close.time() == datetime.time(13, 0)
    assert mc.session_for(D(2026, 9, 22)).source == "broker_calendar"
    assert mc.session_for(D(2026, 9, 23)) is None
