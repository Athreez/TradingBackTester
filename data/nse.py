"""India VIX from NSE's public website, for when INDmoney has no India VIX data.

nseindia.com serves JSON only to a session that has first loaded the home page (it sets cookies), so the
session is warmed up once and again after any failure. Nothing here needs a login or the INDmoney token.
"""
from __future__ import annotations

import logging

import requests

log = logging.getLogger(__name__)

HOME = "https://www.nseindia.com"
ALL_INDICES = "https://www.nseindia.com/api/allIndices"
HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
                         "Chrome/124.0 Safari/537.36",
           "Accept": "application/json, text/plain, */*", "Accept-Language": "en-US,en;q=0.9", "Referer": HOME + "/"}


class NseIndices:
    def __init__(self, session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.session.headers.update(HEADERS)
        self._warm = False

    def last(self, index: str = "INDIA VIX") -> float | None:
        """Latest value of an NSE index (e.g. "INDIA VIX", "NIFTY 50"), or None if NSE didn't answer."""
        try:
            if not self._warm:
                self.session.get(HOME, timeout=15)
                self._warm = True
            rows = self.session.get(ALL_INDICES, timeout=15).json()["data"]
            value = next((r.get("last") for r in rows if r.get("index") == index), None)
            return float(value) if value else None
        except Exception as e:  # cookies expired, NSE throttling, network: warm up again next time
            self._warm = False
            log.warning("NSE %s not available: %s", index, e)
            return None

    def india_vix(self) -> float | None:
        return self.last("INDIA VIX")
