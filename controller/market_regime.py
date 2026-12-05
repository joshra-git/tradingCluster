"""
Market regime scoring - 0 to 100, where 100 is risk-on.

Why this exists: a momentum strategy buys things going up. In a broad downtrend
most things go down, so the strategy either finds nothing or buys weak bounces
that fail. Trend filters cut losses in bad conditions; they also cost upside by
lagging recoveries. This is a brake, not an accelerator.

Everything here uses Alpaca bar data the Controller already fetches. No new API
keys, no external services, no model calls.

IMPORTANT: thresholds and weights below are reasoned guesses, not backtested.
"""
import logging

import alpaca_client
import major_coins

log = logging.getLogger("market_regime")

CRYPTO_ANCHOR = "BTC/USD"
STOCK_ANCHOR = "SPY"
TOP3_COINS = ("BTC/USD", "ETH/USD", "XRP/USD")


def _sma(values, window):
    if len(values) < window:
        return None
    return sum(values[-window:]) / window


def _closes(bars):
    return [float(b.close) for b in bars]


def _score_vs_average(price, avg, rising):
    """25 if above a rising average, 0 if below a falling one. The middle cases
    are deliberately unequal: below a rising average is a pullback in an uptrend;
    above a falling one is a bounce in a downtrend, which is the more dangerous
    place to be buying."""
    if avg is None or not avg:
        return 12
    above = price > avg
    if above and rising:
        return 25
    if above and not rising:
        return 12
    if not above and rising:
        return 8
    return 0


def _fetch_history(symbol, asset_class, days=260):
    if asset_class == "crypto":
        bars = alpaca_client.get_crypto_batch_bars([symbol], lookback_days=days)
    else:
        bars = alpaca_client.get_batch_bars([symbol], lookback_days=days)
    return bars.get(symbol, [])


def score_from_closes(anchor, anchor_closes, universe_closes):
    """The actual scoring rule - pure arithmetic, no network calls. Both the
    live Controller (via compute() below) and the backtester call this exact
    function, so a backtest result can never silently measure different math
    than what runs live.

    anchor_closes: daily closes for the anchor symbol, oldest first.
    universe_closes: {symbol: [closes]} for the breadth check, same order.
    An empty/partial universe degrades to a neutral breadth score (12) rather
    than raising - this mirrors what compute() already did when the breadth
    fetch itself failed."""
    components = {}

    if len(anchor_closes) < 60:
        return {"score": 50, "regime": "unknown", "components": {},
                "note": f"only {len(anchor_closes)} bars of {anchor}, need 60+"}

    price = anchor_closes[-1]

    sma200 = _sma(anchor_closes, 200)
    sma200_prev = _sma(anchor_closes[:-20], 200) if len(anchor_closes) >= 220 else None
    rising200 = (sma200 is not None and sma200_prev is not None and sma200 > sma200_prev)
    components["anchor_vs_200d"] = _score_vs_average(price, sma200, rising200)
    if sma200:  # plain numbers for the Telegram brake update; "_" keys aren't scored
        components["_200d_pct"] = round((price / sma200 - 1) * 100, 1)
        components["_200d_rising"] = rising200

    sma50 = _sma(anchor_closes, 50)
    sma50_prev = _sma(anchor_closes[:-10], 50) if len(anchor_closes) >= 60 else None
    rising50 = (sma50 is not None and sma50_prev is not None and sma50 > sma50_prev)
    components["anchor_vs_50d"] = _score_vs_average(price, sma50, rising50)
    if sma50:
        components["_50d_pct"] = round((price / sma50 - 1) * 100, 1)
        components["_50d_rising"] = rising50

    # Breadth: an anchor holding up while everything else falls is a narrow,
    # fragile market. The anchor alone cannot show that.
    above, total = 0, 0
    for sym, c in universe_closes.items():
        avg = _sma(c, 50)
        if avg:
            total += 1
            if c[-1] > avg:
                above += 1
    pct = (above / total) if total else 0.5
    components["breadth"] = round(pct * 25)
    components["_breadth_detail"] = f"{above}/{total} above their 50-day average"
    components["_breadth_above"], components["_breadth_total"] = above, total

    # Shadow reading only - NOT part of the score. The owner's alternative
    # (5 Dec 2026): the 3 biggest coins, each "good" when above its own
    # 50-day average; 3/3 full size, 2/3 half, 0-1 no buying. Backtested it
    # beat the Bitcoin anchor on average but only via one window (the Oct-Nov
    # 2026 crash), so it's shown in the 6-hourly Telegram update to be judged
    # live before anything switches. XRP stands in for #3 (BNB isn't on Alpaca).
    top3 = []
    for sym in TOP3_COINS:
        c = universe_closes.get(sym) or []
        avg = _sma(c, 50)
        if avg:
            top3.append([sym, round((c[-1] / avg - 1) * 100, 1)])
    if top3:
        components["_top3"] = top3

    if len(anchor_closes) >= 21:
        change = (anchor_closes[-1] - anchor_closes[-21]) / anchor_closes[-21] * 100
        components["momentum_20d"] = 25 if change > 10 else 18 if change > 0 else 8 if change > -10 else 0
        components["_momentum_detail"] = f"{anchor} {change:+.1f}% over 20 days"
        components["_momentum_pct"] = round(change, 1)
    else:
        components["momentum_20d"] = 12

    score = sum(v for k, v in components.items() if not k.startswith("_"))
    return {"score": score, "regime": label_for(score), "components": components,
            "anchor": anchor, "anchor_price": round(price, 4)}


def compute(asset_class="crypto"):
    """Live wrapper: fetches current bars, then hands off to score_from_closes()."""
    anchor = CRYPTO_ANCHOR if asset_class == "crypto" else STOCK_ANCHOR

    try:
        anchor_closes = _closes(_fetch_history(anchor, asset_class))
    except Exception as e:
        log.error(f"regime: could not fetch {anchor} history: {e}")
        return {"score": 50, "regime": "unknown", "components": {},
                "note": f"could not read {anchor}, defaulting to neutral"}

    universe_closes = {}
    try:
        if asset_class == "crypto":
            universe = major_coins.tradable_universe()
            all_bars = alpaca_client.get_crypto_batch_bars(universe, lookback_days=60)
        else:
            import safe_universe
            universe = safe_universe.SAFE_UNIVERSE
            all_bars = alpaca_client.get_batch_bars(universe, lookback_days=60)
        universe_closes = {sym: _closes(all_bars.get(sym) or []) for sym in universe}
    except Exception as e:
        log.warning(f"regime: breadth fetch failed ({e}), scoring neutral")

    return score_from_closes(anchor, anchor_closes, universe_closes)


def label_for(score, cfg=None):
    cfg = cfg or {}
    if score >= cfg.get("regime_risk_on_threshold", 70):
        return "risk-on"
    if score >= cfg.get("regime_risk_off_threshold", 40):
        return "neutral"
    return "risk-off"


def exposure_multiplier(score, cfg=None):
    """How much of its normal position size an agent may deploy.
    risk-on  -> full size
    neutral  -> half, because a market neither trending up nor collapsing is
                where momentum strategies bleed most
    risk-off -> no new positions. Existing holdings and their stop-losses are
                untouched; this only blocks new entries."""
    cfg = cfg or {}
    regime = label_for(score, cfg)
    if regime == "risk-on":
        return 1.0
    if regime == "neutral":
        return cfg.get("regime_neutral_multiplier", 0.5)
    return 0.0
