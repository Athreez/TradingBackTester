"""Real-money trading bot: the paper bot's loop with a LiveBroker (live_trader/broker.py) placing INDmoney orders.

Usage: python -m live_trader.runner          (needs LIVE_TRADING_ENABLED=yes in .env)
       python -m live_trader.runner --once   (exit after today's session)

Same strategy, candle feed, Telegram messages and commands as the paper bot. Journals go to
live_trader/logs/ (fills.csv, daily.csv, equity.csv, orders.csv, events.csv, live_YYYYMMDD.log) and state
to live_trader/state/. It takes the paper bot's lock, so the two never run at once: they would share (and
fight over) one INDmoney login.

.env: LIVE_MAX_LOTS (default 1) caps every order; LIVE_MAX_ENTRY_ORDERS (default 4) caps entry orders a day
(stops, exits and retries are never blocked).
"""
from __future__ import annotations

import argparse
import logging
import time as _time
from datetime import date, datetime, timedelta
from pathlib import Path

from core.config import env, load_env
from core.logsafe import protect_handlers
from core.strategy_base import Context
from live_trader import figures as ind
from live_trader.broker import LiveBroker
from paper_trader import runner as paper
from paper_trader.runner import PaperBot, ist_now, setup_day_logfile

HERE = Path(__file__).parent
FAST_POLL_SECONDS = 1  # while an order is in flight, read INDmoney's order book this often
CLOSE_POLLS = 6  # day end: polls (POLL_SECONDS apart) waiting for INDmoney to confirm the cancels
INDMONEY_EVERY = timedelta(seconds=30)  # how often INDmoney's funds / positions figures are read

log = logging.getLogger("live")


class LiveBot(PaperBot):
    broker: LiveBroker

    def __init__(self, strategy_name: str, capital: float | None):
        self._ind: dict | None = None  # INDmoney's latest figures (live_trader/figures.py)
        self._ind_at: datetime | None = None
        super().__init__(strategy_name, capital)
        self.broker.attach(self.client, {}, ist_now)
        self.broker._quote = lambda inst: None  # set to the day's candles in _run_day

    def _indmoney(self, force: bool = False) -> dict | None:
        """Today's P&L from the bot's own orders only (live_trader/figures.bot_figures): their fill prices as
        INDmoney reports them, open legs at INDmoney's live prices. Trades made outside the bot on the same
        account are not counted. Refreshed at most every 30 s; during the session each refresh is also
        logged, for the dashboard's intraday chart."""
        now = ist_now()
        if not force and self._ind_at and now - self._ind_at < INDMONEY_EVERY:
            return self._ind
        self._ind_at = now  # also after a failure: don't retry on every poll
        b = getattr(self, "broker", None)
        if b is None:
            return self._ind
        try:
            positions = b.positions()
            codes = {b.codes[i.symbol]: i for i in positions if i.symbol in getattr(b, "codes", {})}
            prices = {codes[c]: p for c, p in self.client.ltp(list(codes)).items()} if codes else {}
        except Exception as e:  # open legs are then valued at their average price until the next read
            log.warning("could not read live prices for the P&L: %s", e)
            prices = {}
        try:
            funds = self.client.funds() or {}
        except Exception as e:  # only the available balance comes from /funds
            log.debug("could not read INDmoney's funds: %s", e)
            funds = {}
        today = [f for f in b.fills() if f.ts.date() == now.date()]
        self._ind = ind.bot_figures(today, positions, prices, now, self.costs.brokerage_per_order, funds)
        if now.weekday() < 5 and paper.SESSION_START <= now.time() <= paper.SESSION_END:
            f = self._ind
            ind.append(self.log_dir, ind.INTRADAY, {"ts": now.isoformat(timespec="seconds"), "net": round(f["net"], 2),
                                                    "realized": f["realized"], "unrealized": f["unrealized"],
                                                    "charges": round(f["brokerage"] + f["charges"], 2)})
        return self._ind

    def _paths(self):
        return HERE / "state" / "state.pkl", HERE / "state" / "live.json", HERE / "logs"

    def _new_broker(self) -> LiveBroker:
        log.info("New LIVE account record: capital %.0f, strategy %s", self.capital, self.strategy_name)
        return LiveBroker(self.client, {}, self.costs, self.capital, self.log_dir, now=ist_now,
                          max_lots=int(env("LIVE_MAX_LOTS", "1")), max_entries=int(env("LIVE_MAX_ENTRY_ORDERS", "4")))

    def _broker_class(self) -> type:
        return LiveBroker

    def _mirror_wanted(self) -> bool:
        return False  # the orders are real: nothing to mirror

    def _setup_logfile(self, today: date) -> None:
        setup_day_logfile(self.log_dir, today, prefix="live")

    def _snapshot_extra(self) -> dict:
        b = self.broker
        return {"mode": "live", "mirror": "not used (live trading)", "halted": b.halted, "indmoney": self._indmoney(),
                "start_capital": self.capital, "capital": ind.capital(self.log_dir, self.capital),
                "live_orders": [{"tag": b._by_id[s.order_id].tag, "symbol": b._by_id[s.order_id].instrument.symbol,
                                 "side": b._by_id[s.order_id].side.value, "qty": s.qty, "kind": s.kind,
                                 "filled": s.filled, "price": s.avg_price, "done": s.done,
                                 "status": ", ".join(s.statuses.values()) or ("unknown" if s.unknown else "sent")}
                                for s in b.sent.values() if b.day and s.sent_at.date() == b.day]}

    # ---- broker hooks ---------------------------------------------------

    def _start_broker_day(self, feed, data, today: date) -> None:
        """Before anything is traded: read INDmoney's orders and positions, book what happened while the bot
        was away (stops that fired, legs you closed, orders you cancelled), and say what it will do next."""
        self.broker.attach(self.client, feed._symbol_to_code, ist_now)
        self.broker.start_day(today)
        self.broker.poll()  # order book first, then the positions check (acts at once after a start)
        self._drain_alerts()
        now = ist_now().time()
        if self.notifier and paper.SESSION_START <= now < paper.SESSION_END:  # a restart during the session
            self.notifier.alert(self._state_report())

    def _state_report(self) -> str:
        b, s = self.broker, self.strategy
        legs = ", ".join(f"{i.symbol} {p.quantity:+d}" for i, p in b.positions().items()) or "none"
        stops = ", ".join(f"{o.instrument.symbol} @ {o.trigger_price:.2f}" for o in b.open_orders()
                          if o.trigger_price is not None) or "none"
        bare = [i.symbol for i, p in b.positions().items() if p.quantity < 0 and not any(
            o.instrument == i and o.trigger_price is not None for o in b.open_orders())]
        state = getattr(s, "state", "IDLE")
        if b.halted:
            nxt = f"no new entries today ({b.halted})"
        elif state == "OPEN" or b.positions():
            nxt = f"managing the open legs, exit at {self._day_times()['exit']}"
        elif state == "DONE":
            nxt = "done for today"
        else:
            nxt = f"entry at {self._day_times()['entry']} if VIX allows (not if that time has passed)"
        return (f"Checked INDmoney. Open legs: {legs}. Stop-losses: {stops}."
                + (f" ⚠️ No stop-loss on: {', '.join(bare)}." if bare else "") + f" Next: {nxt}.")

    def _before_bar(self, live: bool) -> None:
        self.broker.accept_opening = live  # never open positions from bars replayed after a late start

    def _sync_broker(self, ctx: Context) -> None:
        """Every poll and after every bar: read INDmoney, hand fills to the strategy, send what is queued."""
        b = self.broker
        b.poll()
        if ctx.data._now is None:  # no bar yet (just restarted): fills wait for the first bar, which hands
            b.send_pending()       # them to the strategy through run_bar with the clock set
            self._drain_alerts()
            self._save()
            return
        for fill in b.take_fills():
            self.strategy.on_fill(ctx, fill)
        self._check_max_loss(ctx)
        if b.entry_failed:
            self._abandon_entry(ctx)
        b.send_pending()
        self._log_new_fills()
        self._drain_alerts()
        self._save()

    def _wait(self, ctx: Context, seconds: float) -> None:
        """Instead of idling between polls, follow orders in flight every second: the shorts go out about a
        second after the hedges fill, and an exit about a second after its stop's cancel is confirmed."""
        end = _time.monotonic() + seconds
        while (left := end - _time.monotonic()) > 0:
            paper._pause(min(left, FAST_POLL_SECONDS))
            if self.broker.in_flight():
                self._sync_broker(ctx)

    def _check_max_loss(self, ctx: Context) -> None:
        """The strategy's trailing max loss on live option prices at every poll (every 5 s, every second
        while orders are in flight), instead of only at each minute's close."""
        s, b = self.strategy, self.broker
        if getattr(s, "max_loss", None) is None or getattr(s, "state", None) != "OPEN":
            return
        positions = b.positions()
        codes = {b.codes[i.symbol]: i for i in positions if i.symbol in b.codes}
        if not codes or len(codes) < len(positions):
            return
        try:
            quotes = self.client.ltp(list(codes))
        except Exception as e:  # the bar-close check still runs
            log.debug("live prices for the max-loss check failed: %s", e)
            return
        if len(quotes) == len(codes):
            s.check_max_loss(ctx, ist_now(), {codes[c]: p for c, p in quotes.items()})

    def _abandon_entry(self, ctx: Context) -> None:
        """An entry leg failed: close whatever did fill and stop for the day (never hold an unhedged fly)."""
        if self.strategy.state != "DONE":
            self.strategy.state = "DONE"
            self.strategy.note = (getattr(self.strategy, "note", "") or "") + f"; entry abandoned: {self.broker.entry_failed}"
            log.error("entry abandoned: %s", self.broker.entry_failed)
            if self.notifier:
                self.notifier.alert(f"Entry abandoned: {self.broker.entry_failed}. Closing what filled.")
        ctx.cancel_all()
        if self.broker.positions() and not self.broker._pending:
            ctx.square_off_all(tag="entry-failed")

    def _before_close(self, ctx: Context) -> None:
        b = self.broker
        b.cancel_everything()  # GTT stops would otherwise stay live on INDmoney for a year
        for _ in range(CLOSE_POLLS):
            b.poll()
            if not b.working():
                break
            paper._pause(paper.POLL_SECONDS)
        for fill in b.take_fills():
            self.strategy.on_fill(ctx, fill)
        b.reconcile()
        if b.working():
            b._alert("Orders still open on INDmoney after the close: " + ", ".join(
                f"{b._by_id[s.order_id].tag} {b._by_id[s.order_id].instrument.symbol}" for s in b.working())
                + ". Cancel them in the INDmoney app.")
        if b.positions():
            b._alert("Positions still open after the close: " + ", ".join(
                f"{i.symbol} {p.quantity}" for i, p in b.positions().items()) + ". Check the INDmoney app.")
        self._log_new_fills()
        self._drain_alerts()
        if self.last_bar and self.last_bar.date() == self.day:  # a trading day (not a holiday): record it
            fig = self._indmoney(force=True)
            if fig:
                ind.append(self.log_dir, ind.DAILY, ind.daily_row(self.day, fig, traded=any(f.ts.date() == self.day for f in b.fills())))

    def _send_day_summary(self, today: date, row: dict) -> None:
        """The day's result as INDmoney reports it."""
        fig = self._indmoney()
        if fig is None:
            return super()._send_day_summary(today, row)
        self.notifier.indmoney_day_summary(today, fig, ind.total_since_start(self.log_dir, fig, today), self.strategy,
                                           capital=ind.capital(self.log_dir, self.capital))  # today's row is in

    def _drain_alerts(self) -> None:
        alerts, self.broker.alerts = self.broker.alerts, []
        for text in alerts:
            if self.notifier:
                self.notifier.alert(f"LIVE: {text}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--once", action="store_true", help="exit after today's session")
    args = p.parse_args()

    load_env()
    logging.basicConfig(level=env("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    protect_handlers()
    if env("LIVE_TRADING_ENABLED") != "yes":
        raise SystemExit("LIVE_TRADING_ENABLED is not 'yes' in .env -- refusing to trade real money.")
    name = env("STRATEGY")
    if not name:
        raise SystemExit("Set STRATEGY in .env (see .env.example)")
    capital = float(env("CAPITAL")) if env("CAPITAL") else None
    lock = paper._single_instance_lock()  # noqa: F841 (same lock as the paper bot: one INDmoney login)
    bot = LiveBot(name, capital)
    bot.start_commands()
    bot.announce_start()
    if bot.notifier:
        bot.notifier.alert(f"LIVE bot started ({name}, max {bot.broker.max_lots} lot per order). Real money.")
    bot.run(once=args.once)


if __name__ == "__main__":
    main()
