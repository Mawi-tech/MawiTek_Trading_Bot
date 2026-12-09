"""Pytest config — put the project root on sys.path so tests can import the
bot modules directly (state_io, order_manager, ...) regardless of cwd, and
isolate every test from the production account, credentials, and files.

WHY MOCK_MODE IS FORCED HERE
----------------------------
`tradier_client` derives mock mode at import time:

    MOCK_MODE = (not TRADIER_API_KEY) or (not TRADIER_ACCOUNT_ID)

On a developer machine with real credentials in `.env`, MOCK_MODE came out
**False** and the suite ran with live broker calls one un-monkeypatched call
away. Setting the credentials to the empty string *before* the first bot import
fixes that: `load_dotenv(..., override=False)` skips any key already present in
the environment, so an empty value here wins over `.env`.

Do not replace the empty strings with dummy values: non-empty credentials
switch MOCK_MODE *off*, which is the opposite of the intent.

WHY EVERY TEST RUNS IN A TEMP DIRECTORY
---------------------------------------
Almost every state file (risk_state.json, closed_trades.json, the position
books, drawdown_state.json ...) is a path RELATIVE to the working directory, and
the bot runs with the repository as its working directory. A test that forgot
to chdir therefore read and wrote the real account's records. The autouse
fixture below gives every test its own empty working directory, and the few
modules that build ABSOLUTE paths (logs, heartbeats, the pending-order ledger,
the universe rotation state, the earnings cache) are redirected too.

The network guard refuses any non-loopback connection, so a missed mock fails
loudly instead of reaching the broker or a notification channel.
"""

import os
import socket
import sys
import tempfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# ── Credentials: must precede any `import tradier_client` ─────────────────────
os.environ["TRADIER_API_KEY"] = ""
os.environ["TRADIER_ACCOUNT_ID"] = ""
os.environ["TRADIER_SANDBOX"] = "true"
# Notification channels and other secrets: blank them so .env can't enable a
# real Telegram / Discord / SMTP send from a test.
for _k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID", "DISCORD_WEBHOOK_URL",
           "SMTP_HOST", "SMTP_USER", "SMTP_PASSWORD", "ALERT_EMAIL_TO",
           "ALERT_SMS_TO", "UNUSUAL_WHALES_API_KEY", "ENABLE_ORPHAN_AUTO_EXIT"):
    os.environ[_k] = ""

# ── Logs: every logger opens its file under LOG_DIR at first use ──────────────
_SESSION_DIR = tempfile.mkdtemp(prefix="mawitek_tests_")
os.environ["MAWITEK_LOG_DIR"] = os.path.join(_SESSION_DIR, "logs")

# Start the session somewhere harmless too, so anything that runs at import
# time (before the per-test fixture) cannot touch the repository's state files.
os.chdir(_SESSION_DIR)


# ── Network guard ─────────────────────────────────────────────────────────────
_LOOPBACK = {"localhost", "127.0.0.1", "::1", "0.0.0.0", ""}
_real_connect = socket.socket.connect
_real_getaddrinfo = socket.getaddrinfo


def _host_of(address):
    if isinstance(address, tuple) and address:
        return str(address[0])
    return str(address)


def _guarded_connect(self, address):
    if self.family in (socket.AF_INET, socket.AF_INET6) and _host_of(address) not in _LOOPBACK:
        raise RuntimeError(f"test attempted a network connection to {address!r}")
    return _real_connect(self, address)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if host is not None and str(host) not in _LOOPBACK:
        raise RuntimeError(f"test attempted DNS resolution of {host!r}")
    return _real_getaddrinfo(host, *args, **kwargs)


socket.socket.connect = _guarded_connect
socket.getaddrinfo = _guarded_getaddrinfo


# ── Production-file tripwire ──────────────────────────────────────────────────
# Snapshot the repository's machine-local state and log files at session start
# and fail the run if any of them changed by the end. This is the check that
# proves the isolation above actually held.

def _production_snapshot() -> dict:
    snap = {}
    candidates = []
    for name in os.listdir(ROOT):
        if name.endswith((".json", ".jsonl", ".lock")):
            candidates.append(os.path.join(ROOT, name))
    for sub in ("logs", "heartbeats"):
        d = os.path.join(ROOT, sub)
        if os.path.isdir(d):
            candidates += [os.path.join(d, n) for n in os.listdir(d)]
    for p in candidates:
        try:
            st = os.stat(p)
            snap[p] = (st.st_size, st.st_mtime_ns)
        except OSError:
            pass
    return snap


_BASELINE: dict = {}


def pytest_sessionstart(session):
    _BASELINE.update(_production_snapshot())


def pytest_sessionfinish(session, exitstatus):
    after = _production_snapshot()
    changed = sorted(p for p in set(_BASELINE) | set(after) if _BASELINE.get(p) != after.get(p))
    if changed:
        rel = [os.path.relpath(p, ROOT) for p in changed]
        # A live bot process sharing this checkout can legitimately touch these
        # files during a test run; report rather than hide it either way.
        print("\n[conftest] Repository state/log files changed during the test run:\n  "
              + "\n  ".join(rel), file=sys.stderr)
        if os.environ.get("MAWITEK_ALLOW_LIVE_WRITES") != "1":
            session.exitstatus = 1


# ── Per-test isolation ────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolate_state(tmp_path, monkeypatch):
    """Run each test in an empty directory with absolute state paths redirected."""
    monkeypatch.chdir(tmp_path)

    redirects = [
        ("heartbeat", "HEARTBEAT_DIR", str(tmp_path / "heartbeats")),
        ("order_manager", "PENDING_FILE", str(tmp_path / "pending_orders.json")),
        ("universe", "_STATE_FILE", str(tmp_path / ".universe_state.json")),
        ("earnings_provider", "CACHE_FILE", str(tmp_path / "earnings_cache.json")),
    ]
    for mod_name, attr, value in redirects:
        mod = sys.modules.get(mod_name)
        if mod is None:
            try:
                mod = __import__(mod_name)
            except Exception:
                continue
        if hasattr(mod, attr):
            monkeypatch.setattr(mod, attr, value)

    # Third-party market-data clients use their own HTTP stacks (curl_cffi for
    # yfinance), which the socket guard cannot see. Refuse them explicitly;
    # tests that need them monkeypatch over this.
    yf = sys.modules.get("yfinance")
    if yf is not None:
        def _no_yf(*a, **k):
            raise RuntimeError("test attempted a yfinance download")
        monkeypatch.setattr(yf, "download", _no_yf, raising=False)
    yield
