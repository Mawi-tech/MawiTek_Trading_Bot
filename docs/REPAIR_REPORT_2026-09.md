# Repair report — execution, risk, accounting and backtest integrity (2026-09-23)

Scope: code changes only. No orders were placed, cancelled or closed; no bot process
was started or restarted; no credentials, account mode, strategy enablement, trading
records, equity history, drawdown state or position books were modified. Nothing was
committed or pushed.

**Passing tests do not mean the bot is profitable or ready for live trading.** No
strategy here has out-of-sample evidence from real option prices.

---

## 1. What was fixed and why

### 1.1 Incomplete spreads and partial fills (`iv_rank_bot.py`, `order_manager.py`, `tradier_client.py`)

| Audited failure | Fix |
|---|---|
| Legs sent as separate orders; a later leg could fail after earlier legs filled, and the function returned before recording anything (BLDR: 9 long puts, $2,880; WDC: 3 of 4 condor legs) | Entries are **one Tradier multileg order** (`class=multileg`, `type=credit/debit`, up to 4 legs, per the official Place Order schema). A **construction record is written to `iv_rank_positions.json` before any order leaves**, with per-leg `target_qty`, `filled_qty`, `entry_price`, `closed_qty`, `exit_price`, and updated after every fill. |
| Status inferred from order status | Fills come only from the broker's per-leg `exec_quantity`. A terminal order without leg detail is `resolved=False` (uncertain), never "no fill". A cancel that does not take is reported as still-working/uncertain. |
| Uneven fills vanished | Uneven results become `incomplete` and are managed by `INCOMPLETE_CONSTRUCTION_POLICY` (`"unwind"`: close the residual legs, shorts first; `"alert_only"` available). Residuals are counted in every risk check. |
| Timeouts/restarts | `uncertain`/`opening` records are resolved each monitor pass and at startup: by order id, else by the pre-persisted tag (no order with the tag → never reached the broker → void). A failed lookup leaves the record untouched. Legged-fallback legs record their tags before submission. |
| Exit marked a leg closed after any positive partial fill | `closed_qty` is incremented by the filled quantity only; the remainder is re-sent next pass. Exits are **sticky** (`status="closing"`, `exit_reason`). Broker positions and working orders are read strictly before sending; a leg with a working order is not re-sent (no duplicates); quantity missing at the broker is booked closed at an **unknown** price. |
| Risk sized on estimated completed-spread risk only | Sizing uses the construction's worst case at working prices plus estimated commissions (expiry-payoff analysis, `exposure.structure_worst_case`); straddles no longer force one contract; the per-trade loss cap applies to every structure. |
| Legacy records | `_normalize` upgrades old records (with `closed_legs`/`exit_prices`) without inventing data. |

`order_manager` also gained: strict tag lookup in recovery (a failed lookup no longer
clears an in-flight order), fill-price provenance (`price_source`), an order
**attribution registry** (`order_attribution.json`, 120-day retention) and optional
caller-supplied tags / deferred ledger release.

### 1.2 Orphan reconciliation (`orphan_reconciler.py`, all executors, `dashboard_state.py`)

* `reconcile_cycle()` runs at every strategy's startup and, throttled to once per 5
  minutes across processes (`maybe_reconcile`), from their monitor loops.
* Adopted records carry `attributed_strategy`/`construction_id` when the attribution
  registry shows the bot opened them; otherwise "origin unknown" — strategies are never
  invented.
* Ownership classes: `managed` / `adopted` / `unclaimed` / `uncertain`
  (`management_status`). The dashboard shows these instead of "Watching" (which was
  shown for positions no exit manager owned).
* Adopted records whose position left the broker are marked `gone_from_broker` and
  journaled once with **unknown P&L** (not $0); quantity changes mark them `uncertain`;
  records later claimed by a book retire as `claimed_by_book`; contracts with an order
  still in the pending ledger are not adopted.
* `orphan_exit_decision` now has an operational caller (`manage_adopted_exits`); it still
  places nothing unless `ENABLE_ORPHAN_AUTO_EXIT=true`.
* Adopted and unclaimed broker positions count toward position slots, duplicate and
  concentration checks and worst-case exposure; any **undefined-risk** (net short call /
  short stock) or **uncertain** exposure blocks new entries.

### 1.3 Exit timing and monitoring

* `market_calendar.py`: session bounds from Tradier `/markets/calendar`, with an NYSE
  rules fallback (holidays with observance, Good Friday, 13:00 early closes).
* HFT: all cutoffs are offsets from the **actual close** (entries 09:35–close−60m, flatten
  from close−45m — identical to 15:00/15:15 on normal days, 12:00/12:15 on half-days).
  `run_cycle()` checks the flatten branch before anything else; the old loop's "closed
  after 15:15" branch skipped it (the BUD overnight hold). Positions found outside the
  session are marked for immediate exit at the next open and alerted.
* `monitor_scheduler.MonitorScheduler`: exits run on their own clock (HFT/VWAP 15 s,
  PEAD/bounce/IV-rank/catalyst 60 s), ticked between scanned tickers and during sleeps —
  no longer behind a universe scan plus a 30-minute sleep.
* `single_leg_exec.py`: shared confirmed-fill exits for HFT/PEAD/bounce/VWAP — sticky
  `pending_exit`, strict broker verification before and after, no order while one is
  working, remaining quantity persisted, unknown prices journaled as unknown.
* Time and DTE rules are evaluated before any quote-dependent rule; an unparseable entry
  time is treated as expired. VWAP fade manages/flattens positions even while disabled.
* Legacy catalyst exits (`position_manager`) now use `place_and_confirm`, journal only the
  filled quantity at the broker's price, and no longer fall back to mid/entry prices.
  Exit decisions use the bid, and the expiry / post-earnings rules no longer wait for a
  quote (they were skipped whenever the quote was missing).
* Kill switch (`kill_switch.py`): sets the daily AND the persistent operator halt
  *before* flattening, closes short legs before longs, reads the broker strictly (a failed
  read is reported, not treated as "nothing to flatten"), reports partial fills as partial
  and re-reads the account to report exactly what is still open (exit code 2 if not flat).

### 1.4 Risk controls (`risk_manager.py`, `exposure.py`, `bot_control.py`)

* **Universal account halts**: the drawdown governor no longer exempts bounce (it now
  applies to every strategy; the bear-regime *size* throttle exemption remains, as a
  sizing rule).
* **Fail closed** for new risk when equity, broker positions, any position book, the
  pending-order ledger, the control file or the drawdown state can't be read. A corrupt
  `drawdown_state.json` is no longer read as `{}` and silently re-anchored. Regime,
  red-day, vega and IV-sizing inputs remain advisory and fail open (documented).
* **`authorize_entry()`** (final gate before every opening order): re-checks the halts,
  applies the per-trade worst-case cap to every structure including long premium, and
  requires *open worst case + this trade ≤ equity − HWM×(1−13%)*. That makes the 13%
  limit a bound on loss from open positions, not only an entry switch. It runs under a
  cross-process lock and records a reservation; pending orders carry their worst case.
* **HWM provenance / cash flows**: `hwm_source` is recorded; a missing state file
  anchors at the equity-curve peak (not current equity); deposits/withdrawals are
  recorded explicitly (`python risk_manager.py record-cash-flow --amount --date --note`)
  and adjust the effective HWM and weekly-loss window. Nothing resets history.
* Duplicate guard matches the parsed OCC underlying (no `BLD`/`BLDR` prefix collision).
* HFT/VWAP sizing now respects the pre-trade risk budget (drawdown/bear/red-day
  multipliers and allocation) as a ceiling.

### 1.5 Liquidity, freshness, volatility

* `data_quality.py`: quote timestamps (`bid_date`/`ask_date`/`trade_date`), feed
  provenance (`tradier_sandbox_delayed`, declared 15-min delay), freshness assessment.
  Entries require a timestamped, two-sided quote no older than the declared delay + 2
  min; exits are never blocked but are labelled. Records carry `provenance`.
* Revalidation immediately before submission: IV-rank re-quotes every leg and re-applies
  credit floors; single-leg entries re-quote the contract; HFT rejects signals older than
  two bars beyond the feed delay; PEAD revalidates live gap retention, setup age and
  extension (see §4).
* HFT entry spread gate is tied to the stop: crossing the spread (ask→bid, relative to
  the ask) may cost at most half the stop (10% with a 20% stop), replacing the 30%-of-mid
  gate under which a 1.15/0.85 quote was −26% at entry. Stops/TPs in HFT, PEAD, bounce
  and VWAP use the **bid**; IV-rank credit exits use short asks − long bids.
* IV rank: implied vol comes from the chain's greeks or a labelled Black-Scholes
  inversion of the ATM option's own quote — **never realized vol**. The traded metric is
  renamed `iv_vs_hv_range`; a **true IV rank** from same-source accumulated IV history is
  reported separately and is unavailable (None, with reason) until 200 readings over 300
  days exist. `iv_history.json` rows now carry `source`.

### 1.6 Accounting (`trade_journal.py`, `analytics_metrics.py`, `reconciliation_report.py`)

* Closes with an unconfirmed exit are journaled `pnl_status="unknown"`, P&L `None`.
* Outcomes are counted as positive / negative / breakeven / unknown; rates and
  expectancy use known outcomes (breakevens and unknowns were previously wins).
  Pre-existing `closed_externally` records are treated as unknown in derived metrics;
  the records themselves are untouched.
* `reconciliation_report.py` (read-only, with input hashes): equity change − recorded
  cash flows − known realized P&L = unattributed residual, by strategy, with outcome
  counts and the list of unknown-P&L records.

### 1.7 Backtests (`portfolio_sim.py`, `backtest_schema.py`, `backtest_pead.py`, `backtest_iv_rank.py`, `backtest_bounce.py`, `walk_forward.py`)

* Backtests now emit one-contract **candidates**; `portfolio_sim.simulate` takes them in
  time order against one account: realized-equity sizing at entry, no forced minimum
  contract, concurrency / one-per-ticker / exposure / cash limits, P&L only at exit,
  skipped-candidate reasons, concentration, cost sensitivity (0×–3×).
* Signal at close *t* → entry at open *t+1* (PEAD and IV-rank).
* IV-rank backtest uses the live thresholds, credit floor and **live exit rules** (was
  hold-to-expiry), and states the remaining mismatches (HV-rank proxy signal; bull-put +
  straddle only; synthetic prices).
* Common schema (`pnl_dollar`, `exit_time`, …) with validation; `walk_forward.prepare`
  normalizes legacy rows and reports unusable ones; `purged_split` gives a hold-out with
  purging/embargo for overlapping holds.
* Every run writes `backtest_runs/<strategy>_<confighash>_<runid>.json` with git commit,
  dirty flag, command, config, data provenance, `option_pricing="synthetic_bs_hv"` and an
  evidence warning.
* Bounce backtest: forced minimum contract removed; research flags exposed.

### 1.8 Strategy-specific

* Catalyst stays retired; VWAP fade stays disabled (`ENABLE_VWAP_FADE=False`,
  `PAUSED_STRATEGIES`).
* HFT confluence counts only indicators agreeing with the trade direction in both modes
  (the long-only mode let bullish VWAP/spike signals confirm a bearish ORB breakdown).
  A test that locked in the old behaviour was replaced.
* Bounce: documented that it flips a bearish *continuation* setup into long calls with no
  reversal confirmation; `RESEARCH_REQUIRE_REVERSAL_CONFIRMATION` /
  `RESEARCH_REQUIRE_UP_CLOSE` (off) and matching backtest flags added.
* No allocation or conviction-size increases were made.

### 1.9 Test isolation

The existing suite wrote to the production `logs/` directory and ran with most relative
state paths pointed at the repository. `tests/conftest.py` now runs every test in its own
temp directory, redirects logs/heartbeats/pending ledger/caches, blanks notifier secrets,
refuses non-loopback network and yfinance, and fails the session if any repository state
or log file changes (`tests/test_isolation.py` checks the guard).

---

## 2. Evidence

* Test suite: **817 passed, 3 failed** (`python -m pytest tests -q`). The 3 failures are
  caused by an uncommitted edit to `user_config.py` made during this session by someone
  other than this repair (standard tier `max_swing_positions` 8→15, `max_day_positions`
  5→10, file modified 07:21). With the committed values restored in memory, those tests
  pass (53/53). That edit was left untouched.
* New regression suites: `test_iv_constructions` (BLDR/WDC shapes, uneven fills, unwind,
  partial closes, duplicates, external closes, legacy records, restart recovery),
  `test_hft_timing` (post-15:15 flatten, half-day, sticky retries, overnight carry, slow
  scans, bid stops, spread gate, stale signals), `test_market_calendar`,
  `test_orphan_runtime`, `test_risk_fail_closed`, `test_data_provenance`,
  `test_reconciliation_report`, `test_backtest_portfolio`, `test_isolation`,
  `test_kill_switch`, `test_catalyst_exits`, `test_multileg_preview`.
* Derived reconciliation of the local records (read-only, output to a scratch dir):
  equity 98,699.65 → 60,647.98 (−38,051.67); known realized P&L −16,222.50;
  **unattributed −21,829.17**; outcomes 10 positive / 41 negative / 0 breakeven /
  7 unknown.
* Tradier documentation checked 2026-09-23: multileg request schema (docs.tradier.com
  Place Order reference); account history "Only available for live accounts (sandbox
  history not available)".

---

## 3. Remaining defects and unverifiable history

* **Sandbox multileg acceptance is unverified** (not documented; verifying needs a
  sandbox order or preview). A rejection is safe (zero fills, no exposure), but IV-rank
  would then open nothing. `USE_MULTILEG_ORDERS=False` restores tracked legging.
* The −$21,829.17 residual **cannot be itemized**: sandbox account history is
  unavailable, gain/loss is sparse, fees are not reported per order, and positions that
  expired or were closed outside the bot before adoption left no fill records.
* Worst-case exposure uses entry prices and the last recorded mark; a position that
  gained after its last mark is understated until the next monitor pass.
* Assignment/exercise, early-exercise and dividend effects are not modelled in
  exposure or backtests.
* `lifecycle_validator.py` and `sandbox_validator.py` (manual tools) were not reworked.
* The rule-based calendar does not know one-off closures; it is only a fallback.
* Order fees are estimated ($0.65/contract/side) in sizing; actual fees are unknown.

## 4. Strategy conclusions that still require research

* **No strategy has evidence of an executable edge.** All backtests price options
  synthetically (Black-Scholes on historical vol). Saved results (PEAD +158%, IV-rank
  +79%, bounce PF ~3, HFT) predate the portfolio simulator and must be re-run; their
  concentration and cost sensitivity must be reviewed.
* IV-rank: the live signal (implied vs realized range) is not what the backtest tests
  (realized vs realized). Iron condors (the preferred live structure) are not backtested.
  True IV rank has no history yet. Switching `IV_SIGNAL_MODE` is a research decision.
* PEAD: `MAX_EXTENSION_SINCE_SIGNAL = 0.25` is a new, unvalidated guard; next-open
  entry changes results relative to the saved runs.
* HFT: the stop-tied spread gate and the confluence-direction fix change the trade set;
  the 5-minute backtest must be re-run with executable-price exits. Trading on a
  15-minute-delayed feed is not production-quality evidence.
* Bounce: whether a continuation-flip has an edge, and whether reversal confirmation
  improves it, is untested out of sample.
* Any allocation or conviction-size increase needs held-out evidence first.

## 5. Deployment / restart checklist (for later approval — not performed)

1. Decide on the uncommitted `user_config.py` change (15/10 caps) — it raises position
   limits and breaks three tier-parity tests.
2. Review this diff; run `python -m pytest tests -q` — expect all green once item 1 is
   resolved.
3. Back up (copy, do not edit) all `*_positions.json`, `adopted_positions.json`,
   `closed_trades.json`, `equity_curve.json`, `drawdown_state.json`, `risk_state.json`,
   `pending_orders.json`, `control_state.json`.
4. Confirm `drawdown_state.json` provenance: it holds `hwm 94011.95 (2026-06-30)` while
   the equity curve peaked at 98,699.65; decide whether to leave it or re-anchor
   deliberately. If any deposits/withdrawals occurred, record them with
   `python risk_manager.py record-cash-flow`.
5. With the bot stopped, run read-only checks: `python orphan_reconciler.py` (report),
   `python reconciliation_report.py --out reports/`, `python order_manager.py pending`.
   Expect the eight August adopted records to be marked `gone_from_broker` (unknown P&L)
   on the first reconcile after restart.
6. Operator-verify multileg support with `python multileg_preview.py --symbol SPY
   --contact-broker` (Tradier `preview=true` validates without submitting — nothing is
   placed). If the preview is rejected, set `USE_MULTILEG_ORDERS=False` before relying on
   IV-rank entries.
7. Choose `INCOMPLETE_CONSTRUCTION_POLICY` (`unwind` default) and whether to enable
   `ENABLE_ORPHAN_AUTO_EXIT` (default off).
8. Expect **no new entries** at current equity: the account is ~35–38% below its peak,
   past the 13% drawdown halt, which now applies to every strategy. Exits and
   reconciliation continue.
9. Start the fleet only after 1–8; watch the first session's logs for
   `authorize_entry`, `data_quality`, `closing`, `incomplete`, and orphan messages.
10. Re-run backtests with the new simulator before any parameter or allocation change.
