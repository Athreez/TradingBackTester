"""Intraday iron fly on the nearest weekly expiry, gated by India VIX (see README.md).

At entry_time: buy hedges at ATM +/- hedge_distance, sell ATM CE + PE.
Each short leg gets a stop-loss at entry * (1 + stop_loss_pct/100). When one
fires: `exit_all` (default) squares off every remaining leg and stops for the
day; `exit_side` only sells that side's hedge. Anything left is squared off at exit_time.
Each day trades the `schedule` underlying whose weekly expiry comes soonest (ties: first listed), so the
choice follows the exchanges' expiry weekdays as they change (NIFTY Tue / SENSEX Thu since Sep 2025).
"""
from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

from core.models import Fill, Instrument, OptionType, Order, OrderType, Side
from core.strategy_base import Context, Strategy
from data.underlyings import get_underlying

log = logging.getLogger(__name__)


def _tick(price: float, tick: float = 0.05) -> float:
    """Round to the exchange tick size (INDmoney GTT triggers must be tick multiples)."""
    return round(round(price / tick) * tick, 2)


def _matches(regime: dict, vix: float) -> bool:
    below, above = regime.get("vix_below"), regime.get("vix_above")
    return (below is None or vix < below) and (above is None or vix > above)


class VixIronFly(Strategy):
    def __init__(self, params):
        super().__init__(params)
        self.entry_time = time.fromisoformat(params["entry_time"])
        self.exit_time = time.fromisoformat(params["exit_time"])
        self.entry_window = timedelta(minutes=int(params.get("entry_window_minutes", 5)))
        self.sl_pct = float(params["stop_loss_pct"]) / 100
        self.skip_expiry_day = bool(params.get("skip_expiry_day", False))
        self.vix_min = params.get("vix_min")  # trade only if India VIX at entry is within [vix_min, vix_max]
        self.vix_max = params.get("vix_max")
        # Optional VIX regimes: first match sets the day's SL; no match -> no trade.
        # e.g. [{vix_below: 11, stop_loss_pct: 40}, {vix_above: 14, stop_loss_pct: 30}]
        self.vix_regimes = params.get("vix_regimes") or []
        # A hedge strike is liquid if each of the last `lookback` 1-min bars before entry traded and
        # together they traded at least `min_lots` lots; otherwise fall back to the nearest round strike.
        liq = params.get("hedge_liquidity") or {}
        self.liq_lookback = int(liq.get("lookback_minutes", 5))
        self.liq_min_lots = float(liq.get("min_lots", 0))
        self.on_stop_loss = params.get("on_stop_loss", "exit_all")
        # Stop-loss order: SL-M (`market`) or INDmoney GTT-style stop-limit (`limit`) with the limit
        # `limit_buffer_pct` above the trigger; a triggered stop still unfilled after
        # `chase_after_minutes` is cancelled and replaced by a market buy.
        stop = params.get("stop_order") or {}
        self.stop_type = stop.get("type", "market")
        if self.stop_type not in ("market", "limit"):
            raise ValueError("stop_order.type must be 'market' or 'limit'")
        self.stop_buffer = float(stop.get("limit_buffer_pct", 5)) / 100
        self.chase_after = timedelta(minutes=int(stop.get("chase_after_minutes", 1)))
        if self.on_stop_loss not in ("exit_all", "exit_side"):
            raise ValueError("on_stop_loss must be 'exit_all' or 'exit_side'")
        # exit_side only: once one short is stopped, move the other short's stop to this % above its
        # entry price (0 = breakeven; null = leave it where it is).
        self.other_stop_pct = params.get("other_stop_after_sl_pct")
        # exit_side only: once one short is stopped, also sell the *other* side's hedge (the surviving short
        # runs naked with its own stop) when the account has the margin for a naked short. Backtests estimate
        # it with `naked_margin`; live, INDmoney decides: a rejected sell keeps the hedge, nothing is retried.
        self.drop_other_hedge = bool(params.get("sell_other_hedge_on_sl", False))
        nm = params.get("naked_margin") or {}
        self.nm_capital = float(nm.get("capital", 225000))
        self.nm_pct = float(nm.get("pct_of_notional", 9)) / 100
        self.nm_expiry_extra = float(nm.get("expiry_day_extra_pct", 2)) / 100
        # false = naked short straddle (no protective wings): same entry, stops and exit, shorts only.
        self.use_hedges = bool(params.get("use_hedges", True))
        self.short_px: dict[str, float] = {}
        self.schedule: dict[str, dict] = params["schedule"]
        # Trade only when the chosen expiry is at most this many calendar days away (null = any).
        self.max_dte = params.get("max_days_to_expiry")
        # Optional stop-loss by calendar days to expiry, e.g. {0: 40, 1: 30}: overrides stop_loss_pct and the
        # VIX regimes' stop on those days (a VIX no-trade band still applies). null = off.
        self.dte_sl = {int(k): float(v) for k, v in (params.get("dte_stop_loss_pct") or {}).items()}
        # Days to expiry on which the VIX rule (vix_min / vix_max / vix_regimes) applies, e.g. [1]; on other
        # days the trade goes ahead whatever VIX is. null = every day.
        vix_days = params.get("vix_rule_days")
        self.vix_days = None if vix_days is None else {int(d) for d in vix_days}
        # Stop-loss % when no India VIX is available at entry (INDmoney and NSE both down); null = no trade.
        missing = params.get("vix_unavailable_stop_loss_pct")
        self.vix_missing_sl = None if missing is None else float(missing)
        # Trailing max loss on the day's total P&L (all legs: closed + open at the last candle, before charges):
        # exit everything once P&L <= max(-max_loss, peak - max_loss). trail_max_loss_to: the highest the
        # floor may trail to (e.g. 0 = stop at break-even; null = keep trailing). null max_loss = off.
        max_loss = params.get("max_loss_rupees")
        self.max_loss = None if max_loss is None else float(max_loss)
        cap = params.get("trail_max_loss_to")
        self.trail_cap = None if cap is None else float(cap)
        self.day_cash, self.day_peak = 0.0, 0.0
        self._day: date | None = None

    def _pick_underlying(self, ctx: Context, today: date) -> tuple[str, dict] | None:
        """The scheduled underlying with the soonest live expiry."""
        best = None
        for underlying, cfg in self.schedule.items():
            expiries = [e for e in ctx.data.expiries(underlying) if e >= today]
            if expiries and (best is None or expiries[0] < best[0]):
                best = (expiries[0], underlying, cfg)
        return best and (best[1], best[2])

    @staticmethod
    def _hedge_distance(underlying: str, cfg: dict, spot: float) -> float:
        """Points from ATM to each hedge: `hedge_pct` of spot rounded to the strike step (at least one
        step), or a fixed `hedge_distance`."""
        if "hedge_pct" not in cfg:
            return cfg["hedge_distance"]
        step = get_underlying(underlying).strike_step
        return max(step, round(spot * float(cfg["hedge_pct"]) / 100 / step) * step)

    def _chase_stops(self, ctx: Context, clock: datetime) -> None:
        """A stop-limit that triggered but price ran past its limit: replace it with a market buy."""
        for order in ctx.broker.open_orders():
            if order.tag.startswith("sl:") and order.triggered_at and clock - order.triggered_at >= self.chase_after:
                ctx.broker.cancel_order(order.id)
                ctx.buy(order.instrument, self.lots, tag=order.tag)
                log.info("%s: %s stop-limit unfilled since %s, chasing at market", self._day, order.instrument.symbol,
                         f"{order.triggered_at:%H:%M}")

    def _is_liquid(self, ctx: Context, inst: Instrument) -> bool:
        bars = ctx.data.history(inst, self.liq_lookback)
        bars = bars[bars.index.date == self._day]
        return (len(bars) == self.liq_lookback and bool((bars["volume"] > 0).all())
                and bars["volume"].sum() >= self.liq_min_lots * inst.lot_size)

    def _pick_hedge(self, ctx: Context, underlying: str, cfg: dict, expiry: date, atm: float,
                    target: float, option_type: OptionType) -> tuple[Instrument | None, str]:
        """The target strike if liquid, else the nearest liquid round strike (ties: nearer ATM)."""
        inst = ctx.data.find_option(underlying, expiry, target, option_type)
        if inst is None:
            return None, f"{target:.0f}{option_type.value} not listed"
        if self.liq_min_lots <= 0 or self._is_liquid(ctx, inst):
            return inst, ""
        why = f"{target:.0f}{option_type.value} illiquid"
        step = cfg.get("round_strike")
        if not step:
            return None, why
        below = target // step * step
        rounds = [k for k in (below, below + step) if k != target and (k > atm if option_type is OptionType.CE else k < atm)]
        for k in sorted(rounds, key=lambda k: (abs(k - target), abs(k - atm))):
            alt = ctx.data.find_option(underlying, expiry, k, option_type)
            if alt is not None and self._is_liquid(ctx, alt):
                return alt, f"{why}, used {k:.0f}{option_type.value}"
        return None, f"{why}, no liquid round strike"

    def entry_at(self, day: date | None) -> time:
        """Entry time on `day`: the config's, unless the bot set a one-day override (Telegram /startTime)."""
        o = (getattr(self, "time_overrides", None) or {}).get("entry")
        return o[1] if o and o[0] == day else self.entry_time

    def exit_at(self, day: date | None) -> time:
        """Exit time on `day`: the config's, unless the bot set a one-day override (Telegram /endTime)."""
        o = (getattr(self, "time_overrides", None) or {}).get("exit")
        return o[1] if o and o[0] == day else self.exit_time

    def _reset_day(self, ctx: Context, today: date) -> None:
        self._day = today
        self.state = "IDLE"  # IDLE -> OPEN -> DONE
        self.today = self._pick_underlying(ctx, today)  # (underlying, cfg) or None
        self.hedges: dict[OptionType, Instrument] = {}
        self.lots = 0
        self.short_px = {}
        self.day_cash, self.day_peak = 0.0, 0.0  # premium received - paid today; best P&L so far
        self.day_sl_pct = self.sl_pct
        self.day_vix: float | None = None
        self.note = "no expiry data for any underlying" if self.today is None else "waiting for entry time"

    # ---- lifecycle ------------------------------------------------------

    def on_bar(self, ctx: Context) -> None:
        clock = ctx.data.bar_end()
        if clock.date() != self._day:
            self._reset_day(ctx, clock.date())
        if self.today is None or self.state == "DONE":
            return

        entry_time, exit_time = self.entry_at(self._day), self.exit_at(self._day)
        if self.state == "IDLE" and entry_time <= clock.time() < exit_time:
            if getattr(self, "paused", False):  # set by the paper bot's Telegram /pause
                self.state = "DONE"
                self.note = "entry skipped: paused with /pause"
                return
            if clock - datetime.combine(clock.date(), entry_time) > self.entry_window:
                self.state = "DONE"  # session started late (e.g. Muhurat trading): no trade today
                self.note = "session started after the entry window, no trade"
                return
            self._enter(ctx)
        elif self.state == "OPEN" and clock.time() < exit_time:
            if self.max_loss is not None and self.check_max_loss(ctx, clock):
                return
            self._chase_stops(ctx, clock)
        elif self.state == "OPEN" and clock.time() >= exit_time:
            ctx.cancel_all()
            ctx.square_off_all(tag="exit-time")
            self.state = "DONE"
            self.note += f"; exited at {clock:%H:%M}"

    def day_pnl(self, ctx: Context, prices: dict[Instrument, float] | None = None) -> float:
        """Today's P&L across all legs: premium in - premium out, plus open legs at `prices` (the live bot's
        latest quotes) or else their last candle's close."""
        open_value = 0.0
        for inst, pos in ctx.broker.positions().items():
            price = (prices or {}).get(inst)
            if price is None:
                bar = ctx.data.last_bar(inst)
                price = bar.close if bar else pos.avg_price
            open_value += pos.quantity * price
        return self.day_cash + open_value

    def _floor(self) -> float:
        floor = self.day_peak - self.max_loss
        if self.trail_cap is not None:
            floor = min(floor, self.trail_cap)
        return max(floor, -self.max_loss)

    def check_max_loss(self, ctx: Context, clock: datetime, prices: dict[Instrument, float] | None = None) -> bool:
        """Exit everything if today's P&L is at or below the trailing floor. Called on every bar's close, and by
        the live bot on every poll with live prices (so a fast market overshoots by seconds, not a minute)."""
        if self.max_loss is None or self.state != "OPEN":
            return False
        pnl = self.day_pnl(ctx, prices)
        self.day_peak = max(self.day_peak, pnl)
        floor = self._floor()
        if pnl > floor:
            return False
        ctx.cancel_all()
        ctx.square_off_all(tag="max-loss")
        self.state = "DONE"
        self.note += f"; max loss hit at {clock:%H:%M:%S} (P&L {pnl:,.0f}, best {self.day_peak:,.0f}, floor {floor:,.0f})"
        log.info("%s: %s", self._day, self.note)
        return True

    def before_bar_fills(self, ctx: Context, ts: datetime) -> None:
        """Backtests (SimBroker): was the max-loss floor reached *inside* this minute? The live bot checks
        every few seconds, so a 1-minute backtest that only looks at closes overshoots on fast days.

        Two consistent paths are tried: the market rising through the minute (calls from open to high, puts
        from open to low) and falling (the reverse), every leg moving linearly together. Along a path a pending
        stop fills at its trigger when reached; if the day's P&L reaches the floor, every remaining leg is
        closed at its price there and the remaining orders are cancelled (the path reaching it first wins).
        If neither path reaches the floor, the bar is processed normally."""
        if self.max_loss is None or getattr(self, "state", None) != "OPEN" or not hasattr(ctx.broker, "fill_now"):
            return
        bars = {}
        for inst, pos in ctx.broker.positions().items():
            bar = ctx.data.bar_at(inst, ts)
            if bar is None:
                return  # a leg didn't trade this minute: can't place the path
            bars[inst] = (pos.quantity, bar)
        if not bars:
            return
        floor = self._floor()
        stops = {o.instrument: o for o in ctx.broker.open_orders() if o.trigger_price is not None and o.side is Side.BUY}
        hits = [h for h in (self._path_to_floor(bars, stops, floor, up) for up in (True, False)) if h]
        if hits:
            _, stops_hit, closes = min(hits, key=lambda h: h[0])
            self._exit_inside_bar(ctx, ts, stops_hit, closes, floor)

    def _path_to_floor(self, bars: dict, stops: dict, floor: float, up: bool):
        """(where along the minute the floor is reached, stops filled before it, legs to close at what price),
        or None, for the market moving up (calls to their high, puts to their low) or down through the minute."""
        legs = []  # [instrument, signed qty, open, end of this path]
        for inst, (qty, bar) in bars.items():
            rises = (inst.option_type is OptionType.CE) == up
            legs.append([inst, qty, bar.open, bar.high if rises else bar.low])
        events = []  # (t, leg, stop): where a short's stop is reached on this path
        for leg in legs:
            o = stops.get(leg[0])
            if o is None or leg[1] >= 0:
                continue
            if leg[2] >= o.trigger_price:
                events.append((0.0, leg, o))
            elif leg[3] >= o.trigger_price:
                events.append(((o.trigger_price - leg[2]) / (leg[3] - leg[2]), leg, o))
        events.sort(key=lambda e: e[0])

        def price(leg, t):
            return leg[2] + t * (leg[3] - leg[2])

        cash, active, done, t_prev = self.day_cash, list(legs), [], 0.0
        for t_next, leg, stop in events + [(1.0, None, None)]:
            p0 = cash + sum(l[1] * price(l, t_prev) for l in active)
            p1 = cash + sum(l[1] * price(l, t_next) for l in active)
            if p1 <= floor:
                t_hit = t_prev if p0 <= floor else t_prev + (floor - p0) / (p1 - p0) * (t_next - t_prev)
                return t_hit, done, [(l, price(l, t_hit)) for l in active]
            if leg is None:
                return None
            fill_px = max(leg[2], stop.trigger_price)
            done.append((stop, fill_px))
            cash += leg[1] * fill_px  # buying back the short: leg[1] < 0
            active.remove(leg)
            t_prev = t_next
        return None

    def _exit_inside_bar(self, ctx: Context, ts: datetime, stops_hit: list, closes: list, floor: float) -> None:
        self.state = "DONE"  # before the fills: the stops' on_fill must not start a hedge exit
        for stop, px in stops_hit:
            self.on_fill(ctx, ctx.broker.fill_now(stop, px, ts))
        ctx.cancel_all()
        for leg, px in closes:
            inst, qty = leg[0], leg[1]
            order = Order(inst, Side.SELL if qty > 0 else Side.BUY, abs(qty), OrderType.MARKET, tag="max-loss",
                          created_at=ts)
            self.on_fill(ctx, ctx.broker.fill_now(order, px, ts))
        self.note += f"; max loss hit inside the {ts:%H:%M} minute (floor {floor:,.0f}, P&L {self.day_cash:,.0f})"
        log.info("%s: %s", self._day, self.note)

    def on_fill(self, ctx: Context, fill: Fill) -> None:
        if fill.ts.date() == self._day:
            self.day_cash += fill.quantity * fill.price * (1 if fill.side.value == "SELL" else -1)
        kind, _, side = fill.tag.partition(":")
        if kind == "short":
            self.short_px[side] = fill.price
            self._place_stop(ctx, fill.instrument, side, fill.price * (1 + self.day_sl_pct))
        elif kind == "sl" and self.state == "OPEN":  # a 2nd SL in the same bar is already handled
            self.note += f"; {side} stop-loss hit at {fill.ts:%H:%M}"
            if self.on_stop_loss == "exit_all":
                ctx.cancel_all()
                ctx.square_off_all(tag="sl-exit")
                self.state = "DONE"
            else:
                other = "PE" if side == "CE" else "CE"
                if self._hedge_held(ctx, side):
                    ctx.sell(self.hedges[OptionType(side)], self.lots, tag=f"hedge-exit:{side}")
                if self.drop_other_hedge and self._hedge_held(ctx, other) and self._short_open(ctx, other):
                    if self._naked_margin_ok(ctx, other, fill.ts):
                        ctx.sell(self.hedges[OptionType(other)], self.lots, tag=f"hedge-drop:{other}")
                        self.note += f"; {other} hedge sold, {other} short runs naked"
                    else:
                        self.note += f"; {other} hedge kept (not enough margin for a naked short)"
                if self.other_stop_pct is not None:
                    self._tighten_stop(ctx, other)

    # ---- helpers --------------------------------------------------------

    def _place_stop(self, ctx: Context, inst: Instrument, side: str, trigger: float) -> None:
        if self.stop_type == "market":
            ctx.stop_buy(inst, self.lots, round(trigger, 2), tag=f"sl:{side}")
        else:
            trigger = _tick(trigger)
            ctx.stop_buy(inst, self.lots, trigger, tag=f"sl:{side}", limit=_tick(trigger * (1 + self.stop_buffer)))

    def _hedge_held(self, ctx: Context, side: str) -> bool:
        """That side's hedge is still bought and no sell of it is already working."""
        inst = self.hedges.get(OptionType(side))
        if inst is None:
            return False
        pos = ctx.broker.positions().get(inst)
        return bool(pos and pos.quantity > 0) and not any(
            o.instrument == inst and o.side is Side.SELL for o in ctx.broker.open_orders())

    def _short_open(self, ctx: Context, side: str) -> bool:
        return any(i.option_type is OptionType(side) and p.quantity < 0 and i not in self.hedges.values()
                   for i, p in ctx.broker.positions().items())

    def _naked_margin_ok(self, ctx: Context, side: str, ts: datetime) -> bool:
        """Live: always try (INDmoney rejects the sell if the margin isn't there). Backtests: the naked short's
        margin, `pct_of_notional` of spot x quantity (+ `expiry_day_extra_pct` on expiry day, NSE's extra ELM),
        must fit in `capital` + today's P&L so far."""
        if getattr(ctx.broker, "checks_margin", False):
            return True
        short = next(i for i, p in ctx.broker.positions().items()
                     if i.option_type is OptionType(side) and p.quantity < 0 and i not in self.hedges.values())
        spot = ctx.data.spot(self.today[0]) or short.strike
        pct = self.nm_pct + (self.nm_expiry_extra if short.expiry == ts.date() else 0)
        need = spot * abs(ctx.broker.positions()[short].quantity) * pct
        have = self.nm_capital + self.day_pnl(ctx)
        if need > have:
            log.info("%s: naked %s needs ~%.0f margin, %.0f available: hedge kept", self._day, side, need, have)
        return need <= have

    def _tighten_stop(self, ctx: Context, side: str) -> None:
        """Replace the other short's pending stop with one `other_stop_pct` above its entry price."""
        for order in ctx.broker.open_orders():
            if order.tag == f"sl:{side}" and not order.triggered_at and side in self.short_px:
                trigger = self.short_px[side] * (1 + float(self.other_stop_pct) / 100)
                ctx.broker.cancel_order(order.id)
                self._place_stop(ctx, order.instrument, side, trigger)
                self.note += f"; {side} stop moved to {trigger:.2f}"

    def _enter(self, ctx: Context) -> None:
        underlying, cfg = self.today
        self.state = "DONE"  # unless every leg is found below

        dte = (min(e for e in ctx.data.expiries(underlying) if e >= self._day) - self._day).days
        if self.max_dte is not None:
            if dte > self.max_dte:
                self.note = f"{underlying} expiry is {dte} days away (max {self.max_dte}), no trade"
                return

        if (self.vix_min is not None or self.vix_max is not None or self.vix_regimes) and (
                self.vix_days is None or dte in self.vix_days):
            vix = self.day_vix = ctx.data.index_value("INDIAVIX")
            if vix is None and self.vix_missing_sl is None:
                log.warning("%s: no India VIX data, skipping day", self._day)
                self.note = "no India VIX data, no trade"
                return
            if vix is None:  # neither INDmoney nor NSE had it: trade with the fixed no-VIX stop
                log.warning("%s: no India VIX data, trading with a %.0f%% stop-loss", self._day, self.vix_missing_sl)
                self.day_sl_pct = self.vix_missing_sl / 100
            elif (self.vix_min is not None and vix < self.vix_min) or (self.vix_max is not None and vix > self.vix_max):
                log.info("%s %s: VIX %.2f outside [%s, %s], no trade", self._day, underlying, vix,
                         self.vix_min, self.vix_max)
                self.note = f"VIX {vix:.2f} outside [{self.vix_min}, {self.vix_max}], no trade"
                return
            elif self.vix_regimes:
                regime = next((r for r in self.vix_regimes if _matches(r, vix)), None)
                if regime is None:
                    log.info("%s %s: VIX %.2f matches no regime, no trade", self._day, underlying, vix)
                    self.note = f"VIX {vix:.2f} is in the no-trade band, no trade"
                    return
                self.day_sl_pct = float(regime["stop_loss_pct"]) / 100
        if dte in self.dte_sl:
            self.day_sl_pct = self.dte_sl[dte] / 100

        spot = ctx.data.spot(underlying)
        expiries = ctx.data.expiries(underlying)
        if spot is None or not expiries:
            log.warning("%s %s: no spot/expiry data, skipping day", self._day, underlying)
            self.note = "no index/expiry data, no trade"
            return
        expiry = expiries[0]
        if self.skip_expiry_day and expiry == self._day:
            log.info("%s %s: expiry day, no trade", self._day, underlying)
            self.note = "expiry day, no trade"
            return
        chain = ctx.data.option_chain(underlying, expiry)
        if not chain:
            log.warning("%s %s: empty option chain for %s, skipping day", self._day, underlying, expiry)
            self.note = "empty option chain, no trade"
            return

        atm = min({i.strike for i in chain}, key=lambda s: abs(s - spot))
        legs = {
            "short_ce": ctx.data.find_option(underlying, expiry, atm, OptionType.CE),
            "short_pe": ctx.data.find_option(underlying, expiry, atm, OptionType.PE),
        }
        why_ce = why_pe = None
        if self.use_hedges:
            dist = self._hedge_distance(underlying, cfg, spot)
            legs["hedge_ce"], why_ce = self._pick_hedge(ctx, underlying, cfg, expiry, atm, atm + dist, OptionType.CE)
            legs["hedge_pe"], why_pe = self._pick_hedge(ctx, underlying, cfg, expiry, atm, atm - dist, OptionType.PE)
        hedge_notes = "; ".join(w for w in (why_ce, why_pe) if w)
        missing = [k for k, v in legs.items() if v is None]
        if missing:
            log.warning("%s %s: no usable strike for %s (atm %s) %s, skipping day", self._day, underlying, missing,
                        atm, hedge_notes)
            self.note = f"no usable strike for {missing}{f' ({hedge_notes})' if hedge_notes else ''}, no trade"
            return
        if hedge_notes:
            log.info("%s %s: %s", self._day, underlying, hedge_notes)

        self.lots = int(cfg["lots"])
        self.hedges = {OptionType.CE: legs["hedge_ce"], OptionType.PE: legs["hedge_pe"]} if self.use_hedges else {}
        # Hedges first so the shorts get margin benefit when this runs live.
        for opt, inst in self.hedges.items():
            ctx.buy(inst, self.lots, tag=f"hedge:{opt.value}")
        ctx.sell(legs["short_ce"], self.lots, tag="short:CE")
        ctx.sell(legs["short_pe"], self.lots, tag="short:PE")
        self.state = "OPEN"
        self.note = f"entered: ATM {atm:.0f}, expiry {expiry}, SL {self.day_sl_pct:.0%}"
        if hedge_notes:
            self.note += f" ({hedge_notes})"
        log.info("%s %s: entered fly atm=%s spot=%.2f expiry=%s", self._day, underlying, atm, spot, expiry)
