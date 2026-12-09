"""
multileg_preview.py — check that the broker ACCEPTS the multileg orders the
IV-rank bot sends, without placing anything.

Uses Tradier's order preview (`preview=true`: "validates the order without
submitting it"; validation, buying-power checks and fees are returned). It
builds a 1-lot bull-put credit spread (~5% / ~10% OTM, ~20-45 DTE) on the
chosen underlying from the live chain and previews it as a `credit` order,
exactly as iv_rank_bot would submit it.

This is the operator check in docs/REPAIR_REPORT_2026-09.md, deployment step 6.
It reads market data and calls the preview endpoint; it never submits an order.

    python multileg_preview.py --symbol SPY --contact-broker
"""

from __future__ import annotations

import argparse
import datetime
import json
import sys


def build_spread(symbol: str) -> tuple[list[dict], float] | None:
    from tradier_client import get_options_expirations, get_options_chain, get_quote
    spot = get_quote(symbol)
    if spot <= 0:
        return None
    today = datetime.date.today()
    exp = next((e for e in get_options_expirations(symbol)
                if 20 <= (datetime.date.fromisoformat(e) - today).days <= 45), None)
    if not exp:
        return None
    puts = [c for c in get_options_chain(symbol, exp)
            if c.get("option_type") == "put" and float(c.get("bid") or 0) > 0]
    if len(puts) < 2:
        return None
    short = min(puts, key=lambda c: abs(float(c["strike"]) - spot * 0.95))
    long_ = min(puts, key=lambda c: abs(float(c["strike"]) - spot * 0.90))
    if float(long_["strike"]) >= float(short["strike"]):
        return None
    mid = lambda c: (float(c["bid"]) + float(c["ask"])) / 2  # noqa: E731
    credit = round(mid(short) - mid(long_), 2)
    legs = [{"option_symbol": short["symbol"], "side": "sell_to_open", "quantity": 1},
            {"option_symbol": long_["symbol"], "side": "buy_to_open", "quantity": 1}]
    return legs, max(credit, 0.05)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Preview (validate, never place) a multileg order")
    ap.add_argument("--symbol", default="SPY")
    ap.add_argument("--contact-broker", action="store_true",
                    help="required: this reads quotes and calls the broker's preview endpoint")
    a = ap.parse_args(argv)
    if not a.contact_broker:
        print("Refusing: pass --contact-broker to call the broker's preview endpoint "
              "(no order is ever placed).")
        return 2
    import tradier_client as tc
    if tc.MOCK_MODE:
        print("MOCK_MODE — no credentials; nothing to preview.")
        return 2
    built = build_spread(a.symbol)
    if not built:
        print(f"Could not build a bull-put spread on {a.symbol} from the current chain.")
        return 1
    legs, credit = built
    print(f"Environment: {'SANDBOX' if tc.TRADIER_SANDBOX else 'LIVE'} | previewing credit "
          f"{credit:.2f}: {json.dumps(legs)}")
    res = tc.preview_multileg_order(a.symbol, legs, order_type="credit", price=credit)
    print(json.dumps(res, indent=2, default=str))
    return 0 if res.get("status") == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
