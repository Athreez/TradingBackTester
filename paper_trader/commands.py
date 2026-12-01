"""Telegram commands for the paper bot (/help lists them).

A background thread long-polls Telegram for messages and answers only the chats in TELEGRAM_CHAT_IDS
(others get no reply; their chat id is logged once so it can be whitelisted).
Read-only commands answer from the files the bot already writes (state/live.json, logs/daily.csv, the
day's log, live_trader/state), so they never touch the trading loop. Control commands only set flags in
Controls (saved to state/controls.json); the trading loop applies them on its next pass.

Only one program can read a bot's messages: while this runs, `python -m paper_trader.notify chat-id`
elsewhere gets nothing (and would take these commands if it ran).
"""
from __future__ import annotations

import csv
import html
import json
import logging
import threading
import time as _time  # `time` below is datetime's (time of day)
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path

log = logging.getLogger("commands")

COMMANDS = [
    ("status", "bot state, open legs with live P&L, pending stop-losses"),
    ("today", "today's plan: index, expiry, VIX and the rule it gives, entry time"),
    ("pnl", "P&L today, this week, this month and since start"),
    ("history", "last N days, e.g. /history 10"),
    ("live", "INDmoney orders sent today and how INDmoney answered"),
    ("health", "token, data freshness, mirror and pause state"),
    ("log", "last N lines of today's log, e.g. /log 20"),
    ("pause", "skip new entries until /resume (open trades keep their stops)"),
    ("resume", "allow entries again"),
    ("exitnow", "close every open position now (asks for YES first)"),
    ("starttime", "change today's entry time (asks for the time next; only before today's entry)"),
    ("endtime", "change today's exit time (asks for the time next; only until today's exit)"),
    ("mirror", "/mirror on or /mirror off: INDmoney live orders"),
    ("mute", "stop trade messages (alerts still come)"),
    ("unmute", "trade messages back on"),
    ("help", "this list"),
]
CONFIRM_SECONDS = 60
TIME_REPLY_SECONDS = 120  # /startTime, /endTime: the new time must come within this
SNAPSHOT_STALE_SECONDS = 180  # older than this: the bot isn't running, so a time can't be checked or applied
FIRST_ENTRY, LAST_EXIT = time(9, 16), time(15, 15)  # first completed candle; stay clear of the broker's auto square-off
IST = timezone(timedelta(hours=5, minutes=30))
STALE_UPDATE_SECONDS = 300  # commands older than this when the bot starts are ignored (no stale /exitnow)


def _inr(x: float, signed: bool = False) -> str:
    s = f"Rs {abs(x):,.0f}"
    return (("+" if x >= 0 else "-") if signed else ("-" if x < 0 else "")) + s


class Controls:
    """Switches set from Telegram and read by the trading loop. Saved so a restart keeps them."""

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()
        # mirror None = as LIVE_ORDERS says; time_overrides: {"entry"|"exit": {"day": iso date, "time": "HH:MM"}}
        self._data = {"paused": False, "mirror": None, "muted": False, "time_overrides": {}}
        if path.exists():
            try:
                self._data.update(json.loads(path.read_text()))
            except ValueError:
                log.warning("ignoring unreadable %s", path)
        self.exit_requested = threading.Event()

    def get(self, key: str):
        with self._lock:
            return self._data[key]

    def set(self, key: str, value) -> None:
        with self._lock:
            self._data[key] = value
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self._data))


@dataclass
class Paths:
    snapshot: Path  # paper_trader/state/live.json
    log_dir: Path  # paper_trader/logs
    live_dir: Path  # live_trader


class CommandHandler:
    """Turns a command into a reply. No Telegram here, so it is easy to test."""

    def __init__(self, controls: Controls, paths: Paths, now=datetime.now):
        self.controls, self.paths, self.now = controls, paths, now
        self._exit_asked: dict[str, datetime] = {}  # chat -> when it sent /exitnow (YES must come from that chat)
        self._time_asked: dict[str, tuple[str, datetime]] = {}  # chat -> ("entry"|"exit", when it asked)
        self._chat = ""

    def handle(self, text: str, chat: str | int = "", sent_at: datetime | None = None) -> str:
        """`sent_at`: when Telegram says the message was sent (naive IST), so the /exitnow -> YES window is
        measured between your two messages, not between when the bot happened to read them."""
        self._chat = str(chat)
        self._sent_at = sent_at or self.now()
        parts = text.strip().split()
        if not parts:
            return ""
        if parts[0].upper() == "YES" and self._chat in self._exit_asked:
            return self._confirm_exit()
        asked = self._time_asked.pop(self._chat, None)
        if asked and not parts[0].startswith("/"):  # the answer to /startTime or /endTime
            return self._set_time(asked, text.strip())
        if parts[0].upper() == "YES":
            return self._confirm_exit()
        cmd = parts[0].lstrip("/").split("@")[0].lower()  # /status@MyBot in groups
        arg = parts[1] if len(parts) > 1 else ""
        fn = getattr(self, f"cmd_{cmd}", None)
        if fn is None:
            return f"Unknown command {html.escape(parts[0])}. /help lists them."
        try:
            return fn(arg)
        except Exception as e:
            log.exception("command %s failed", cmd)
            return f"⚠️ /{cmd} failed: {html.escape(str(e))}"

    # ---- read-only ----------------------------------------------------------

    def _snap(self) -> dict:
        return json.loads(self.paths.snapshot.read_text()) if self.paths.snapshot.exists() else {}

    def _daily(self) -> list[dict]:
        path = self.paths.log_dir / "daily.csv"
        return list(csv.DictReader(path.open())) if path.exists() else []

    def _age(self, iso: str | None) -> str:
        if not iso:
            return "never"
        secs = (self.now() - datetime.fromisoformat(iso)).total_seconds()
        return f"{secs:.0f}s ago" if secs < 120 else f"{secs / 60:.0f} min ago" if secs < 7200 else f"{secs / 3600:.1f} h ago"

    def cmd_help(self, _="") -> str:
        return "<b>Commands</b>\n" + "\n".join(f"/{c} — {html.escape(d)}" for c, d in COMMANDS)

    cmd_start = cmd_help

    def cmd_status(self, _="") -> str:
        s = self._snap()
        if not s:
            return "No status yet: the bot has not written its snapshot."
        mode = "💰 <b>LIVE</b> · " if s.get("mode") == "live" else ""
        lines = [f"{mode}<b>{html.escape(s.get('phase') or '')}</b> · updated {self._age(s.get('updated_at'))}",
                 f"Day {s.get('day')} · {s.get('underlying') or 'no underlying'} · state {s.get('state')}",
                 html.escape(s.get("note") or "")]
        if self.controls.get("paused"):
            lines.append("⏸ Entries paused (/resume)")
        if s.get("halted"):
            lines.append(f"⛔ No new entries: {html.escape(s['halted'])}")
        fig = s.get("indmoney") if s.get("mode") == "live" else None
        if fig:  # live: the bot's own legs and P&L (INDmoney prices)
            open_legs = [p for p in fig["positions"] if p["qty"]]
            if open_legs:
                lines.append("<b>Open legs (bot)</b>")
                lines += [f"{p['contract']} {p['qty']:+d} @ {p['avg_price']:.2f}" for p in open_legs]
        elif s.get("positions"):
            lines.append("<b>Open legs</b>")
            total = 0.0
            for p in s["positions"]:
                u = p.get("unrealized")
                total += u or 0
                lines.append(f"{p['symbol']} {p['qty']:+d} @ {p['avg_price']} · last {p.get('ltp')} · "
                             f"{_inr(u, True) if u is not None else '?'}")
            lines.append(f"Unrealized {_inr(total, True)}")
        if s.get("open_orders"):
            lines.append("<b>Pending stop-losses</b>")
            for o in s["open_orders"]:
                lim = f" limit {o['limit']}" if o.get("limit") else ""
                lines.append(f"{o['side']} {o['symbol']} × {o['qty']} trigger {o.get('trigger')}{lim}")
        if fig:
            lines.append(f"Today (bot's trades) {_inr(fig['net'], True)} (unrealized {_inr(fig['unrealized'], True)}) · "
                         f"capital {_inr(s.get('capital') or 0)} · as of {fig['at'][11:16]}")
        else:
            lines.append(f"Equity {_inr(s.get('equity', 0))}")
        return "\n".join(l for l in lines if l)

    def cmd_today(self, _="") -> str:
        s = self._snap()
        plan = s.get("plan") or {}
        if not plan:
            return (f"Day {s.get('day') or '?'}: plan not available yet (the bot works it out once candles arrive "
                    f"after 09:15).\n{html.escape(s.get('note') or '')}")
        lines = [f"<b>{plan.get('underlying')}</b> expiry {plan.get('expiry')} ({plan.get('dte')} days away)",
                 f"Entry {plan.get('entry_time')} · exit {plan.get('exit_time')}"]
        if plan.get("vix") is not None:
            lines.append(f"India VIX {plan['vix']:.2f} → {html.escape(plan.get('rule') or '')}")
        if plan.get("max_dte") is not None and plan.get("dte", 0) > plan["max_dte"]:
            lines.append(f"Skipped: expiry more than {plan['max_dte']} day(s) away")
        lines.append(f"Status: {html.escape(s.get('note') or '')}")
        if self.controls.get("paused"):
            lines.append("⏸ Entries paused (/resume)")
        return "\n".join(lines)

    def _indmoney_pnl(self, s: dict) -> str:
        """Live bot: P&L of the bot's own orders at INDmoney's prices (trades made outside the bot not counted)."""
        from live_trader import figures as ind
        fig, rows, today = s.get("indmoney"), ind.read_daily(self.paths.log_dir), self.now().date()
        recorded = {r["date"] for r in rows}

        def since(day: date) -> float:
            past = sum(float(r["net"]) for r in rows if date.fromisoformat(r["date"]) >= day)
            return past + (fig["net"] if fig and today.isoformat() not in recorded else 0.0)

        lines = ["<b>P&L (bot's trades, INDmoney prices)</b>"]
        if fig:
            lines.append(f"Today {_inr(fig['net'], True)} (realized {_inr(fig['realized'], True)}, unrealized "
                         f"{_inr(fig['unrealized'], True)}, brokerage {_inr(fig['brokerage'])}, charges {_inr(fig['charges'])})")
        week_start = today - timedelta(days=today.weekday())
        lines += [f"This week {_inr(since(week_start), True)}",
                  f"This month {_inr(since(today.replace(day=1)), True)}",
                  f"Since start {_inr(ind.total_since_start(self.paths.log_dir, fig, today), True)}"]
        if fig:
            lines.append(f"as of {fig['at'][11:16]}")
        if s.get("capital") is not None:
            lines.append(f"Capital {_inr(s['capital'])} (start {_inr(s.get('start_capital') or 0)} + each closed "
                         "day's net; updated after the close)")
        return "\n".join(lines)

    def cmd_pnl(self, _="") -> str:
        s = self._snap()
        if s.get("mode") == "live":
            return self._indmoney_pnl(s)
        rows = self._daily()
        equity = float(s.get("equity") or (rows[-1]["equity"] if rows else 0))
        start = float(s.get("initial_capital") or 0)
        today = self.now().date()

        def equity_before(day: date) -> float:
            before = [r for r in rows if date.fromisoformat(r["date"]) < day]
            return float(before[-1]["equity"]) if before else start

        week_start = today - timedelta(days=today.weekday())
        return "\n".join([
            f"Today {_inr(equity - equity_before(today), True)}",
            f"This week {_inr(equity - equity_before(week_start), True)}",
            f"This month {_inr(equity - equity_before(today.replace(day=1)), True)}",
            f"Since start {_inr(equity - start, True)} (on {_inr(start)})",
            f"Equity {_inr(equity)}"])

    def cmd_history(self, arg="") -> str:
        n = max(1, min(int(arg or 10), 30))
        if self._snap().get("mode") == "live":  # INDmoney's daily figures
            from live_trader import figures as ind
            rows = ind.read_daily(self.paths.log_dir)[-n:]
            if not rows:
                return "No completed live sessions yet."
            out = [f"{date.fromisoformat(r['date']):%a %d %b}  "
                   + ("· no trade" if not int(r["traded"]) else f"{'✅' if float(r['net']) > 0 else '❌'} {_inr(float(r['net']), True)}")
                   for r in rows]
            traded = [r for r in rows if int(r["traded"])]
            out.append(f"\n{len(traded)} traded, {sum(float(r['net']) > 0 for r in traded)} won, "
                       f"net {_inr(sum(float(r['net']) for r in rows), True)} (bot's trades)")
            return "\n".join(out)
        rows = self._daily()[-n:]
        if not rows:
            return "No completed sessions yet."
        out = [f"{date.fromisoformat(r['date']):%a %d %b}  {'·' if int(r['fills']) == 0 else ('✅' if float(r['net']) > 0 else '❌')} "
               f"{_inr(float(r['net']), True) if int(r['fills']) else 'no trade'}" for r in rows]
        traded = [r for r in rows if int(r["fills"])]
        out.append(f"\n{len(traded)} traded, {sum(float(r['net']) > 0 for r in traded)} won, "
                   f"net {_inr(sum(float(r['net']) for r in rows), True)}")
        return "\n".join(out)

    def cmd_live(self, _="") -> str:
        s = self._snap()
        day = s.get("day") or self.now().date().isoformat()
        if s.get("mode") == "live":
            lines = [f"<b>LIVE orders {day}</b>"] + [
                f"{o['tag']} {o['side']} {o['symbol']} × {o['qty']}: {html.escape(o['status'])}"
                + (f" · filled {o['filled']} @ {o['price']:.2f}" if o.get("filled") else "")
                for o in s.get("live_orders") or []]
            if s.get("halted"):
                lines.append(f"⛔ {html.escape(s['halted'])}")
            return "\n".join(lines) if len(lines) > 1 else f"No live orders on {day}."
        lines = [f"Mirror: {html.escape(s.get('mirror') or 'unknown')}"]
        state = self.paths.live_dir / "state" / f"mirror_{day.replace('-', '')}.json"
        if not state.exists():
            return "\n".join(lines + [f"No orders mirrored on {day}."])
        m = json.loads(state.read_text())
        for o in m["orders"]:
            last = list(o["statuses"].values())[-1] if o["statuses"] else "no answer yet"
            book = f" · book {o['book_price']:.2f}" if o.get("book_price") else ""
            lines.append(f"{o['tag']} {o['side']} {o['symbol']} × {o['qty']}: {html.escape(last)}{book}")
        if m.get("halted"):
            lines.append(f"Stopped: {html.escape(m['halted'])}")
        compare = self.paths.live_dir / "logs" / "compare.csv"
        if compare.exists():
            rows = [r for r in csv.DictReader(compare.open()) if r["ts"].startswith(day)]
            if rows:
                worse = sum(float(r["worse_by_rupees"]) for r in rows)
                lines.append(f"Live book vs paper fills: {'paper better by' if worse > 0 else 'live book better by'} "
                             f"{_inr(abs(worse))} over {len(rows)} fills")
        return "\n".join(lines)

    def cmd_health(self, _="") -> str:
        s = self._snap()
        lines = [f"Snapshot updated {self._age(s.get('updated_at'))} ({html.escape(s.get('phase') or '?')})",
                 f"Last candle {s.get('last_bar') or 'none'} ({self._age(s.get('last_bar'))})",
                 f"INDmoney token valid until {s.get('token_valid_until') or 'unknown'}",
                 f"Mirror: {html.escape(s.get('mirror') or 'unknown')}",
                 f"Entries {'⏸ paused' if self.controls.get('paused') else 'allowed'} · "
                 f"messages {'🔇 muted' if self.controls.get('muted') else 'on'}"]
        return "\n".join(lines)

    def cmd_log(self, arg="") -> str:
        n = max(1, min(int(arg or 20), 60))
        logs = sorted(self.paths.log_dir.glob("*_????????.log"))
        if not logs:
            return "No log yet."
        tail = logs[-1].read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
        return f"<b>{logs[-1].name}</b>\n<pre>{html.escape(chr(10).join(l[11:] for l in tail))[-3500:]}</pre>"

    # ---- control ------------------------------------------------------------

    def cmd_pause(self, _="") -> str:
        self.controls.set("paused", True)
        return "⏸ New entries paused. Open positions keep their stop-losses and the 14:45 exit. /resume to undo."

    def cmd_resume(self, _="") -> str:
        self.controls.set("paused", False)
        return "▶️ Entries allowed again (a day already skipped while paused stays skipped)."

    # ---- /startTime, /endTime: today's entry / exit time --------------------

    def cmd_starttime(self, arg="") -> str:
        return self._ask_time("entry", arg)

    def cmd_endtime(self, arg="") -> str:
        return self._ask_time("exit", arg)

    def _ask_time(self, kind: str, arg: str) -> str:
        why = self._time_blocked(kind)
        if why:
            return f"No effect: {why}"
        if arg:  # /startTime 10:05 in one message works too
            return self._set_time((kind, self._sent_at), arg)
        t = self._times()
        lo, hi = self._time_bounds(kind, t)
        if lo > hi:
            return f"No effect: it's too late today to move the {kind} (it would have to be after {lo:%H:%M})."
        self._time_asked[self._chat] = (kind, self._sent_at)
        return (f"🕘 Today's {kind} time is {t.get(kind)}"
                + (f" (changed today; default {t.get('default_' + kind)})" if t.get(f"{kind}_changed") else "")
                + f". Send the new {kind} time for today as HH:MM, between {lo:%H:%M} and {hi:%H:%M}, within "
                f"{TIME_REPLY_SECONDS // 60} min. Send <b>cancel</b> to keep it.")

    def _times(self) -> dict:
        """Today's entry / exit times: the bot's last snapshot, with changes made here since then on top (the
        snapshot catches up on the bot's next pass, a few seconds later)."""
        t = dict(self._snap().get("times") or {})
        today = self.now().date().isoformat()
        for kind, v in (self.controls.get("time_overrides") or {}).items():
            if isinstance(v, dict) and v.get("day") == today:
                t[kind], t[f"{kind}_changed"] = v["time"], True
        return t

    def _time_blocked(self, kind: str) -> str | None:
        """Why today's entry / exit time can't be changed now (None = it can)."""
        s, today = self._snap(), self.now().date()
        if not s or not s.get("updated_at"):
            return "the bot isn't running (no status yet). Start it first."
        age = (self.now() - datetime.fromisoformat(s["updated_at"])).total_seconds()
        if age > SNAPSHOT_STALE_SECONDS:
            return f"the bot isn't running (last update {self._age(s['updated_at'])}). Start it first."
        if not s.get("times"):
            return "the running bot is an older version without this command. Restart it first."
        phase = s.get("phase") or ""
        if phase.startswith("idle until next session"):
            nxt = phase.rsplit(" ", 1)[-1]
            if s.get("day") == today.isoformat():
                return "today's session is over."
            if nxt != today.isoformat():
                return f"there is no session today (next: {nxt})."
        if s.get("day") != today.isoformat():
            return None  # before today's first candle: nothing has happened yet today
        state, note = s.get("state"), s.get("note") or ""
        entered = state == "OPEN" or (state == "DONE" and note.startswith("entered"))
        if kind == "entry" and entered:
            return f"the bot already entered today ({html.escape(note)})."
        if kind == "exit" and state == "DONE":
            return (f"today's trade is already closed ({html.escape(note)})." if entered
                    else f"no entry today ({html.escape(note)}).")
        if state == "DONE":
            return f"no entry today ({html.escape(note)})."
        if not entered:  # days known in advance to have no entry
            if not s.get("underlying"):
                return "no entry today (no expiry to trade)."
            plan = s.get("plan") or {}
            if plan.get("max_dte") is not None and plan.get("dte", 0) > plan["max_dte"]:
                return f"no entry today (expiry {plan['dte']} days away, max {plan['max_dte']})."
            if self.controls.get("paused"):
                return "entries are paused today (/resume first, then set the time)."
        return None

    def _time_bounds(self, kind: str, t: dict) -> tuple[time, time]:
        """The earliest and latest time allowed now: later than the current minute, entry before the exit,
        exit after the entry (if not entered yet), never before the first candle or after LAST_EXIT."""
        now = self.now()
        nxt = (now.replace(second=0, microsecond=0) + timedelta(minutes=1)).time()
        if kind == "entry":
            exit_at = time.fromisoformat(t["exit"]) if t.get("exit") else LAST_EXIT
            hi = (datetime.combine(now.date(), exit_at) - timedelta(minutes=1)).time()
            return max(FIRST_ENTRY, nxt), hi
        lo = max(FIRST_ENTRY, nxt)
        s = self._snap()
        if s.get("state") != "OPEN" and t.get("entry"):  # not entered yet: the exit must come after the entry
            after_entry = (datetime.combine(now.date(), time.fromisoformat(t["entry"])) + timedelta(minutes=1)).time()
            lo = max(lo, after_entry)
        return lo, LAST_EXIT

    @staticmethod
    def _parse_time(text: str) -> time | None:
        """10:05, 9:40, 09.40, 0940 or 940 -> time; anything else -> None."""
        raw = text.strip().lower().replace(".", ":")
        if ":" not in raw and raw.isdigit() and len(raw) in (3, 4):
            raw = f"{raw[:-2]}:{raw[-2:]}"
        try:
            h, m = (int(x) for x in raw.split(":"))
            return time(h, m)
        except ValueError:
            return None

    def _set_time(self, asked: tuple[str, datetime], text: str) -> str:
        kind, when = asked
        if text.lower() in ("cancel", "no", "stop"):
            return f"Kept today's {kind} time."
        if (self._sent_at - when).total_seconds() > TIME_REPLY_SECONDS:
            return f"Too late: send /{'startTime' if kind == 'entry' else 'endTime'} again. Nothing changed."
        why = self._time_blocked(kind)  # things may have moved on since the question
        if why:
            return f"No effect: {why}"
        t = self._times()
        new = self._parse_time(text)
        lo, hi = self._time_bounds(kind, t)
        if new is None or not lo <= new <= hi:
            self._time_asked[self._chat] = asked  # let them try again within the same window
            problem = "That isn't a time" if new is None else f"{new:%H:%M} is outside the allowed range"
            return (f"{problem}. Send HH:MM between {lo:%H:%M} and {hi:%H:%M}, or <b>cancel</b>.")
        old = t.get(kind)
        overrides = dict(self.controls.get("time_overrides") or {})
        overrides[kind] = {"day": self.now().date().isoformat(), "time": f"{new:%H:%M}"}
        self.controls.set("time_overrides", overrides)
        default = t.get(f"default_{kind}")
        extra = (" The VIX check and the 5-minute entry window apply from the new time."
                 if kind == "entry" else " Stop-losses and the max loss keep running until then.")
        return (f"✅ Today's {kind} time: {new:%H:%M} (was {old}).{extra} "
                f"Back to the default {default} from tomorrow.")

    def _nothing_to_close(self) -> bool:
        """No session running and nothing open: an exit would only make the bot skip the next day."""
        s = self._snap()
        return bool(s) and s.get("phase") != "trading session" and not s.get("positions") and not s.get("open_orders")

    def cmd_exitnow(self, _="") -> str:
        if self._nothing_to_close():
            return "Nothing is open and no session is running: nothing to close. To skip a day, use /pause."
        self._exit_asked[self._chat] = self._sent_at
        return f"🛑 Close ALL open positions at market now? Reply <b>YES</b> within {CONFIRM_SECONDS}s."

    def _confirm_exit(self) -> str:
        asked = self._exit_asked.pop(self._chat, None)
        if asked is None or (self._sent_at - asked).total_seconds() > CONFIRM_SECONDS:
            return "Nothing to confirm (send /exitnow first)."
        if self._nothing_to_close():
            return "Nothing is open and no session is running: nothing to close. To skip a day, use /pause."
        self.controls.exit_requested.set()
        return "🛑 Closing everything on the next bar; you'll get the exit messages."

    def cmd_mirror(self, arg="") -> str:
        if self._snap().get("mode") == "live":
            return "The bot is trading live: there is no mirror to switch."
        if arg.lower() not in ("on", "off"):
            return "Use /mirror on or /mirror off."
        self.controls.set("mirror", arg.lower() == "on")
        return (f"INDmoney mirroring turned {arg.lower()}. "
                + ("Orders are sent again from the next one (only while the account is empty)."
                   if arg.lower() == "on" else "No more live orders are sent; open ones are cancelled at day end."))

    def cmd_mute(self, _="") -> str:
        self.controls.set("muted", True)
        return "🔇 Trade messages muted. Alerts still come. /unmute to undo."

    def cmd_unmute(self, _="") -> str:
        self.controls.set("muted", False)
        return "🔔 Trade messages back on."


class CommandBot:
    """Long-polls Telegram and answers commands from the one allowed chat."""

    def __init__(self, tg, handler: CommandHandler, blocked_path: Path | None = None):
        self.tg, self.handler = tg, handler
        self.offset: int | None = None
        self._blocked_seen: set[str] = set()
        self.blocked_path = blocked_path  # state/blocked_chats.json: chats that wrote but aren't whitelisted

    def start(self) -> None:
        try:
            self.tg.call("setMyCommands", {"commands": [{"command": c, "description": d[:256]} for c, d in COMMANDS]})
        except Exception as e:
            log.warning("could not register the command menu: %s", e)
        threading.Thread(target=self._run, name="telegram-commands", daemon=True).start()

    def _run(self) -> None:
        started = _time.time()
        while True:
            try:
                updates = self.tg.call("getUpdates", {"timeout": 25, **({"offset": self.offset} if self.offset else {})},
                                       timeout=35)
            except Exception as e:
                log.debug("getUpdates failed: %s", e)
                _time.sleep(10)
                continue
            for u in updates or []:
                self.offset = u["update_id"] + 1
                self.process(u, started)

    def process(self, update: dict, started: float) -> None:
        msg = update.get("message") or {}
        chat = msg.get("chat", {})
        chat_id = str(chat.get("id"))
        if not self.tg.allowed(chat_id):  # not whitelisted: no reply; logged once so it can be added
            if chat_id not in self._blocked_seen:
                self._blocked_seen.add(chat_id)
                who = chat.get("username") or chat.get("first_name") or chat.get("title") or "?"
                log.warning("ignored Telegram message from chat %s (%s): not in TELEGRAM_CHAT_IDS", chat_id, who)
                self._record_blocked(chat_id, who, msg.get("date", 0))
            return
        text = (msg.get("text") or "").strip()
        sent_at = datetime.fromtimestamp(msg.get("date", 0), IST).replace(tzinfo=None)
        if msg.get("date", 0) < started - STALE_UPDATE_SECONDS:  # sent long before the bot started: not acted on
            if text.startswith("/") or text.upper() == "YES":  # but say so, or you'd think it was done
                when = f"{sent_at:%H:%M}" if sent_at.date() == datetime.now(IST).date() else f"{sent_at:%d %b %H:%M}"
                self.tg.send(f"⏭ Not done: <code>{html.escape(text[:50])}</code> was sent at {when} while I was "
                             "offline. Send it again if you still want it.", chat_id=chat_id)
            return
        reply = self.handler.handle(text, chat=chat_id, sent_at=sent_at)
        if reply:
            self.tg.send(reply, chat_id=chat_id)  # answer only the chat that asked

    def _record_blocked(self, chat_id: str, who: str, ts: int) -> None:
        """Keep the ids of chats that tried, so one can be copied into TELEGRAM_CHAT_IDS."""
        if self.blocked_path is None:
            return
        try:
            seen = json.loads(self.blocked_path.read_text()) if self.blocked_path.exists() else {}
            seen[chat_id] = {"name": who, "last_message": datetime.fromtimestamp(ts).isoformat(timespec="seconds")}
            self.blocked_path.parent.mkdir(parents=True, exist_ok=True)
            self.blocked_path.write_text(json.dumps(seen, indent=1))
        except (OSError, ValueError) as e:
            log.warning("could not record blocked chat: %s", e)
