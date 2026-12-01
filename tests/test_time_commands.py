"""Telegram /startTime and /endTime: change today's entry / exit time (files and fakes only)."""
import json
from datetime import date, datetime, time

import pytest

from paper_trader.commands import CommandHandler, Controls, Paths

TODAY = date(2026, 12, 1)


def snap(**kw):
    base = {"updated_at": "2026-12-01T09:05:00", "phase": "trading session", "day": "2026-12-01",
            "underlying": "NIFTY", "state": "IDLE", "note": "waiting for entry time", "positions": [],
            "open_orders": [], "plan": {"dte": 0, "max_dte": None},
            "times": {"entry": "09:22", "exit": "14:45", "default_entry": "09:22", "default_exit": "14:45",
                      "entry_changed": False, "exit_changed": False}}
    return {**base, **kw}


@pytest.fixture
def bot(tmp_path):
    paths = Paths(tmp_path / "live.json", tmp_path, tmp_path)
    controls = Controls(tmp_path / "controls.json")
    clock = {"now": datetime(2026, 12, 1, 9, 5, 30)}
    h = CommandHandler(controls, paths, now=lambda: clock["now"])

    def write(**kw):
        s = snap(**{"updated_at": clock["now"].isoformat(timespec="seconds"), **kw})
        paths.snapshot.write_text(json.dumps(s))

    write()
    return h, controls, clock, write


def ask(h, text, chat="1", at=None):
    return h.handle(text, chat=chat, sent_at=at)


def test_start_time_asks_then_sets_todays_entry(bot):
    h, controls, clock, _ = bot
    q = ask(h, "/startTime")
    assert "entry time is 09:22" in q and "between 09:16 and 14:44" in q
    r = ask(h, "10:05")
    assert "✅ Today's entry time: 10:05 (was 09:22)" in r and "default 09:22 from tomorrow" in r
    assert controls.get("time_overrides") == {"entry": {"day": "2026-12-01", "time": "10:05"}}


def test_time_in_the_same_message_and_other_formats(bot):
    h, controls, *_ = bot
    assert "✅" in ask(h, "/starttime 9.40")
    assert controls.get("time_overrides")["entry"]["time"] == "09:40"
    ask(h, "/endTime")
    assert "✅" in ask(h, "1430")
    assert controls.get("time_overrides")["exit"]["time"] == "14:30"


def test_no_effect_once_entered(bot):
    h, controls, _, write = bot
    write(state="OPEN", note="entered: ATM 26000, expiry 2026-12-01, SL 30%")
    assert ask(h, "/startTime").startswith("No effect: the bot already entered today")
    # exit can still be moved while the trade is open
    assert "Send the new exit time" in ask(h, "/endTime")


def test_exit_no_effect_once_the_trade_is_closed(bot):
    h, _, _, write = bot
    write(state="DONE", note="entered: ATM 26000; CE stop-loss hit at 10:20; exited at 14:45")
    assert "already closed" in ask(h, "/endTime") and "already entered" in ask(h, "/startTime")


@pytest.mark.parametrize("kw, why", [
    ({"state": "DONE", "note": "VIX 12.10 is in the no-trade band, no trade"}, "no entry today (VIX 12.10"),
    ({"state": "DONE", "note": "entry skipped: paused with /pause"}, "no entry today"),
    ({"underlying": None}, "no expiry to trade"),
    ({"plan": {"dte": 3, "max_dte": 1}}, "expiry 3 days away, max 1"),
    ({"phase": "idle until next session 2026-12-02", "day": "2026-11-30"}, "no session today (next: 2026-12-02)"),
    ({"phase": "idle until next session 2026-12-02", "state": "DONE"}, "today's session is over"),
])
def test_no_entry_days_have_no_effect(bot, kw, why):
    h, controls, _, write = bot
    write(**kw)
    for cmd in ("/startTime", "/endTime"):
        r = ask(h, cmd)
        assert r.startswith("No effect") and why in r, (cmd, r)
    assert controls.get("time_overrides") == {}


def test_paused_day_has_no_effect(bot):
    h, controls, *_ = bot
    controls.set("paused", True)
    assert "entries are paused" in ask(h, "/startTime")


def test_bot_not_running_or_old_version(bot):
    h, _, clock, write = bot
    write(updated_at="2026-12-01T08:00:00")
    assert "isn't running" in ask(h, "/startTime")
    write(times=None)
    assert "older version" in ask(h, "/startTime")


def test_before_todays_first_candle_is_allowed(bot):
    h, controls, _, write = bot
    write(phase="waiting for session start (09:05)", day="2026-11-30", state="DONE", note="exited at 14:45")
    ask(h, "/startTime")
    assert "✅" in ask(h, "09:45")


def test_bad_or_out_of_range_time_asks_again(bot):
    h, controls, clock, write = bot
    clock["now"] = datetime(2026, 12, 1, 9, 30, 10)
    write()
    ask(h, "/startTime")
    assert "That isn't a time" in ask(h, "ten")
    assert "09:20 is outside the allowed range" in ask(h, "09:20")  # already past
    assert "14:50 is outside" in ask(h, "14:50")  # after the exit
    assert "✅" in ask(h, "09:31")  # the next minute is the earliest
    ask(h, "/endTime")
    assert "09:31 is outside" in ask(h, "09:31")  # exit must come after the (new) entry
    assert "15:20 is outside" in ask(h, "15:20")  # after the latest exit (15:15)
    assert "✅" in ask(h, "15:15")


def test_cancel_timeout_and_other_commands(bot):
    h, controls, clock, _ = bot
    t0 = datetime(2026, 12, 1, 9, 5, 30)
    ask(h, "/startTime", at=t0)
    assert "Kept" in ask(h, "cancel")
    ask(h, "/startTime", at=t0)
    assert "Too late" in ask(h, "10:00", at=datetime(2026, 12, 1, 9, 8))
    ask(h, "/startTime")
    assert "Unknown command" not in ask(h, "/status")  # another command drops the question
    assert "Unknown command" in ask(h, "10:00")
    assert controls.get("time_overrides") == {}


def test_each_chat_answers_its_own_question(bot):
    h, controls, *_ = bot
    ask(h, "/startTime", chat="1")
    assert "Unknown command" in ask(h, "10:00", chat="2")
    assert "✅" in ask(h, "10:00", chat="1")


def test_telegram_thread_reads_and_answers(bot):
    """The polling loop itself must run (a name clash once broke it: nothing was answered)."""
    from paper_trader.commands import CommandBot
    h, *_ = bot
    calls = {"n": 0}

    class FakeTg:
        sent = []

        def allowed(self, chat):
            return chat == "1"

        def call(self, method, payload, timeout=15):
            calls["n"] += 1
            if calls["n"] > 1:
                raise SystemExit  # stop the endless loop after one batch
            return [{"update_id": 5, "message": {"chat": {"id": 1}, "text": "/help",
                                                 "date": int(datetime.now().timestamp())}}]

        def send(self, text, chat_id=None):
            self.sent.append((chat_id, text))

    tg = FakeTg()
    with pytest.raises(SystemExit):
        CommandBot(tg, h)._run()
    assert tg.sent and tg.sent[0][0] == "1" and "/starttime" in tg.sent[0][1]


def test_strategy_uses_the_override_only_on_its_day():
    from strategies.vix_iron_fly.strategy import VixIronFly
    import yaml
    from core.config import ROOT
    params = yaml.safe_load((ROOT / "strategies" / "vix_iron_fly" / "config.yaml").read_text(encoding="utf-8"))["params"]
    s = VixIronFly(params)
    s.time_overrides = {"entry": (TODAY, time(10, 5)), "exit": (TODAY, time(13, 0))}
    assert s.entry_at(TODAY) == time(10, 5) and s.exit_at(TODAY) == time(13, 0)
    assert s.entry_at(date(2026, 12, 2)) == s.entry_time and s.exit_at(date(2026, 12, 2)) == s.exit_time
