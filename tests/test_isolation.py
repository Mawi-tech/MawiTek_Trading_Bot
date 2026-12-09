"""The suite itself must not be able to reach the broker, read real
credentials into the broker client, or write the repository's state/logs."""

import os
import socket

import pytest

import conftest
import logger
import tradier_client as tc


def test_broker_client_is_in_mock_mode_without_credentials():
    assert tc.MOCK_MODE is True
    assert tc.TRADIER_API_KEY == "" and tc.TRADIER_ACCOUNT_ID == ""
    assert tc.HEADERS["Authorization"] == "Bearer "
    assert tc.place_option_order("X", "X261016C00100000", "buy_to_open", 1)["status"] == "error"
    assert tc.place_multileg_order("X", [{"option_symbol": "a", "side": "buy_to_open", "quantity": 1}] * 2)["status"] == "error"


def test_notifier_secrets_are_blank():
    for k in ("TELEGRAM_BOT_TOKEN", "DISCORD_WEBHOOK_URL", "SMTP_PASSWORD"):
        assert os.environ.get(k, "") == ""


def test_state_and_logs_are_outside_the_repository():
    root = os.path.normcase(conftest.ROOT)
    assert not os.path.normcase(os.getcwd()).startswith(root)
    assert not os.path.normcase(os.path.abspath(logger.LOG_DIR)).startswith(root)
    import order_manager, heartbeat
    assert not os.path.normcase(order_manager.PENDING_FILE).startswith(root)
    assert not os.path.normcase(heartbeat.HEARTBEAT_DIR).startswith(root)


def test_network_is_refused():
    with pytest.raises(RuntimeError):
        socket.getaddrinfo("sandbox.tradier.com", 443)
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        with pytest.raises(RuntimeError):
            s.connect(("93.184.216.34", 443))
    finally:
        s.close()
