"""
backtest_schema.py — one trade schema, validation, and reproducible run
metadata for every backtest output.

WHY THIS EXISTS
---------------
* walk_forward.py reads `pnl_dollar` and `exit_time`; the PEAD backtest wrote
  `pnl` and `entry_date` and the IV backtest `pnl`/`exit_date`, so the
  walk-forward reader silently saw every trade as $0 with no timestamp.
* Two saved PEAD CSVs were byte-identical with nothing to say whether they
  came from the same configuration and data.
* Nothing recorded that the option prices were SYNTHETIC (Black-Scholes on
  historical volatility), so a profitable run could be read as evidence of an
  executable edge.

Every backtest output now carries a metadata block: run id, git commit and
dirty flag, command line, configuration (and its hash), data provenance
(including an explicit `option_pricing` label) and the validation result.
"""

from __future__ import annotations

import datetime
import hashlib
import json
import os
import platform
import subprocess
import sys
import uuid

TRADE_FIELDS = {
    "strategy": str, "ticker": str, "signal_time": str, "entry_time": str,
    "exit_time": str, "contracts": int, "pnl_dollar": (int, float),
    "gross_pnl": (int, float), "costs": (int, float), "exit_reason": str,
}

# Labels for how option prices were obtained. Anything other than
# "historical_option_quotes" is a MODEL, and results must say so.
OPTION_PRICING = {
    "synthetic_bs_hv": "Black-Scholes with the stock's historical volatility as IV; "
                       "no quotes, no skew, no IV term structure",
    "historical_option_quotes": "recorded option bid/ask history",
}


def validate_trades(trades: list[dict]) -> list[str]:
    """Schema and ordering errors (empty list = valid)."""
    errors = []
    for i, t in enumerate(trades):
        for k, typ in TRADE_FIELDS.items():
            if k not in t:
                errors.append(f"trade {i}: missing {k}")
            elif t[k] is not None and not isinstance(t[k], typ):
                errors.append(f"trade {i}: {k} has type {type(t[k]).__name__}")
        if all(k in t for k in ("signal_time", "entry_time", "exit_time")):
            if not (t["signal_time"] <= t["entry_time"] < t["exit_time"]):
                errors.append(f"trade {i}: times out of order "
                              f"({t['signal_time']} / {t['entry_time']} / {t['exit_time']})")
        if isinstance(t.get("contracts"), int) and t["contracts"] <= 0:
            errors.append(f"trade {i}: non-positive contracts")
    return errors


def normalize_legacy(t: dict) -> dict:
    """Map an old backtest row onto the schema's reader-facing fields
    (pnl → pnl_dollar, exit_date/entry_date → exit_time) without inventing
    anything: a row with no exit date gets no exit_time."""
    out = dict(t)
    if "pnl_dollar" not in out and "pnl" in out:
        out["pnl_dollar"] = out["pnl"]
    if "exit_time" not in out:
        if out.get("exit_date"):
            out["exit_time"] = str(out["exit_date"])
    return out


def _git(*args) -> str | None:
    try:
        return subprocess.check_output(["git", *args], cwd=os.path.dirname(os.path.abspath(__file__)),
                                       stderr=subprocess.DEVNULL, timeout=10).decode().strip()
    except Exception:
        return None


def run_metadata(strategy: str, config: dict, data: dict) -> dict:
    cfg_json = json.dumps(config, sort_keys=True, default=str)
    return {
        "run_id": uuid.uuid4().hex[:12],
        "strategy": strategy,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "git_commit": _git("rev-parse", "HEAD"),
        "git_dirty": bool(_git("status", "--porcelain")),
        "command": " ".join(sys.argv),
        "python": platform.python_version(),
        "config": config,
        "config_hash": hashlib.sha256(cfg_json.encode()).hexdigest()[:16],
        "data": data,
        "option_pricing_note": OPTION_PRICING.get(data.get("option_pricing", ""), "unspecified"),
        "evidence_warning": (None if data.get("option_pricing") == "historical_option_quotes" else
                             "Option prices are MODELLED. This run is not evidence of an "
                             "executable edge; see data.option_pricing."),
    }


def write_outputs(prefix: str, trades: list[dict], summary: dict, meta: dict,
                  out_dir: str = "backtest_runs") -> str:
    """Write <out_dir>/<prefix>_<config_hash>_<run_id>.json (trades + summary +
    metadata + validation). Returns the path."""
    errors = validate_trades(trades)
    meta = {**meta, "validation_errors": errors[:50], "valid": not errors}
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{prefix}_{meta['config_hash']}_{meta['run_id']}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"metadata": meta, "summary": summary, "trades": trades}, f, indent=2, default=str)
    return path
