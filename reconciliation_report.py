"""
reconciliation_report.py — how much of the account's equity change is
explained by recorded trades, and how much is not.

A DERIVED, READ-ONLY report. It never edits closed_trades.json,
equity_curve.json, drawdown_state.json or any position book, and it never
invents a transaction to make the numbers tie. What cannot be attributed is
reported as unattributed, with the reasons it may exist.

    equity change (first → last snapshot in the window)
  − recorded external cash flows (drawdown_state.json "cash_flows")
  − KNOWN realized P&L of journaled closes in the window
  = unattributed residual
      (open-position mark changes, closes journaled with unknown P&L,
       positions that were never journaled, fees, assignments/exercises,
       unrecorded deposits/withdrawals)

Outcome counts are split positive / negative / breakeven / unknown. Legacy
`closed_externally` records written before pnl_status existed were journaled
at a placeholder $0 and are counted as UNKNOWN here.

History limits (stated, not guessed around): Tradier's account-history
endpoint is "Only available for live accounts (sandbox history not
available)" (docs.tradier.com, Get Account History). The gain/loss endpoint
is batch-updated nightly and sparse in the sandbox. So fees, expirations,
assignments and cash movements before the bot recorded them cannot be
recovered from the broker for this account.

Usage:
    python reconciliation_report.py                 # whole equity curve
    python reconciliation_report.py --start 2026-05-27 --end 2026-09-22
    python reconciliation_report.py --out reports/  # also write .json + .md
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
from collections import defaultdict

from analytics_metrics import trade_outcome

INPUTS = {
    "equity_curve": "equity_curve.json",
    "closed_trades": "closed_trades.json",
    "drawdown_state": "drawdown_state.json",
    "adopted_positions": "adopted_positions.json",
}
REPORT_VERSION = "1"


def _read(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def _provenance(path: str) -> dict:
    if not os.path.exists(path):
        return {"path": path, "present": False}
    with open(path, "rb") as f:
        data = f.read()
    st = os.stat(path)
    return {"path": path, "present": True, "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "modified": datetime.datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds")}


def _day(ts: str | None) -> str:
    return str(ts or "")[:10]


def build_report(curve: list[dict], trades: list[dict], drawdown_state: dict,
                 adopted: list[dict], start: str | None = None, end: str | None = None) -> dict:
    pts = sorted((p for p in curve if float(p.get("equity") or 0) > 0),
                 key=lambda p: str(p.get("timestamp") or p.get("date")))
    if start:
        pts = [p for p in pts if _day(p.get("date") or p.get("timestamp")) >= start]
    if end:
        pts = [p for p in pts if _day(p.get("date") or p.get("timestamp")) <= end]
    if len(pts) < 2:
        return {"error": "fewer than two equity snapshots in the window"}
    first, last = pts[0], pts[-1]
    w_start, w_end = _day(first.get("date") or first.get("timestamp")), _day(last.get("date") or last.get("timestamp"))
    equity_change = round(float(last["equity"]) - float(first["equity"]), 2)

    flows = [cf for cf in (drawdown_state or {}).get("cash_flows", []) or []
             if w_start < str(cf.get("date", "")) <= w_end]
    net_flows = round(sum(float(cf.get("amount") or 0) for cf in flows), 2)

    in_window = [t for t in trades if w_start <= _day(t.get("exit_time")) <= w_end]
    outcomes = defaultdict(int)
    by_strategy: dict[str, dict] = defaultdict(lambda: {"known_pnl": 0.0, "trades": 0,
                                                        "positive": 0, "negative": 0,
                                                        "breakeven": 0, "unknown": 0})
    unknown_records = []
    known_pnl = 0.0
    for t in in_window:
        o = trade_outcome(t)
        outcomes[o] += 1
        s = by_strategy[t.get("strategy", "unknown")]
        s["trades"] += 1
        s[o] += 1
        if o == "unknown":
            unknown_records.append({k: t.get(k) for k in ("option_symbol", "strategy", "quantity",
                                                           "entry_price", "exit_reason", "exit_time",
                                                           "pnl_dollar", "pnl_status")})
        else:
            p = float(t["pnl_dollar"])
            known_pnl += p
            s["known_pnl"] = round(s["known_pnl"] + p, 2)
    known_pnl = round(known_pnl, 2)
    residual = round(equity_change - net_flows - known_pnl, 2)

    trades_outside = [t for t in trades if not (w_start <= _day(t.get("exit_time")) <= w_end)]
    gone_adopted = [a for a in adopted or [] if a.get("status") == "gone_from_broker"]
    active_adopted = [a for a in adopted or [] if a.get("status") not in
                      ("gone_from_broker", "closed", "claimed_by_book")]
    # Snapshots record the broker's own unrealized figure; the change between
    # the ends of the window is the only mark-to-market evidence available.
    unreal_first = first.get("unrealized_pnl")
    unreal_last = last.get("unrealized_pnl")
    unreal_change = (round(float(unreal_last) - float(unreal_first), 2)
                     if unreal_first is not None and unreal_last is not None else None)

    return {
        "window": {"start": w_start, "end": w_end, "snapshots": len(pts)},
        "equity": {"start": round(float(first["equity"]), 2), "end": round(float(last["equity"]), 2),
                   "change": equity_change},
        "cash_flows": {"recorded_net": net_flows, "records": flows,
                       "note": "only operator-recorded flows; none are detectable from sandbox history"},
        "attributed_realized_pnl": known_pnl,
        "unattributed_residual": residual,
        "unrealized_pnl_change_per_snapshots": unreal_change,
        "outcomes": {k: outcomes.get(k, 0) for k in ("positive", "negative", "breakeven", "unknown")},
        "by_strategy": {k: dict(v) for k, v in sorted(by_strategy.items())},
        "unknown_pnl_records": unknown_records,
        "journal_records_outside_window": len(trades_outside),
        "adopted_positions": {"active": len(active_adopted), "gone_from_broker": len(gone_adopted),
                              "active_cost_basis": round(sum(abs(float(a.get("cost_basis") or 0))
                                                             for a in active_adopted), 2)},
        "possible_residual_sources": [
            "closes journaled with UNKNOWN P&L (listed above) — their real results are in the residual",
            "positions opened but never journaled (e.g. residual legs of failed spreads that "
            "expired or were closed outside the bot before adoption)",
            "open-position mark-to-market change between the window's end snapshots",
            "commissions/fees (not reported per order by the order endpoints)",
            "exercise/assignment cash flows",
            "deposits/withdrawals not recorded with `risk_manager.py record-cash-flow`",
        ],
        "history_limits": [
            "Tradier account history is unavailable for sandbox accounts "
            "(docs: 'Only available for live accounts (sandbox history not available)').",
            "The residual therefore cannot be itemized from broker records for this account.",
        ],
    }


def to_markdown(r: dict) -> str:
    if "error" in r:
        return f"# Reconciliation report\n\n{r['error']}\n"
    o = r["outcomes"]
    lines = [
        "# Equity reconciliation (derived report)",
        "",
        f"Window: {r['window']['start']} → {r['window']['end']} ({r['window']['snapshots']} snapshots)",
        "",
        "| | $ |", "|---|---:|",
        f"| Equity change | {r['equity']['change']:,.2f} |",
        f"| Recorded cash flows | {r['cash_flows']['recorded_net']:,.2f} |",
        f"| Attributed realized P&L (known outcomes) | {r['attributed_realized_pnl']:,.2f} |",
        f"| **Unattributed residual** | **{r['unattributed_residual']:,.2f}** |",
        "",
        f"Outcomes: {o['positive']} positive, {o['negative']} negative, {o['breakeven']} breakeven, "
        f"**{o['unknown']} unknown**.",
        "",
        "## By strategy", "", "| strategy | trades | known P&L | + | − | 0 | unknown |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for k, v in r["by_strategy"].items():
        lines.append(f"| {k} | {v['trades']} | {v['known_pnl']:,.2f} | {v['positive']} | "
                     f"{v['negative']} | {v['breakeven']} | {v['unknown']} |")
    lines += ["", "## Possible sources of the residual", ""]
    lines += [f"- {s}" for s in r["possible_residual_sources"]]
    lines += ["", "## History limits", ""] + [f"- {s}" for s in r["history_limits"]]
    lines += ["", "## Inputs", ""]
    for name, p in r.get("provenance", {}).items():
        lines.append(f"- {name}: {p.get('path')} "
                     + (f"sha256 {p['sha256'][:16]}… ({p['bytes']} bytes, modified {p['modified']})"
                        if p.get("present") else "(absent)"))
    return "\n".join(lines) + "\n"


def run(start: str | None = None, end: str | None = None, base: str = ".") -> dict:
    paths = {k: os.path.join(base, v) for k, v in INPUTS.items()}
    r = build_report(_read(paths["equity_curve"], []), _read(paths["closed_trades"], []),
                     _read(paths["drawdown_state"], {}), _read(paths["adopted_positions"], []),
                     start, end)
    r["provenance"] = {k: _provenance(p) for k, p in paths.items()}
    r["generated_at"] = datetime.datetime.now().isoformat(timespec="seconds")
    r["report_version"] = REPORT_VERSION
    return r


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Derived equity reconciliation report (read-only)")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--base", default=".", help="directory holding the state files")
    ap.add_argument("--out", help="directory to write reconciliation_<end>.json/.md")
    a = ap.parse_args()
    rep = run(a.start, a.end, a.base)
    md = to_markdown(rep)
    print(md)
    if a.out:
        os.makedirs(a.out, exist_ok=True)
        stem = os.path.join(a.out, f"reconciliation_{rep.get('window', {}).get('end', 'na')}")
        with open(stem + ".json", "w", encoding="utf-8") as f:
            json.dump(rep, f, indent=2, default=str)
        with open(stem + ".md", "w", encoding="utf-8") as f:
            f.write(md)
