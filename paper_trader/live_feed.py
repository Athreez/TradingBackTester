"""Live 1-minute candles from INDmoney, served through the same MarketData the backtester uses.

MemoryStore replaces the Parquet cache: the day's contracts come from the live
instrument master, and candles are appended as each minute completes. Wrapping
it in HistoricalMarketData means the strategy sees exactly what it sees in a
backtest (no look-ahead, fills on the next bar's open).

Fallbacks when INDmoney has no index data (as when it moved indices to NIDX_/BIDX_ codes around 19 Nov
2026 and the old NSE_/BSE_ ones returned DATA_NOT_AVAILABLE while options kept working). A minute
INDmoney doesn't deliver is filled, in this order, with:
  1. NSE's value (`nse`: NIFTY 50 and India VIX; SENSEX is a BSE index, not on NSE), read ONCE a day per
     index (at most NSE_TRIES attempts, NSE_RETRY apart), so NSE never sees enough requests to throttle us.
     One reading covers the strategy: VIX is read once, from ~09:18, ahead of the 09:22 entry;
  2. for NIFTY / SENSEX, the level implied by the nearest expiry's near-the-money CE/PE pair
     (K * discount + CE - PE), which also fills any minute NSE missed.
Each fallback is announced once a day in `notices`, for the bot to send to Telegram.
"""
from __future__ import annotations

import logging
import math
from datetime import date, datetime, time, timedelta, timezone
from typing import Callable

import pandas as pd

from data.indmoney_client import IndMoneyClient
from data.store import DataStore
from data.underlyings import get_underlying, index_spec, option_symbol  # noqa: F401 (re-exported)

log = logging.getLogger(__name__)

EMPTY = pd.DataFrame(columns=["open", "high", "low", "close", "volume"], index=pd.DatetimeIndex([], name="ts"))
IST = timezone(timedelta(hours=5, minutes=30))
SESSION_OPEN = time(9, 15)
SESSION_CLOSE = time(15, 30)
FIRST_CANDLE_BY = time(9, 18)  # before this a missing index candle is just the session starting
STALE_AFTER = timedelta(minutes=3)  # no candle from INDmoney for this long: use the fallbacks
RETRY_EVERY = timedelta(seconds=55)  # reference-strike searches at most this often
NSE_TRIES, NSE_RETRY = 3, timedelta(minutes=5)  # one successful NSE read per index per day; failed reads retried
CARRY_RATE = 0.07  # as backtester.historical_data: removes the forward carry from put-call parity
NSE_NAMES = {"NIFTY": "NIFTY 50", "INDIAVIX": "INDIA VIX"}  # indices NSE publishes (not SENSEX: BSE)




class MemoryStore(DataStore):
    """In-memory DataStore for one trading day (index scrip codes still come from data/cache).

    fetch_missing(exchange, symbol) is called the first time a series is asked for, so a strategy that
    picks strikes mid-replay gets their candles from the session open (fills stay on the right bar)."""

    def __init__(self, fetch_missing: Callable[[str, str], pd.DataFrame | None] | None = None):
        super().__init__()
        self._candles: dict[tuple[str, str], pd.DataFrame] = {}
        self._contracts: dict[tuple[str, date], pd.DataFrame] = {}
        self.fetch_missing = fetch_missing
        self._fetched: set[tuple[str, str]] = set()

    def save_candles(self, interval, exchange, symbol, df):
        if df.empty:
            return
        old = self._candles.get((exchange, symbol))
        if old is not None:
            df = pd.concat([old, df])
            df = df[~df.index.duplicated(keep="last")]
        self._candles[(exchange, symbol)] = df.sort_index()

    def load_candles(self, interval, exchange, symbol):
        key = (exchange, symbol)
        if key not in self._candles and key not in self._fetched and self.fetch_missing:
            df = self.fetch_missing(exchange, symbol)
            if df is not None:  # None = fetch failed; try again on the next request
                self._fetched.add(key)
                self.save_candles(interval, exchange, symbol, df)
        return self._candles.get(key, EMPTY)

    def has_candles(self, interval, exchange, symbol):
        return (exchange, symbol) in self._candles

    def save_contracts(self, underlying, expiry, df):
        self._contracts[(underlying, expiry)] = df

    def load_contracts(self, underlying, expiry):
        return self._contracts.get((underlying, expiry), pd.DataFrame())

    def expiries(self, underlying):
        return sorted(e for u, e in self._contracts if u == underlying)


class LiveFeed:
    def __init__(self, client: IndMoneyClient, store: MemoryStore, underlyings: list[str],
                 signal_indices: tuple[str, ...] = ("INDIAVIX",), interval: str = "1minute", nse=None):
        self.client = client
        self.nse = nse  # data.nse.NseIndices: NIFTY 50 / India VIX when INDmoney has none (None = off)
        self.store = store
        self.underlyings = underlyings
        self.interval = interval
        self.indices = [*underlyings, *signal_indices]
        self._code_to_key: dict[str, tuple[str, str]] = {}  # scrip code -> (exchange, symbol)
        self._symbol_to_code: dict[str, str] = {}
        self._day: date | None = None
        self._last_real: dict[str, datetime] = {}  # index -> latest candle INDmoney itself delivered today
        self._refs: dict[str, tuple[float, str, str, date]] = {}  # underlying -> (strike, CE, PE, expiry)
        self._tried: dict[str, datetime] = {}  # fallback -> when it was last attempted
        self._announced: set[str] = set()
        self._nse_tries: dict[str, int] = {}  # index -> NSE reads attempted today (stops at the first success)
        self._nse_done: set[str] = set()
        self.notices: list[str] = []  # fallbacks switched on today, for the bot to send to Telegram
        store.fetch_missing = self._fetch_session

    def _fetch_session(self, exchange: str, symbol: str) -> pd.DataFrame | None:
        """Today's candles so far for one option (used by MemoryStore on first access)."""
        code = self._symbol_to_code.get(symbol)
        if code is None or self._day is None:
            return EMPTY  # not an option we know (e.g. an index): nothing to fetch
        start = datetime.combine(self._day, SESSION_OPEN)
        end = datetime.now(IST).replace(tzinfo=None)
        try:
            return self.client.historical([code], self.interval, start, end).get(code, EMPTY)
        except Exception as e:  # network hiccup: the next poll fetches it instead
            log.warning("fetching %s failed: %s", symbol, e)
            return None

    def load_contracts(self, today: date, expiries_per_underlying: int = 2) -> None:
        """Today's tradable option contracts (nearest expiries) from the live instrument master."""
        self._day = today
        master = self.client.instruments("fno")
        master = master[master["OPTION_TYPE"].isin(["CE", "PE"])]
        for name in self.indices:
            index_name, exchange = index_spec(name)
            code = self.store.get_index_code(name)
            if code is None:  # fresh install: look it up once and cache it, like the downloader does
                code = self.client.index_scrip_code(index_name, exchange.value)
                self.store.set_index_code(name, code)
                log.info("Resolved %s index scrip code: %s", name, code)
            self._code_to_key[code] = (exchange.value, name)

        for name in self.underlyings:
            u = get_underlying(name)
            rows = master[master["TRADING_SYMBOL"].astype(str).str.startswith(f"{name}-")].copy()
            rows["expiry"] = pd.to_datetime(rows["EXPIRY_DATE"], format="%m/%d/%Y %H:%M").dt.date
            expiries = sorted(e for e in rows["expiry"].unique() if e >= today)[:expiries_per_underlying]
            for expiry in expiries:
                chain = rows[rows["expiry"] == expiry]
                lots = set(chain["LOT_UNITS"].astype(int))
                if lots != {u.lot_size(expiry)}:
                    log.warning("%s %s: live lot size %s != our table %s -- update data/underlyings.py",
                                name, expiry, lots, u.lot_size(expiry))
                strikes = chain["STRIKE_PRICE"].astype(float).values
                symbols = [option_symbol(name, expiry, k, t) for k, t in zip(strikes, chain["OPTION_TYPE"])]
                self.store.save_contracts(name, expiry, pd.DataFrame({
                    "trading_symbol": symbols,
                    "strike_price": strikes,
                    "option_type": chain["OPTION_TYPE"].values,
                    "expiry": expiry,
                }))
                for sym, sec_id in zip(symbols, chain["SECURITY_ID"]):
                    code = f"{u.option_exchange.value}_{int(sec_id)}"
                    self._code_to_key[code] = (u.option_exchange.value, sym)
                    self._symbol_to_code[sym] = code
            log.info("%s: loaded %d contracts for expiries %s", name,
                     int((rows["expiry"].isin(expiries)).sum()), [str(e) for e in expiries])

        # Recent sessions' index candles: the reference level the options-implied spot starts from if the
        # index feed has a gap today (INDmoney had no NIFTY 50 candles on 2026-11-03). Never replayed as bars.
        session_open = datetime.combine(today, SESSION_OPEN)
        try:
            self.poll([], session_open - timedelta(days=6), session_open)
        except Exception as e:
            log.warning("could not load previous sessions' index candles: %s", e)

    def poll(self, symbols: list[str], start: datetime, end: datetime) -> None:
        """Fetch candles in [start, end) for all indices plus the given option symbols (and the options an
        index is being derived from), then fill whatever INDmoney didn't deliver from the fallbacks."""
        refs = [s for _, ce, pe, _ in self._refs.values() for s in (ce, pe)]
        codes = [c for c, (_, sym) in self._code_to_key.items() if sym in self.indices]
        codes += [self._symbol_to_code[s] for s in dict.fromkeys([*symbols, *refs]) if s in self._symbol_to_code]
        frames = self.client.historical(codes, self.interval, start, end)
        for code, df in frames.items():
            exchange, symbol = self._code_to_key[code]
            self.store.save_candles(self.interval, exchange, symbol, df)
            if symbol in self.indices and self._day and not df.empty:
                today = df.index[df.index.date == self._day]
                if len(today):
                    self._last_real[symbol] = today.max().to_pydatetime()
        self._fill_gaps(end)

    # ---- fallbacks when INDmoney has no index data -------------------------

    def take_notices(self) -> list[str]:
        out, self.notices = self.notices, []
        return out

    def _missing(self, name: str, now: datetime) -> bool:
        """INDmoney isn't delivering this index: nothing by FIRST_CANDLE_BY, or nothing for STALE_AFTER."""
        last = self._last_real.get(name)
        return now - last > STALE_AFTER if last else now.time() >= FIRST_CANDLE_BY

    def _due(self, what: str, now: datetime, every: timedelta = RETRY_EVERY) -> bool:
        if what in self._tried and now - self._tried[what] < every:
            return False
        self._tried[what] = now
        return True

    def _announce(self, key: str, text: str) -> None:
        if key not in self._announced:
            self._announced.add(key)
            log.warning("%s", text)
            self.notices.append(text)

    def _save_index(self, name: str, values: pd.Series) -> None:
        self.store.save_candles(self.interval, *index_spec_key(name), pd.DataFrame(
            {"open": values, "high": values, "low": values, "close": values, "volume": 0.0},
            index=values.index.rename("ts")))

    def _fill_gaps(self, now: datetime) -> None:
        if self._day is None or now.date() != self._day or not SESSION_OPEN <= now.time() <= SESSION_CLOSE:
            return
        for name in [*self.underlyings, "INDIAVIX"]:
            if name not in self.indices or not self._missing(name, now):
                continue
            if (self.nse and name in NSE_NAMES and name not in self._nse_done
                    and self._nse_tries.get(name, 0) < NSE_TRIES and self._due(f"nse:{name}", now, NSE_RETRY)):
                self._nse_tries[name] = self._nse_tries.get(name, 0) + 1
                self._from_nse(name, now)
            if name in self.underlyings:
                self._index_from_options(name, now)  # any minute NSE didn't cover

    def _from_nse(self, name: str, now: datetime) -> None:
        value = self.nse.last(NSE_NAMES[name])
        if value is None:
            if name == "INDIAVIX" and self._nse_tries.get(name, 0) >= NSE_TRIES:
                self._announce("vix-none", "No India VIX from INDmoney or NSE: the strategy uses its no-VIX stop-loss")
            return
        self._nse_done.add(name)  # once a day is enough: never ask NSE again today
        minute = now.replace(second=0, microsecond=0) - timedelta(minutes=1)  # the minute that just completed
        self._save_index(name, pd.Series([value], index=pd.DatetimeIndex([minute])))
        self._announce(f"nse:{name}", f"INDmoney has no {name} data: using NSE's {NSE_NAMES[name]} (now {value:,.2f})")

    def _index_from_options(self, name: str, now: datetime) -> None:
        ref = self._refs.get(name) or (self._pick_reference(name) if self._due(f"ref:{name}", now) else None)
        if ref is None:
            return
        strike, ce_sym, pe_sym, expiry = ref
        exchange = get_underlying(name).option_exchange.value
        ce, pe = (self.store.load_candles(self.interval, exchange, s) for s in (ce_sym, pe_sym))
        done = now.replace(second=0, microsecond=0) - timedelta(minutes=1)  # the minute in progress isn't final
        both = ce.index.intersection(pe.index)
        both = both[(both.date == self._day) & (both <= done)]
        if both.empty:
            return
        expiry_at = datetime.combine(expiry, SESSION_CLOSE)
        discount = [math.exp(-CARRY_RATE * max((expiry_at - ts).total_seconds(), 0) / (365 * 86400)) for ts in both]
        level = strike * pd.Series(discount, index=both) + ce.loc[both, "close"] - pe.loc[both, "close"]
        have = self.store.load_candles(self.interval, *index_spec_key(name)).index
        new = level[~level.index.isin(have)]
        if len(new):
            self._save_index(name, new)
            self._announce(f"options:{name}", f"INDmoney has no {name} data: using the level implied by its "
                           f"{expiry:%d %b} {strike:g} CE/PE options (now {level.iloc[-1]:,.2f})")
        if abs(level.iloc[-1] - strike) > 1.5 * get_underlying(name).strike_step:
            del self._refs[name]  # moved away from this strike: the next poll picks a nearer pair

    def _pick_reference(self, name: str) -> tuple[float, str, str, date] | None:
        """The nearest expiry's strike where CE and PE trade closest together (ATM), from live prices."""
        expiries = [e for e in self.store.expiries(name) if e >= self._day]
        if not expiries:
            return None
        pairs: dict[float, dict[str, str]] = {}
        for r in self.store.load_contracts(name, expiries[0]).itertuples():
            pairs.setdefault(float(r.strike_price), {})[r.option_type] = r.trading_symbol
        codes = [self._symbol_to_code[s] for p in pairs.values() for s in p.values() if s in self._symbol_to_code]
        try:
            prices = self.client.ltp(codes)
        except Exception as e:
            log.warning("%s: option prices for the index fallback failed: %s", name, e)
            return None
        best = None
        for k, p in pairs.items():
            ce, pe = (prices.get(self._symbol_to_code.get(p.get(t, ""), "")) for t in ("CE", "PE"))
            if ce and pe and (best is None or abs(ce - pe) < best[0]):
                best = (abs(ce - pe), k, p["CE"], p["PE"])
        if best is None:
            return None
        self._refs[name] = (best[1], best[2], best[3], expiries[0])
        log.info("%s: index fallback uses the %s %g CE/PE pair", name, expiries[0], best[1])
        return self._refs[name]

    def index_bars(self, after: datetime | None, upto: datetime) -> list[datetime]:
        """Today's completed index bar timestamps in (after, upto], across all underlyings."""
        out = set()
        for name in self.underlyings:
            idx = self.store.load_candles(self.interval, *index_spec_key(name)).index
            idx = idx[idx.date == self._day] if self._day else idx
            sel = idx[(idx <= upto) & ((idx > after) if after else True)]
            out.update(sel)
        return [t.to_pydatetime() for t in sorted(out)]


def index_spec_key(name: str) -> tuple[str, str]:
    _, exchange = index_spec(name)
    return exchange.value, name.upper()
