import pytest
from datetime import date

import pandas as pd

from paper_trader.live_feed import LiveFeed, MemoryStore, option_symbol


class FakeClient:
    """Live master where two expiries share one TRADING_SYMBOL, as INDmoney's does."""

    def __init__(self):
        self.requested: list[list[str]] = []

    def instruments(self, source):
        return pd.DataFrame({
            "TRADING_SYMBOL": ["NIFTY-Nov2026-23600-PE"] * 2,
            "OPTION_TYPE": ["PE", "PE"],
            "EXPIRY_DATE": ["11/03/2026 14:00", "11/09/2026 14:00"],
            "LOT_UNITS": [65, 65],
            "STRIKE_PRICE": [23600.0, 23600.0],
            "SECURITY_ID": [54065, 39944],
        })

    def index_scrip_code(self, index_name, exchange):
        return {"NIFTY 50": "NIDX_40000001", "INDIA VIX": "NIDX_40000107"}[index_name.upper()]

    def historical(self, codes, interval, start, end):
        self.requested.append(codes)
        idx = pd.DatetimeIndex([pd.Timestamp("2026-11-03 09:15")], name="ts")
        return {c: pd.DataFrame({"open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0], "volume": [0]}, index=idx)
                for c in codes}


def make_feed(tmp_path, cached_codes: bool = True):
    store = MemoryStore()
    store.root = tmp_path
    if cached_codes:
        for name, code in (("NIFTY", "NIDX_40000001"), ("INDIAVIX", "NIDX_40000107")):
            store.set_index_code(name, code)
    client = FakeClient()
    feed = LiveFeed(client, store, ["NIFTY"])
    feed.load_contracts(date(2026, 11, 3))
    return feed, store, client


def test_option_symbol_matches_expired_format():
    assert option_symbol("NIFTY", date(2026, 10, 6), 24000.0, "CE") == "NIFTY26OCT0624000CE"


def test_expiries_sharing_a_trading_symbol_get_their_own_contract(tmp_path):
    feed, store, _ = make_feed(tmp_path)
    near = store.load_contracts("NIFTY", date(2026, 11, 3))["trading_symbol"].tolist()
    far = store.load_contracts("NIFTY", date(2026, 11, 9))["trading_symbol"].tolist()
    assert near == ["NIFTY26NOV0323600PE"] and far == ["NIFTY26NOV0923600PE"]
    assert feed._symbol_to_code["NIFTY26NOV0323600PE"] == "NFO_54065"
    assert feed._symbol_to_code["NIFTY26NOV0923600PE"] == "NFO_39944"


def test_option_candles_are_fetched_once_on_first_access(tmp_path):
    _, store, client = make_feed(tmp_path)
    assert len(store.load_candles("1minute", "NFO", "NIFTY26NOV0323600PE")) == 1
    store.load_candles("1minute", "NFO", "NIFTY26NOV0323600PE")
    assert client.requested[-1] == ["NFO_54065"] and client.requested.count(["NFO_54065"]) == 1


def test_missing_index_codes_are_resolved_and_cached(tmp_path):
    feed, store, _ = make_feed(tmp_path, cached_codes=False)
    assert store.get_index_code("NIFTY") == "NIDX_40000001"
    assert store.get_index_code("INDIAVIX") == "NIDX_40000107"
    assert feed._code_to_key["NIDX_40000001"] == ("NSE", "NIFTY")


def test_previous_sessions_are_loaded_but_never_replayed_as_bars(tmp_path):
    feed, store, client = make_feed(tmp_path)
    assert any("NIDX_40000001" in r for r in client.requested)  # index history fetched at startup
    idx = pd.DatetimeIndex([pd.Timestamp("2026-11-02 15:29"), pd.Timestamp("2026-11-03 09:15"),
                            pd.Timestamp("2026-11-03 09:16")], name="ts")
    store.save_candles("1minute", "NSE", "NIFTY", pd.DataFrame(
        {"open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0, "volume": 0.0}, index=idx))
    bars = feed.index_bars(None, pd.Timestamp("2026-11-03 09:30").to_pydatetime())
    assert [b.strftime("%m-%d %H:%M") for b in bars] == ["11-03 09:15", "11-03 09:16"]


# ---- fallbacks when INDmoney has no index data: INDmoney -> NSE -> option-implied ---------------------

from datetime import datetime  # noqa: E402

from paper_trader.live_feed import index_spec_key  # noqa: E402

DAY = date(2026, 11, 23)  # Monday, NIFTY expiry
MINUTES = pd.date_range(f"{DAY} 09:15", f"{DAY} 09:24", freq="1min", name="ts")


class NoIndexClient:
    """INDmoney as on 23 Nov 2026: options trade, every index returns nothing."""

    def __init__(self, index_candles: bool = False):
        self.index_candles = index_candles
        self.ltp_calls = 0
        strikes = [25500.0, 25600.0, 25700.0]
        self.rows = [(k, t) for k in strikes for t in ("CE", "PE")]
        self.code = {f"NIFTY26NOV23{int(k)}{t}": f"NFO_{i}" for i, (k, t) in enumerate(self.rows, 100)}
        # NIFTY at 25640: CE - PE = 40 at 25600, the ATM pair
        self.price = {"25600CE": 100.0, "25600PE": 60.0, "25500CE": 170.0, "25500PE": 30.0,
                      "25700CE": 50.0, "25700PE": 110.0}

    def instruments(self, source):
        return pd.DataFrame({
            "TRADING_SYMBOL": [f"NIFTY-Nov2026-{int(k)}-{t}" for k, t in self.rows],
            "OPTION_TYPE": [t for _, t in self.rows], "EXPIRY_DATE": ["11/23/2026 14:00"] * len(self.rows),
            "LOT_UNITS": [65] * len(self.rows), "STRIKE_PRICE": [k for k, _ in self.rows],
            "SECURITY_ID": [int(self.code[f"NIFTY26NOV23{int(k)}{t}"][4:]) for k, t in self.rows]})

    def index_scrip_code(self, index_name, exchange):
        return {"NIFTY 50": "NIDX_40000001", "INDIA VIX": "NIDX_40000107"}[index_name.upper()]

    def _key(self, code):
        sym = next(s for s, c in self.code.items() if c == code)
        return sym[-7:]

    def historical(self, codes, interval, start, end):
        out = {}
        for c in codes:
            if c.startswith("NIDX_4"):
                if self.index_candles and c == "NIDX_40000001":
                    out[c] = pd.DataFrame({"open": 25640.0, "high": 25640.0, "low": 25640.0, "close": 25640.0,
                                           "volume": 0.0}, index=MINUTES)
                continue  # DATA_NOT_AVAILABLE
            p = self.price[self._key(c)]
            out[c] = pd.DataFrame({"open": p, "high": p, "low": p, "close": p, "volume": 1.0}, index=MINUTES)
        return out

    def ltp(self, codes):
        self.ltp_calls += 1
        return {c: self.price[self._key(c)] for c in codes}


class FakeNse:
    def __init__(self, values):
        self.values, self.asked = values, []

    def last(self, index):
        self.asked.append(index)
        return self.values.get(index)


def no_index_feed(tmp_path, nse=None, index_candles=False):
    store = MemoryStore()
    store.root = tmp_path
    for name, code in (("NIFTY", "NIDX_40000001"), ("INDIAVIX", "NIDX_40000107")):
        store.set_index_code(name, code)
    client = NoIndexClient(index_candles)
    feed = LiveFeed(client, store, ["NIFTY"], nse=nse)
    feed.load_contracts(DAY)
    return feed, store, client


def index_closes(store, name="NIFTY"):
    df = store.load_candles("1minute", *index_spec_key(name))
    return df[df.index.date == DAY]["close"]


def test_option_implied_index_fills_every_minute_when_nse_is_off(tmp_path):
    feed, store, client = no_index_feed(tmp_path)
    feed.poll([], datetime(2026, 11, 23, 9, 15), datetime(2026, 11, 23, 9, 25, 5))
    closes = index_closes(store)
    assert len(closes) == len(MINUTES)  # the bot's clock keeps ticking
    assert closes.iloc[-1] == pytest.approx(25640, abs=2)  # 25600 + 100 - 60, less ~1.2 of carry to 15:30
    assert feed.index_bars(None, datetime(2026, 11, 23, 9, 24))[-1] == datetime(2026, 11, 23, 9, 24)
    assert len(feed.take_notices()) == 1 and feed.take_notices() == []  # announced once


def test_nse_first_then_options_for_the_rest(tmp_path):
    nse = FakeNse({"NIFTY 50": 25645.5, "INDIA VIX": 18.1})
    feed, store, _ = no_index_feed(tmp_path, nse=nse)
    feed.poll([], datetime(2026, 11, 23, 9, 15), datetime(2026, 11, 23, 9, 25, 5))
    closes = index_closes(store)
    assert closes[pd.Timestamp(f"{DAY} 09:24")] == 25645.5  # NSE's value for the minute that just completed
    assert closes[pd.Timestamp(f"{DAY} 09:20")] == pytest.approx(25640, abs=2)  # earlier minutes: options
    assert index_closes(store, "INDIAVIX").iloc[-1] == 18.1
    notices = " | ".join(feed.take_notices())
    assert "NSE's NIFTY 50" in notices and "NSE's INDIA VIX" in notices


def test_indmoney_data_means_no_fallback(tmp_path):
    nse = FakeNse({"NIFTY 50": 1.0, "INDIA VIX": 1.0})
    feed, store, client = no_index_feed(tmp_path, nse=nse, index_candles=True)
    feed.poll([], datetime(2026, 11, 23, 9, 15), datetime(2026, 11, 23, 9, 25, 5))
    assert index_closes(store).iloc[-1] == 25640.0 and client.ltp_calls == 0
    assert "NIFTY 50" not in nse.asked  # NIFTY is fine; only the missing VIX goes to NSE
    assert all("NIFTY data" not in n for n in feed.take_notices())


def test_no_fallback_in_the_first_minutes(tmp_path):
    feed, store, client = no_index_feed(tmp_path, nse=FakeNse({"NIFTY 50": 1.0}))
    feed.poll([], datetime(2026, 11, 23, 9, 15), datetime(2026, 11, 23, 9, 17))
    assert index_closes(store).empty and client.ltp_calls == 0 and feed.take_notices() == []


def test_nse_is_asked_once_a_day_per_index(tmp_path):
    nse = FakeNse({"NIFTY 50": 25645.5, "INDIA VIX": 18.1})
    feed, store, _ = no_index_feed(tmp_path, nse=nse)
    for m in range(20, 60):  # 40 minutes of 5-second polls' worth of calls
        feed.poll([], datetime(2026, 11, 23, 9, 15), datetime(2026, 11, 23, 9, m, 5))
    assert sorted(nse.asked) == ["INDIA VIX", "NIFTY 50"]  # one read each, all day
    assert len(index_closes(store)) == len(MINUTES)  # the rest of the minutes come from options


def test_failed_nse_reads_are_retried_a_few_times_then_dropped(tmp_path):
    nse = FakeNse({})  # NSE answers nothing
    feed, _, _ = no_index_feed(tmp_path, nse=nse)
    for m in range(20, 60):
        feed.poll([], datetime(2026, 11, 23, 9, 15), datetime(2026, 11, 23, 9, m, 5))
    assert nse.asked.count("INDIA VIX") == 3 and nse.asked.count("NIFTY 50") == 3
    assert any("No India VIX" in n for n in feed.take_notices())


def test_old_cached_index_codes_are_upgraded(tmp_path):
    """index_codes.json written before INDmoney moved indices to NIDX_/BIDX_ codes."""
    store = MemoryStore()
    store.root = tmp_path
    store.set_index_code("NIFTY", "NSE_40000001")
    store.set_index_code("SENSEX", "BSE_40000006")
    assert store.get_index_code("NIFTY") == "NIDX_40000001"
    assert store.get_index_code("SENSEX") == "BIDX_40000006"
    assert '"NIDX_40000001"' in (tmp_path / "index_codes.json").read_text()  # rewritten once


def test_index_scrip_code_uses_index_prefixes():
    from data.indmoney_client import IndMoneyClient
    c = IndMoneyClient.__new__(IndMoneyClient)
    c.instruments = lambda source: pd.DataFrame({"EXCH": ["NSE", "BSE"], "SEGMENT": ["NIFTY 50", "SENSEX"],
                                                 "SECURITY_ID": [40000001, 40000006]})
    assert c.index_scrip_code("NIFTY 50", "NSE") == "NIDX_40000001"
    assert c.index_scrip_code("SENSEX", "BSE") == "BIDX_40000006"
