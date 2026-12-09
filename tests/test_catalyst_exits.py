"""Retired catalyst book: exits use the bid, and quote-free rules never wait for a quote."""


def test_catalyst_expiry_exit_fires_without_a_quote(monkeypatch):
    import position_manager as pm
    monkeypatch.setattr(pm, "days_until_expiry", lambda e: 0)
    assert pm.should_exit("X", 2.0, 0.0, "2026-09-25", None)[0] is True


def test_catalyst_stop_uses_the_price_it_is_given():
    import position_manager as pm
    # Mid 1.05 would be -47.5% (no stop at -50%); the bid 0.95 is -52.5%.
    exit_now, reason = pm.should_exit("X", 2.0, 0.95, "2030-01-17", None)
    assert exit_now and "Stop loss" in reason
