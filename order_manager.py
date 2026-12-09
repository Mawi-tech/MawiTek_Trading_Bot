"""
order_manager.py — place orders and confirm they actually fill.

Why this exists
---------------
Before this module, every strategy placed an order and immediately recorded
the position at the *mid price*, assuming the fill happened at the price we
asked for. That is wrong in three ways:

  1. A limit order may not fill at all (or only partially).
  2. A market order fills at the actual NBBO, not the mid we computed.
  3. A rejected order would still get recorded as an open position.

`place_and_confirm()` places the order, then polls the broker until the order
reaches a terminal state (filled / partially_filled / rejected / canceled /
expired) or a timeout elapses. It returns the REAL fill price and the REAL
filled quantity, so position records reflect what actually happened.

Idempotency
-----------
Every order is placed with a unique client `tag`. The tag is recorded in a
local pending-orders ledger (pending_orders.json) BEFORE the network call.
If the bot crashes between submit and confirmation, `recover_pending_orders()`
on the next startup looks each tag up at the broker and resolves it, so we
never lose track of a fill or blindly re-submit.

Public API
----------
    place_and_confirm(...) -> FillResult
    place_multileg_and_confirm(...) -> MultilegResult   (one package order, per-leg fills)
    lookup_multileg(order_id, legs) -> MultilegResult | None
    recover_pending_orders() -> list[FillResult | MultilegResult]
    release_pending(tag)                  (after booking a fill placed with clear_pending=False)
    attribution_for(option_symbol)        (every order the bot sent for a contract)
    make_order_tag(strategy, symbol) -> str

Nothing here assumes an outcome: a canceled order can carry fills, and an
order whose final state can't be read is returned with resolved=False and
left in the ledger — never reported as "no fill".

FillResult fields
-----------------
    ok              bool   — order reached a usable terminal state with fills
    status          str    — final broker status
    filled_qty      int    — contracts actually filled
    avg_fill_price  float  — average fill price per share (×100 = per contract)
    order_id        str
    tag             str
    reason          str    — human-readable summary / error
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass, field

from logger import get_logger
from state_io import file_lock, atomic_write_json, read_json
from tradier_client import (
    place_option_order, place_multileg_order, get_order_status, find_orders_by_tag,
    cancel_order, BrokerReadError, MOCK_MODE,
)

log = get_logger("order_manager")

PENDING_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pending_orders.json")

# Order lifecycle
_TERMINAL_FILLED   = {"filled"}
_TERMINAL_PARTIAL  = {"partially_filled"}
_TERMINAL_DEAD     = {"rejected", "canceled", "cancelled", "expired", "error"}
_WORKING           = {"open", "pending", "submitted", "accepted", "calculated", "queued"}

# Poll config
POLL_INTERVAL_SECONDS = 2.0
DEFAULT_TIMEOUT_SECONDS = 30.0


@dataclass
class FillResult:
    ok: bool
    status: str
    filled_qty: int
    avg_fill_price: float
    order_id: str
    tag: str
    reason: str
    # Where avg_fill_price came from: "broker" (reported by the broker),
    # "fallback_estimate" (broker omitted it; caller's estimate substituted) or
    # "missing". Accounting must not present a fallback as a confirmed fill.
    price_source: str = "broker"
    # False when the order's final state could not be confirmed — filled_qty is
    # then NOT known to be zero, and the caller must treat the exposure as
    # uncertain rather than absent.
    resolved: bool = True
    meta: dict | None = None

    @property
    def partially_filled(self) -> bool:
        return self.status in _TERMINAL_PARTIAL


# ─── Pending-order ledger (atomic) ────────────────────────────────────────────

def _load_pending() -> dict:
    # strict: this ledger is the only record of orders that were submitted but
    # not yet confirmed. Reading a corrupt one as {} would tell recovery there
    # is nothing in flight, orphaning a real fill at the broker with no local
    # position and no exit management.
    data = read_json(PENDING_FILE, {}, strict=True)
    return data if isinstance(data, dict) else {}


def _save_pending(pending: dict) -> None:
    try:
        atomic_write_json(PENDING_FILE, pending)
    except Exception as e:
        log.warning("Could not persist pending orders: %s", e)


def _record_pending(tag: str, meta: dict) -> None:
    # Locked RMW — all three strategy processes share this ledger.
    with file_lock(PENDING_FILE):
        pending = _load_pending()
        pending[tag] = {**meta, "recorded_at": time.time()}
        _save_pending(pending)


def _clear_pending(tag: str) -> None:
    with file_lock(PENDING_FILE):
        pending = _load_pending()
        if tag in pending:
            del pending[tag]
            _save_pending(pending)


def make_order_tag(strategy: str, symbol: str) -> str:
    """Build a unique, broker-safe client tag for an order."""
    short = "".join(c for c in f"{strategy}{symbol}" if c.isalnum())[:24]
    return f"{short}-{uuid.uuid4().hex[:8]}"


# ─── Order attribution registry (durable ownership evidence) ─────────────────
# The pending ledger forgets an order the moment it resolves. The orphan
# reconciler later needs to know whether a position it finds at the broker was
# opened by THIS bot (and by which strategy) or by hand — without that, a
# residual leg from a failed spread looks exactly like a manual trade. Every
# order the bot sends is recorded here before the network call and kept for
# ATTRIBUTION_RETENTION_DAYS.

ATTRIBUTION_FILE = "order_attribution.json"
ATTRIBUTION_RETENTION_DAYS = 120


def _record_attribution(option_symbols: list[str], meta: dict) -> None:
    try:
        cutoff = time.time() - ATTRIBUTION_RETENTION_DAYS * 86400
        with file_lock(ATTRIBUTION_FILE):
            book = read_json(ATTRIBUTION_FILE, {})
            if not isinstance(book, dict):
                book = {}
            for sym in option_symbols:
                rows = [r for r in book.get(sym, []) if isinstance(r, dict)
                        and float(r.get("ts", 0) or 0) >= cutoff]
                rows.append({**meta, "ts": time.time()})
                book[sym] = rows[-20:]
            atomic_write_json(ATTRIBUTION_FILE, book)
    except Exception as e:   # attribution is evidence, never a reason to block an order
        log.warning("Could not record order attribution for %s: %s", option_symbols, e)


def attribution_for(option_symbol: str) -> list[dict]:
    """Every recorded order the bot sent for this contract (oldest first)."""
    data = read_json(ATTRIBUTION_FILE, {})
    rows = data.get(option_symbol, []) if isinstance(data, dict) else []
    return [r for r in rows if isinstance(r, dict)]


# ─── Core: place + confirm ────────────────────────────────────────────────────

def _interpret(order: dict, tag: str, order_id: str) -> FillResult | None:
    """
    Turn a broker order dict into a FillResult if it's terminal, else None
    (meaning: keep polling).
    """
    status = str(order.get("status", "")).lower()

    filled_qty = int(float(order.get("exec_quantity", 0) or 0))
    avg_price  = float(order.get("avg_fill_price", 0) or 0)
    price_source = "broker" if avg_price > 0 else "missing"

    if status in _TERMINAL_FILLED:
        return FillResult(True, status, filled_qty, avg_price, order_id, tag,
                          f"filled {filled_qty} @ ${avg_price:.2f}", price_source)

    if status in _TERMINAL_PARTIAL:
        # Partial is terminal only if the order is no longer working. Tradier
        # reports partially_filled while still open; treat as non-terminal
        # unless remaining_quantity is 0.
        remaining = float(order.get("remaining_quantity", 0) or 0)
        if remaining <= 0:
            return FillResult(filled_qty > 0, status, filled_qty, avg_price,
                              order_id, tag, f"partial fill {filled_qty} @ ${avg_price:.2f}",
                              price_source)
        return None  # still working

    if status in _TERMINAL_DEAD:
        # Canceled/expired/rejected. If some contracts filled before the order
        # died (partial fill that then got canceled), those are genuinely ours
        # — surface them as a fill so the caller records the position rather
        # than ignoring a real fill.
        if filled_qty > 0:
            return FillResult(True, "partially_filled", filled_qty, avg_price, order_id, tag,
                              f"{status} after partial fill of {filled_qty} @ ${avg_price:.2f}",
                              price_source)
        return FillResult(False, status, 0, avg_price, order_id, tag,
                          f"order {status}: {order.get('reason_description', 'no reason given')}",
                          price_source)

    # Working states → keep polling
    return None


def _apply_fallback(result: FillResult, fallback_price: float | None) -> FillResult:
    if result.ok and result.avg_fill_price <= 0 and fallback_price:
        result.avg_fill_price = fallback_price
        result.price_source = "fallback_estimate"
        result.reason += f" (broker gave no price; estimate ${fallback_price:.2f} used)"
    return result


def place_and_confirm(
    symbol: str,
    option_symbol: str,
    side: str,
    quantity: int,
    order_type: str = "market",
    price: float | None = None,
    duration: str = "day",
    strategy: str = "unknown",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    fallback_price: float | None = None,
    meta: dict | None = None,
    clear_pending: bool = True,
    tag: str | None = None,
) -> FillResult:
    """
    Place an order and poll until it reaches a terminal state or `timeout`.

    `fallback_price` is used as avg_fill_price only if the broker reports a
    fill but returns no price; the result then carries
    price_source="fallback_estimate" so accounting can tell it apart.

    `meta` is stored in the pending ledger with the order (e.g. the reserved
    worst-case loss of an opening order, or the construction it belongs to), so
    exposure checks and crash recovery can see what the order was for.

    clear_pending=False leaves the ledger entry in place after a fill; the
    caller removes it with release_pending(tag) once the position is recorded
    in its book. That closes the window in which a filled opening order is in
    neither the ledger nor a book and so invisible to exposure checks.

    In MOCK_MODE returns a simulated successful fill at `price`/`fallback_price`
    so the rest of the pipeline can be exercised without a broker.

    `tag` may be supplied by a caller that persisted it before calling (so a
    crash mid-submit leaves a record recovery can look up by tag).
    """
    tag = tag or make_order_tag(strategy, symbol)
    meta = dict(meta or {})

    if MOCK_MODE:
        px = price or fallback_price or 0.0
        log.info("[MOCK] simulated fill %s %dx %s @ $%.2f", side, quantity, option_symbol, px)
        return FillResult(True, "filled", quantity, px, "MOCK", tag, "mock fill",
                          "broker" if px else "missing", True, meta)

    # Record intent BEFORE the network call so a crash is recoverable.
    record = {
        "symbol": symbol, "option_symbol": option_symbol, "side": side,
        "quantity": quantity, "strategy": strategy, "order_type": order_type,
        "limit_price": price, **meta,
    }
    _record_pending(tag, record)
    _record_attribution([option_symbol], {"strategy": strategy, "tag": tag, "side": side,
                                          "quantity": quantity,
                                          "construction_id": meta.get("construction_id")})

    order = place_option_order(
        symbol=symbol, option_symbol=option_symbol, side=side,
        quantity=quantity, order_type=order_type, price=price,
        duration=duration, tag=tag,
    )

    if order.get("status") == "error":
        _clear_pending(tag)
        return FillResult(False, "error", 0, 0.0, "", tag,
                          f"submit failed: {order.get('error')}", "missing", True, meta)

    order_id = str(order.get("id", ""))
    _annotate_pending(tag, {"order_id": order_id})

    def _done(result: FillResult) -> FillResult:
        result.meta = meta
        if clear_pending or not (result.ok and result.filled_qty > 0):
            _clear_pending(tag)
        return result

    # Poll loop
    deadline = time.time() + timeout
    last_status = str(order.get("status", "pending"))
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL_SECONDS)
        cur = get_order_status(order_id)
        if cur.get("status") == "error":
            continue  # transient — keep trying until deadline
        last_status = str(cur.get("status", last_status))
        result = _interpret(cur, tag, order_id)
        if result is not None:
            _apply_fallback(result, fallback_price)
            log.info("Order %s resolved: %s", order_id, result.reason)
            return _done(result)

    # Timed out while still working. Cancel the unfilled order so it can't fill
    # minutes later as an unmanaged surprise position, then resolve its TRUE
    # final state — the cancel may have raced a fill, or it may have partially
    # filled before we cancelled.
    log.warning("Order %s still '%s' after %.0fs — cancelling unfilled remainder",
                order_id, last_status, timeout)
    try:
        cancel_order(order_id)
    except Exception as e:
        log.warning("Could not cancel timed-out order %s: %s", order_id, e)

    final = get_order_status(order_id)
    if final.get("status") != "error":
        result = _interpret(final, tag, order_id)
        if result is not None:
            _apply_fallback(result, fallback_price)
            if result.ok and result.filled_qty > 0:
                log.info("Order %s resolved after cancel: %s", order_id, result.reason)
            return _done(result)
        # Still reported as working after our cancel: the cancel did not take.
        # Its fills so far are real; the rest may still fill.
        partial = int(float(final.get("exec_quantity", 0) or 0))
        log.warning("Order %s still working after cancel (filled so far: %d) — "
                    "left in pending ledger; exposure is UNCERTAIN", order_id, partial)
        return FillResult(False, str(final.get("status", last_status)), partial,
                          float(final.get("avg_fill_price", 0) or 0), order_id, tag,
                          "cancel did not take; order may still fill", "broker", False, meta)

    # Couldn't confirm the outcome (status fetch failed). Leave it in the ledger
    # so recovery reconciles it; do NOT assume zero fills.
    log.warning("Order %s outcome unresolved after timeout — left in pending ledger for recovery", order_id)
    return FillResult(False, last_status or "timeout", 0, 0.0, order_id, tag,
                      f"timed out after {timeout:.0f}s; outcome unresolved", "missing", False, meta)


def release_pending(tag: str) -> None:
    """Drop a ledger entry kept by clear_pending=False once its fill is booked."""
    _clear_pending(tag)


def _annotate_pending(tag: str, fields: dict) -> None:
    try:
        with file_lock(PENDING_FILE):
            pending = _load_pending()
            if tag in pending:
                pending[tag].update(fields)
                _save_pending(pending)
    except Exception as e:
        log.warning("Could not annotate pending order %s: %s", tag, e)


# ─── Multileg orders ──────────────────────────────────────────────────────────

@dataclass
class LegFill:
    option_symbol: str
    side: str
    requested_qty: int
    filled_qty: int
    avg_fill_price: float | None      # None = broker did not report one


@dataclass
class MultilegResult:
    """
    Outcome of one multileg order, per leg.

    resolved=False means the final state could not be confirmed: leg fills are
    what was last observed, NOT known final values. Callers must treat that as
    uncertain exposure and reconcile against broker positions — never as "no
    fill".
    """
    status: str
    order_id: str
    tag: str
    reason: str
    legs: list[LegFill] = field(default_factory=list)
    resolved: bool = True
    meta: dict | None = None

    @property
    def any_fill(self) -> bool:
        return any(l.filled_qty > 0 for l in self.legs)

    @property
    def complete(self) -> bool:
        return self.resolved and all(l.filled_qty >= l.requested_qty for l in self.legs)

    @property
    def balanced_qty(self) -> int | None:
        """Common filled quantity when every leg filled the same amount."""
        qs = {l.filled_qty for l in self.legs}
        return qs.pop() if len(qs) == 1 else None


def _leg_list(order: dict) -> list[dict]:
    legs = order.get("leg")
    if isinstance(legs, dict):
        legs = [legs]
    return [l for l in (legs or []) if isinstance(l, dict)]


def _interpret_multileg(order: dict, requested: list[dict], tag: str,
                        order_id: str) -> MultilegResult | None:
    """
    MultilegResult if the order is terminal, None to keep polling.

    Per-leg quantities come ONLY from the broker's `leg` array. A terminal
    order without leg detail is returned unresolved unless it was rejected
    (a rejected order never worked, so nothing can have filled).
    """
    status = str(order.get("status", "")).lower()
    remaining = float(order.get("remaining_quantity", 0) or 0)
    terminal = (status in _TERMINAL_FILLED or status in _TERMINAL_DEAD
                or (status in _TERMINAL_PARTIAL and remaining <= 0))
    if not terminal:
        return None

    broker_legs = {str(l.get("option_symbol")): l for l in _leg_list(order)}
    legs: list[LegFill] = []
    have_detail = bool(broker_legs)
    for req in requested:
        b = broker_legs.get(str(req["option_symbol"]))
        if b is None:
            have_detail = False
            legs.append(LegFill(req["option_symbol"], req["side"], int(req["quantity"]), 0, None))
            continue
        filled = int(float(b.get("exec_quantity", 0) or 0))
        px = float(b.get("avg_fill_price", 0) or 0)
        legs.append(LegFill(req["option_symbol"], req["side"], int(req["quantity"]),
                            filled, px if px > 0 else None))

    if not have_detail:
        if status == "rejected":
            return MultilegResult(status, order_id, tag,
                                  f"rejected: {order.get('reason_description', 'no reason given')}",
                                  legs, resolved=True)
        return MultilegResult(status, order_id, tag,
                              f"{status} but broker gave no per-leg fill detail — exposure uncertain",
                              legs, resolved=False)

    filled_desc = ", ".join(f"{l.option_symbol} {l.filled_qty}/{l.requested_qty}" for l in legs)
    return MultilegResult(status, order_id, tag, f"{status}: {filled_desc}", legs, resolved=True)


def place_multileg_and_confirm(
    symbol: str,
    legs: list[dict],
    order_type: str,
    price: float | None = None,
    duration: str = "day",
    strategy: str = "unknown",
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    meta: dict | None = None,
    clear_pending: bool = True,
    tag: str | None = None,
) -> MultilegResult:
    """
    Submit ONE multileg order and poll it to a terminal state.

    `legs` = [{"option_symbol", "side", "quantity", "price_hint"?}]. price_hint
    is only used by MOCK_MODE to simulate fills.

    Unlike legging in with separate orders, the broker works the whole package,
    so the usual outcomes are all-filled or nothing-filled. Partial package
    fills and (rarely) uneven leg fills are still possible and are reported per
    leg; the caller decides what an uneven result means for its position.
    """
    tag = tag or make_order_tag(strategy, symbol)
    meta = dict(meta or {})
    requested = [{"option_symbol": l["option_symbol"], "side": l["side"],
                  "quantity": int(l["quantity"])} for l in legs]

    if MOCK_MODE:
        fills = [LegFill(l["option_symbol"], l["side"], int(l["quantity"]), int(l["quantity"]),
                         float(l.get("price_hint") or 0) or None) for l in legs]
        log.info("[MOCK] simulated multileg fill %s %s", symbol, [l.option_symbol for l in fills])
        return MultilegResult("filled", "MOCK", tag, "mock fill", fills, True, meta)

    _record_pending(tag, {"symbol": symbol, "multileg": True, "legs": requested,
                          "strategy": strategy, "order_type": order_type,
                          "limit_price": price, **meta})
    _record_attribution([l["option_symbol"] for l in requested],
                        {"strategy": strategy, "tag": tag, "multileg": True,
                         "construction_id": meta.get("construction_id")})

    order = place_multileg_order(symbol, requested, order_type=order_type,
                                 price=price, duration=duration, tag=tag)
    if order.get("status") == "error":
        _clear_pending(tag)
        return MultilegResult("error", "", tag, f"submit failed: {order.get('error')}",
                              [LegFill(r["option_symbol"], r["side"], r["quantity"], 0, None)
                               for r in requested], True, meta)

    order_id = str(order.get("id", ""))
    _annotate_pending(tag, {"order_id": order_id})

    def _done(res: MultilegResult) -> MultilegResult:
        res.meta = meta
        if res.resolved and (clear_pending or not res.any_fill):
            _clear_pending(tag)
        return res

    deadline = time.time() + timeout
    last = order
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL_SECONDS)
        cur = get_order_status(order_id)
        if cur.get("status") == "error":
            continue
        last = cur
        res = _interpret_multileg(cur, requested, tag, order_id)
        if res is not None:
            log.info("Multileg order %s resolved: %s", order_id, res.reason)
            return _done(res)

    log.warning("Multileg order %s still '%s' after %.0fs — cancelling",
                order_id, last.get("status"), timeout)
    try:
        cancel_order(order_id)
    except Exception as e:
        log.warning("Could not cancel timed-out multileg order %s: %s", order_id, e)

    final = get_order_status(order_id)
    if final.get("status") != "error":
        res = _interpret_multileg(final, requested, tag, order_id)
        if res is not None:
            return _done(res)
        last = final

    # Unresolved: report what was last seen, flagged uncertain; ledger kept.
    seen = {str(l.get("option_symbol")): l for l in _leg_list(last)}
    legs_seen = [LegFill(r["option_symbol"], r["side"], r["quantity"],
                         int(float((seen.get(r["option_symbol"]) or {}).get("exec_quantity", 0) or 0)),
                         None) for r in requested]
    log.warning("Multileg order %s outcome unresolved — left in pending ledger", order_id)
    return MultilegResult(str(last.get("status", "timeout")), order_id, tag,
                          "outcome unresolved after timeout/cancel", legs_seen, False, meta)


def lookup_multileg(order_id: str, requested: list[dict], tag: str = "") -> MultilegResult | None:
    """Re-read a multileg order by id (restart recovery). None if unreadable."""
    if MOCK_MODE or not order_id:
        return None
    cur = get_order_status(order_id)
    if cur.get("status") == "error":
        return None
    res = _interpret_multileg(cur, requested, tag, order_id)
    if res is None:   # still working
        seen = {str(l.get("option_symbol")): l for l in _leg_list(cur)}
        return MultilegResult(str(cur.get("status", "open")), order_id, tag, "still working",
                              [LegFill(r["option_symbol"], r["side"], int(r["quantity"]),
                                       int(float((seen.get(r["option_symbol"]) or {}).get("exec_quantity", 0) or 0)),
                                       None) for r in requested], False)
    return res


# ─── Crash recovery ───────────────────────────────────────────────────────────

def pending_snapshot() -> dict:
    """Strict read of the ledger for exposure checks (raises StateCorruption)."""
    return _load_pending()


def recover_pending_orders() -> list:
    """
    Called at startup. For each tag in the pending ledger, look it up at the
    broker and resolve its true outcome. Clears resolved entries.

    A failed lookup is NOT "order never placed": the entry stays in the ledger
    and is retried next time, because dropping it could orphan a real fill.

    Returns FillResult / MultilegResult objects (with .meta = the ledger
    record) so the caller can re-book fills that completed while the bot was
    down.
    """
    pending = _load_pending()
    if not pending:
        return []

    log.info("Recovering %d pending order(s) from previous session", len(pending))
    resolved: list = []

    for tag, meta in list(pending.items()):
        try:
            orders = find_orders_by_tag(tag, strict=True)
        except BrokerReadError as e:
            log.warning("Pending tag %s: broker lookup failed (%s) — keeping it for the next attempt",
                        tag, e)
            continue
        if not orders:
            # The lookup succeeded and no order carries this tag, so the submit
            # never reached the broker.
            log.info("Pending tag %s not found at broker — order never placed, clearing", tag)
            _clear_pending(tag)
            continue

        order = orders[0]
        order_id = str(order.get("id", ""))
        if meta.get("multileg"):
            result = _interpret_multileg(order, meta.get("legs", []), tag, order_id)
            if result is None or not result.resolved:
                log.info("Pending multileg tag %s not final at broker (status=%s)",
                         tag, order.get("status"))
                continue
            result.meta = meta
            if result.any_fill:
                _alert_recovered(meta, f"multileg {result.reason}")
            resolved.append(result)
            _clear_pending(tag)
            continue

        result = _interpret(order, tag, order_id)
        if result is None:
            # Still working — leave it; we'll catch it next startup or it'll
            # expire. Don't clear.
            log.info("Pending tag %s still working at broker (status=%s)", tag, order.get("status"))
            continue
        result.meta = meta

        if result.ok and result.filled_qty > 0:
            _alert_recovered(meta, f"{meta.get('side')} {result.filled_qty}x "
                                   f"{meta.get('option_symbol', '?')} @ ${result.avg_fill_price:.2f}")
        else:
            log.info("Recovered tag %s: %s", tag, result.reason)
        resolved.append(result)
        _clear_pending(tag)

    return resolved


def _alert_recovered(meta: dict, desc: str) -> None:
    # A fill completed while we were down. The position may not be in the
    # local book (so not exit-managed). Warn loudly; the orphan reconciler
    # will adopt it with this order's strategy attribution.
    log.warning("RECOVERED FILL while bot was down (%s): %s — the orphan reconciler "
                "will adopt it if no book holds it", meta.get("strategy"), desc)
    try:
        from event_notifier import _dispatch
        _dispatch(
            subject="Order filled while bot was offline",
            lines=[f"{desc} ({meta.get('strategy')})",
                   "This filled during downtime — confirm it's tracked and has exit management."],
            severity="warning",
        )
    except Exception:
        pass


# ─── CLI ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Order manager utilities.")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("pending", help="Show the pending-orders ledger")
    sub.add_parser("recover", help="Resolve pending orders against the broker")
    args = parser.parse_args()

    if args.cmd == "pending":
        p = _load_pending()
        if not p:
            print("No pending orders.")
        else:
            for tag, meta in p.items():
                print(f"  {tag}: {meta.get('side')} {meta.get('quantity')}x "
                      f"{meta.get('option_symbol')} ({meta.get('strategy')})")
    elif args.cmd == "recover":
        results = recover_pending_orders()
        if not results:
            print("Nothing to recover.")
        for r in results:
            print(f"  {r.tag}: {r.status} — {r.reason}")
    else:
        parser.print_help()
