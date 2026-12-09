"""
orphan_reconciler.py — adopt broker positions that no local book knows about.

WHY THIS EXISTS
---------------
Every strategy already reconciles one direction: `reconcile_*_positions()` drops
local book rows the broker no longer holds, journaling them `closed_externally`:

    stale = [p for p in local if p.get("option_symbol") not in broker_syms]

Nothing reconciles the OTHER direction. A position that exists at the broker but
in no local book is invisible to every exit manager — no take-profit, no stop,
no DTE close — and stays that way through expiry. Restarting the fleet does not
help, because the drop-only reconcilers never adopt.

This is not hypothetical. On 2026-08-18 the sandbox held eight such positions,
every local book empty, three days from expiry, one of them (BLDR 70P x9) in the
money and therefore headed for automatic exercise into a 900-share short.

Orphans arise routinely:
  * a fill confirmed during downtime (order_manager warns loudly, but cannot
    rebuild the entry metadata a book record needs)
  * a partial fill on a multi-leg structure, where some legs record and some do not
  * a book file lost, reset, or quarantined as corrupt by state_io
  * anything opened by hand in the broker UI

WHAT THIS DOES, AND DELIBERATELY DOES NOT DO
--------------------------------------------
Adopting is safe: it writes a book record so the position becomes visible, is
counted by the risk caps, and shows on the dashboard.

EXITING an orphan is NOT safe by default. The original entry intent is gone — we
do not know the take-profit, the stop, or the strategy that opened it, and
guessing wrong realises a loss the operator never chose. So:

  * detection, adoption and alerting are ALWAYS on
  * automated exits are OFF unless ENABLE_ORPHAN_AUTO_EXIT is set

With auto-exit off this module cannot place an order, so merging it can never
close a position by surprise.

RUNTIME WIRING (2026-09): reconcile_cycle() runs at every strategy's startup
and, throttled by maybe_reconcile(), from their monitor loops — adoption used
to be reachable only from this file's CLI. Adopted records carry the strategy
that opened them when the bot's order-attribution registry shows it, their
management class is explicit (see management_status), and a record whose
position has left the broker is closed out with UNKNOWN P&L instead of
lingering (or being counted as a breakeven). Turning it on enables ONE exit rule — a DTE floor
— which exists to prevent automatic exercise/assignment at expiry, the single
mechanical harm an unmanaged option position causes on its own.

Entry price is reconstructed from the broker's cost basis, which is exact:

    entry_price = abs(cost_basis) / (abs(quantity) * 100)

Everything else a book record normally carries (setup score, signals) is gone
and is recorded as absent, so a later closed-trade record stays honest.
"""

from __future__ import annotations

import datetime
import os
import re

from logger import get_logger
from state_io import read_json, atomic_write_json, file_lock
from utils import today_est, now_est

log = get_logger("orphan_reconciler")

# ─── Config ───────────────────────────────────────────────────────────────────

ORPHAN_BOOK = "adopted_positions.json"

# Automated exits for adopted positions. OFF by default — see the module
# docstring. Turning this on lets the DTE floor below place closing orders.
ENABLE_ORPHAN_AUTO_EXIT = os.getenv("ENABLE_ORPHAN_AUTO_EXIT", "").lower() == "true"

# The one exit rule adopted positions get, and only when auto-exit is enabled.
# An in-the-money long option left to expire is auto-exercised; a short one is
# assigned. Either converts a defined-risk option into an unwanted stock
# position — a long ITM put on 9 contracts becomes a 900-share short. Closing
# before expiry is a mechanical safety net, not a view on the trade.
ORPHAN_MIN_DTE_EXIT = 2

# Canonical registry of every position book. (strategy key, file, book is a list)
# The catalyst book is a DICT keyed by option symbol; the rest are lists.
# tests/test_orphan_reconciler.py asserts this matches risk_manager's own list,
# so adding a strategy cannot silently create a blind spot here.
BOOKS: list[tuple[str, str, bool]] = [
    ("catalyst_long_call", "open_positions.json",       False),
    ("iv_rank",            "iv_rank_positions.json",    True),
    ("hft_intraday",       "hft_positions.json",        True),
    ("pead",               "pead_positions.json",       True),
    ("bounce",             "bounce_positions.json",     True),
    ("vwap_fade",          "vwap_fade_positions.json",  True),
]

_OCC = re.compile(r"^([A-Z]+)(\d{2})(\d{2})(\d{2})([CP])(\d{8})$")


# ─── OCC helpers ──────────────────────────────────────────────────────────────

def parse_occ(symbol: str) -> dict | None:
    """<UNDERLYING><YYMMDD><C|P><8-digit strike> to components, or None."""
    m = _OCC.match((symbol or "").strip().upper())
    if not m:
        return None
    und, yy, mm, dd, cp, strike = m.groups()
    return {
        "underlying": und,
        "expiration": f"20{yy}-{mm}-{dd}",
        "option_type": "call" if cp == "C" else "put",
        "strike": int(strike) / 1000.0,
    }


def dte_for(expiration: str, as_of: datetime.date | None = None) -> int | None:
    """Calendar days to expiry, anchored to the EASTERN trading day."""
    try:
        exp = datetime.date.fromisoformat(expiration)
    except (TypeError, ValueError):
        return None
    return (exp - (as_of or today_est())).days


# ─── Which symbols does a local book already own? ─────────────────────────────

def held_symbols(books: list[tuple[str, str, bool]] | None = None) -> dict[str, str]:
    """
    Map every option symbol any local book holds to that book's strategy key.

    Reads leniently: a book that is missing or unreadable contributes nothing.
    That is the correct failure direction — a book we cannot read must not cause
    its positions to be re-adopted as orphans and counted twice.
    """
    out: dict[str, str] = {}
    for strat, path, is_list in (books or BOOKS):
        if not os.path.exists(path):
            continue
        data = read_json(path, None)
        if data is None:
            log.warning("Book %s unreadable — treating its positions as still owned "
                        "rather than adopting them, to avoid double-counting", path)
            continue
        if isinstance(data, dict) and not is_list:
            for sym in data:                       # catalyst book: keyed BY symbol
                out[str(sym)] = strat
        elif isinstance(data, list):
            for rec in data:
                if not isinstance(rec, dict):
                    continue
                sym = rec.get("option_symbol") or rec.get("symbol")
                if sym:
                    out[str(sym)] = strat
                for leg in rec.get("legs", []) or []:      # iv_rank multi-leg
                    lsym = (leg or {}).get("option_symbol") or (leg or {}).get("symbol")
                    if lsym:
                        out[str(lsym)] = strat
    return out


# ─── Detection ────────────────────────────────────────────────────────────────

def find_orphans(broker_positions: list[dict],
                 books: list[tuple[str, str, bool]] | None = None) -> list[dict]:
    """
    Broker option positions that no local book claims and that are not already
    adopted. Equities and zero-quantity rows are skipped — this manages options.
    """
    owned = held_symbols(books)
    adopted = set(_active_adopted())
    # An order still in the pending ledger is being booked by its strategy
    # right now (entries keep their ledger entry until the book is written),
    # so its contracts are not orphans.
    try:
        from order_manager import _load_pending
        for meta in (_load_pending() or {}).values():
            if isinstance(meta, dict):
                if meta.get("option_symbol"):
                    owned.setdefault(meta["option_symbol"], meta.get("strategy", "in_flight"))
                for leg in meta.get("legs", []) or []:
                    if leg.get("option_symbol"):
                        owned.setdefault(leg["option_symbol"], meta.get("strategy", "in_flight"))
    except Exception:
        pass
    orphans: list[dict] = []
    for pos in broker_positions or []:
        sym = str(pos.get("symbol", "") or "")
        qty = float(pos.get("quantity", 0) or 0)
        parsed = parse_occ(sym)
        if not parsed or qty == 0 or sym in owned or sym in adopted:
            continue
        cost = float(pos.get("cost_basis", 0) or 0)
        # Exact — the broker gives us the real basis. abs() on both sides so a
        # short leg (negative qty AND negative basis) yields a positive
        # per-contract price like every other book record.
        entry = abs(cost) / (abs(qty) * 100) if qty else 0.0
        orphans.append({
            "option_symbol": sym,
            "underlying":    parsed["underlying"],
            "expiration":    parsed["expiration"],
            "option_type":   parsed["option_type"],
            "strike":        parsed["strike"],
            "quantity":      int(qty),
            "side":          "long" if qty > 0 else "short",
            "entry_price":   round(entry, 4),
            "cost_basis":    round(cost, 2),
            "dte":           dte_for(parsed["expiration"]),
        })
    return orphans


# ─── Adoption ─────────────────────────────────────────────────────────────────

def adopt_orphans(broker_positions: list[dict],
                  books: list[tuple[str, str, bool]] | None = None,
                  notify: bool = True) -> list[dict]:
    """
    Record every orphan into ORPHAN_BOOK and alert once per symbol.

    Idempotent: find_orphans already excludes anything adopted, so repeated
    calls add nothing. Returns the newly adopted records.
    """
    new = find_orphans(broker_positions, books)
    if not new:
        return []

    stamp = now_est().isoformat(timespec="seconds")
    with file_lock(ORPHAN_BOOK):
        book = read_json(ORPHAN_BOOK, []) or []
        existing = {r.get("option_symbol") for r in book
                    if r.get("status") not in ("gone_from_broker", "closed", "claimed_by_book")}
        for rec in new:
            if rec["option_symbol"] in existing:
                continue
            book.append({
                **rec,
                **_attribution(rec["option_symbol"]),
                "status": "adopted",
                "strategy": "adopted",
                "adopted_at": stamp,
                "entry_time": stamp,
                # Honest about what could not be recovered: the entry intent is
                # gone, so a later closed-trade record must not imply a setup
                # score or signal snapshot it never had.
                "setup_score": None,
                "signals": {"origin": "orphan_adoption",
                            "note": "entry intent unrecoverable"},
            })
        atomic_write_json(ORPHAN_BOOK, book)

    for rec in new:
        log.warning("ADOPTED ORPHAN %s %s x%d @ $%.2f (DTE %s) — was at the broker "
                    "with no local book, so nothing was exit-managing it",
                    rec["side"], rec["option_symbol"], rec["quantity"],
                    rec["entry_price"], rec["dte"])
    if notify:
        _alert(new)
    return new


def _alert(records: list[dict]) -> None:
    """Best-effort operator alert. Never raises — adoption already succeeded."""
    try:
        from event_notifier import _dispatch
        lines = [f"{len(records)} broker position(s) had no local book and were not "
                 f"being exit-managed. They are now adopted and visible."]
        for r in records:
            near = ""
            if r.get("dte") is not None and r["dte"] <= ORPHAN_MIN_DTE_EXIT:
                near = "   <-- EXPIRES SOON"
            lines.append(f"{r['side']} {r['option_symbol']} x{r['quantity']} "
                         f"@ ${r['entry_price']:.2f}, DTE {r['dte']}{near}")
        if not ENABLE_ORPHAN_AUTO_EXIT:
            lines.append("Automated exits are OFF for adopted positions "
                         "(ENABLE_ORPHAN_AUTO_EXIT). Decide and act manually.")
        _dispatch(subject="Orphaned broker positions adopted",
                  lines=lines, severity="warning")
    except Exception as e:  # noqa: BLE001
        log.warning("could not send orphan alert: %s", e)


# ─── The one exit rule (opt-in) ───────────────────────────────────────────────

def orphan_exit_decision(position: dict, as_of: datetime.date | None = None) -> str | None:
    """
    Exit reason for an adopted position, or None to hold.

    Returns None unconditionally while ENABLE_ORPHAN_AUTO_EXIT is off, so this
    cannot place an order by default. When on, the only rule is the DTE floor:
    close before expiry so an in-the-money option is not auto-exercised or
    assigned into a stock position nobody chose.
    """
    if not ENABLE_ORPHAN_AUTO_EXIT:
        return None
    dte = dte_for(position.get("expiration", ""), as_of)
    if dte is not None and dte <= ORPHAN_MIN_DTE_EXIT:
        return "orphan_dte_floor"
    return None


# ─── Ownership / management classification ───────────────────────────────────
#
# Every broker position falls in exactly one class, and the dashboard shows it:
#
#   managed    — a strategy book owns it and that strategy's exit rules run on it
#   adopted    — at the broker with no owning book; recorded here. Either
#                bot-origin (an order the bot sent is on record — typically the
#                residual of a construction that failed half-way) or of unknown
#                origin (manual, or pre-dating the attribution registry). No
#                strategy's exit rules apply; only the opt-in DTE floor does.
#   unclaimed  — at the broker, in no book and not (yet) adopted
#   uncertain  — broker and records disagree in a way that can't be settled
#                automatically (e.g. quantity changed on an adopted record)
#
# Unknown positions are never assigned a strategy, and never liquidated
# automatically beyond the expiry-protection floor (and only when enabled).

def _active_adopted() -> dict[str, dict]:
    return {r.get("option_symbol"): r for r in (read_json(ORPHAN_BOOK, []) or [])
            if isinstance(r, dict)
            and r.get("status") not in ("gone_from_broker", "closed", "claimed_by_book")}


def management_status(symbol: str, owned: dict[str, str] | None = None,
                      adopted: dict[str, dict] | None = None) -> tuple[str, str]:
    """(class, human label) for one broker symbol."""
    owned = held_symbols() if owned is None else owned
    adopted = _active_adopted() if adopted is None else adopted
    if symbol in owned:
        return "managed", f"Managed — {owned[symbol]} exit rules"
    rec = adopted.get(symbol)
    if rec:
        origin = (f"bot-origin ({rec['attributed_strategy']})" if rec.get("attributed_strategy")
                  else "origin unknown")
        if rec.get("status") == "uncertain":
            return "uncertain", f"UNCERTAIN — adopted, {origin}; broker quantity changed"
        if ENABLE_ORPHAN_AUTO_EXIT:
            return "adopted", f"Adopted, {origin} — only the expiry (DTE≤{ORPHAN_MIN_DTE_EXIT}) auto-exit applies"
        return "adopted", f"Adopted, {origin} — NO exit manager; decide manually"
    return "unclaimed", "UNMANAGED — in no book (awaiting adoption)"


def _attribution(symbol: str) -> dict:
    """What the bot's own order records say about this contract, if anything."""
    try:
        from order_manager import attribution_for
        rows = attribution_for(symbol)
    except Exception:
        rows = []
    opens = [r for r in rows if str(r.get("side", "")).endswith("_to_open") or r.get("multileg")]
    if not opens:
        return {}
    last = opens[-1]
    return {"attributed_strategy": last.get("strategy"),
            "attribution_tag": last.get("tag"),
            "construction_id": last.get("construction_id")}


# ─── Runtime reconciliation ───────────────────────────────────────────────────

ORPHAN_SCAN_STATE = "orphan_scan_state.json"
ORPHAN_SCAN_INTERVAL_SEC = 300


def reconcile_cycle(broker_positions: list[dict] | None = None, notify: bool = True,
                    place_fn=None) -> dict:
    """
    One broker ⇄ local reconciliation pass. Safe to run from any strategy
    process (all writes are locked and idempotent).

      1. Adopt positions no book claims, with strategy attribution when the
         bot's own order records show it opened them.
      2. Adopted records the broker no longer holds are marked
         gone_from_broker and journaled closed with UNKNOWN P&L (never $0).
         Quantity changes mark the record uncertain.
      3. Apply the opt-in DTE-floor exit (ENABLE_ORPHAN_AUTO_EXIT).

    A failed broker read changes nothing.
    """
    import time as _time
    if broker_positions is None:
        try:
            from tradier_client import get_open_positions, MOCK_MODE
            if MOCK_MODE:
                return {"status": "mock"}
            broker_positions = get_open_positions(strict=True)
        except Exception as e:
            log.warning("orphan reconcile skipped — broker positions unreadable: %s", e)
            return {"status": "broker_unreadable", "error": str(e)}

    adopted = adopt_orphans(broker_positions, notify=notify)
    broker_qty: dict[str, int] = {}
    for p in broker_positions or []:
        if p.get("symbol"):
            broker_qty[str(p["symbol"])] = broker_qty.get(str(p["symbol"]), 0) + int(float(p.get("quantity", 0) or 0))

    gone: list[dict] = []
    changed = 0
    stamp = now_est().isoformat(timespec="seconds")
    owned = held_symbols()
    with file_lock(ORPHAN_BOOK):
        book = read_json(ORPHAN_BOOK, []) or []
        for rec in book:
            if not isinstance(rec, dict) or rec.get("status") in ("gone_from_broker", "closed",
                                                                   "claimed_by_book"):
                continue
            if rec.get("option_symbol") in owned:
                # A strategy book now owns it (e.g. a fill booked just after an
                # adoption scan saw it). The book manages it; retire this record.
                rec["status"] = "claimed_by_book"
                rec["claimed_by"] = owned[rec["option_symbol"]]
                changed += 1
                continue
            q = broker_qty.get(rec.get("option_symbol"), 0)
            if q == 0:
                rec["status"] = "gone_from_broker"
                rec["gone_detected_at"] = stamp
                rec["dte_when_gone"] = dte_for(rec.get("expiration", ""))
                gone.append(dict(rec))
                changed += 1
            elif q != int(rec.get("quantity", 0) or 0) and rec.get("status") != "uncertain":
                rec["status"] = "uncertain"
                rec["broker_quantity"] = q
                rec["uncertain_since"] = stamp
                changed += 1
        if changed:
            atomic_write_json(ORPHAN_BOOK, book)

    for rec in gone:
        _journal_gone(rec)

    exits = manage_adopted_exits(broker_positions, place_fn=place_fn)
    try:
        atomic_write_json(ORPHAN_SCAN_STATE, {"last_run": _time.time(), "at": stamp,
                                              "adopted": len(adopted), "gone": len(gone)})
    except Exception:
        pass
    return {"status": "ok", "adopted": len(adopted), "gone": len(gone),
            "records_changed": changed, "exits": exits}


def maybe_reconcile(**kw) -> dict | None:
    """reconcile_cycle at most every ORPHAN_SCAN_INTERVAL_SEC across all processes."""
    import time as _time
    try:
        with file_lock(ORPHAN_SCAN_STATE):
            st = read_json(ORPHAN_SCAN_STATE, {}) or {}
            if _time.time() - float(st.get("last_run", 0) or 0) < ORPHAN_SCAN_INTERVAL_SEC:
                return None
            st["last_run"] = _time.time()          # claim this slot
            atomic_write_json(ORPHAN_SCAN_STATE, st)
    except Exception as e:
        log.warning("orphan scan throttle unavailable (%s) — running anyway", e)
    return reconcile_cycle(**kw)


def _journal_gone(rec: dict) -> None:
    """An adopted position left the broker (expired, assigned, closed by hand).
    Its exit price is unknown — record exactly that."""
    try:
        from trade_journal import record_closed_trade
        dte = rec.get("dte_when_gone")
        reason = ("adopted_expired_or_closed_unknown" if dte is not None and dte < 0
                  else "adopted_closed_outside_bot_unknown")
        record_closed_trade(
            option_symbol=rec.get("option_symbol", ""), underlying=rec.get("underlying", ""),
            entry_price=float(rec.get("entry_price", 0) or 0), exit_price=None,
            quantity=abs(int(rec.get("quantity", 0) or 0)), expiration=rec.get("expiration", ""),
            entry_time=rec.get("entry_time"), exit_reason=reason, setup_score=None,
            signals={"origin": "orphan_adoption", "side": rec.get("side"),
                     "attributed_strategy": rec.get("attributed_strategy")},
            strategy=rec.get("attributed_strategy") or "adopted",
            pnl_status="unknown",
            provenance={"exit_price_source": "none — position left the broker; sandbox "
                                             "account history is unavailable to price it"},
        )
    except Exception as e:
        log.warning("could not journal gone adopted position %s: %s", rec.get("option_symbol"), e)


def manage_adopted_exits(broker_positions: list[dict], place_fn=None) -> list[dict]:
    """
    The operational caller of orphan_exit_decision. With auto-exit OFF (the
    default) this places nothing. With it ON, adopted positions within the DTE
    floor are closed with a confirmed order, and the close is journaled with
    the broker's fill price (or UNKNOWN).
    """
    if not ENABLE_ORPHAN_AUTO_EXIT:
        return []
    from order_manager import place_and_confirm
    place = place_fn or place_and_confirm
    held = {str(p.get("symbol")): int(float(p.get("quantity", 0) or 0)) for p in broker_positions or []}
    out = []
    for sym, rec in _active_adopted().items():
        if rec.get("status") == "uncertain":
            continue
        reason = orphan_exit_decision(rec)
        q = held.get(sym, 0)
        if not reason or q == 0:
            continue
        side = "sell_to_close" if q > 0 else "buy_to_close"
        fill = place(symbol=rec.get("underlying", ""), option_symbol=sym, side=side,
                     quantity=abs(q), order_type="market", strategy="orphan_dte_floor",
                     timeout=20.0)
        out.append({"symbol": sym, "reason": reason, "status": fill.status,
                    "filled": int(fill.filled_qty)})
        if fill.resolved and fill.filled_qty >= abs(q):
            px = fill.avg_fill_price if fill.price_source == "broker" and fill.avg_fill_price > 0 else None
            _close_adopted(rec, px, reason)
    return out


def _close_adopted(rec: dict, exit_price: float | None, reason: str) -> None:
    with file_lock(ORPHAN_BOOK):
        book = read_json(ORPHAN_BOOK, []) or []
        for r in book:
            if r.get("option_symbol") == rec.get("option_symbol") and r.get("status") not in ("closed", "gone_from_broker"):
                r["status"] = "closed"
                r["closed_at"] = now_est().isoformat(timespec="seconds")
                r["exit_price"] = exit_price
        atomic_write_json(ORPHAN_BOOK, book)
    try:
        from trade_journal import record_closed_trade
        entry = float(rec.get("entry_price", 0) or 0)
        qty = abs(int(rec.get("quantity", 0) or 0))
        known = exit_price is not None
        sign = 1 if rec.get("side") == "long" else -1
        record_closed_trade(
            option_symbol=rec.get("option_symbol", ""), underlying=rec.get("underlying", ""),
            entry_price=entry, exit_price=exit_price, quantity=qty,
            expiration=rec.get("expiration", ""), entry_time=rec.get("entry_time"),
            exit_reason=reason, setup_score=None,
            signals={"origin": "orphan_adoption", "side": rec.get("side")},
            strategy=rec.get("attributed_strategy") or "adopted",
            pnl_dollar=round(sign * (exit_price - entry) * qty * 100, 2) if known else None,
            pnl_pct=round(sign * (exit_price - entry) / entry * 100, 2) if known and entry else (0.0 if known else None),
            pnl_status="computed" if known else "unknown",
        )
    except Exception as e:
        log.warning("could not journal adopted close %s: %s", rec.get("option_symbol"), e)


# ─── Read-only report (CLI) ───────────────────────────────────────────────────

def report() -> list[dict]:
    """Print the current orphan set without writing or trading anything."""
    from tradier_client import get_open_positions
    orphans = find_orphans(get_open_positions())
    if not orphans:
        print("No orphaned broker positions — every position is in a local book.")
        return []
    print(f"{len(orphans)} orphaned broker position(s) — in NO local book, so "
          f"nothing is exit-managing them:\n")
    print(f"  {'SYMBOL':22} {'SIDE':6} {'QTY':>4} {'ENTRY':>9} {'DTE':>4}")
    for o in orphans:
        flag = ""
        if o["dte"] is not None and o["dte"] <= ORPHAN_MIN_DTE_EXIT:
            flag = "   <-- expiry risk"
        print(f"  {o['option_symbol']:22} {o['side']:6} {o['quantity']:4d} "
              f"{o['entry_price']:9.2f} {str(o['dte']):>4}{flag}")
    print(f"\nAuto-exit is {'ON' if ENABLE_ORPHAN_AUTO_EXIT else 'OFF'} "
          f"(ENABLE_ORPHAN_AUTO_EXIT). Run with --adopt to record them.")
    return orphans


if __name__ == "__main__":
    import sys
    if "--adopt" in sys.argv:
        from tradier_client import get_open_positions
        adopted = adopt_orphans(get_open_positions(strict=True))
        print(f"Adopted {len(adopted)} orphan(s) into {ORPHAN_BOOK}.")
    elif "--reconcile" in sys.argv:
        print(reconcile_cycle())
    else:
        report()
