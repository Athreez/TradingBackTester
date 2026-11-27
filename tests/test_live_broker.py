"""LiveBroker against a fake INDmoney: nothing here talks to the real API."""
import pickle
from datetime import date, datetime, timedelta

import pytest
import requests

from backtester.engine import run_bar
from backtester.historical_data import HistoricalMarketData
from core.costs import CostModel
from core.models import Exchange, Instrument, OptionType, Order, OrderStatus, OrderType, Side
from core.registry import load_strategy
from core.strategy_base import Context
from data.indmoney_client import IndMoneyError
from live_trader.broker import LiveBroker
from live_trader.runner import LiveBot
from paper_trader.runner import save_state
from test_vix_iron_fly import BASE, DAY, SYMS, store  # noqa: F401 (store is a fixture)

T0 = datetime(2025, 9, 8, 9, 30)


class FakeIndMoney:
    """Order book, GTTs and positions the way INDmoney reports them (numbers as strings)."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.calls: list[tuple[str, dict]] = []
        self.price = lambda sid: 100.0  # security id -> market price
        self.fill_market = True  # market orders trade at once
        self.reject = set()  # security ids whose orders FAIL
        self.reject_sells = set()  # security ids whose next SELL FAILS (e.g. no margin for a naked short)
        self.raise_on_place = None  # exception for the next place call
        self.hide_triggered = False  # a fired GTT's order never shows in the order book (positions only)
        self.refuse_gtt = False
        self._n = 0

    def _row(self, prefix, body, status):
        self._n += 1
        rid = f"{prefix}-{self._n}"
        self.rows[rid] = {"id": rid, "status": status, "traded_qty": 0, "traded_price": "", "extra_info": "",
                          "requested_qty": body["qty"], "remarks": body.get("remarks"), "txn_type": body["txn_type"],
                          "security_id": body["security_id"], "trigger": body.get("trigger_price"),
                          "limit": body.get("trigger_limit_price")}
        return rid

    def _trade(self, rid, price):
        r = self.rows[rid]
        r.update(status="SUCCESS", traded_qty=r["requested_qty"], traded_price=f"{price:.2f}")

    def place_order(self, body):
        self.calls.append(("order", body))
        if self.raise_on_place:
            e, self.raise_on_place = self.raise_on_place, None
            if isinstance(e, tuple):  # (exception, place it anyway)
                rid = self._row("DRV", body, "PENDING")
                self._trade(rid, self.price(body["security_id"]))
                raise e[0]
            raise e
        rid = self._row("DRV", body, "PENDING")
        once = body["txn_type"] == "SELL" and body["security_id"] in self.reject_sells
        if body["security_id"] in self.reject or once:
            self.reject_sells.discard(body["security_id"])
            self.rows[rid].update(status="FAILED", extra_info="Insufficient margin")
        elif self.fill_market:
            self._trade(rid, self.price(body["security_id"]))
        return {"order_id": rid, "order_status": "INITIATED"}

    def place_smart_order(self, body):
        self.calls.append(("gtt", body))
        if self.refuse_gtt:
            raise IndMoneyError("POST /smart/order failed: HTTP 400: trigger price must be greater than CMP")
        rid = self._row("GTT", body, "PENDING")
        return {"order_data": [{"order_id": rid, "order_status": "CREATED"}]}

    def fire(self, gtt_id, price):
        """The GTT's trigger trades: INDmoney creates an order carrying the GTT's remark."""
        g = self.rows[gtt_id]
        g["status"] = "SUCCESS"
        body = {"qty": g["requested_qty"], "remarks": g["remarks"], "txn_type": g["txn_type"],
                "security_id": g["security_id"]}
        rid = self._row("DRV", body, "PENDING")
        self._trade(rid, price)
        if self.hide_triggered:
            self.rows[rid]["remarks"] = None
            self.rows[rid]["hidden"] = True
        return rid

    def cancel_order(self, rid):
        self.calls.append(("cancel", {"id": rid}))
        if self.rows[rid]["status"] not in ("SUCCESS", "FAILED"):
            self.rows[rid]["status"] = "CANCELLED"

    cancel_smart_order = cancel_order

    def order_book(self):
        return [dict(r) for r in self.rows.values() if not r.get("hidden")]

    def positions(self):
        out = {}
        for r in self.rows.values():
            if r["traded_qty"]:
                p = out.setdefault(r["security_id"], {"security_id": r["security_id"], "product": "INTRADAY",
                                                      "net_qty": 0, "day_buy_qty": 0, "day_buy_val": 0.0,
                                                      "day_sell_qty": 0, "day_sell_val": 0.0})
                side = "buy" if r["txn_type"] == "BUY" else "sell"
                p["net_qty"] += r["traded_qty"] if side == "buy" else -r["traded_qty"]
                p[f"day_{side}_qty"] += r["traded_qty"]
                p[f"day_{side}_val"] += r["traded_qty"] * float(r["traded_price"])
        return [{k: str(v) for k, v in p.items()} for p in out.values()]

    def sent(self, kind=None):
        return [b for k, b in self.calls if k != "cancel" and (kind is None or k == kind)]


INST = Instrument("NIFTY25SEP0924000CE", Exchange.NFO, "NIFTY", 75, date(2025, 9, 9), 24000.0, OptionType.CE)
HEDGE = Instrument("NIFTY25SEP0924400CE", Exchange.NFO, "NIFTY", 75, date(2025, 9, 9), 24400.0, OptionType.CE)


@pytest.fixture
def setup(tmp_path):
    fake, clock = FakeIndMoney(), {"now": T0}
    codes = {INST.symbol: "NFO_1", HEDGE.symbol: "NFO_2"}
    b = LiveBroker(fake, codes, CostModel(), 500_000, tmp_path, now=lambda: clock["now"])
    b.start_day(T0.date())
    return b, fake, clock


def order(inst, side, qty=75, tag="", **kw):
    return Order(inst, side, qty, tag=tag, **kw)


def tick(b, clock, seconds=5):
    clock["now"] += timedelta(seconds=seconds)
    b.poll()
    b.send_pending()


def test_shorts_wait_for_the_hedges(setup):
    b, fake, clock = setup
    fake.fill_market = False
    b.place_order(order(HEDGE, Side.BUY, tag="hedge:CE"))
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    assert [x["security_id"] for x in fake.sent()] == ["2"]  # only the hedge went out
    fake._trade("DRV-1", 20.0)
    tick(b, clock)
    assert [(x["security_id"], x["txn_type"]) for x in fake.sent()] == [("2", "BUY"), ("1", "SELL")]
    assert [f.tag for f in b.take_fills()] == ["hedge:CE"]


def test_exit_buys_back_the_short_before_selling_the_hedge(setup):
    b, fake, clock = setup
    b.place_order(order(HEDGE, Side.BUY, tag="hedge:CE"))
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)  # hedge filled: the short goes out
    tick(b, clock)
    assert b.positions()[INST].quantity == -75 and b.positions()[HEDGE].quantity == 75
    fake.fill_market = False
    b.place_order(order(HEDGE, Side.SELL, tag="max-loss"))  # square-off order: hedge first in the book
    b.place_order(order(INST, Side.BUY, tag="max-loss"))
    b.send_pending()
    assert [(x["security_id"], x["txn_type"]) for x in fake.sent()][-1:] == [("1", "BUY")]  # hedge held back
    tick(b, clock)
    assert len(fake.sent()) == 3  # the short's buy-back hasn't filled yet: hedge still waits
    fake._trade("DRV-3", 120.0)
    tick(b, clock)
    assert [(x["security_id"], x["txn_type"]) for x in fake.sent()][-1:] == [("2", "SELL")]
    assert INST not in b.positions()


def test_failed_hedge_means_no_short(setup):
    b, fake, clock = setup
    fake.reject = {"2"}
    b.place_order(order(HEDGE, Side.BUY, tag="hedge:CE"))
    short = b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    assert "Insufficient margin" in b.entry_failed and short.status is OrderStatus.REJECTED
    assert [x["security_id"] for x in fake.sent()] == ["2"]
    assert any("Insufficient margin" in a for a in b.alerts)


def test_stop_is_a_gtt_and_its_fill_is_found_by_remark(setup):
    b, fake, clock = setup
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    stop = b.place_order(order(INST, Side.BUY, tag="sl:CE", order_type=OrderType.STOP_LIMIT,
                               trigger_price=130.03, limit_price=136.5))
    b.send_pending()
    gtt = fake.sent("gtt")[0]
    assert gtt["order_type"] == "TRIGGER" and gtt["trigger_price"] == 130.05 and gtt["trigger_limit_price"] == 136.5
    assert b.open_orders() == [stop]
    fake.fire("GTT-2", 131.0)
    tick(b, clock)
    assert stop.status is OrderStatus.FILLED and b.positions() == {}
    assert [(f.tag, f.price) for f in b.take_fills()] == [("short:CE", 100.0), ("sl:CE", 131.0)]


def test_exit_waits_for_the_stop_cancel_and_never_buys_twice(setup):
    b, fake, clock = setup
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    stop = b.place_order(order(INST, Side.BUY, tag="sl:CE", order_type=OrderType.STOP, trigger_price=130))
    b.send_pending()
    # 14:45: the strategy cancels the stop and buys back -- but the GTT fires before the cancel lands
    fake.fire("GTT-2", 132.0)
    real_cancel = fake.cancel_smart_order
    fake.cancel_smart_order = lambda rid: fake.calls.append(("cancel", {"id": rid}))  # too late: already traded
    b.cancel_order(stop.id)
    exit_ = b.place_order(order(INST, Side.BUY, tag="exit-time"))
    b.send_pending()
    assert len(fake.sent("order")) == 1  # the exit waits for the cancel to resolve
    tick(b, clock)
    assert stop.status is OrderStatus.FILLED and exit_.status is OrderStatus.CANCELLED
    assert len(fake.sent("order")) == 1 and b.positions() == {}
    fake.cancel_smart_order = real_cancel


def test_tightened_stop_replaces_the_old_one(setup):
    b, fake, clock = setup
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    old = b.place_order(order(INST, Side.BUY, tag="sl:CE", order_type=OrderType.STOP, trigger_price=130))
    b.send_pending()
    b.cancel_order(old.id)
    b.place_order(order(INST, Side.BUY, tag="sl:CE", order_type=OrderType.STOP, trigger_price=110))
    b.send_pending()
    assert len(fake.sent("gtt")) == 1  # waits for the cancel
    tick(b, clock)
    assert [g["trigger_price"] for g in fake.sent("gtt")] == [130.0, 110.0] and old.status is OrderStatus.CANCELLED


def test_refused_gtt_closes_at_market(setup):
    b, fake, clock = setup
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    fake.refuse_gtt = True
    b.place_order(order(INST, Side.BUY, tag="sl:CE", order_type=OrderType.STOP, trigger_price=99))
    b.send_pending()
    tick(b, clock)
    assert fake.sent()[-1]["order_type"] == "MARKET" and b.positions() == {}
    assert any("refused" in a for a in b.alerts)


def test_timeout_is_looked_up_by_remark_not_resent(setup):
    b, fake, clock = setup
    fake.raise_on_place = (requests.Timeout("read timed out"), True)  # timed out, but INDmoney placed it
    o = b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    assert o.status is OrderStatus.FILLED and len(fake.sent()) == 1


def test_lost_closing_order_is_sent_again(setup):
    b, fake, clock = setup
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    fake.raise_on_place = requests.ConnectionError("reset")  # never reached INDmoney
    b.place_order(order(INST, Side.BUY, tag="exit-time"))
    b.send_pending()
    tick(b, clock, 40)  # not in the order book after 30s: sent again
    tick(b, clock)
    assert len(fake.sent()) == 3 and b.positions() == {}


def test_stuck_market_order_is_cancelled_and_resent(setup):
    b, fake, clock = setup
    fake.fill_market = False
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock, 61)  # still open after a minute: cancel requested
    tick(b, clock)  # cancel confirmed: remainder sent again
    assert len(fake.sent()) == 2 and fake.rows["DRV-1"]["status"] == "CANCELLED"
    fake._trade("DRV-2", 99.0)
    tick(b, clock)
    assert b.positions()[INST].quantity == -75


def test_positions_book_a_fill_the_order_book_never_shows(setup):
    b, fake, clock = setup
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    b.place_order(order(INST, Side.BUY, tag="sl:CE", order_type=OrderType.STOP, trigger_price=130))
    b.send_pending()
    fake.hide_triggered = True
    fake.fire("GTT-2", 133.0)
    for _ in range(3):
        tick(b, clock, 31)
    assert b.positions() == {} and b.fills()[-1].price == 133.0 and b.halted is None


def test_unexplained_difference_halts_new_entries(setup):
    b, fake, clock = setup
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    fake.rows["DRV-1"]["traded_qty"] = 150  # INDmoney now shows more than the bot ever sold
    for _ in range(4):
        tick(b, clock, 31)
    assert "positions differ" in b.halted
    assert b.place_order(order(HEDGE, Side.BUY, tag="hedge:CE")).status is OrderStatus.REJECTED
    assert any("positions differ" in a for a in b.alerts)


def _short_with_stop(b, fake, clock):
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    stop = b.place_order(order(INST, Side.BUY, tag="sl:CE", order_type=OrderType.STOP_LIMIT,
                               trigger_price=130, limit_price=136.5))
    b.send_pending()
    tick(b, clock)
    return stop


def close_by_hand(fake, qty, price):
    fake._n += 1
    rid = f"DRV-{fake._n}"
    fake.rows[rid] = {"id": rid, "status": "SUCCESS", "traded_qty": qty, "traded_price": f"{price:.2f}",
                      "requested_qty": qty, "remarks": None, "txn_type": "BUY", "security_id": "1", "extra_info": ""}


def test_leg_you_closed_by_hand_is_booked_and_its_stop_cancelled(setup):
    b, fake, clock = setup
    stop = _short_with_stop(b, fake, clock)
    close_by_hand(fake, 75, 90.0)  # you bought it back in the app; the GTT is still waiting
    tick(b, clock, 31)  # seen once: could be order-book lag
    tick(b, clock, 31)  # seen twice: booked as yours, stop cancel requested
    tick(b, clock)  # cancel confirmed
    assert b.positions() == {} and b.fills()[-1].tag == "manual:CE" and b.fills()[-1].price == 90.0
    assert fake.rows["GTT-2"]["status"] == "CANCELLED" and stop.status is OrderStatus.CANCELLED
    assert b.halted is None and any("You closed 75" in a for a in b.alerts)


def test_hedge_you_sold_by_hand_is_booked_at_your_price_when_day_fields_are_null(setup):
    """27 Nov: INDmoney's positions had day_* = null and only buy/sell qty + avg; the bot booked your sale of
    the hedge at its entry price (22.25) instead of your 10.05."""
    b, fake, clock = setup
    fake.price = lambda sid: 22.25
    b.place_order(order(HEDGE, Side.BUY, tag="hedge:CE"))
    b.send_pending()
    tick(b, clock)
    real = fake.positions

    def positions_like_indmoney():  # day_* null, buy/sell totals as qty + avg (as on 27 Nov)
        out = []
        for p in real():
            bq, sq = float(p["day_buy_qty"]), float(p["day_sell_qty"])
            out.append({"security_id": p["security_id"], "product": "INTRADAY", "net_qty": p["net_qty"],
                        "buy_qty": bq, "buy_avg": float(p["day_buy_val"]) / bq if bq else 0,
                        "sell_qty": sq, "sell_avg": float(p["day_sell_val"]) / sq if sq else 0,
                        "day_buy_qty": None, "day_buy_val": None, "day_sell_qty": None, "day_sell_val": None})
        return out

    fake.positions = positions_like_indmoney
    fake._n += 1
    fake.rows[f"DRV-{fake._n}"] = {"id": f"DRV-{fake._n}", "status": "SUCCESS", "traded_qty": 75, "traded_price": "10.05",
                                   "requested_qty": 75, "remarks": None, "txn_type": "SELL", "security_id": "2",
                                   "extra_info": ""}
    tick(b, clock, 31)
    tick(b, clock, 31)
    f = b.fills()[-1]
    assert f.tag == "manual:CE" and f.side is Side.SELL and f.price == pytest.approx(10.05)
    assert b.positions() == {}


def test_part_closed_by_hand_resizes_the_stop(setup):
    b, fake, clock = setup
    b.place_order(order(INST, Side.SELL, qty=75, tag="short:CE"))
    b.send_pending()
    tick(b, clock)
    b.place_order(order(INST, Side.BUY, tag="sl:CE", order_type=OrderType.STOP, trigger_price=130))
    b.send_pending()
    close_by_hand(fake, 25, 95.0)
    tick(b, clock, 31)
    tick(b, clock, 31)
    tick(b, clock)
    assert b.positions()[INST].quantity == -50
    assert [(g["qty"], g["trigger_price"]) for g in fake.sent("gtt")] == [(75, 130.0), (50, 130.0)]


def test_stop_you_cancelled_is_not_put_back(setup):
    b, fake, clock = setup
    stop = _short_with_stop(b, fake, clock)
    fake.rows["GTT-2"]["status"] = "CANCELLED"  # you cancelled it in the app
    tick(b, clock, 31)
    tick(b, clock, 31)
    assert stop.status is OrderStatus.CANCELLED and len(fake.sent()) == 2  # nothing re-sent
    assert b.positions()[INST].quantity == -75 and b.halted is None
    assert any("NO stop-loss" in a for a in b.alerts)


def test_entry_order_you_cancelled_abandons_the_entry(setup):
    b, fake, clock = setup
    fake.fill_market = False
    b.place_order(order(HEDGE, Side.BUY, tag="hedge:CE"))
    short = b.place_order(order(INST, Side.SELL, tag="short:CE"))
    b.send_pending()
    fake.rows["DRV-1"]["status"] = "CANCELLED"
    tick(b, clock)
    assert "cancelled outside the bot" in b.entry_failed and short.status is OrderStatus.REJECTED
    assert len(fake.sent()) == 1


def test_restart_finds_an_unknown_position_and_takes_no_new_entry(setup):
    b, fake, clock = setup
    close_by_hand(fake, 75, 90.0)  # e.g. the bot's state was lost, but INDmoney holds a position
    b.start_day(T0.date())  # what a restart does
    b.poll()
    assert "doesn't know" in b.halted
    assert b.place_order(order(HEDGE, Side.BUY, tag="hedge:CE")).status is OrderStatus.REJECTED
    assert len(fake.sent()) == 0  # and it never touches that position


def test_refusals(setup):
    b, *_ = setup
    assert b.place_order(order(INST, Side.SELL, qty=150)).status is OrderStatus.REJECTED  # 2 lots > max 1
    b.accept_opening = False
    assert b.place_order(order(INST, Side.SELL)).status is OrderStatus.REJECTED  # catch-up bar


def test_state_pickles_without_the_connection(setup, tmp_path):
    b, *_ = setup
    b._quote = lambda i: None
    save_state(tmp_path / "s.pkl", "vix_iron_fly", b, None, None, None, False)
    state = pickle.loads((tmp_path / "s.pkl").read_bytes())["broker"]
    assert "client" not in state and "sent" in state


# ---- the strategy end to end, through LiveBot's sync step -------------------------------------------------

def run_live_day(store, tmp_path, reject=(), reject_sells=(), **params):
    """A full session: strategy -> LiveBroker -> fake INDmoney, synced the way LiveBot syncs every poll."""
    data = HistoricalMarketData(store, "1minute")
    codes = {sym: f"NFO_{i}" for i, sym in enumerate(SYMS.values(), 100)}
    by_sid = {c.split("_")[1]: s for s, c in codes.items()}
    clock = {"now": datetime.fromisoformat(f"{DAY} 09:15")}
    fake = FakeIndMoney()
    fake.reject = {codes[sym].split("_")[1] for sym in reject}
    fake.reject_sells = {codes[sym].split("_")[1] for sym in reject_sells}

    fake.price = lambda sid: float(_candles(store, by_sid[sid]).loc[:data.now()].iloc[-1]["close"])
    broker = LiveBroker(fake, codes, CostModel(), 500_000, tmp_path, now=lambda: clock["now"])
    broker.start_day(date.fromisoformat(DAY))
    broker._quote = lambda inst: data.bar_at(inst, data.now())
    strategy, _ = load_strategy("vix_iron_fly", {**BASE, "on_stop_loss": "exit_side", **params})
    bot = LiveBot.__new__(LiveBot)
    bot.broker, bot.strategy, bot.notifier = broker, strategy, None
    bot._log_new_fills = lambda **kw: None
    bot._save = lambda: None
    ctx = Context(data, broker)

    for ts in data.index_frame("NIFTY").index:
        ts = ts.to_pydatetime()
        clock["now"] = ts + timedelta(minutes=1, seconds=5)
        for gid, r in list(fake.rows.items()):  # GTTs fire on INDmoney's side when the price gets there
            if gid.startswith("GTT") and r["status"] == "PENDING":
                bar = _candles(store, by_sid[r["security_id"]]).loc[ts]
                if bar["high"] >= r["trigger"]:
                    fake.fire(gid, min(bar["close"], r["limit"]))
        run_bar(strategy, ctx, broker, data, ts)
        bot._sync_broker(ctx)
        bot._sync_broker(ctx)
    return broker, fake, strategy, codes


def test_iron_fly_day_through_the_live_broker(store, tmp_path):  # noqa: F811
    broker, fake, strategy, codes = run_live_day(store, tmp_path)
    first = [(b["txn_type"], b["security_id"]) for b in fake.sent()[:4]]
    assert first[:2] == [("BUY", codes[SYMS[("CE", 24400)]][4:]), ("BUY", codes[SYMS[("PE", 23600)]][4:])]
    assert {t for t, _ in first[2:]} == {"SELL"}
    gtts = fake.sent("gtt")
    assert len(gtts) == 2 and all(g["order_type"] == "TRIGGER" for g in gtts)
    tags = [f.tag for f in broker.fills()]
    assert tags.count("sl:CE") == 1 and "hedge-exit:CE" in tags and tags.count("exit-time") == 2
    assert broker.positions() == {} and broker.working() == [] and not broker.alerts
    assert {p["net_qty"] for p in fake.positions()} == {"0"}


@pytest.mark.parametrize("no_margin", [False, True])
def test_other_hedge_sold_after_a_stop_live(store, tmp_path, no_margin, caplog):  # noqa: F811
    """sell_other_hedge_on_sl live: INDmoney decides on margin. Rejected -> the hedge stays, isn't retried,
    and is closed with the rest at 14:45."""
    hpe = SYMS[("PE", 23600)]
    broker, fake, strategy, codes = run_live_day(store, tmp_path, reject_sells=[hpe] if no_margin else [],
                                                 sell_other_hedge_on_sl=True,
                                                 naked_margin={"capital": 0})  # ignored live
    tags = [(f.tag, f.instrument.symbol) for f in broker.fills()]
    sid = codes[hpe][4:]
    hedge_sells = [b for b in fake.sent() if b["txn_type"] == "SELL" and b["security_id"] == sid]
    if no_margin:
        assert ("hedge-drop:PE", hpe) not in tags and ("exit-time", hpe) in tags
        assert len(hedge_sells) == 2  # the rejected drop (once, no retries) + the 14:45 exit
        assert "keeping that hedge" in caplog.text and "Could not" not in caplog.text
    else:
        assert ("hedge-drop:PE", hpe) in tags and ("exit-time", hpe) not in tags
        assert len(hedge_sells) == 1 and "ALERT" not in caplog.text
    assert broker.positions() == {} and broker.working() == []
    assert {p["net_qty"] for p in fake.positions()} == {"0"}


def _candles(store, symbol):
    return store.load_candles("1minute", "NFO", symbol)


def test_rejected_hedge_closes_the_other_and_never_sells(store, tmp_path):  # noqa: F811
    broker, fake, strategy, codes = run_live_day(store, tmp_path, reject=[SYMS[("PE", 23600)]])
    assert not any(b["txn_type"] == "SELL" and b["security_id"] in {codes[SYMS[("CE", 24000)]][4:],
                                                                   codes[SYMS[("PE", 24000)]][4:]}
                   for b in fake.sent())
    assert [f.tag for f in broker.fills()] == ["hedge:CE", "entry-failed"]
    assert broker.positions() == {} and strategy.state == "DONE" and "entry abandoned" in strategy.note


def test_only_four_entry_orders_a_day(setup):
    b, fake, clock = setup
    for _ in range(4):
        assert b.place_order(order(HEDGE, Side.BUY, tag="hedge:CE")).status is OrderStatus.PENDING
        b.send_pending()
        tick(b, clock)
    fifth = b.place_order(order(HEDGE, Side.BUY, tag="hedge:CE"))
    assert fifth.status is OrderStatus.REJECTED and "LIVE_MAX_ENTRY_ORDERS" in b.alerts[-1]
    b.place_order(order(HEDGE, Side.SELL, tag="exit-time"))  # exits are never blocked
    b.send_pending()
    tick(b, clock)
    assert b.positions()[HEDGE].quantity == 225  # 4 bought, 1 lot sold back


def test_in_flight_only_while_something_is_about_to_change(setup):
    b, fake, clock = setup
    fake.fill_market = False
    assert not b.in_flight()
    b.place_order(order(INST, Side.SELL, tag="short:CE"))
    assert b.in_flight()  # queued
    b.send_pending()
    assert b.in_flight()  # market order working
    fake._trade("DRV-1", 100.0)
    tick(b, clock)
    stop = b.place_order(order(INST, Side.BUY, tag="sl:CE", order_type=OrderType.STOP, trigger_price=130))
    b.send_pending()
    assert not b.in_flight()  # a GTT resting at its trigger: normal 5 s polling is enough
    stop.triggered_at = clock["now"]
    assert b.in_flight()  # its trigger traded: watch closely


def test_live_bot_follows_orders_every_second_between_polls(monkeypatch):
    import live_trader.runner as live
    bot = live.LiveBot.__new__(live.LiveBot)
    flight = iter([True, True, False, False, False])
    bot.broker = type("B", (), {"in_flight": lambda self: next(flight)})()
    synced, slept = [], []
    bot._sync_broker = lambda ctx: synced.append(1)
    t = {"now": 0.0}
    monkeypatch.setattr(live._time, "monotonic", lambda: t["now"])
    monkeypatch.setattr(live.paper, "_pause", lambda s: (slept.append(s), t.__setitem__("now", t["now"] + s)))
    bot._wait(None, 5)
    assert slept == [1, 1, 1, 1, 1] and len(synced) == 2  # synced only while something was in flight


def test_live_bot_checks_max_loss_on_live_prices():
    from types import SimpleNamespace
    seen = []
    bot = LiveBot.__new__(LiveBot)
    bot.strategy = SimpleNamespace(max_loss=2000, state="OPEN",
                                   check_max_loss=lambda ctx, clock, prices: seen.append(prices))
    bot.broker = SimpleNamespace(positions=lambda: {INST: object(), HEDGE: object()},
                                 codes={INST.symbol: "NFO_1", HEDGE.symbol: "NFO_2"})
    bot.client = SimpleNamespace(ltp=lambda codes: {"NFO_1": 131.5, "NFO_2": 4.2})
    bot._check_max_loss(None)
    assert seen == [{INST: 131.5, HEDGE: 4.2}]
    bot.client = SimpleNamespace(ltp=lambda codes: {"NFO_1": 131.5})  # a quote missing: leave it to the bar close
    bot._check_max_loss(None)
    assert len(seen) == 1
