"""
Every proposal from an agent pod passes through here before it touches Alpaca.
The model proposes; this file has the final veto. Keep these checks boring and
deterministic on purpose - this is not a place for another LLM call.
"""
import math


def _floor6(qty):
    """Crypto quantity to Alpaca's 6 decimals, rounded down."""
    return math.floor(float(qty) * 1_000_000) / 1_000_000


def sellable_price(bid, fee_pct):
    """What one coin really turns into if sold now: the live bid minus
    Alpaca's selling fee. Crypto exits compare THIS against the entry price
    (which already includes the buying fee - see app.fill_effect), so the
    $10 take-profit, the give-back guard and the trailing stop all measure
    money you would actually get back, not the screen price. Shared with the
    backtester."""
    return bid * (1 - fee_pct / 100)


def compute_stop(entry, price, qty, hwm, stop_loss_pct_override, pos_asset_class, cfg):
    """The actual stop-price math. Used by enforce_exits() (which acts on it),
    the /status snapshot (which only displays it) and the backtester (which
    replays it) - one definition, so none of the three can drift from what
    really triggers a sell. Returns (stop_price, stop_pct, profit_locked)."""
    if pos_asset_class == "crypto":
        default_stop = cfg["crypto_stop_loss_pct"]
    else:
        default_stop = cfg["default_stop_loss_pct"]
    stop_pct = float(stop_loss_pct_override or default_stop)

    if not cfg["trailing_stop_enabled"]:
        return entry * (1 - stop_pct / 100), stop_pct, False

    hwm = max(hwm, entry, price)
    stop_price = hwm * (1 - stop_pct / 100)

    # Profit-giveback floor. The percentage trail above is measured against the
    # whole position, so on a small account it permits a give-back far larger
    # than the entire gain it is nominally protecting. This floor is measured
    # against the PROFIT instead, and only ever raises the sell price - it can
    # never loosen the underlying stop-loss.
    # Applies to shares too since the stocks fallback (owner's choice, Dec 2026).
    profit_locked = False
    if qty > 0:
        peak_profit = (hwm - entry) * qty
        if peak_profit >= cfg["crypto_profit_lock_trigger_usd"]:
            keep = peak_profit * (cfg["crypto_profit_keep_pct"] / 100.0)
            profit_floor_price = entry + keep / qty
            if profit_floor_price > stop_price:
                stop_price = profit_floor_price
                profit_locked = True
                stop_pct = (hwm - stop_price) / hwm * 100 if hwm else stop_pct
    return stop_price, stop_pct, profit_locked


def take_profit_price(entry, qty, pos_asset_class, cfg):
    """Price at which this position reaches the flat dollar take-profit, or
    None if that's disabled. Expressed as a price so it composes with the
    same comparison enforce_exits() already makes, and so /status can show
    the actual number to watch for."""
    if qty <= 0:  # shares get the same $ target as coins (owner's choice, Dec 2026)
        return None
    target = cfg.get("crypto_take_profit_usd", 0)
    if not target:
        return None
    return entry + target / qty


def spiked_without_pullback(stats, config):
    """The dip-buy guardrail: a coin that has jumped more than
    crypto_max_24h_runup_pct today must come back at least
    crypto_min_pullback_from_high_pct off its high before we buy it.

    Both conditions together, deliberately. The two used to be checked
    independently, which turned "don't chase a spike" into "never buy anything
    within 1% of its daily high" - and a coin that is steadily climbing is
    ALWAYS near its daily high. That removed BTC at +0.3% on the day, and
    would have stripped out exactly the steady climbers the agent playbook
    asks for. Shared by risk.validate_proposal() and the /screen pre-filter so
    the two can never disagree."""
    return (stats["change_24h_pct"] > config.get("crypto_max_24h_runup_pct", 10)
            and stats["pullback_from_high_pct"] < config.get("crypto_min_pullback_from_high_pct", 2))


def validate_proposal(agent, proposal, config, todays_pnl, account_day_trade_count,
                      claimed_symbols=None):
    """
    agent: dict from db.get_agent()
    proposal: dict with symbol, side, qty, stop_loss_pct (for buys)
    config: parsed tier config
    claimed_symbols: symbols other agents already hold or have pending orders for
    Returns (approved: bool, reason: str | None, sized_qty: int)
    """
    balance = float(agent["current_balance"])
    qty = float(proposal["qty"])
    side = proposal["side"]
    symbol = proposal["symbol"]
    claimed_symbols = claimed_symbols or []
    # Crypto trades in fractions and has no pattern-day-trader rule, so two of
    # the checks below simply do not apply to it.
    is_crypto = proposal.get("asset_class") == "crypto"
    # Crypto is always fractional; stocks depend on the asset. Fractional sizing
    # is what lets a $650 share fit inside a $300 position budget at all.
    allows_fractions = is_crypto or proposal.get("fractionable", False)

    # 1. Mandatory stop-loss on every buy. No exceptions - this is the one rule
    #    that most directly caps how bad a single bad call can get.
    if side == "buy" and not proposal.get("stop_loss_pct"):
        return False, "buy proposals must include stop_loss_pct", 0
    # Present isn't enough - it has to be a sane distance. One live buy came
    # through with 0.07 (almost certainly 7% written as a fraction), a trailing
    # stop so tight it sells on the next tick. Reject rather than guess what was
    # meant; the next cycle can propose it properly.
    if side == "buy":
        stop = float(proposal["stop_loss_pct"])
        lo, hi = config.get("min_stop_loss_pct", 1.0), config.get("max_stop_loss_pct", 25.0)
        if not lo <= stop <= hi:
            return False, (f"stop-loss of {stop:g}% is outside the sensible {lo:g}-{hi:g}% "
                           f"range (a percentage like 7, not a fraction like 0.07)"), 0

    # 2. Diversification: one agent per symbol. If another agent is already in this
    #    name, this one has to find something else. Without this, agents looking at
    #    an identical shortlist reliably converge on the same pick, which quietly
    #    doubles exposure to a single company while looking like two positions.
    #    Only applies to buys - selling out of something is always allowed.
    if (side == "buy" and config.get("enforce_diversification", True)
            and symbol in claimed_symbols):
        return False, f"another agent already holds {symbol} - keeping the eggs in different baskets", 0

    # 2b. Dip-buy guardrails for crypto. Don't buy something already
    #     up hard in the last 24h - enter on a pullback, not at the peak.
    #     Fails open (no stats = no block) so a data hiccup can't halt trades.
    if side == "buy" and is_crypto and config.get("dip_buy_guardrails_enabled", True):
        stats = proposal.get("stats_24h")
        if stats is None:
            from alpaca_client import get_crypto_24h_stats
            stats = get_crypto_24h_stats(symbol)
        if stats and spiked_without_pullback(stats, config):
            return False, (f"{symbol} is up {stats['change_24h_pct']:.1f}% in 24h and only "
                           f"{stats['pullback_from_high_pct']:.1f}% off its high - waiting "
                           f"for a pullback"), 0

    # 3. Max position size as a fraction of this agent's TOTAL capital - cash
    #    plus what it already holds - not of the cash it happens to have left.
    #
    #    Sizing off remaining cash compounds downward: each buy takes 25% of
    #    what's left, so the next one is 25% of 75%, then of 56%, and so on.
    #    One agent's positions came out $192, $130, $90, $47, $43 - the same
    #    rule each time, shrinking geometrically, and it can never finish
    #    deploying because 25% of the remainder is never the remainder. Worse,
    #    a flat dollar take-profit becomes unreachable on the small ones: $10
    #    on a $43 position needs a 23% move, versus 5% on a $192 one, so the
    #    later buys quietly can't ever hit the target the earlier ones can.
    #    Against total capital, every position is the same ~25% slice and four
    #    of them is fully invested, which is what the cap always meant.
    max_position_pct = config.get("max_position_pct", 0.25)
    equity = balance + float(agent.get("position_value") or 0)
    # Never size above the cash actually on hand, whatever the equity says.
    position_cap = min(equity * max_position_pct, balance)
    cap_reason = f"max_position_pct ({max_position_pct:.0%})"

    # 3b. Per-coin concentration limit. max_position_pct caps each ORDER, so an
    #     agent adding to the same coin again and again could still end up with
    #     most of its money in one name (one did: 85% in BCH). This caps the
    #     total held in any single coin as a share of the agent's own capital.
    max_coin = config.get("max_single_coin_pct", 1.0)
    if side == "buy" and max_coin < 1.0:
        held = float(proposal.get("held_value_in_symbol") or 0)
        room = equity * max_coin - held
        if room < config.get("min_cash_to_act", 25.0):
            return False, (f"already has ${held:,.2f} in {symbol} - the limit is {max_coin:.0%} "
                           f"of this agent's money in any one coin"), 0
        if room < position_cap:
            cap_reason = f"the {max_coin:.0%}-per-coin limit"
        position_cap = min(position_cap, room)

    ref_price = proposal.get("ref_price", 0)
    est_cost = qty * ref_price
    resize_note = None
    if side == "buy" and est_cost > position_cap:
        # Whole shares only - Alpaca rejects fractional quantities on many stocks,
        # and rounding down is the safe direction (never spend more than intended).
        budget = position_cap
        raw_qty = budget / max(ref_price, 0.01)
        if allows_fractions:
            qty = _floor6(raw_qty)
            if qty <= 0:
                return False, f"position budget of ${budget:,.2f} is too small to buy any {symbol}", 0
        else:
            qty = int(raw_qty)
            if qty < 1:
                return False, (f"one whole share of {symbol} costs more than this agent's "
                               f"per-position limit of ${budget:,.2f}, and it cannot be "
                               f"bought in fractions"), 0
        # Carry on to the remaining checks. This used to `return True` right
        # here, so any buy that needed trimming skipped the daily-loss halt and
        # the PDT check below entirely.
        resize_note = f"resized to respect {cap_reason}"

    # 4. Daily loss circuit breaker, per agent.
    max_daily_loss_pct = config.get("max_daily_loss_pct", 0.10)
    if todays_pnl < -balance * max_daily_loss_pct:
        return False, "daily loss limit hit for this agent - halted for today", 0

    # 5. PDT awareness. This is an ACCOUNT-WIDE limit on Alpaca's side, not per-agent,
    #    so it's checked against the account total, not this agent alone.
    pdt_threshold = config.get("pdt_day_trade_limit", 3)
    if not is_crypto and account_day_trade_count >= pdt_threshold and balance < 25000:
        return False, "approaching PDT day-trade limit for the account - blocking further same-day round trips", 0

    if side == "buy" and not allows_fractions and int(qty) < 1:
        return False, "proposed quantity rounds down to zero whole shares", 0

    if allows_fractions:
        # DOWN, never to nearest: rounding up a full-position sell asks for
        # more coins than are held and Alpaca rejects it outright.
        return True, resize_note, _floor6(qty)
    return True, resize_note, int(qty) if side == "buy" else qty
