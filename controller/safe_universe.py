"""
A curated universe of large, liquid, established companies.

This exists because Alpaca's "movers" screener returns the day's biggest
percentage gainers - structurally a list of the most volatile stocks in the
market. Buying from that list means repeatedly buying things that have already
spiked, moments before the people sitting on those gains take them. GTBP was
bought that way and gapped down 13% at the open.

These names move less, but they gap less, fill cleanly, and do not run 15%
intraday swings that blow through a stop-loss before it can act.
"""
import alpaca_client

MAX_RUNUP_PCT = 25.0        # already up this much? too late, skip it
MAX_DAILY_SWING_PCT = 8.0   # too choppy to hold a stop through

SAFE_UNIVERSE = [
    "AAPL","MSFT","GOOGL","AMZN","NVDA","META","AVGO","ORCL","CRM","ADBE",
    "CSCO","AMD","INTC","QCOM","TXN","IBM","NOW","INTU",
    "JPM","BAC","WFC","GS","MS","V","MA","AXP","BLK","SCHW","C","PGR",
    "UNH","JNJ","LLY","ABBV","MRK","PFE","TMO","ABT","DHR","AMGN","BMY","CVS",
    "WMT","COST","HD","PG","KO","PEP","MCD","NKE","SBUX","TGT","LOW","CL","MDLZ",
    "CAT","BA","HON","GE","UPS","LMT","RTX","DE","XOM","CVX","COP","NEE","UNP",
    "DIS","NFLX","CMCSA","T","VZ","TMUS",
    "SPY","QQQ","DIA","IWM","VOO","VTI",
]


def screen(lookback_days=5, top_n=5):
    prices = alpaca_client.get_batch_quotes(SAFE_UNIVERSE)
    bars_by_symbol = alpaca_client.get_batch_bars(SAFE_UNIVERSE, lookback_days)

    scored = []
    for sym in SAFE_UNIVERSE:
        if sym not in prices or sym not in bars_by_symbol:
            continue
        bars = bars_by_symbol[sym]
        if len(bars) < 2:
            continue
        price = prices[sym]
        change_pct = (price - float(bars[0].close)) / float(bars[0].close) * 100

        # Only buy things going up. A large cap falling is still a falling knife.
        if change_pct <= 0 or change_pct > MAX_RUNUP_PCT:
            continue

        swings = [(float(b.high) - float(b.low)) / float(b.low) * 100 for b in bars if b.low]
        avg_swing = sum(swings) / len(swings) if swings else 0
        if avg_swing > MAX_DAILY_SWING_PCT:
            continue

        scored.append({
            "symbol": sym,
            "price": round(price, 2),
            f"{lookback_days}d_change_pct": round(change_pct, 2),
            "avg_daily_swing_pct": round(avg_swing, 1),
            "recent_closes": [round(float(b.close), 2) for b in bars],
        })

    scored.sort(key=lambda x: x[f"{lookback_days}d_change_pct"], reverse=True)
    return {x["symbol"]: x for x in scored[:top_n]}


# ---------------------------------------------------------------------------
# The stocks fallback (owner's design, Dec 2026): while the CRYPTO brake is
# on, crypto agents buy US shares instead, picking the same way they pick
# coins (the same dip rule, major_coins.rank_by_dip). Chosen from roughly the
# S&P 100 - the biggest, most-traded US companies - not from the daily movers
# list, which is structurally a list of the jumpiest stocks in the market.
# Checked against Alpaca 7 Dec 2026: all tradable and fractional (BK is not
# listed, so it is left out). Index funds are deliberately not here - the
# brake already judges the market as a whole.
# ---------------------------------------------------------------------------
SP100 = [
    "AAPL", "ABBV", "ABT", "ACN", "ADBE", "AIG", "AMD", "AMGN", "AMT", "AMZN",
    "AVGO", "AXP", "BA", "BAC", "BKNG", "BLK", "BMY", "BRK.B", "C", "CAT",
    "CHTR", "CL", "CMCSA", "COF", "COP", "COST", "CRM", "CSCO", "CVS", "CVX",
    "DE", "DHR", "DIS", "DUK", "EMR", "F", "FDX", "GD", "GE", "GILD",
    "GM", "GOOGL", "GS", "HD", "HON", "IBM", "INTC", "INTU", "ISRG", "JNJ",
    "JPM", "KO", "LIN", "LLY", "LMT", "LOW", "MA", "MCD", "MDLZ", "MDT",
    "MET", "META", "MMM", "MO", "MRK", "MS", "MSFT", "NEE", "NFLX", "NKE",
    "NOW", "NVDA", "ORCL", "PEP", "PFE", "PG", "PLTR", "PM", "PYPL", "QCOM",
    "RTX", "SBUX", "SCHW", "SO", "SPG", "T", "TGT", "TMO", "TMUS", "TSLA",
    "TXN", "UBER", "UNH", "UNP", "UPS", "USB", "V", "VZ", "WFC", "WMT", "XOM",
]


def screen_dips(cfg, require_bounce=True):
    """Stock version of major_coins.screen_dips(): the same pure rank_by_dip()
    rule, fed from DAILY closes (the backtester's approximation) rather than
    hourly bars - stocks trade 6.5 hours a day, so "the last 48 hours" of
    hourly bars would mostly be overnight gaps. Closes only, never highs or
    lows (bad prints - see CLAUDE.md gotchas).

    week high = highest of the last 6 daily closes (about a week of trading
    days) and today's price; 2-day high/low = the last 3 closes and today's
    price."""
    import major_coins  # local: major_coins imports alpaca_client too
    bars = alpaca_client.get_batch_bars(SP100, lookback_days=7)
    levels, closes_by = {}, {}
    for sym, bs in bars.items():
        closes = [float(b.close) for b in bs]
        if len(closes) < 4:
            continue
        # Today's (still-forming) daily bar's close IS the latest trade, which
        # is a better "price now" than IEX's quote (a single venue, often wide).
        price = closes[-1]
        levels[sym] = (price, max(closes[-6:]), min(closes[-3:]), max(closes[-3:]))
        closes_by[sym] = closes
    ranked = major_coins.rank_by_dip(levels, cfg["dip_min_drop_pct"], cfg["dip_bounce_min_pct"],
                                     cfg["dip_bounce_max_pct"], cfg["screen_top_n"],
                                     require_bounce=require_bounce)
    for sym, info in ranked.items():
        info["daily_closes_last_week"] = [round(c, 2) for c in closes_by[sym][-6:]]
    return ranked
