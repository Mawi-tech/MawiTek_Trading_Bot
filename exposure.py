"""
exposure.py — one strict, account-wide view of open risk.

WHY THIS EXISTS
---------------
Risk checks used to read each strategy's book leniently and count only what
those books contained. Four kinds of real exposure were invisible to them:

  * positions adopted by the orphan reconciler (adopted_positions.json)
  * half-built constructions — e.g. nine long puts left behind when the rest
    of a spread failed — which were never written to any book
  * orders in flight (submitted, not yet resolved)
  * broker positions no local file claims at all (manual trades, fills that
    completed while the bot was down)

and an unreadable book counted as zero, so a corrupt file loosened every cap.

This module lists ALL of it, with a worst-case loss for each item, and raises
ExposureUnavailable instead of guessing when an essential input can't be read.
Callers opening NEW risk must fail closed on that exception; exit management
never depends on it.

Worst-case loss
---------------
For any option structure the worst case is read off its expiry payoff, which
handles verticals, condors, straddles and lopsided residuals alike:

    payoff(S) = Σ signed_qty × intrinsic(leg, S) × 100
    worst     = max( -(min_S payoff + entry cash) ,        # loss vs. what was paid/received
                     mark value − min_S payoff )           # loss still possible from the last mark

A net short call position has no finite worst case (payoff → -∞ as S → ∞); it
is reported as UNDEFINED (worst_case=None). The entry-price term needs every
leg's fill price; a missing one makes the item UNCERTAIN.

The entry-based term is conservative for a position that has lost value and
understates one that has gained since its last recorded mark — the monitors
persist `last_mark` on positions for that reason.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from state_io import read_json, StateCorruption, file_lock, atomic_write_json

RESERVATIONS_FILE = "risk_reservations.json"
RESERVATION_TTL_SEC = 20 * 60


class ExposureUnavailable(RuntimeError):
    """An input needed to bound open risk could not be read."""


@dataclass
class ExposureItem:
    source: str               # book file / "adopted" / "pending_order" / "reservation" / "broker_unclaimed"
    strategy: str
    underlying: str
    symbols: list[str]
    management: str           # "managed" | "unmanaged" | "uncertain" | "in_flight"
    worst_case: float | None  # dollars; None = undefined (unbounded)
    detail: str = ""
    trade_type: str = "swing"


@dataclass
class ExposureSnapshot:
    items: list[ExposureItem] = field(default_factory=list)

    @property
    def undefined(self) -> list[ExposureItem]:
        """Known positions with no finite worst case (e.g. a net short call).
        Items whose worst case is merely UNKNOWN are reported as uncertain."""
        return [i for i in self.items if i.worst_case is None and i.management != "uncertain"]

    @property
    def uncertain(self) -> list[ExposureItem]:
        return [i for i in self.items if i.management == "uncertain"]

    @property
    def unmanaged(self) -> list[ExposureItem]:
        return [i for i in self.items if i.management == "unmanaged"]

    @property
    def total_worst_case(self) -> float:
        return round(sum(i.worst_case for i in self.items if i.worst_case is not None), 2)

    def underlyings(self) -> list[str]:
        return [i.underlying for i in self.items if i.underlying and i.source != "reservation"]

    def count(self, trade_type: str) -> int:
        return sum(1 for i in self.items
                   if i.trade_type == trade_type and i.source not in ("pending_order",))

    def worst_case_by_strategy(self) -> dict[str, float]:
        out: dict[str, float] = {}
        for i in self.items:
            if i.worst_case is not None:
                out[i.strategy] = round(out.get(i.strategy, 0.0) + i.worst_case, 2)
        return out


# ─── Structure math ───────────────────────────────────────────────────────────

def _intrinsic(opt_type: str, strike: float, s: float) -> float:
    return max(0.0, s - strike) if opt_type == "call" else max(0.0, strike - s)


def structure_worst_case(legs: list[dict]) -> tuple[float | None, bool]:
    """
    Worst-case loss (dollars) of a set of held option legs, and whether it is
    exact (every entry price known).

    legs: [{"type": "call"|"put", "strike": float, "qty": signed int (+long/-short),
            "entry_price": float|None, "last_mark": float|None}]

    * entry-based: -(min expiry payoff + cash received/paid at entry). Exact at
      entry — this is what sizes a new trade (credit spread: width − credit).
    * mark-based (when every leg has a last_mark): current mark value minus the
      min expiry payoff — the loss still possible FROM NOW, which exceeds the
      entry-based figure once a position has moved in the bot's favour.
    * inexact (a held leg's entry price unknown): falls back to the pure
      liability bound (-min payoff) and the mark-based figure.

    Returns (None, False) for an undefined (unbounded) structure.
    """
    legs = [l for l in legs if int(l.get("qty", 0) or 0) != 0]
    if not legs:
        return 0.0, True

    net_calls = sum(int(l["qty"]) for l in legs if l["type"] == "call")
    if net_calls < 0:
        return None, False          # net short calls: unbounded upside loss

    strikes = sorted({float(l["strike"]) for l in legs})
    cands = [0.0] + strikes + [max(strikes) * 10 + 1]

    def payoff(s: float) -> float:
        return sum(int(l["qty"]) * _intrinsic(l["type"], float(l["strike"]), s) * 100 for l in legs)

    min_payoff = min(payoff(s) for s in cands)

    mark_based = 0.0
    if all(l.get("last_mark") is not None for l in legs):
        mark_value = sum(int(l["qty"]) * float(l["last_mark"]) * 100 for l in legs)
        mark_based = max(0.0, mark_value - min_payoff)

    exact = all(l.get("entry_price") is not None for l in legs)
    if exact:
        entry_cash = sum(-int(l["qty"]) * float(l["entry_price"]) * 100 for l in legs)
        entry_based = max(0.0, -(min_payoff + entry_cash))
        return round(max(entry_based, mark_based), 2), True
    return round(max(max(0.0, -min_payoff), mark_based), 2), False


def _occ(symbol: str) -> dict | None:
    from orphan_reconciler import parse_occ
    return parse_occ(symbol)


def _trade_type(strategy: str, expiration: str | None) -> str:
    from risk_manager import classify_trade_type
    dte = None
    if expiration:
        from orphan_reconciler import dte_for
        dte = dte_for(expiration)
    return classify_trade_type(strategy, dte)


# ─── Book readers ─────────────────────────────────────────────────────────────

def _read_book(path: str, default):
    try:
        return read_json(path, default, strict=True)
    except StateCorruption as e:
        raise ExposureUnavailable(f"position book {path} is unreadable: {e}") from e


def _single_leg_item(source: str, strategy: str, rec: dict) -> ExposureItem:
    sym = str(rec.get("option_symbol") or "")
    parsed = _occ(sym) or {}
    qty = int(rec.get("quantity", 0) or 0)
    entry = rec.get("entry_price")
    worst, exact = structure_worst_case([{
        "type": rec.get("option_type") or parsed.get("option_type") or "call",
        "strike": float(rec.get("strike") or parsed.get("strike") or 0),
        "qty": qty,
        "entry_price": float(entry) if entry not in (None, "") else None,
        "last_mark": rec.get("last_mark"),
    }])
    und = str(rec.get("underlying") or parsed.get("underlying") or "").upper()
    return ExposureItem(
        source=source, strategy=strategy, underlying=und, symbols=[sym],
        management="managed" if exact else "uncertain", worst_case=worst,
        detail="" if exact else "entry price unknown",
        trade_type=_trade_type(strategy, rec.get("expiration") or parsed.get("expiration")),
    )


def iv_position_legs(rec: dict, *, assume_target: bool = False) -> list[dict]:
    """Held legs of an iv_rank book record as structure_worst_case input."""
    out = []
    for leg in rec.get("legs", []) or []:
        if assume_target:
            held = int(leg.get("target_qty", rec.get("target_quantity", rec.get("quantity", 0))) or 0)
        elif "filled_qty" in leg:
            held = int(leg.get("filled_qty", 0) or 0) - int(leg.get("closed_qty", 0) or 0)
        else:
            # Legacy record: every leg holds `quantity` unless recorded closed.
            closed = leg.get("symbol") in set(rec.get("closed_legs", []) or [])
            held = 0 if closed else int(rec.get("quantity", 0) or 0)
        sign = 1 if leg.get("side") == "long" else -1
        px = leg.get("entry_price")
        entry = float(px) if px not in (None, "") else None
        if entry is None and held <= 0:
            entry = 0.0          # nothing held → its price can't matter
        occ = _occ(leg.get("symbol", "")) or {}
        out.append({
            "type": leg.get("type") or occ.get("option_type", "call"),
            "strike": float(leg.get("strike") or occ.get("strike", 0)),
            "qty": sign * max(0, held),
            "entry_price": entry,
            "last_mark": leg.get("last_mark"),
        })
    return out


def _iv_item(rec: dict) -> ExposureItem:
    status = rec.get("status", "open")
    uncertain = status in ("opening", "uncertain")
    legs = iv_position_legs(rec, assume_target=uncertain)
    if uncertain:
        # Price the full intended construction at its planned prices: the
        # order may have filled completely.
        for l, leg in zip(legs, rec.get("legs", []) or []):
            if l["entry_price"] is None:
                l["entry_price"] = float(leg.get("plan_price") or 0)
    worst, exact = structure_worst_case(legs)
    if uncertain:
        mgmt, detail = "uncertain", f"construction status '{status}' — fills not confirmed"
    elif status == "incomplete":
        mgmt, detail = "managed", "incomplete construction (residual legs being unwound)"
    elif not exact:
        mgmt, detail = "uncertain", "a held leg has no confirmed entry price"
    else:
        mgmt, detail = "managed", ""
    return ExposureItem(
        source="iv_rank_positions.json", strategy="iv_rank",
        underlying=str(rec.get("ticker", "")).upper(),
        symbols=[l.get("symbol", "") for l in rec.get("legs", []) or []],
        management=mgmt, worst_case=worst, detail=detail,
        trade_type=_trade_type("iv_rank", rec.get("expiration")),
    )


def book_items() -> list[ExposureItem]:
    """Every position in every strategy book. Raises ExposureUnavailable."""
    from orphan_reconciler import BOOKS
    items: list[ExposureItem] = []
    for strategy, path, is_list in BOOKS:
        data = _read_book(path, [] if is_list else {})
        if strategy == "iv_rank":
            for rec in data if isinstance(data, list) else []:
                if isinstance(rec, dict):
                    items.append(_iv_item(rec))
            continue
        records = list(data.values()) if isinstance(data, dict) else (data if isinstance(data, list) else [])
        for rec in records:
            if isinstance(rec, dict):
                items.append(_single_leg_item(path, rec.get("strategy") or strategy, rec))
    return items


def adopted_items() -> list[ExposureItem]:
    from orphan_reconciler import ORPHAN_BOOK
    data = _read_book(ORPHAN_BOOK, [])
    items = []
    for rec in data if isinstance(data, list) else []:
        if not isinstance(rec, dict) or rec.get("status") in ("gone_from_broker", "closed",
                                                               "claimed_by_book"):
            continue
        qty = int(rec.get("quantity", 0) or 0)
        worst, _exact = structure_worst_case([{
            "type": rec.get("option_type", "call"), "strike": float(rec.get("strike", 0) or 0),
            "qty": qty, "entry_price": rec.get("entry_price"), "last_mark": rec.get("last_mark"),
        }])
        attributed = rec.get("attributed_strategy")
        items.append(ExposureItem(
            source="adopted", strategy=attributed or "adopted",
            underlying=str(rec.get("underlying", "")).upper(),
            symbols=[rec.get("option_symbol", "")],
            management="uncertain" if rec.get("status") == "uncertain" else "unmanaged",
            worst_case=worst,
            detail=("bot-origin residual (" + attributed + ")") if attributed else "origin unknown",
            trade_type=_trade_type("adopted", rec.get("expiration")),
        ))
    return items


def pending_items(skip_constructions: set[str]) -> list[ExposureItem]:
    """Opening orders still in flight. Closing orders add no new exposure."""
    import order_manager
    try:
        pending = order_manager.pending_snapshot()
    except StateCorruption as e:
        raise ExposureUnavailable(f"pending-order ledger unreadable: {e}") from e
    items = []
    for tag, meta in (pending or {}).items():
        if not isinstance(meta, dict):
            continue
        if meta.get("construction_id") in skip_constructions:
            continue          # the construction record in its book already counts it
        sides = [l.get("side", "") for l in meta.get("legs", [])] or [meta.get("side", "")]
        if not any(str(s).endswith("_to_open") for s in sides):
            continue
        wc = meta.get("worst_case_loss")
        items.append(ExposureItem(
            source="pending_order", strategy=meta.get("strategy", "unknown"),
            underlying=str(meta.get("symbol", "")).upper(),
            symbols=[meta.get("option_symbol", "")] if meta.get("option_symbol")
                    else [l.get("option_symbol", "") for l in meta.get("legs", [])],
            management="in_flight" if wc is not None else "uncertain",
            worst_case=float(wc) if wc is not None else None,
            detail=f"order {tag} in flight" + ("" if wc is not None else " with no recorded worst case"),
        ))
    return items


def reservation_items(now: float | None = None) -> list[ExposureItem]:
    now = now or time.time()
    data = read_json(RESERVATIONS_FILE, {})
    items = []
    for key, r in (data or {}).items() if isinstance(data, dict) else []:
        if not isinstance(r, dict) or now - float(r.get("ts", 0) or 0) > RESERVATION_TTL_SEC:
            continue
        items.append(ExposureItem(
            source="reservation", strategy=r.get("strategy", "unknown"),
            underlying=str(r.get("ticker", "")).upper(), symbols=[],
            management="in_flight", worst_case=float(r.get("worst_case", 0) or 0),
            detail=f"reserved {key}", trade_type=r.get("trade_type", "swing"),
        ))
    return items


def broker_unclaimed_items(broker_positions: list[dict], claimed: set[str]) -> list[ExposureItem]:
    """Broker positions that no book and no adoption record claims."""
    items = []
    for p in broker_positions or []:
        sym = str(p.get("symbol", "") or "")
        qty = float(p.get("quantity", 0) or 0)
        if not sym or qty == 0 or sym in claimed:
            continue
        parsed = _occ(sym)
        cost = abs(float(p.get("cost_basis", 0) or 0))
        if parsed:
            entry = cost / (abs(qty) * 100) if qty else None
            worst, _ = structure_worst_case([{
                "type": parsed["option_type"], "strike": parsed["strike"],
                "qty": int(qty), "entry_price": entry,
            }])
            und, exp = parsed["underlying"], parsed["expiration"]
        else:
            worst = cost if qty > 0 else None      # short stock: unbounded
            und, exp = sym, None
        items.append(ExposureItem(
            source="broker_unclaimed", strategy="unknown", underlying=und, symbols=[sym],
            management="unmanaged", worst_case=worst,
            detail="at the broker but in no local book (not yet adopted)",
            trade_type=_trade_type("unknown", exp),
        ))
    return items


def snapshot(broker_positions: list[dict] | None = None) -> ExposureSnapshot:
    """
    Everything the account is exposed to. Raises ExposureUnavailable when an
    essential input can't be read. Pass `broker_positions` (a strict broker
    read) to include positions no local file claims.
    """
    books = book_items()
    adopted = adopted_items()
    constructions = set()
    from orphan_reconciler import BOOKS
    for strategy, path, is_list in BOOKS:
        if strategy == "iv_rank":
            for rec in _read_book(path, []) or []:
                if isinstance(rec, dict) and rec.get("id"):
                    constructions.add(rec["id"])
    items = books + adopted + pending_items(constructions) + reservation_items()
    if broker_positions is not None:
        claimed = {s for i in books + adopted for s in i.symbols if s}
        items += broker_unclaimed_items(broker_positions, claimed)
    return ExposureSnapshot(items)


# ─── Reservations (cross-process) ─────────────────────────────────────────────

def add_reservation(key: str, strategy: str, ticker: str, worst_case: float,
                    trade_type: str = "swing") -> None:
    """Record reserved exposure. Prunes expired entries as it writes."""
    now = time.time()
    with file_lock(RESERVATIONS_FILE):
        data = read_json(RESERVATIONS_FILE, {})
        data = {k: v for k, v in (data.items() if isinstance(data, dict) else [])
                if isinstance(v, dict) and now - float(v.get("ts", 0) or 0) <= RESERVATION_TTL_SEC}
        data[key] = {"strategy": strategy, "ticker": ticker, "worst_case": round(float(worst_case), 2),
                     "trade_type": trade_type, "ts": now}
        atomic_write_json(RESERVATIONS_FILE, data)


def release_reservation(key: str) -> None:
    with file_lock(RESERVATIONS_FILE):
        data = read_json(RESERVATIONS_FILE, {})
        if isinstance(data, dict) and key in data:
            del data[key]
            atomic_write_json(RESERVATIONS_FILE, data)
