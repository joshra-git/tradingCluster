"""
Historical daily crypto bars for the backtester, cached locally so repeated
runs and parameter sweeps don't keep re-hitting Alpaca.

Deliberately independent of controller/alpaca_client.py's live-trading setup:
Alpaca crypto market data needs no API key at all, so this needs none either,
and this module never touches the Controller's broker credentials.
"""
import json
import os
import time

from alpaca.data.historical import CryptoHistoricalDataClient
from alpaca.data.requests import CryptoBarsRequest
from alpaca.data.timeframe import TimeFrame

CACHE_DIR = os.path.join(os.path.dirname(__file__), "data_cache")
_client = CryptoHistoricalDataClient()


def _cache_path(symbol, start, end):
    safe = symbol.replace("/", "-")
    return os.path.join(CACHE_DIR, f"{safe}_{start.date()}_{end.date()}.json")


def fetch_daily_closes(symbols, start, end):
    """Returns {symbol: [(date_str, close, high, low), ...]}, oldest first.
    Fetched once per (symbol, date range) then cached to disk - a symbol with
    no data for the range (delisted, launched after `start`) comes back as an
    empty list rather than raising, since callers already handle sparse/missing
    history gracefully (this is exactly what real trading has to tolerate too)."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    out = {}
    to_fetch = []
    for sym in symbols:
        path = _cache_path(sym, start, end)
        if os.path.exists(path):
            with open(path) as f:
                out[sym] = json.load(f)
        else:
            to_fetch.append(sym)

    if to_fetch:
        req = CryptoBarsRequest(symbol_or_symbols=to_fetch, timeframe=TimeFrame.Day, start=start, end=end)
        bar_set = _client.get_crypto_bars(req)
        for sym in to_fetch:
            try:
                bars = bar_set[sym]
            except (KeyError, IndexError):
                bars = []
            rows = [(b.timestamp.date().isoformat(), float(b.close), float(b.high), float(b.low)) for b in bars]
            out[sym] = rows
            with open(_cache_path(sym, start, end), "w") as f:
                json.dump(rows, f)

    return out


def fetch_daily_clean(symbols, start, end):
    """Same shape as fetch_daily_closes(), but built from HOURLY bars so a
    single bad print can't fake a price.

    Alpaca's daily bars for thinly traded coins carry bogus highs: YFI showed
    daily highs 27-49% above its close, day after day, with normal closes and
    lows. Any exit rule that "sells at the high" (take-profit, the give-back
    guard locking a share of the peak) then books profit at prices that never
    really traded - $250 of a 60-day window's $247 profit was YFI fiction.

    So: close = last hourly close of the day; high = the highest HOURLY CLOSE
    (a price that actually held to the end of an hour, not a one-tick spike);
    low = the lowest hourly LOW (kept as the raw low - a bad downward tick
    only makes stops fire early, which errs against the strategy, not for it).
    Days are UTC, matching Alpaca's daily bars."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    out, to_fetch = {}, []
    for sym in symbols:
        path = _cache_path(sym, start, end).replace(".json", "_hourly_clean.json")
        if os.path.exists(path):
            with open(path) as f:
                out[sym] = json.load(f)
        else:
            to_fetch.append(sym)
    for sym in to_fetch:
        req = CryptoBarsRequest(symbol_or_symbols=sym, timeframe=TimeFrame.Hour, start=start, end=end)
        # The keyless data API rate-limits a year of hourly bars hard; wait it out.
        for attempt in range(20):
            try:
                bars = _client.get_crypto_bars(req)[sym]
                break
            except (KeyError, IndexError):
                bars = []
                break
            except Exception as e:
                if "too many" not in str(e).lower():
                    raise
                time.sleep(20 + 10 * attempt)
        days = {}
        for b in bars:
            d = b.timestamp.date().isoformat()
            c, lo = float(b.close), float(b.low)
            if d not in days:
                days[d] = [c, c, lo]
            else:
                days[d][0] = c
                days[d][1] = max(days[d][1], c)
                days[d][2] = min(days[d][2], lo)
        rows = [(d, v[0], v[1], v[2]) for d, v in sorted(days.items())]
        out[sym] = rows
        with open(_cache_path(sym, start, end).replace(".json", "_hourly_clean.json"), "w") as f:
            json.dump(rows, f)
    return out
