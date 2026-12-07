"""
Reads the tier config from a mounted ConfigMap volume every time it's called
(NOT cached at startup). ConfigMap volumes sync to disk periodically without a
pod restart, so editing the ConfigMap and re-applying it changes behaviour on
the next reconcile pass with no redeploy needed.
"""
import os
import yaml

CONFIG_PATH = os.environ.get("TIER_CONFIG_PATH", "/etc/trading-config/config.yaml")

DEFAULTS = {
    # --- what to trade ---
    # Both on = agents are split 50/50 between the two. Both off is rejected.
    "stocks_enabled": False,
    "crypto_enabled": True,

    # --- capital tiers ---
    "min_capital": 250,
    "max_capital": 800,
    "initial_pod_count": 2,
    # Style for each agent created at bootstrap, in order (agent-001 first).
    # Empty or shorter than initial_pod_count = the rest default to momentum.
    "initial_agent_styles": [],
    "cull_floor_fraction": 0.2,

    # --- risk limits ---
    "max_position_pct": 0.25,
    "max_daily_loss_pct": 0.10,
    "pdt_day_trade_limit": 3,          # stocks only; crypto has no PDT rule

    # --- exits, enforced by the Controller ---
    # Cost control. A fully invested agent has nothing to decide - the Controller
    # exits positions without any model call - so it stops thinking until it has
    # enough spare cash to actually open a position again.
    "trailing_stop_enabled": True,        # stop follows the price up; winners run
    "min_cash_to_act": 25.0,              # deployable cash below this = don't call the model
    "cycle_fully_invested_seconds": 3600, # how often a fully invested agent looks anyway
    "order_sync_interval_seconds": 20,    # how often we ask Alpaca what actually filled
    # A crypto market order fills in seconds or not at all. Past this, cancel it -
    # an unresolved order holds the agent's one-order-in-flight slot and strands
    # all of that agent's cash until someone notices.
    "order_stale_timeout_seconds": 300,
    # Alpaca's crypto taker fee at the entry volume tier (<$100k/30 days).
    # Charged on paper AND live - in coins on a buy, in USD on a sell - and
    # never shown in accrued_fees. See app.fill_effect().
    "crypto_fee_pct": 0.25,
    # After a trailing stop / stop-loss sells a coin, that agent can't buy the
    # same coin again for this many hours (0 = off). See db.recent_stop_out_symbols().
    "stop_out_cooldown_hours": 24,
    "exit_check_interval_seconds": 60,
    "take_profit_pct": 15.0,
    "default_stop_loss_pct": 8.0,
    "crypto_stop_loss_pct": 12.0,      # crypto swings harder, so a wider stop
    "crypto_take_profit_pct": 20.0,
    # Take the win. Sell outright once a crypto position is up this many
    # DOLLARS. Deliberately a dollar figure, not a percentage: the owner thinks
    # in dollars ("I'd rather bank $10 than wait for $20") and on ~$130
    # positions $10 is a ~7-8% move, comfortably clear of the ~0.9-1.1%
    # round-trip cost of actually trading it. Set to 0 to disable.
    "crypto_take_profit_usd": 10.0,

    # Profit-giveback guard, for positions that gain real money but stall
    # before reaching the take-profit above.
    #
    # The old version of this tightened the PRICE trail to 4%, which sounds
    # protective and isn't: 4% of an $89 position is $3.50, so a $1.78 gain
    # could drain away entirely without ever tripping it. The trail was sized
    # against the money you PUT IN, not the money you MADE - those are wildly
    # different numbers on a small account, and that mismatch is why wins kept
    # evaporating (ARB peaked +$8.64 and fell to -$1.09 untouched).
    #
    # So this now measures the profit itself: once peak profit has crossed the
    # trigger, keep at least this percentage of that peak. Peak $8 with 50% =
    # sell if profit falls back under $4. Scales with the size of the win
    # rather than the size of the position. Triggers on PEAK profit, so it
    # can't flicker off again once earned.
    "crypto_profit_lock_trigger_usd": 5.0,
    "crypto_profit_keep_pct": 50.0,

    # --- discovery and screening ---
    "discovery_interval_seconds": 900,
    "min_price_floor": 5.0,
    "persistence_min_appearances": 2,
    "persistence_lookback": 3,
    "screen_top_n": 8,     # widened alongside the major_coins.py expansion -
                            # a wider universe with the same top-5 cutoff would
                            # still just show the same handful of biggest
                            # movers every cycle
    "trend_window_days": 5,
    # Drop crypto candidates that are DOWN over trend_window_days before Claude
    # sees them - the momentum playbook rejects every one, so asking costs
    # money for a guaranteed "hold". Turn off if switching to a dip-buying style.
    "crypto_require_positive_trend": True,

    # --- daily competition between agents (owner's design, Dec 2026) ---
    # Each night at crypto_active_end_hour, each agent's total value (cash +
    # holdings) is compared with the previous night's. The bigger % gain is
    # king for the next day: it may put up to the king fraction of its capital
    # into each buy, everyone else the challenger fraction. Before anyone has
    # won a day, everyone uses max_position_pct as normal. No money moves
    # between agents - the prize is buying room plus bragging rights.
    "competition_enabled": True,
    "competition_king_position_pct": 0.40,
    "competition_challenger_position_pct": 0.25,
    # Each further day in a row the king wins adds this much to its per-buy cap
    # (owner's idea: 40% -> 42% -> 44%...). Capped at max_single_coin_pct, since
    # a single buy above that would break the per-coin limit anyway.
    "competition_king_streak_bonus_pct": 0.02,
    "competition_goal_pct": 2.0,          # shown on the scoreboard and to Claude

    # No agent may hold more than this fraction of its own total capital in a
    # single coin. Buys are trimmed to fit, or refused if there's no room left.
    # Owner's call (Dec 2026) after one agent put 85% of its money into BCH.
    "max_single_coin_pct": 0.50,
    # Dip-buying agents (strategy style "dip"): a coin qualifies when it is at
    # least dip_min_drop_pct below its 7-day high AND between dip_bounce_min_pct
    # and dip_bounce_max_pct above its 48-hour low - fallen, and just starting
    # to recover. Below the bounce minimum it's still falling; above the maximum
    # the bounce already happened. Backtested Oct 2026: 3%, 5% and 8% drops all
    # landed close together, so 5% is kept as the untuned original choice.
    "dip_min_drop_pct": 5.0,
    "dip_bounce_min_pct": 1.0,
    "dip_bounce_max_pct": 4.0,

    # --- pacing: stocks follow the US market session ---
    "cycle_hunting_seconds": 90,          # has cash: look hard and often for an entry
    # Was 3600. Lowered for the daily competition (Dec 2026) so an agent reviews
    # what it holds often enough to sell a good gain and move the money on. The
    # agent still only pays for a call when something has actually moved (see
    # _worth_asking() in agent.py), so this is a ceiling on cadence, not a cost.
    "cycle_holding_seconds": 900,
    "cycle_weekday_seconds": 600,
    "cycle_weekend_seconds": 3600,

    # --- pacing: crypto trades 24/7, so it thinks on the same cadence around
    #     the clock - no owner-waking-hours gating any more. crypto_timezone
    #     and crypto_active_end_hour are now only used to time the once-daily
    #     Telegram summary, not to decide whether to think.
    "crypto_timezone": "Australia/Brisbane",
    "crypto_active_end_hour": 22,      # 10pm local - daily summary fires here
    "cycle_crypto_active_seconds": 120,

    # Real spend, pulled from Anthropic's Usage & Cost Admin API when an admin
    # key is available. Anthropic bills in USD, so AUD needs a conversion rate.
    "cost_sync_interval_seconds": 21600,  # every 6h; cost data lags a little anyway
    "cost_report_days": 14,
    "usd_aud_fallback_rate": 1.50,        # used only if the FX lookup fails
    "weekly_cost_target_aud": 5.00,       # what you are willing to spend to run this
    # Market regime brake. Scores the broad market 0-100 and scales how much
    # agents may deploy. Only ever reduces exposure - never forces a sale, and
    # existing stop-losses keep running regardless.
    "regime_filter_enabled": True,
    "regime_refresh_seconds": 3600,
    # Telegram update on the market brake every N hours (0 = off), at fixed
    # Brisbane times: 6 -> midnight, 6am, noon, 6pm. Owner's request, 5 Dec 2026.
    "brake_update_every_hours": 6,
    # While the brake reads risk-off, make no AI calls at all, even with coins
    # held (exits don't need the AI). Owner's call, 5 Dec 2026.
    "pause_ai_while_brake_on": True,
    # Owner's design (7 Dec 2026): while the CRYPTO brake is on, crypto agents
    # buy US shares (safe_universe.SP100) instead, obeying the STOCK brake.
    # Crypto stays the priority - back to coins the moment its brake lifts;
    # shares already held are kept until their own exits sell them.
    "stocks_fallback_enabled": True,
    # ...and while BOTH brakes are on, idle cash is parked in a cash-like fund
    # during US market hours and sold as soon as either brake lifts. BOXX, not
    # SGOV: SGOV pays its interest as a monthly dividend, which Alpaca's paper
    # account never credits; BOXX grows in price instead, so paper shows what
    # live would earn.
    "park_idle_cash_enabled": True,
    "park_symbol": "BOXX",
    "park_min_usd": 50,
    "regime_risk_on_threshold": 70,     # at or above: full size
    "regime_risk_off_threshold": 40,    # below: no new positions
    "regime_neutral_multiplier": 0.5,   # between the two: half size
    "daily_call_budget": 1400,
    "reconcile_interval_seconds": 60,
}


def load():
    try:
        with open(CONFIG_PATH) as f:
            cfg = yaml.safe_load(f) or {}
    except FileNotFoundError:
        cfg = {}
    merged = {**DEFAULTS, **cfg}
    if not merged["stocks_enabled"] and not merged["crypto_enabled"]:
        # Refusing to silently do nothing - if both are off, that's a config
        # mistake, and falling back to crypto is the safer guess than halting.
        merged["crypto_enabled"] = True
    return merged


def enabled_asset_classes(cfg=None):
    cfg = cfg or load()
    classes = []
    if cfg["stocks_enabled"]:
        classes.append("stocks")
    if cfg["crypto_enabled"]:
        classes.append("crypto")
    return classes
