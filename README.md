# MawiTek Trading Bot

**Multi-process Python application for broker API integration, stateful automation, and fault-tolerant order processing**

[![Tests](https://github.com/Mawi-tech/MawiTek_Trading_Bot/actions/workflows/tests.yml/badge.svg?branch=main)](https://github.com/Mawi-tech/MawiTek_Trading_Bot/actions/workflows/tests.yml)
![Python](https://img.shields.io/badge/Python-3.10%20%7C%203.11%20%7C%203.12-3776AB?logo=python&logoColor=white)
[![License: MIT](https://img.shields.io/badge/License-MIT-green)](LICENSE)

MawiTek Trading Bot is an independent software engineering project that explores the challenges of integrating external APIs, coordinating concurrent processes, persisting shared state, reconciling asynchronous order events, and presenting operational information through a browser dashboard.

The trading domain provides a demanding environment for testing software behavior when network requests fail, processes restart, or multiple workers access shared resources.

> **Scope:** Personal and educational project, not investment advice or a recommendation to trade. Automated tests verify specified software behaviors, not profitability or readiness for live-money operation. Broker-connected functionality can place orders; use the offline test suite for evaluation.

## Engineering at a glance

| Area | Implementation |
| --- | --- |
| Backend | Python, modular execution engines and shared services |
| Integration | Tradier REST API wrapper, market-data adapters and notifications |
| Concurrency | Independent subprocesses, file locking and heartbeat monitoring |
| Persistence | Atomic JSON writes, order ledger, reconciliation and trade journal |
| Frontend | Vanilla JavaScript dashboard, Chart.js and a dedicated HTTP server |
| Quality | pytest, isolated test state, guarded network access and GitHub Actions |
| Operations | Supervisor, operational records, VPS/systemd deployment documentation |

**843 automated tests passed on each of Python 3.10, 3.11 and 3.12** in the [December 9, 2026 CI run](https://github.com/Mawi-tech/MawiTek_Trading_Bot/actions/runs/48326307577), at [commit 0e36b05](https://github.com/Mawi-tech/MawiTek_Trading_Bot/commit/0e36b055188b8a00abe5d13791956c163e79be12). This is a dated result, not a live counter or coverage percentage.

## Architecture

```mermaid
flowchart TD
    Supervisor["Process supervisor / watchdog"] --> Workers["Independent execution engines"]
    Workers --> Risk["Shared risk checks"]
    Risk --> Orders["Order management and reconciliation"]
    Orders --> Broker["Tradier REST API"]
    Workers --> State["Atomic shared state / file locks"]
    Orders --> State
    Workers --> Heartbeats["Heartbeat files"]
    Heartbeats --> Supervisor
    State --> DashboardState["Dashboard state assembler"]
    DashboardState --> Web["HTTP server / JavaScript dashboard"]
```

This is a simplified view of the main execution and monitoring relationships.

| Component | Representative files |
| --- | --- |
| Process orchestration | [start_all.py](start_all.py), [heartbeat.py](heartbeat.py) |
| Broker and execution | [tradier_client.py](tradier_client.py), [order_manager.py](order_manager.py) |
| State and recovery | [state_io.py](state_io.py), [orphan_reconciler.py](orphan_reconciler.py), [reconciliation_report.py](reconciliation_report.py) |
| Shared risk logic | [risk_manager.py](risk_manager.py), [exposure.py](exposure.py), [portfolio_greeks.py](portfolio_greeks.py) |
| Dashboard | [dashboard_server.py](dashboard_server.py), [dashboard_state.py](dashboard_state.py), [dashboard.html](dashboard.html) |
| Notifications and observability | [event_notifier.py](event_notifier.py), [decision_log.py](decision_log.py), [logger.py](logger.py) |
| Simulation and analysis | [portfolio_sim.py](portfolio_sim.py), [walk_forward.py](walk_forward.py), [analytics_metrics.py](analytics_metrics.py) |

## Engineering case studies

### 1. Shared state and concurrency

Independent worker processes need to update common records without losing another process's changes. The persistence layer combines atomic file replacement with cross-process locks and ownership tokens. Corrupt critical state is handled explicitly rather than silently substituted with an empty record.

Review [state_io.py](state_io.py), [locking regression tests](tests/test_state_io_locking.py) and [corruption tests](tests/test_state_io_corruption.py).

**Trade-off:** file-based persistence keeps this project lightweight, but a transactional database would be a better next step for more complex concurrency or distributed operation.

### 2. Asynchronous order processing and crash recovery

A broker response is not equivalent to a confirmed fill. The order manager tracks actual fills, partial fills and unresolved requests, and uses a pending-order ledger to support recovery across restarts. Reconciliation logic compares local records with broker-reported state.

Review [order_manager.py](order_manager.py), [order manager tests](tests/test_order_manager.py), and the [September repair report](docs/REPAIR_REPORT_2026-09.md) for historical defects, fixes and limitations.

### 3. Dashboard security and failure handling

The dedicated HTTP server limits which files can be served, defaults to a loopback bind, requires authentication configuration for non-loopback operation, and checks requests to its control endpoints. Tests cover file allowlisting, host validation, cross-site requests and corrupted risk state.

Review [dashboard_server.py](dashboard_server.py), [allowlist tests](tests/test_dashboard_server_allowlist.py), [cross-site request tests](tests/test_dashboard_server_csrf.py), and [fail-closed tests](tests/test_risk_fail_closed.py).

These controls reduce specific risks; they are not a claim that the application is fully secure.

### 4. Test isolation and repeatability

The [pytest configuration](tests/conftest.py) explicitly blanks broker and notification credentials, forces broker mock mode through credential absence, isolates test state in temporary directories, blocks external socket/DNS access and checks for unintended modifications to repository state files.

The [CI workflow](.github/workflows/tests.yml) uses SHA-pinned GitHub Actions, read-only permissions and a three-version Python matrix. Tests run on pushes to main and pull requests targeting main.

## Try the project without credentials

The recommended portfolio evaluation path is the offline suite. No broker account, API key or market session is required.

```bash
git clone https://github.com/Mawi-tech/MawiTek_Trading_Bot.git
cd MawiTek_Trading_Bot
python -m venv .venv
```

Activate the environment:

```bash
# macOS / Linux
source .venv/bin/activate
```
```powershell
# Windows PowerShell
.venv\Scripts\Activate.ps1
```

Then install dependencies and run the tests:

```bash
python -m pip install -r requirements.txt
python -m pytest tests/ -q
```

Use a separate checkout from any running bot so that live state cannot interfere with the test isolation checks. Do not populate broker credentials simply to run tests.

## Dashboard

The browser interface includes account and position summaries, per-strategy health, scanner results, decision history, news, sentiment and analytics. The data is assembled by the backend into dashboard-specific state.

```bash
python dashboard_server.py
```

Open http://localhost:8000/dashboard.html. Without generated runtime state, panels may be empty or incomplete. Use the dedicated server rather than a generic directory server, which could expose configuration or state files. Do not expose the dashboard publicly.

## Execution modules

Six strategy engines are represented in the codebase; this does not mean six strategies are currently opening positions.

| Module | Role / code-level status |
| --- | --- |
| [executor.py](executor.py) | Catalyst strategy; retired from new entries |
| [iv_rank_bot.py](iv_rank_bot.py) | Volatility-based strategy engine |
| [hft_executor.py](hft_executor.py) | Intraday momentum engine; not a claim of institutional high-frequency infrastructure |
| [pead_executor.py](pead_executor.py) | Post-earnings drift engine |
| [bounce_executor.py](bounce_executor.py) | Regime-dependent rebound engine |
| [vwap_fade_executor.py](vwap_fade_executor.py) | Experimental VWAP fade engine; paused pending validation |

The code-level retired and paused sets are defined in [risk_manager.py](risk_manager.py). Actual runtime configuration is not established by this README.

## Further technical documentation

- [Architecture and module reference](docs/ARCHITECTURE.md)
- [September engineering repair report](docs/REPAIR_REPORT_2026-09.md)
- [Control API](docs/CONTROL_API.md)
- [Deployment reference](deploy/DEPLOY_VPS.md)
- [Remote access notes](docs/REMOTE_ACCESS.md)
- [Domain glossary](docs/GLOSSARY.md)
- [Environment template](.env.example)
- [Historical detailed README, December 9 snapshot](https://github.com/Mawi-tech/MawiTek_Trading_Bot/blob/0e36b055188b8a00abe5d13791956c163e79be12/README.md) (older strategy details and operational guidance; not the current source of truth)

Use the current source and tests when older documentation disagrees. Broker-connected operation and sandbox validation are separate from offline evaluation and require careful configuration.

## Limitations and next steps

- Passing tests do not establish profitability, live reliability, or full coverage.
- External API behavior and simulated fills are not fully represented by offline tests.
- Shared JSON persistence remains a constraint on distributed execution.
- Dependency versions are pinned directly, but a complete hashed transitive lock and automated security scanning would strengthen reproducibility.
- Add coverage reporting, sanitized dashboard screenshots, and repeatable failure-recovery demonstrations.

## About

Developed by [Marshon Hughes](https://github.com/Mawi-tech) under MawiTek as an independent engineering project focused on backend systems, software testing and operational reliability.

[GitHub portfolio](https://github.com/Mawi-tech) · [LinkedIn](https://www.linkedin.com/in/marshonhughes/)

Released under the [MIT License](LICENSE). The bundled Chart.js library retains its own MIT license notice.
