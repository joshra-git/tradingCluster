"""
Stand-ins for Claude's judgement. Deliberately simple: the point of this
backtester is to test whether a candidate-selection rule plus the real
deterministic scaffolding (regime brake, sizing, stop-loss, take-profit,
give-back guard, fees) has any edge on its own. Replaying Claude's actual
decisions would cost real API money per run and isn't reproducible.

Each strategy answers one question: "which coins would I buy today, best
first?" The engine decides how many it can afford and handles every exit -
exactly like production, where Claude never controls exits either.

Inputs are daily bars only: {symbol: [(date, close, high, low), ...]} up to
and including today, oldest first.
"""
import major_coins


def momentum(history, cfg):
    """What the live system does today: rank by change over trend_window_days
    using the production ranking function, then keep only coins that are
    actually UP over that window (crypto_require_positive_trend) - the agent
    playbook rejects falling coins every time, so live never buys them."""
    n = cfg["trend_window_days"]
    prices, closes = {}, {}
    for s, rows in history.items():
        if len(rows) >= n:
            prices[s] = rows[-1][1]
            closes[s] = [r[1] for r in rows[-n:]]
    ranked = major_coins.rank_by_momentum(list(prices), prices, closes,
                                          lookback_days=n, top_n=cfg["screen_top_n"])
    key = f"{n}d_change_pct"
    return [s for s, d in ranked.items() if d[key] > 0]


def dip(history, cfg):
    """The owner's "buy near the 48-hour low" idea: a coin that has fallen at
    least dip_min_drop_pct from its 7-day high, and has just started to bounce
    - between dip_bounce_min_pct and dip_bounce_max_pct above its 2-day low.

    The bounce window is the important part. Below the minimum, it's still
    falling (no sign anyone is buying yet). Above the maximum, the bounce has
    already happened and we'd be chasing it. Daily-bar approximation of the
    48-hour low: the lowest low of the last two daily bars.

    Ranked by deepest discount first. The rule itself is the production
    function major_coins.rank_by_dip(); only the data extraction is here."""
    return _dip(history, cfg, require_bounce=True)


def dip_anytime(history, cfg):
    """The owner's variant: at least dip_min_drop_pct below the 7-day high and
    below the 2-day high, with no wait for a bounce."""
    return _dip(history, cfg, require_bounce=False)


def _dip(history, cfg, require_bounce):
    levels = {s: (rows[-1][1], max(r[2] for r in rows[-7:]), min(r[3] for r in rows[-2:]),
                  max(r[2] for r in rows[-2:]))
              for s, rows in history.items() if len(rows) >= 7}
    ranked = major_coins.rank_by_dip(levels, cfg["dip_min_drop_pct"], cfg["dip_bounce_min_pct"],
                                     cfg["dip_bounce_max_pct"], cfg["screen_top_n"],
                                     require_bounce=require_bounce)
    return list(ranked)


STRATEGIES = {"momentum": momentum, "dip": dip, "dip_anytime": dip_anytime}
