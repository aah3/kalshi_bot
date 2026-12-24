"""
risk/push_alert.py

Phone alerts through ntfy (https://docs.ntfy.sh/publish/).

Off unless ``KALSHI_NTFY_TOPIC`` is set. Anyone who knows the topic name can
read its messages, so it belongs in ``.env`` only, and messages never carry
tickers, sizes, P&L or account details.

Alerts must never affect trading: nothing here raises.

    python -m risk.push_alert --new-topic   # print a private topic name
    python -m risk.push_alert --test        # send a test alert
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

TOPIC_ENV = "KALSHI_NTFY_TOPIC"
URL_ENV = "KALSHI_NTFY_URL"
DEFAULT_URL = "https://ntfy.sh"

TIMEOUT_SECONDS = 5.0
SEND_ATTEMPTS = 3
RETRY_SECONDS = 5.0


def enabled() -> bool:
    return bool(_topic())


def send(title: str, message: str, **fields: Any) -> bool:
    """Send one alert. True if ntfy took it, or if alerts are off."""
    if not enabled():
        return True
    payload = {
        "topic": _topic(), "title": title, "message": message, "priority": 5, **fields,
    }
    return _request("POST", _server(), json.dumps(payload).encode("utf-8"))


def send_in_background(title: str, message: str) -> None:
    """Send with retries, without holding up the caller."""
    if not enabled():
        return

    def _run() -> None:
        for attempt in range(SEND_ATTEMPTS):
            if attempt:
                time.sleep(RETRY_SECONDS)
            if send(title, message):
                return

    # Not a daemon thread, so an exiting process still sends its last alert.
    threading.Thread(target=_run, name="push_alert").start()


class SilenceAlarm:
    """
    An alert that ntfy sends if this process stops checking in.

    Each check-in replaces a message scheduled for ``DELAY`` from now. A PC that
    loses power, sleeps or goes offline cannot replace it, so it is delivered.
    """

    # ntfy.sh allows 250 messages a day; one per 10 minutes is 144.
    CHECK_IN_SECONDS = 600.0
    RETRY_SECONDS = 60.0
    DELAY = "30m"

    def __init__(self, name: str) -> None:
        self._sequence_id = f"alive-{name}"[:64]
        self._next_check_in = 0.0

    def check_in(self) -> None:
        now = time.monotonic()
        if not enabled() or now < self._next_check_in:
            return
        ok = send(
            "Trading bot went silent",
            "The bot has not checked in for 30 minutes. The PC may be off, asleep "
            "or offline. Open positions may have no stop-loss running.",
            delay=self.DELAY,
            sequence_id=self._sequence_id,
        )
        self._next_check_in = now + (self.CHECK_IN_SECONDS if ok else self.RETRY_SECONDS)

    def cancel(self) -> None:
        """Call on a normal stop."""
        if enabled():
            _request("DELETE", f"{_server()}/{_topic()}/{self._sequence_id}")


def _topic() -> str:
    return os.environ.get(TOPIC_ENV, "").strip()


def _server() -> str:
    return (os.environ.get(URL_ENV, "").strip() or DEFAULT_URL).rstrip("/")


def _request(method: str, url: str, body: bytes | None = None) -> bool:
    try:
        request = urllib.request.Request(url, data=body, method=method)
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS):
            return True
    except Exception as exc:
        # The URL holds the topic, so it stays out of the log.
        print(f"phone alert failed: {exc}", file=sys.stderr, flush=True)
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Set up phone alerts through ntfy.")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--new-topic", action="store_true", help="Print a private topic name")
    group.add_argument("--test", action="store_true", help="Send a test alert")
    args = parser.parse_args(argv)

    if args.new_topic:
        topic = f"bot-{secrets.token_urlsafe(18)}"
        print(f"Add this line to .env:\n  {TOPIC_ENV}={topic}")
        print(f"Then subscribe to this topic in the ntfy app:\n  {topic}")
        return 0

    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    if not enabled():
        print(f"{TOPIC_ENV} is not set in .env. Run with --new-topic first.")
        return 1
    if not send("Trading bot test", "Phone alerts are working."):
        return 1
    print("Sent. It should reach your phone within a few seconds.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
