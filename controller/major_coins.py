"""
A fixed list of major, established cryptocurrencies.

Hardcoded rather than ranked live because Alpaca does not expose market-cap
rankings, and its "movers" screener returns whatever spiked hardest today -
which is how PEPE and HYPE kept reaching the shortlist. This list is boring on
purpose. Edit it directly to add or remove a coin.
"""
import alpaca_client

MAJOR_COINS = [
    "BTC/USD",
    "ETH/USD",
    "SOL/USD",
    "XRP/USD",
    "DOGE/USD",
    "ADA/USD",
    "LINK/USD",
    "AVAX/USD",
    "DOT/USD",
    "LTC/USD",
    "BCH/USD",
    "UNI/USD",
    "AAVE/USD",
    "SHIB/USD",
    "CRV/USD",
    "GRT/USD",
    "ARB/USD",
    "FIL/USD",
    "XTZ/USD",
    # --- added: confirmed tradable with deep historical bars (>200 daily
    # bars each as of 2026-09-22, no thin/spun-up-then-dead listings) ---
    "POL/USD",      # Polygon's current token; replaces the old MATIC/USD
                     # listing below, which Alpaca no longer trades
    "SKY/USD",       # MakerDAO's rebrand; replaces the old MKR/USD listing
    "BAT/USD",
    "LDO/USD",
    "SUSHI/USD",
    "YFI/USD",
]

# Pruned as of 2026-09-22 (confirmed untradable on Alpaca via zero-bar
# historical fetch, per the backtester's own discovery of this - see
# CLAUDE.md's "Known gaps" #12): MATIC/USD (Polygon rebranded to POL, added
# above), MKR/USD (MakerDAO rebranded to SKY, added above), ATOM/USD,
# ALGO/USD, NEAR/USD, OP/USD, INJ/USD, SUI/USD, APT/USD, SAND/USD, MANA/USD.
# Re-add if Alpaca ever re-lists one - check with tradable_universe() first.
#
# RENDER/USD removed separately, and for a DIFFERENT reason worth knowing:
# it passed every check this list can make - present in list_crypto_symbols(),
# 216 days of historical bars, a live quoted spread of 0.446% - and still
# never executed. One market order sat in `new` for ~50 minutes, holding its
# agent's one-order-in-flight slot and stranding ~$500 of that agent's cash.
# Being quoted is not the same as being executable, and nothing here can tell
# the difference in advance; only an actual order can. The stale-order timeout
# in sync_orders() is the general guard for this, since any coin added here
# could turn out the same way.

_TRADABLE_CACHE = None


def tradable_universe():
    """Intersect our list with what this account can actually trade."""
    global _TRADABLE_CACHE
    if _TRADABLE_CACHE is not None:
        return _TRADABLE_CACHE
    try:
        available = set(alpaca_client.list_crypto_symbols())
        _TRADABLE_CACHE = [c for c in MAJOR_COINS if c in available]
    except Exception:
        _TRADABLE_CACHE = list(MAJOR_COINS)
    return _TRADABLE_CACHE


def rank_by_momentum(symbols, prices, closes_by_symbol, lookback_days=20, top_n=5):
    """The actual ranking rule - pure arithmetic, no network calls. Both the
    live Controller (via screen() below) and the backtester call this exact
    function, so a backtest can never silently rank coins differently than
    production does.

    prices: {symbol: current_price}. closes_by_symbol: {symbol: [close, ...]},
    oldest first, at least `lookback_days` of daily closes.

    Deliberately does NOT filter out falling coins the way the stocks path does -
    the intent here is to hold through swings, so the stop-loss protects the
    downside rather than the entry filter.
    """
    scored = []
    for sym in symbols:
        if sym not in prices or sym not in closes_by_symbol:
            continue
        closes = closes_by_symbol[sym]
        if len(closes) < 2:
            continue
        price = prices[sym]
        change_pct = (price - closes[0]) / closes[0] * 100
        scored.append({
            "symbol": sym,
            "price": float(f"{price:.8g}"),
            f"{lookback_days}d_change_pct": round(change_pct, 2),
            "recent_closes": [float(f"{c:.8g}") for c in closes[-10:]],
        })

    scored.sort(key=lambda x: x[f"{lookback_days}d_change_pct"], reverse=True)
    return {x["symbol"]: x for x in scored[:top_n]}


def rank_by_dip(levels, min_drop_pct=5.0, bounce_min_pct=1.0, bounce_max_pct=4.0, top_n=8,
                require_bounce=True):
    """The dip-buying selection rule - pure arithmetic, shared by the live
    Controller (via screen_dips() below) and the backtester, so a backtest can
    never select differently than production.

    levels: {symbol: (price_now, week_high, low_48h, high_48h)}. Each caller
    derives these from whatever bars it has: live uses hourly bars for a true
    48 hours, the backtester approximates with daily bars.

    A coin qualifies when it has fallen at least min_drop_pct below its week
    high, and then either:
      require_bounce=True  ("dip" style) - it is between bounce_min_pct and
          bounce_max_pct above its 48-hour low: dropped, and just starting to
          come back. Waits for a sign the fall has stopped.
      require_bounce=False ("dip_anytime" style, the owner's rule) - it is
          below its 48-hour high: still cheap relative to the last two days,
          with no wait for a bounce. Backtested Oct 2026: higher average but
          bumpier (+4.0% avg, won 2-3 of 6 windows, vs +2.7% / 4 of 6).
    Ranked deepest discount first."""
    picks = []
    for sym, (price, week_high, low_48h, high_48h) in levels.items():
        if not (price and week_high and low_48h and high_48h):
            continue
        from_high = (price - week_high) / week_high * 100
        bounce = (price - low_48h) / low_48h * 100
        below_2d_high = (price - high_48h) / high_48h * 100
        if from_high > -min_drop_pct:
            continue
        if require_bounce and not bounce_min_pct <= bounce <= bounce_max_pct:
            continue
        if not require_bounce and price >= high_48h:
            continue
        picks.append((from_high, sym, bounce, below_2d_high))
    picks.sort()
    return {sym: {
        "price": float(f"{levels[sym][0]:.8g}"),
        "from_week_high_change_pct": round(from_high, 2),
        "above_48h_low_pct": round(bounce, 2),
        "below_48h_high_pct": round(-below_2d_high, 2),
    } for from_high, sym, bounce, below_2d_high in picks[:top_n]}


def screen_dips(cfg, require_bounce=True):
    """Live wrapper for rank_by_dip(): hourly bars give a true 7-day high and
    48-hour low/high (daily bars can't - today's bar is only partly formed, so
    "the last two days" would mean anything from 24 to 48 hours depending on
    the time of day)."""
    symbols = tradable_universe()
    if not symbols:
        return {}
    bars = alpaca_client.get_crypto_hourly_bars(symbols, hours=24 * 7)
    prices = alpaca_client.get_crypto_batch_quotes(symbols)
    levels, daily_closes = {}, {}
    for sym, bs in bars.items():
        if sym not in prices or len(bs) < 48:
            continue
        # Hourly CLOSES, not highs/lows: Alpaca's hourly bars carry stray bad
        # trades (the same fake prints that inflated the early backtests).
        # Using bar highs, 10 of 25 coins looked 11-38% below their week high
        # when they were really 2-6% down (CRV "-38.5%" while trading in a 7%
        # band all week) - the deepest-first shortlist was mostly fakes, and
        # Claude rightly refused them ("something has gone wrong with them"),
        # holding 100+ times in a day with $477 idle.
        closes = [float(b.close) for b in bs]
        levels[sym] = (prices[sym], max(closes), min(closes[-48:]), max(closes[-48:]))
        # Price at this hour on each of the last 7 days, for Claude's context.
        daily_closes[sym] = [float(f"{float(bs[i].close):.8g}") for i in range(len(bs) - 1, -1, -24)][::-1]
    ranked = rank_by_dip(levels, cfg["dip_min_drop_pct"], cfg["dip_bounce_min_pct"],
                         cfg["dip_bounce_max_pct"], cfg["screen_top_n"], require_bounce=require_bounce)
    for sym, info in ranked.items():
        info["daily_prices_last_week"] = daily_closes[sym]
    return ranked


def screen(lookback_days=20, top_n=5):
    """Live wrapper: fetches current quotes + bars, then hands off to
    rank_by_momentum()."""
    symbols = tradable_universe()
    if not symbols:
        return {}

    prices = alpaca_client.get_crypto_batch_quotes(symbols)
    bars_by_symbol = alpaca_client.get_crypto_batch_bars(symbols, lookback_days)
    closes_by_symbol = {sym: [float(b.close) for b in bars] for sym, bars in bars_by_symbol.items()}

    return rank_by_momentum(symbols, prices, closes_by_symbol, lookback_days, top_n)
