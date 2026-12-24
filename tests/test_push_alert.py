"""Phone alerts through ntfy, against a local HTTP server."""

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

import main
from risk import push_alert
from orchestration import supervisor
from tests.test_unattended_lifecycle import supervise  # noqa: F401  (fixture)

TOPIC = "bot-secret"


@pytest.fixture
def ntfy(monkeypatch):
    state = SimpleNamespace(posts=[], deletes=[], status=200)

    class Handler(BaseHTTPRequestHandler):
        def _answer(self):
            self.send_response(state.status)
            self.end_headers()

        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state.posts.append(json.loads(body))
            self._answer()

        def do_DELETE(self):
            state.deletes.append(self.path)
            self._answer()

        def log_message(self, *_):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv(push_alert.TOPIC_ENV, TOPIC)
    monkeypatch.setenv(push_alert.URL_ENV, f"http://127.0.0.1:{server.server_port}/")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setattr(push_alert, "RETRY_SECONDS", 0.0)
    yield state
    server.shutdown()
    server.server_close()


def join_alerts():
    for thread in threading.enumerate():
        if thread.name == "push_alert":
            thread.join(5)


def titles(ntfy):
    join_alerts()
    return [p["title"] for p in ntfy.posts if "delay" not in p]


def test_off_without_a_topic(ntfy, monkeypatch):
    monkeypatch.setenv(push_alert.TOPIC_ENV, "")
    assert push_alert.send("a", "b")
    push_alert.send_in_background("a", "b")
    alarm = push_alert.SilenceAlarm("x")
    alarm.check_in()
    alarm.cancel()
    join_alerts()
    assert ntfy.posts == ntfy.deletes == []


def test_failure_never_raises_or_logs_the_topic(ntfy, capsys):
    ntfy.status = 429
    assert not push_alert.send("a", "b")
    push_alert.SilenceAlarm("x").cancel()
    push_alert.send_in_background("c", "d")
    join_alerts()
    assert len(ntfy.posts) == 1 + push_alert.SEND_ATTEMPTS
    err = capsys.readouterr().err
    assert "429" in err and TOPIC not in err


def test_silence_alarm_replaces_one_scheduled_message(ntfy, monkeypatch):
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(push_alert.time, "monotonic", lambda: clock.now)
    alarm = push_alert.SilenceAlarm("x")
    alarm.check_in()
    alarm.check_in()  # too soon
    ntfy.status = 500
    clock.now += alarm.CHECK_IN_SECONDS
    alarm.check_in()  # refused, so retried sooner
    ntfy.status = 200
    clock.now += alarm.RETRY_SECONDS
    alarm.check_in()
    assert len(ntfy.posts) == 3
    assert {(p["sequence_id"], p["delay"]) for p in ntfy.posts} == {("alive-x", "30m")}
    alarm.cancel()
    assert ntfy.deletes == [f"/{TOPIC}/alive-x"]


def test_normal_stop_sends_no_alert(ntfy, supervise):  # noqa: F811
    _, _, run = supervise
    run(should_stop=lambda: True)
    assert titles(ntfy) == []


def test_normal_stop_cancels_the_silence_alarm(ntfy, supervise):  # noqa: F811
    _, _, run = supervise
    polls = []
    run(should_stop=lambda: polls.append(1) or len(polls) > 2)
    assert len(ntfy.posts) == len(ntfy.deletes) == 1


def test_supervisor_alerts(ntfy, supervise, monkeypatch):  # noqa: F811
    _, procs, run = supervise
    monkeypatch.setattr(supervisor, "evaluate_limits", lambda **_: {
        "halt": True, "pause_entries": False, "reason": "P&L -512c"})
    procs[0].code = 1
    polls = []
    run(should_stop=lambda: polls.append(1) or len(polls) > 3)
    assert sorted(titles(ntfy)) == [
        "Trading bot stopped buying", "Trading bot strategy crashed"]
    assert "512" not in json.dumps(ntfy.posts)


def test_supervisor_crash_alerts_and_keeps_the_alarm(ntfy, supervise, monkeypatch):  # noqa: F811
    _, _, run = supervise
    monkeypatch.setattr(supervisor, "evaluate_limits", lambda **_: 1 / 0)
    with pytest.raises(ZeroDivisionError):
        run()
    assert titles(ntfy) == ["Trading bot stopped with an error"]
    assert ntfy.deletes == []


@pytest.mark.parametrize("portfolio_halt, sent", [(False, 1), (True, 0)])
def test_worker_loss_limit_alerts_once(ntfy, monkeypatch, portfolio_halt, sent):
    monkeypatch.setattr(main, "_shutdown_event", asyncio.Event())
    monkeypatch.setattr(main, "_pending_orders", {})
    monkeypatch.setattr(main, "_blotter", None)
    monkeypatch.setattr(
        main, "_circuit_breaker", SimpleNamespace(portfolio_halt=portfolio_halt))
    asyncio.run(asyncio.wait_for(main.kill_switch(), 2))
    assert len(titles(ntfy)) == sent


def test_lost_feed_alerts_once_and_again_when_back(ntfy, monkeypatch):
    clock = SimpleNamespace(now=10_000.0)
    feed = SimpleNamespace(tickers=[], last_message_at=0.0)
    monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(main, "_ingestor", feed)
    monkeypatch.setattr(main, "FEED_CHECK_SECONDS", 0.001)

    async def run():
        monkeypatch.setattr(main, "_shutdown_event", asyncio.Event())
        task = asyncio.create_task(main._feed_alert_loop())
        await asyncio.sleep(0.05)
        clock.now += 1000  # nothing to watch, so silence is normal
        await asyncio.sleep(0.05)
        assert ntfy.posts == []
        feed.tickers = ["T"]
        clock.now += 299
        await asyncio.sleep(0.05)
        assert ntfy.posts == []
        clock.now += 60
        await asyncio.sleep(0.1)
        assert len(ntfy.posts) == 1
        feed.last_message_at = clock.now
        await asyncio.sleep(0.1)
        main._shutdown_event.set()
        await task

    asyncio.run(run())
    assert titles(ntfy) == ["Trading bot lost the live feed", "Trading bot live feed is back"]


def test_unheld_position_alerts(ntfy, monkeypatch):
    leg = SimpleNamespace(contracts=2, side="yes")
    monkeypatch.setattr(main, "_live_inventory_rows", lambda: [{"ticker": "T", "trade_id": "1"}])
    monkeypatch.setattr(main, "_blotter", SimpleNamespace(query_legs=lambda **_: [leg]))
    monkeypatch.setattr(main, "_strategy", SimpleNamespace(_positions={}))
    assert main._drop_unheld_positions(SimpleNamespace(positions=[])) == ["T"]
    assert titles(ntfy) == ["Trading bot is ignoring a position"]


def test_new_topic_is_valid_and_random(capsys):
    push_alert.main(["--new-topic"])
    push_alert.main(["--new-topic"])
    topics = {l.strip() for l in capsys.readouterr().out.splitlines() if l.startswith("  bot-")}
    assert len(topics) == 2
    assert all(20 < len(t) <= 64 and t.replace("-", "").replace("_", "").isalnum() for t in topics)
