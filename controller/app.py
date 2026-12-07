import logging
from zoneinfo import ZoneInfo
import uuid
from datetime import datetime, timezone
from flask import Flask, request, jsonify
from apscheduler.schedulers.background import BackgroundScheduler

import db
import risk
import alpaca_client
import k8s_client
import tier_config
import market_regime
import major_coins
import market_hours
import safe_universe
import anthropic_admin
import telegram_client

# Log in Brisbane time, not UTC. Container logs default to UTC, which makes it
# genuinely hard to line up "when did it buy that" against your own day.
class _BrisbaneFormatter(logging.Formatter):
    _TZ = ZoneInfo("Australia/Brisbane")

    def formatTime(self, record, datefmt=None):
        dt = datetime.fromtimestamp(record.created, tz=self._TZ)
        return dt.strftime(datefmt or "%H:%M:%S")


_handler = logging.StreamHandler()
_handler.setFormatter(_BrisbaneFormatter("%(asctime)s AEST  %(message)s"))
logging.basicConfig(level=logging.INFO, handlers=[_handler], force=True)
log = logging.getLogger("controller")

# basicConfig above applies to every logger in the process, including
# APScheduler's own - which announces every job starting and finishing at INFO
# level ("Running job...", "...executed successfully"). That's pure scheduler
# bookkeeping, not something that happened in the trading system, and it was
# drowning out the lines that actually matter. Raised to WARNING: APScheduler
# logs a genuine failure via .exception()/.error(), both above WARNING, so a
# broken job (like the reconcile() crash this caught) still surfaces - only
# the "I started, I finished" noise goes quiet.
logging.getLogger("apscheduler").setLevel(logging.WARNING)
# Same problem, different source: Flask's dev server logs every single HTTP
# request/response line by pod IP - "POST /heartbeat 200", "GET /screen 200" -
# once per agent per cycle. That's traffic, not an event; the endpoint
# handlers themselves already log the events that matter (a fill, an exit, a
# regime score). An actual server error still surfaces through Flask's own
# exception handling, which isn't gated by this logger.
logging.getLogger("werkzeug").setLevel(logging.WARNING)

app = Flask(__name__)

# Whether the cost-vs-profit circuit breaker is currently blocking new
# positions - recomputed once per reconcile() pass (not per heartbeat, which
# is far more frequent than this needs to be), read by heartbeat() to gate
# can_act. Module-level is fine: a pod restart just re-evaluates fresh on the
# next reconcile pass, a safe default rather than a risky one.
_cost_breaker = {"tripped": False}


# ---------------------------------------------------------------------------
# Agent-facing API. Agent pods ONLY ever call these two endpoints - they never
# touch Postgres or Alpaca directly.
# ---------------------------------------------------------------------------

def cooling_off_symbols(agent_id, asset_class, cfg):
    """Coins this agent may not buy back yet after a safety-net sale. All of
    them are cleared the moment the market brake comes good (see
    db.recent_stop_out_symbols) - only while the brake is in use, since with
    it switched off its readings aren't being refreshed."""
    hours = cfg.get("stop_out_cooldown_hours", 24)
    if not hours:
        return set()
    lifted = db.brake_lifted_at(asset_class) if cfg.get("regime_filter_enabled", True) else None
    return db.recent_stop_out_symbols(agent_id, hours, cleared_since=lifted)


def symbol_asset_class(symbol):
    """Which market a SYMBOL belongs to - crypto pairs always carry a slash
    ("BTC/USD"), shares never do. Positions, fills and exits go by this, not
    by the agent's home market, because since the stocks fallback a crypto
    agent can hold shares (and keeps them after switching back)."""
    return "crypto" if "/" in symbol else "stocks"


def active_asset_class(agent, cfg):
    """The market this agent BUYS in right now. Crypto agents switch to US
    shares while the crypto brake reads risk-off (owner's design, Dec 2026) -
    a genuine risk-off reading only; a failed read ("unknown") keeps them on
    crypto. They switch back the moment it lifts: crypto is the priority."""
    home = db.agent_asset_class(agent)
    if (home == "crypto" and cfg.get("stocks_fallback_enabled", True)
            and cfg.get("regime_filter_enabled", True)):
        row = db.latest_regime("crypto")
        if row and row["regime"] == "risk-off":
            return "stocks"
    return home


@app.route("/propose", methods=["POST"])
def propose():
    body = request.get_json(force=True)
    agent_name = body["agent_name"]
    agent = db.get_agent(agent_name)
    if agent is None or agent["status"] != "active":
        return jsonify({"approved": False, "reason": "unknown or inactive agent"}), 404

    cfg = tier_config.load()
    # The daily competition decides this agent's buy size (king vs challenger).
    # Applied before the regime multiplier below, which scales whatever it is.
    cfg = {**cfg, "max_position_pct": agent_position_pct(agent_name, cfg)}

    # attach a reference price so the risk layer can size the position correctly
    asset_class = symbol_asset_class(body["symbol"])
    body["asset_class"] = asset_class
    park_symbol = cfg.get("park_symbol", "BOXX")
    if body["symbol"] == park_symbol:
        return jsonify({"approved": False,
                        "reason": f"{park_symbol} is the cash fund - the Controller manages it"}), 200
    if body["side"] == "buy" and asset_class != active_asset_class(agent, cfg):
        return jsonify({"approved": False,
                        "reason": f"this agent is buying {active_asset_class(agent, cfg)} right now, "
                                  f"not {asset_class}"}), 200
    # A share order outside US hours would sit queued until the open (and be
    # cancelled as stale long before). Agents only think in stock mode while
    # the market is open, but one holding shares can try to sell overnight.
    if asset_class == "stocks" and market_hours.get_market_session() != "open":
        return jsonify({"approved": False,
                        "reason": "the US share market is closed - shares can only be traded "
                                  "while it is open"}), 200
    try:
        ref_price = alpaca_client.price_for(body["symbol"], asset_class)
    except Exception as e:
        return jsonify({"approved": False, "reason": f"could not fetch quote: {e}"}), 502
    body["ref_price"] = ref_price
    if body["side"] == "buy":
        held = db.get_position(agent["id"], body["symbol"])
        body["held_value_in_symbol"] = float(held["qty"]) * ref_price if held else 0.0

    todays_pnl = db.todays_trade_pnl(agent["id"])
    # Only matters for shares (risk.py skips it for crypto). Real stock day
    # trades only - the old all-trades count is always over 3 with crypto.
    account_day_trades = db.stock_day_trade_count() if asset_class == "stocks" else 0

    # Until a fill is confirmed the ledger balance still counts money that is
    # already committed, so a second buy could spend it twice - this is exactly
    # how one agent ended up holding 3x its allocation. The original fix was to
    # allow only ONE order in flight per agent, which was correct but blunt: it
    # also meant several small buys had to be spread over several cycles (paying
    # for a model call each time), and one unfillable order stranded the agent
    # entirely. Tracking the committed dollars instead keeps the same guarantee
    # - never approve spending money that is already spoken for - while letting
    # an agent open several positions from a single decision.
    pending_value = db.agent_pending_buy_value(agent["id"]) if body["side"] == "buy" else 0.0
    if body["side"] == "buy":
        spendable = float(agent["current_balance"]) - pending_value
        if spendable < cfg.get("min_cash_to_act", 25.0):
            return jsonify({
                "approved": False,
                "reason": (f"${pending_value:,.2f} of this agent's cash is already committed to "
                           f"buys that haven't filled yet"),
            }), 200
        # Everything downstream sizes against the balance, so hand it the money
        # that is genuinely still available rather than the stale headline figure.
        agent = {**agent, "current_balance": spendable}

    # Large caps mostly allow fractional shares, which is what makes a $650
    # stock buyable on a $300 budget. Only ask once per symbol.
    if asset_class != "crypto":
        body["fractionable"] = alpaca_client.is_fractionable(body["symbol"])

    if cfg.get("regime_filter_enabled", True):
        row = db.latest_regime(asset_class)
        if row:
            mult = market_regime.exposure_multiplier(int(row["score"]), cfg)
            if mult <= 0:
                return jsonify({"approved": False,
                                "reason": f"market regime is {row['regime']} - no new positions"}), 200
            cfg = {**cfg, "max_position_pct": cfg["max_position_pct"] * mult}

    # Same enforcement shape as the regime check above: can_act only slows how
    # OFTEN an agent gets asked (heartbeat's should_think cadence) - it never
    # blocks a buy that reaches this endpoint anyway, e.g. during a slower
    # holding-mode check-in. Without a real reject here too, a tripped cost
    # breaker would only be a rate limiter, not the guarantee it's meant to be.
    if body["side"] == "buy" and not alpaca_client.PAPER and _cost_breaker["tripped"]:
        return jsonify({"approved": False,
                        "reason": "Claude spend has outrun trading profit this week - no new positions"}), 200

    # Cool-down after a safety-net sale: no buying the same coin back for a
    # while (see db.recent_stop_out_symbols). /screen already hides these, so
    # this is the backstop for a proposal that names one anyway.
    cooldown_h = cfg.get("stop_out_cooldown_hours", 24)
    if (body["side"] == "buy" and cooldown_h
            and body["symbol"] in cooling_off_symbols(agent["id"], asset_class, cfg)):
        return jsonify({"approved": False,
                        "reason": (f"the safety net sold {body['symbol']} for this agent in the last "
                                   f"{cooldown_h:g} hours - waiting before buying it back")}), 200

    claimed = db.symbols_claimed_by_others(agent["id"])
    agent = {**agent, "position_value": db.agent_position_value(agent["id"])}
    approved, reason, sized_qty = risk.validate_proposal(
        agent, body, cfg, todays_pnl, account_day_trades, claimed_symbols=claimed
    )

    client_order_id = f"{agent_name}-{uuid.uuid4()}"
    trade = db.record_trade(
        agent_id=agent["id"],
        client_order_id=client_order_id,
        symbol=body["symbol"],
        side=body["side"],
        qty=sized_qty,
        stop_loss_pct=body.get("stop_loss_pct"),
        reasoning=body.get("reasoning"),
        status="accepted" if approved else "rejected",
        est_cost=(sized_qty * ref_price) if (approved and body["side"] == "buy") else None,
    )

    if not approved:
        db.update_trade_status(client_order_id, "rejected", reject_reason=reason)
        return jsonify({"approved": False, "reason": reason}), 200

    try:
        result = alpaca_client.submit_market_order(
            symbol=body["symbol"], side=body["side"], qty=sized_qty,
            client_order_id=client_order_id, asset_class=asset_class
        )
    except Exception as e:
        db.update_trade_status(client_order_id, "failed", reject_reason=str(e))
        return jsonify({"approved": True, "executed": False, "error": str(e)}), 502

    filled_price = result.get("filled_price")
    db.update_trade_status(
        client_order_id, "filled" if filled_price else "accepted",
        alpaca_order_id=result["alpaca_order_id"], filled_price=filled_price,
        filled_at=datetime.now(timezone.utc) if filled_price else None,
    )

    if filled_price:
        # Re-read the stored balance: for buys, `agent` above holds the
        # SPENDABLE figure (stored balance minus other unfilled commitments),
        # and writing a balance derived from that would permanently drop the
        # still-pending amounts from the ledger.
        balance_before = float(db.get_agent(agent_name)["current_balance"])
        cash_delta, pos_qty, pos_price = fill_effect(body["side"], sized_qty, filled_price, asset_class, cfg)
        new_balance = balance_before + cash_delta
        entry_price = None
        if body["side"] == "sell":
            pos = db.get_position(agent["id"], body["symbol"])
            entry_price = float(pos["avg_entry_price"]) if pos and pos["avg_entry_price"] else None
        db.update_balance(agent_name, new_balance)
        db.apply_fill_to_position(agent["id"], body["symbol"], body["side"], pos_qty, pos_price,
                                   body.get("stop_loss_pct"))
        if body["side"] == "buy":
            telegram_client.notify_buy(agent_name, body["symbol"], sized_qty, filled_price,
                                        balance_before, new_balance,
                                        stop_loss_pct=body.get("stop_loss_pct"),
                                        reasoning=body.get("reasoning"),
                                        fee_pct=cfg.get("crypto_fee_pct", 0.25) if asset_class == "crypto" else 0)
        else:
            telegram_client.notify_sell(agent_name, body["symbol"], sized_qty, pos_price, entry_price,
                                         new_balance, is_auto_exit=False,
                                         opened_at=pos["opened_at"] if pos else None,
                                         reasoning=body.get("reasoning"))

    return jsonify({"approved": True, "executed": True, "sizing_note": reason, "order": result}), 200


@app.route("/screen", methods=["GET"])
def screen():
    """Returns the shortlist for whichever market the requesting agent trades.
    Stocks go through the stored discovery scans; crypto ranks its (much
    smaller) tradable universe directly, since Alpaca's screener is stocks-only."""
    cfg = tier_config.load()
    agent_name = request.args.get("agent_name")
    asset_class = "stocks"
    style = "momentum"
    if agent_name:
        agent = db.get_agent(agent_name)
        if agent:
            asset_class = active_asset_class(agent, cfg)
            style = db.agent_style(agent)

    try:
        if asset_class == "stocks" and style in ("dip", "dip_anytime"):
            # The stocks fallback: same dip rule, S&P 100 shares.
            shortlist = safe_universe.screen_dips(cfg, require_bounce=(style == "dip"))
        elif asset_class == "crypto" and style in ("dip", "dip_anytime"):
            shortlist = major_coins.screen_dips(cfg, require_bounce=(style == "dip"))
        elif asset_class == "crypto" and cfg.get("crypto_universe_mode", "major") == "major":
            shortlist = major_coins.screen(
                lookback_days=cfg["trend_window_days"], top_n=cfg["screen_top_n"]
            )
        elif asset_class == "crypto":
            shortlist = alpaca_client.screen_crypto(
                lookback_days=cfg["trend_window_days"], top_n=cfg["screen_top_n"]
            )
        elif cfg.get("universe_mode", "safe") == "safe":
            shortlist = safe_universe.screen(
                lookback_days=cfg["trend_window_days"], top_n=cfg["screen_top_n"]
            )
        else:
            pool = db.persistent_candidates(
                min_appearances=cfg["persistence_min_appearances"],
                lookback_batches=cfg["persistence_lookback"],
            )
            if not pool:
                return jsonify({})
            shortlist = alpaca_client.screen_universe(
                pool, lookback_days=cfg["trend_window_days"], top_n=cfg["screen_top_n"]
            )
        # Drop anything another agent already holds. Without this an agent can
        # pick the same coin every cycle, get rejected by the diversification
        # rule, and burn a model call each time repeating itself.
        if agent_name and cfg.get("enforce_diversification", True):
            agent_row = db.get_agent(agent_name)
            if agent_row:
                taken = set(db.symbols_claimed_by_others(agent_row["id"]))
                shortlist = {k: v for k, v in shortlist.items() if k not in taken}

        # Same idea, a different rule: drop crypto candidates the dip-buy
        # guardrail would block right now anyway (already up too much in the
        # last 24h with no pullback yet). Without this, a fast-climbing coin
        # stays the #1 momentum pick every cycle, gets proposed, gets
        # rejected by risk.py for the exact same reason, and burns a model
        # call each time - this is what kept happening with AVAX. This is a
        # deterministic Alpaca lookup, not a Claude call - cheap insurance
        # against paying repeatedly for an answer the risk layer already knows.
        if asset_class == "crypto" and cfg.get("dip_buy_guardrails_enabled", True) and shortlist:
            blocked = []
            for sym in list(shortlist):
                try:
                    stats = alpaca_client.get_crypto_24h_stats(sym)
                except Exception as e:
                    log.warning(f"24h stats lookup failed for {sym}, leaving it in the shortlist: {e}")
                    continue
                if stats and risk.spiked_without_pullback(stats, cfg):
                    blocked.append(sym)
            if blocked:
                shortlist = {k: v for k, v in shortlist.items() if k not in blocked}

        # The momentum ranking always returns its "top N", even when every coin
        # is falling - in a downtrend those are just the least-bad losers. The
        # agent playbook only buys steady climbers, so Claude rejects them every
        # time: 398 calls in one 22-hour stretch, every one "hold", every reason
        # "all of these are down over the last five days". Paying for an answer
        # the rules already guarantee is exactly what the pre-filters above
        # exist to avoid. Momentum agents only - dip agents are SUPPOSED to be
        # looking at coins that have fallen.
        if (asset_class == "crypto" and style == "momentum"
                and cfg.get("crypto_require_positive_trend", True) and shortlist):
            falling = [s for s, d in shortlist.items()
                       if next((v for k, v in d.items() if k.endswith("_change_pct")), 0) <= 0]
            if falling:
                shortlist = {k: v for k, v in shortlist.items() if k not in falling}

        # Same principle once more: don't pay Claude to consider a coin whose
        # orders demonstrably never fill. Nothing in Alpaca's metadata marks
        # these, so repeated real failures are the only signal available.
        if shortlist:
            dead = db.nonexecutable_symbols() & set(shortlist)
            if dead:
                log.info(f"dropping {', '.join(sorted(dead))} from the shortlist - "
                         f"orders for these keep being accepted but never fill")
                shortlist = {k: v for k, v in shortlist.items() if k not in dead}

        # And coins this agent's safety net sold recently - /propose would
        # refuse them (stop-out cool-down), so don't pay Claude to pick one.
        cooldown_h = cfg.get("stop_out_cooldown_hours", 24)
        if shortlist and agent_name and cooldown_h:
            agent_row = db.get_agent(agent_name)
            if agent_row:
                cooling = cooling_off_symbols(agent_row["id"], asset_class, cfg) & set(shortlist)
                if cooling:
                    log.info(f"{agent_name}: leaving {', '.join(sorted(cooling))} off the shortlist - "
                             f"sold by the safety net in the last {cooldown_h:g}h")
                    shortlist = {k: v for k, v in shortlist.items() if k not in cooling}

        # The dashboard cache holds ONE shortlist. With agents on different
        # styles, both writing to it would make the dashboard flip between two
        # unrelated lists every couple of minutes - keep it to the momentum one.
        if style == "momentum":
            db.save_shortlist(shortlist)
    except Exception as e:
        log.error(f"screen failed for {asset_class}: {e}")
        return jsonify({"error": str(e)}), 502
    return jsonify(shortlist)


@app.route("/discover-debug", methods=["GET"])
def discover_debug():
    """Raw, unparsed screener responses - for confirming the actual field names
    Alpaca returns before trusting discover_candidates()'s parsing of them."""
    try:
        return jsonify({
            "movers_raw": alpaca_client.fetch_movers(top=5),
            "most_actives_raw": alpaca_client.fetch_most_actives(top=5),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 502


@app.route("/market-data", methods=["GET"])
def market_data():
    symbols = request.args.get("symbols", "").split(",")
    snapshot = {}
    for symbol in symbols:
        symbol = symbol.strip()
        if not symbol:
            continue
        try:
            snapshot[symbol] = alpaca_client.get_daily_snapshot(symbol)
        except Exception as e:
            snapshot[symbol] = {"error": str(e)}
    return jsonify(snapshot)


@app.route("/heartbeat", methods=["POST"])
def heartbeat():
    agent_name = request.get_json(force=True)["agent_name"]
    db.heartbeat(agent_name)
    agent = db.get_agent(agent_name)
    cfg = tier_config.load()
    used = db.calls_today()
    budget = cfg["daily_call_budget"]

    asset_class = active_asset_class(agent, cfg)
    session = market_hours.session_for(asset_class, cfg)
    holding = db.agent_has_position(agent["id"])
    park_symbol = cfg.get("park_symbol", "BOXX")

    # Tell the agent what it already owns. Without this the model decides in a
    # vacuum every cycle - it cannot judge "add to this" vs "diversify into
    # something else", because it has no idea it already holds anything.
    # The parked cash fund is left out: the Controller manages it, and to the
    # agent it is just cash that isn't free yet.
    holdings = []
    for pos in db.list_open_positions():
        if pos["agent_name"] != agent_name or pos["symbol"] == park_symbol:
            continue
        entry = float(pos["avg_entry_price"] or 0)
        qty = float(pos["qty"])
        try:
            now_price = alpaca_client.price_for(pos["symbol"], symbol_asset_class(pos["symbol"]))
        except Exception:
            now_price = entry
        holdings.append({
            "symbol": pos["symbol"],
            "qty": round(qty, 6),
            "bought_at": round(entry, 4),
            "now": round(now_price, 4),
            "value": round(qty * now_price, 2),
            "change_pct": round((now_price - entry) / entry * 100, 2) if entry else 0,
        })

    # Can this agent actually do anything with the cash it has? If it is fully
    # invested, there is no decision to make - exits are enforced deterministically
    # by the Controller with no model call, so asking Claude "still holding?" every
    # cycle is pure spend for no information. This is the single biggest lever on
    # running cost: a fully invested agent thinks rarely instead of constantly.
    spare = float(agent["current_balance"])
    deployable = spare * agent_position_pct(agent_name, cfg)
    can_act = deployable >= cfg["min_cash_to_act"]

    # Regime brake. A missing or stale reading yields 1.0 - the filter can
    # only ever reduce exposure, never silently block everything on a failure.
    exposure = 1.0
    regime_label = "unknown"
    if cfg.get("regime_filter_enabled", True):
        row = db.latest_regime(asset_class)
        if row:
            exposure = market_regime.exposure_multiplier(int(row["score"]), cfg)
            regime_label = row["regime"]
    if exposure <= 0:
        can_act = False

    # Cost-vs-profit circuit breaker. Only ever blocks NEW positions, exactly
    # like the regime brake above - existing holdings and their stop-losses
    # are completely unaffected. Paper accounts never trip this; testing at a
    # net cost while tuning is explicitly fine. Live is a different question -
    # this is what actually enforces "must not cost more than it makes."
    cost_breaker = not alpaca_client.PAPER and _cost_breaker["tripped"]
    if cost_breaker:
        can_act = False

    think, interval, why = market_hours.should_think(asset_class, session, can_act, cfg)
    # should_think() falls back to an hourly "holding - periodic check" whenever
    # it can't buy, which only makes sense if there IS a holding to judge. With
    # buying blocked (market brake, cost breaker) and nothing held, Claude can't
    # buy or sell anything - yet both agents were paying for that call every
    # hour, and Claude dutifully chose a buy each time for the brake to reject.
    if think and not can_act and not holdings:
        think = False
    # Owner's call (5 Dec 2026): while the brake says risk-off, no AI calls at
    # all - even with coins held. Nothing new can be bought, and selling is
    # covered without the AI (trailing stop, take-profit and give-back guard
    # run every 60s in enforce_exits). What's given up is Claude choosing to
    # sell early on its own judgement. The agent still heartbeats (free) at
    # the holding cadence, so it resumes within one interval of the lift.
    brake_pause = exposure <= 0 and cfg.get("pause_ai_while_brake_on", True)
    if brake_pause:
        think = False
        interval = cfg["cycle_holding_seconds"]
        why = (f"market regime is {regime_label} - no AI calls until the brake lifts; "
               f"safety nets still watch anything held")
    elif exposure <= 0 and not think:
        why = f"market regime is {regime_label} - not opening new positions"
    elif cost_breaker and not think:
        why = "Claude spend has outrun trading profit this week - not opening new positions"

    return jsonify({
        "status": agent["status"],
        "current_balance": float(agent["current_balance"]),
        "holdings": holdings,
        "can_act": can_act,
        "regime": regime_label,
        "exposure_multiplier": exposure,
        "should_think": think,
        "idle_reason": why,
        "deployable": round(deployable, 2),
        "asset_class": asset_class,
        "home_asset_class": db.agent_asset_class(agent),
        "style": db.agent_style(agent),
        "competition": competition_standing(agent_name, cfg),
        "market_session": session,
        "holding_position": holding,
        "next_cycle_seconds": interval,
        "calls_today": used,
        "budget_remaining": max(budget - used, 0),
    })


@app.route("/capital/inject", methods=["POST"])
def inject_capital():
    """Manual endpoint: curl this when you add real money to the account."""
    amount = float(request.get_json(force=True)["amount"])
    db.set_pool_balance(float(db.get_pool_balance()) + amount)
    db.log_capital_event(agent_id=None, event_type="injection", amount=amount)
    return jsonify({"pool_balance": float(db.get_pool_balance())})


@app.route("/decision", methods=["POST"])
def record_decision():
    """Logs EVERY decision including holds, so 'what is this agent thinking' is a
    persistent answer rather than something that only existed in a pod's logs."""
    body = request.get_json(force=True)
    agent = db.get_agent(body["agent_name"])
    if agent is None:
        return jsonify({"ok": False, "reason": "unknown agent"}), 404
    db.record_decision(agent["id"], body["action"], body.get("symbol"), body.get("reasoning"))
    return jsonify({"ok": True})


@app.route("/usage", methods=["POST"])
def report_usage():
    body = request.get_json(force=True)
    db.record_usage(
        body["agent_name"], body["input_tokens"], body["output_tokens"],
        cache_creation_tokens=body.get("cache_creation_tokens", 0),
        cache_read_tokens=body.get("cache_read_tokens", 0),
    )
    return jsonify({"ok": True})


@app.route("/agents", methods=["GET"])
def list_agents():
    return jsonify(db.list_active_agents())


@app.route("/positions", methods=["GET"])
def list_positions():
    return jsonify(db.list_open_positions())


# ---------------------------------------------------------------------------
# Reconcile loop - this is where scaling decisions actually happen.
# Runs on a timer, not on every request, so config changes and balance
# changes are picked up together on a predictable cadence.
# ---------------------------------------------------------------------------

def sync_orders():
    """THE most important loop in this system. submit_order() returns before the
    fill happens, so without this the ledger never learns that money left the
    account - an agent would keep 'spending' a balance it no longer has, and no
    position would ever be recorded (which also means stop-losses could never
    fire, since enforce_exits iterates open positions).

    Runs frequently, is idempotent, and only ever acts on a trade once because it
    moves the row out of 'accepted' as soon as it resolves."""
    cfg = tier_config.load()
    stale_after = cfg["order_stale_timeout_seconds"]
    for t in db.pending_orders():
        try:
            o = alpaca_client.get_order(t["alpaca_order_id"])
        except Exception as e:
            log.error(f"order sync: could not read {t['alpaca_order_id']}: {e}")
            continue

        status = o["status"]
        if status in ("canceled", "cancelled", "expired", "rejected", "suspended"):
            db.update_trade_status(t["client_order_id"], "failed", reject_reason=f"order {status}")
            log.info(f"order sync: {t['symbol']} {status} - no money moved")
            continue

        if status != "filled" or not o["filled_price"]:
            # Still working - but not forever. A crypto market order fills in
            # seconds or not at all, and while it sits unresolved it holds the
            # agent's one-order-in-flight slot, blocking every later buy and
            # leaving that agent's cash stranded. RENDER/USD sat in `new` for
            # ~50 minutes doing exactly that: quoted by Alpaca, listed as
            # tradable, with real historical bars - and still never executable.
            age = (datetime.now(timezone.utc) - t["created_at"]).total_seconds()
            if age > stale_after:
                try:
                    alpaca_client.cancel_order(t["alpaca_order_id"])
                except Exception as e:
                    # Most likely it just filled underneath us - leave the row
                    # alone so the next pass records the fill properly.
                    log.warning(f"order sync: could not cancel stale {t['symbol']}: {e}")
                    continue
                db.update_trade_status(t["client_order_id"], "failed",
                                        reject_reason=f"never filled after {int(age)}s - canceled")
                log.warning(f"order sync: {t['symbol']} for {t['agent_name']} never filled after "
                            f"{int(age / 60)}m - canceled so the agent isn't stuck")
            continue

        qty = o["filled_qty"] or float(t["qty"])
        price = o["filled_price"]
        agent = db.get_agent(t["agent_name"])
        if agent is None:
            continue

        db.update_trade_status(
            t["client_order_id"], "filled",
            alpaca_order_id=t["alpaca_order_id"], filled_price=price,
            filled_at=datetime.now(timezone.utc),
        )
        balance_before = float(agent["current_balance"])
        cash_delta, pos_qty, pos_price = fill_effect(t["side"], qty, price, symbol_asset_class(t["symbol"]), cfg)
        new_balance = balance_before + cash_delta
        entry_price = None
        if t["side"] == "sell":
            pos = db.get_position(agent["id"], t["symbol"])
            entry_price = float(pos["avg_entry_price"]) if pos and pos["avg_entry_price"] else None
        db.update_balance(t["agent_name"], new_balance)
        db.apply_fill_to_position(
            agent["id"], t["symbol"], t["side"], pos_qty, pos_price,
            float(t["stop_loss_pct"]) if t["stop_loss_pct"] else None,
        )
        log.info(f"order sync: {t['agent_name']} {t['side']} {qty} {t['symbol']} "
                 f"filled at ${price:,.4f} - balance now ${new_balance:,.2f}")
        if t["symbol"] == cfg.get("park_symbol", "BOXX"):
            telegram_client.notify_park(t["agent_name"], t["side"], abs(cash_delta), new_balance,
                                        entry_price=entry_price, qty=qty, price=pos_price)
        elif t["side"] == "buy":
            telegram_client.notify_buy(t["agent_name"], t["symbol"], qty, price,
                                        balance_before, new_balance,
                                        stop_loss_pct=float(t["stop_loss_pct"]) if t["stop_loss_pct"] else None,
                                        reasoning=t.get("reasoning"),
                                        fee_pct=cfg.get("crypto_fee_pct", 0.25)
                                        if symbol_asset_class(t["symbol"]) == "crypto" else 0)
        else:
            telegram_client.notify_sell(t["agent_name"], t["symbol"], qty, pos_price, entry_price,
                                         new_balance, is_auto_exit=False,
                                         opened_at=pos["opened_at"] if pos else None,
                                         reasoning=t.get("reasoning"))


def _reconcile_position_qty(pos, agent_row, pos_asset_class, broker_qtys):
    """Trues the ledger's recorded qty up against what Alpaca actually holds,
    BEFORE any exit logic runs against it. Without this, a position closed
    outside the Controller (sold manually, or resolved by an order this
    ledger never learned about) leaves enforce_exits() trying to sell a
    quantity that no longer exists, forever, failing with 'insufficient
    balance' every single pass until someone notices and fixes it by hand -
    which is exactly what was happening. This only ever adjusts the ledger;
    it never places an order at the broker itself.

    Returns the (possibly corrected) qty to use this pass, or None if the
    position was fully gone and has already been closed out in the ledger -
    the caller should skip straight to the next position."""
    symbol = pos["symbol"]
    ledger_qty = float(pos["qty"])
    if broker_qtys is None:
        return ledger_qty  # broker unreadable this pass - never guess
    # Missing entirely from broker_qtys means the broker holds NONE of it -
    # a dict lookup default of 0, not "no data, skip" (which .get(symbol)
    # alone would wrongly imply, since a fully-closed position is exactly why
    # the symbol wouldn't be a key at all). Safe ONLY because broker_qtys is
    # None rather than {} when the read itself failed, and because the caller
    # refuses to act on an implausible number of simultaneous disappearances.
    actual_qty = broker_qtys.get(symbol, 0.0)
    if actual_qty >= ledger_qty - 0.0001:
        return ledger_qty  # broker has as much or more - nothing to true up

    if actual_qty <= 0.0001:
        # Gone entirely - closed outside the Controller. Credit the agent at
        # today's price (we have no record of the actual external fill price)
        # and clear it so enforce_exits() stops retrying something that isn't
        # there.
        try:
            price = alpaca_client.price_for(symbol, pos_asset_class)
        except Exception:
            price = float(pos["last_price"] or pos["avg_entry_price"] or 0)
        if not price or not agent_row:
            log.error(f"position reconcile: {symbol} is gone at the broker for "
                      f"{pos['agent_name']} but could not price it to credit the ledger")
            return ledger_qty
        if pos_asset_class == "crypto":
            # A manual sale paid Alpaca's selling fee too.
            price = risk.sellable_price(price, tier_config.load().get("crypto_fee_pct", 0.25))
        proceeds = ledger_qty * price
        new_balance = float(agent_row["current_balance"]) + proceeds
        db.update_balance(pos["agent_name"], new_balance)
        db.set_position_qty(pos["agent_id"], symbol, 0)
        db.log_capital_event(agent_row["id"], "external_close_reconciled", proceeds,
                              note=f"{symbol} was closed outside the Controller - "
                                   f"reconciled at ~${price:,.4f}, not the actual fill price")
        log.warning(f"position reconcile: {pos['agent_name']}'s {symbol} was gone at the "
                    f"broker (closed manually?) - credited ${proceeds:,.2f} at today's price "
                    f"and cleared it from the ledger")
        telegram_client.notify_sell(
            pos["agent_name"], symbol, ledger_qty, price, float(pos["avg_entry_price"] or 0),
            new_balance, is_auto_exit=True,
            cause_reason="closed outside the Controller — the ledger just caught up automatically",
        )
        return None

    # Broker has some, just less than the ledger thinks (typically fee/
    # rounding drift compounding over several fills) - true it down so a real
    # exit can actually sell what's really there instead of being rejected.
    log.warning(f"position reconcile: {pos['agent_name']}'s {symbol} ledger qty "
                f"{ledger_qty} > broker qty {actual_qty} - truing the ledger down")
    db.set_position_qty(pos["agent_id"], symbol, actual_qty)
    return actual_qty


def fill_effect(side, qty, price, asset_class, cfg):
    """What a fill actually does to the ledger: (cash_delta, position_qty,
    position_price).

    Alpaca charges its crypto taker fee on the PAPER account too, not just live
    - it just never shows up in `accrued_fees`, which is why this was missed for
    weeks. On a buy it delivers fewer coins (you pay for 66.807 FIL, you hold
    66.640); on a sell it takes the fee out of the USD proceeds. Booking the
    gross figures over-credited cash on every sale and made every buy look
    0.25% bigger than it was until the qty reconcile trued it down.

    Buys are recorded at the coins actually received, with the entry price
    raised so qty * entry equals the cash really spent. Sells are recorded at
    the price net of the fee. That way the realised P&L, the $10 take-profit
    and the cash balance all already include both fees."""
    fee = cfg.get("crypto_fee_pct", 0.25) / 100 if asset_class == "crypto" else 0.0
    if side == "buy":
        return -qty * price, qty * (1 - fee), price / (1 - fee)
    return qty * price * (1 - fee), qty, price * (1 - fee)


# Exit maths lives in risk.py (pure, no Flask/DB) so the backtester replays the
# exact same rules production acts on. Re-exported here because enforce_exits()
# and the /status snapshot call them by these names.
compute_stop = risk.compute_stop
take_profit_price = risk.take_profit_price


def _crypto_exit_price(symbol, bid, screen_price, cfg):
    """The price crypto exits are judged on: what selling one coin right now
    would really put in the agent's cash (live bid minus the selling fee).

    Before Dec 2026 exits used the broker's position price - the last trade,
    which ran ~1% above the bid on LTC and could sit unchanged for minutes -
    with no selling fee taken off, so a "$10 take-profit" banked about $7-9.
    Stored as positions.last_price too, so /status, the daily summary, the
    competition and the agents' prompts all see real money.

    A missing bid, or one more than 5% under the screen price (a glitchy
    quote, not a real market - a genuine fall moves the last trade too),
    falls back to the screen price, still minus the fee, rather than firing a
    stop on bad data."""
    fee = cfg.get("crypto_fee_pct", 0.25)
    if bid and (screen_price is None or bid >= screen_price * 0.95):
        return risk.sellable_price(bid, fee)
    log.warning(f"exit check: no usable live bid for {symbol} (bid={bid}, screen={screen_price}) "
                f"- using the screen price minus the fee")
    return risk.sellable_price(screen_price, fee)


def enforce_exits():
    """Deterministic exit rules, run by the Controller every reconcile pass rather
    than waiting on an agent's next cycle or an LLM call succeeding. A stop-loss that
    depends on an API being available isn't really a stop-loss - this is the backstop.
    Claude can still decide to sell earlier for its own reasons; this just guarantees
    the mechanical rules always fire."""
    cfg = tier_config.load()
    take_profit_pct = cfg["take_profit_pct"]
    park_symbol = cfg.get("park_symbol", "BOXX")
    us_open = market_hours.get_market_session() == "open"

    broker_prices = alpaca_client.broker_position_prices()
    broker_qtys = alpaca_client.broker_position_qtys()
    crypto_bids = alpaca_client.crypto_bid_prices(
        {p["symbol"] for p in db.list_open_positions() if "/" in p["symbol"]})

    # This used to refuse the whole reconcile step whenever more than one
    # position looked gone, on the theory that several vanishing at once meant
    # a bad broker read. That was over-correction, and it did real harm: over a
    # few days the owner closed positions in small batches, and the guard read
    # eight genuine external sales as one implausible event and refused to
    # reconcile ANY of them - every 60s pass, for days, while the ledger drifted
    # $964 away from reality and the agents sized their trades off cash that was
    # not there. A guard that can never be satisfied is not a safe guard.
    #
    # The real protection is upstream: broker_position_qtys() returns None (not
    # {}) when the read fails, so a failed read can no longer masquerade as a
    # flat account - which was the actual mechanism of the original disaster. A
    # read that SUCCEEDS is trustworthy, whatever it says, so a symbol missing
    # from it really is gone. Log loudly on a multi-close so it stays visible.
    if broker_qtys is not None:
        vanished = [p["symbol"] for p in db.list_open_positions()
                    if broker_qtys.get(p["symbol"], 0.0) <= 0.0001]
        if len(vanished) > 1:
            log.warning(f"position reconcile: {len(vanished)} positions are gone at the broker "
                        f"({', '.join(vanished)}) - reconciling all of them. If you did not "
                        f"close these yourself, something else is selling.")

    for pos in db.list_open_positions():
        symbol = pos["symbol"]
        entry = float(pos["avg_entry_price"] or 0)
        if entry <= 0 or float(pos["qty"]) <= 0:
            continue

        agent_row = db.get_agent(pos["agent_name"])
        pos_asset_class = symbol_asset_class(symbol)

        qty = _reconcile_position_qty(pos, agent_row, pos_asset_class, broker_qtys)
        if qty is None:
            continue

        try:
            # Prefer the broker's own price for held positions - it is the
            # consolidated tape, not a single-venue quote.
            price = broker_prices.get(symbol)
            if price is None:
                price = alpaca_client.price_for(symbol, pos_asset_class)
        except Exception as e:
            log.error(f"exit check: could not price {symbol}: {e}")
            continue
        if pos_asset_class == "crypto":
            price = _crypto_exit_price(symbol, crypto_bids.get(symbol), price, cfg)

        db.update_position_price(pos["agent_id"], symbol, price)
        # The parked cash fund has no stop or target - manage_parked_cash()
        # sells it when a brake lifts. And shares are only judged while the
        # US market is open: an after-hours print is thin and can't be sold
        # into anyway (the order would just queue for the open).
        if symbol == park_symbol or (pos_asset_class == "stocks" and not us_open):
            continue
        change_pct = (price - entry) / entry * 100
        # Crypto moves far harder than stocks, so an 8% stop there would fire on
        # ordinary noise. Its thresholds are configured separately.
        if pos_asset_class == "crypto":
            default_stop = cfg["crypto_stop_loss_pct"]
            take_profit_pct = cfg["crypto_take_profit_pct"]
        else:
            default_stop = cfg["default_stop_loss_pct"]
        stop_pct = float(pos["stop_loss_pct"] or default_stop)

        reason = None
        if cfg["trailing_stop_enabled"]:
            # Measure the stop down from the highest price seen, not from entry.
            # A position that keeps climbing drags its own stop up behind it and is
            # never force-sold for "winning too much"; it only exits when the move
            # actually turns over by stop_pct from its peak.
            db.update_high_water_mark(agent_row["id"] if agent_row else pos["agent_id"], symbol, price)
            hwm = max(float(pos["high_water_mark"] or 0), entry, price)
            stop_price, stop_pct, profit_locked = compute_stop(
                entry, price, qty, hwm, pos["stop_loss_pct"], pos_asset_class, cfg
            )
            tp_price = take_profit_price(entry, qty, pos_asset_class, cfg)
            if tp_price is not None and price >= tp_price:
                # Take the win before checking the downside - if both would
                # fire on the same pass, banking the gain is the better outcome.
                reason = (f"take profit: up ${(price - entry) * qty:,.2f} "
                          f"(target was ${cfg['crypto_take_profit_usd']:,.2f})")
            elif price <= stop_price:
                drop_from_peak = (price - hwm) / hwm * 100
                gain = (hwm - entry) / entry * 100
                if profit_locked:
                    kept = (price - entry) * qty
                    peak_profit = (hwm - entry) * qty
                    reason = (f"profit lock: giving back too much of a ${peak_profit:,.2f} gain "
                              f"- banking ${kept:,.2f} rather than risking the rest")
                else:
                    reason = (f"trailing stop: fell {abs(drop_from_peak):.2f}% from its peak of "
                              f"${hwm:,.4f} (which was {gain:+.1f}% above entry)")
        else:
            if change_pct <= -stop_pct:
                reason = f"stop-loss hit: {change_pct:.2f}% vs -{stop_pct:.2f}% limit"
            elif change_pct >= take_profit_pct:
                reason = f"take-profit hit: {change_pct:.2f}% vs +{take_profit_pct:.2f}% target"

        if not reason:
            continue

        log.info(f"EXIT {symbol} for {pos['agent_name']}: {reason}")
        client_order_id = f"exit-{pos['agent_name']}-{uuid.uuid4()}"
        agent = db.get_agent(pos["agent_name"])
        try:
            # Fractional shares exist now (S&P 100 fallback) - int() would
            # leave the fraction behind, or sell nothing at all on 0.4 shares.
            sell_qty = qty if pos_asset_class == "crypto" or qty != int(qty) else int(qty)
            if pos_asset_class != "crypto" and sell_qty != int(sell_qty):
                sell_qty = risk._floor6(sell_qty)
            result = alpaca_client.submit_market_order(
                symbol=symbol, side="sell", qty=sell_qty,
                client_order_id=client_order_id, asset_class=pos_asset_class
            )
        except Exception as e:
            log.error(f"exit order failed for {symbol}: {e}")
            continue

        filled_price = result.get("filled_price")
        db.record_trade(
            agent_id=agent["id"], client_order_id=client_order_id, symbol=symbol,
            side="sell", qty=sell_qty, stop_loss_pct=None,
            reasoning=f"Automatic exit by Controller - {reason}",
            status="filled" if filled_price else "accepted",
        )
        db.update_trade_status(
            client_order_id, "filled" if filled_price else "accepted",
            alpaca_order_id=result["alpaca_order_id"], filled_price=filled_price,
            filled_at=datetime.now(timezone.utc) if filled_price else None,
        )
        if filled_price:
            cash_delta, pos_qty, pos_price = fill_effect("sell", sell_qty, filled_price, pos_asset_class, cfg)
            new_balance = float(agent["current_balance"]) + cash_delta
            db.update_balance(pos["agent_name"], new_balance)
            db.apply_fill_to_position(agent["id"], symbol, "sell", pos_qty, pos_price)
            telegram_client.notify_sell(pos["agent_name"], symbol, sell_qty, pos_price, entry,
                                         new_balance, is_auto_exit=True,
                                         opened_at=pos["opened_at"], cause_reason=reason)


def manage_parked_cash():
    """Owner's rule (7 Dec 2026): while BOTH brakes are on (crypto and stocks),
    money that can't be used is parked in a cash-like fund instead of sitting
    idle, and sold as soon as either brake lifts so it can trade again.

    Deterministic, no AI. Only during US market hours (it's a US-listed fund).
    Orders go in as 'accepted' and sync_orders() books the fills, the same as
    any other order. Lifting needs a GENUINE neutral/risk-on reading - a
    failed read ('unknown') doesn't count - and a fund bought today (New York
    date) is kept until tomorrow, since selling it would be a day trade.
    The flip side: if crypto's brake lifts while the US market is shut, the
    parked cash only frees up at the next US open."""
    cfg = tier_config.load()
    sym = cfg.get("park_symbol", "BOXX")
    if market_hours.get_market_session() != "open":
        return
    enabled = (cfg.get("park_idle_cash_enabled", True) and cfg.get("regime_filter_enabled", True)
               and cfg.get("stocks_fallback_enabled", True))
    readings = [db.latest_regime(ac) for ac in ("crypto", "stocks")]
    both_off = all(r and r["regime"] == "risk-off" for r in readings)
    lifted = any(r and r["regime"] in ("neutral", "risk-on") for r in readings)

    in_flight = {t["agent_name"] for t in db.pending_orders() if t["symbol"] == sym}
    price = None
    for a in db.list_active_agents():
        if a["name"] in in_flight:
            continue
        pos = db.get_position(a["id"], sym)
        held = float(pos["qty"]) if pos else 0.0
        if held > 0 and (lifted or not enabled):
            if db.bought_today_ny(a["id"], sym):
                continue
            side, qty, est = "sell", risk._floor6(held), None
            reason = "Automatic exit by Controller - unpark: a market brake has lifted, freeing the cash"
        elif enabled and both_off:
            spendable = float(a["current_balance"]) - db.agent_pending_buy_value(a["id"])
            if spendable < cfg.get("park_min_usd", 50):
                continue
            if price is None:
                try:
                    price = alpaca_client.get_latest_price(sym)
                except Exception as e:
                    log.error(f"cash parking: could not price {sym}: {e}")
                    return
            # Keep ~0.5% back so a slightly higher fill can't overdraw the agent.
            qty = risk._floor6(spendable * 0.995 / price)
            if qty <= 0:
                continue
            side, est = "buy", qty * price
            reason = f"Parked idle cash in {sym} (cash fund) - both market brakes are on"
        else:
            continue

        client_order_id = f"park-{a['name']}-{uuid.uuid4()}"
        db.record_trade(agent_id=a["id"], client_order_id=client_order_id, symbol=sym,
                        side=side, qty=qty, stop_loss_pct=None, reasoning=reason,
                        status="accepted", est_cost=est)
        try:
            result = alpaca_client.submit_market_order(symbol=sym, side=side, qty=qty,
                                                       client_order_id=client_order_id,
                                                       asset_class="stocks")
        except Exception as e:
            db.update_trade_status(client_order_id, "failed", reject_reason=str(e))
            log.error(f"cash parking: {side} {sym} for {a['name']} failed: {e}")
            continue
        # Left 'accepted' even if it filled instantly: sync_orders() books it.
        db.update_trade_status(client_order_id, "accepted", alpaca_order_id=result["alpaca_order_id"])
        log.info(f"cash parking: {a['name']} {side} {qty} {sym} ({reason})")


def reconcile():
    cfg = tier_config.load()
    agents = db.list_active_agents()

    for agent in agents:
        balance = float(agent["current_balance"])
        max_capital = float(agent["max_capital"])
        min_capital = float(agent["min_capital"])
        floor = min_capital * cfg["cull_floor_fraction"]

        # --- scale up: spawn siblings while there's enough profit above the ceiling ---
        while balance >= max_capital:
            child_name = f"{agent['name']}-{uuid.uuid4().hex[:6]}"
            try:
                child = db.spawn_sibling_transaction(agent["name"], child_name, min_capital, agent["strategy"])
                k8s_client.spawn_agent_pod(child_name, agent["strategy"])
                log.info(f"spawned {child_name} from {agent['name']}")
                balance -= min_capital
            except Exception as e:
                log.error(f"spawn failed for {agent['name']}: {e}")
                break

        # --- scale down: cull agents that have dropped near zero ---
        # Cull on TOTAL value, not cash. An agent that is fully invested has
        # almost no cash by definition - judging it on cash alone kills healthy
        # agents for the crime of having bought something.
        held_value = sum(
            float(p["qty"]) * float(p["last_price"] or p["avg_entry_price"] or 0)
            for p in db.list_open_positions() if p["agent_name"] == agent["name"]
        )
        total_value = balance + held_value
        if held_value > 0:
            log.debug(f"{agent['name']}: cash {balance:.2f} + positions {held_value:.2f} = {total_value:.2f}")

        if total_value <= floor:
            log.info(f"culling {agent['name']} at total value {total_value:.2f} "
                     f"(cash {balance:.2f} + positions {held_value:.2f}, floor {floor})")
            db.set_status(agent["name"], "culled")
            db.set_pool_balance(float(db.get_pool_balance()) + max(balance, 0))
            db.log_capital_event(agent["id"], "cull_return", max(balance, 0))
            k8s_client.delete_agent_pod(agent["name"])

    # --- deploy pool capital toward agents that are actually trending up ---
    # Record each agent's value so the detail page has real history to draw.
    try:
        positions = db.list_open_positions()
        for agent in agents:
            invested = sum(
                float(p["qty"]) * float(p["last_price"] or p["avg_entry_price"] or 0)
                for p in positions if p["agent_name"] == agent["name"]
            )
            db.record_equity_snapshot(agent["id"], float(agent["current_balance"]), invested)
    except Exception as e:
        log.error(f"equity snapshot failed: {e}")

    # Idle pool cash never just sits there below a lump-sum threshold. As the
    # total (agents + pool) clears another whole min_capital share, a new
    # agent spawns funded directly FROM THE POOL - never by debiting an
    # existing agent's own trading balance, which is what the old
    # spawn_sibling_transaction call here was actually doing despite
    # decrementing the pool number alongside it. Whatever's left over (not
    # enough for a whole new agent) tops up agents that are actually trending
    # up rather than waiting around - new capital still never goes to
    # something currently losing just because it exists.
    pool = float(db.get_pool_balance())
    active_agents = [a for a in agents if a["status"] == "active"]

    if pool > 0 and active_agents:
        total_capital = sum(float(a["current_balance"]) for a in active_agents) + pool
        target_count = max(len(active_agents), int(total_capital // cfg["min_capital"]))

        while len(active_agents) < target_count and pool >= cfg["min_capital"]:
            child_name = f"agent-{uuid.uuid4().hex[:6]}"
            classes = tier_config.enabled_asset_classes(cfg)
            strategy = {"asset_class": classes[len(active_agents) % len(classes)]}
            try:
                db.spawn_from_pool_transaction(child_name, cfg["min_capital"], strategy,
                                                cfg["min_capital"], cfg["max_capital"])
                k8s_client.spawn_agent_pod(child_name, strategy)
                pool -= cfg["min_capital"]
                log.info(f"pool spawn: created {child_name} with ${cfg['min_capital']:.2f} "
                         f"(pool now ${pool:.2f})")
                active_agents = db.list_active_agents()
            except Exception as e:
                log.error(f"pool spawn failed: {e}")
                break

        # >= 0, not > 0: a brand-new agent with no trade history yet also reads
        # as 0 here, and there's no evidence it's failing - only an agent with
        # an actual recorded loss gets excluded from a top-up. The stricter
        # "> 0, genuinely proving itself" bar still applies to spawning a new
        # sibling elsewhere; this is just about not letting cash rot.
        not_losing = [a for a in active_agents
                      if db.rolling_pnl_trend(a["id"], cfg["trend_window_days"]) >= 0]
        if pool > 0 and not_losing:
            share = pool / len(not_losing)
            for agent in not_losing:
                db.update_balance(agent["name"], float(agent["current_balance"]) + share)
                db.log_capital_event(agent["id"], "pool_topup", share,
                                      note="idle pool cash distributed rather than left unused")
            log.info(f"pool topup: distributed ${pool:.2f} across {len(not_losing)} agent(s) not currently losing")
            pool = 0

        db.set_pool_balance(pool)
        agents = db.list_active_agents()  # refresh so the drift check below sees this pass's changes

    # --- cost-vs-profit circuit breaker (live accounts only) ---
    # Testing on paper is explicitly fine to run at a net cost while tuning
    # the balance. Once real money is involved, spend must never be allowed
    # to run ahead of what the system is actually making - so this compares
    # trailing 7-day REALIZED profit only (not unrealized gains sitting in
    # open positions, which could still evaporate) against trailing 7-day
    # actual Claude cost. Only ever blocks new positions; never forces a
    # sale, exactly like the regime brake.
    try:
        if not alpaca_client.PAPER:
            window_hours = 168
            # Need at least one closed trade before profit means anything -
            # otherwise day one of going live has $0 realized profit against
            # any nonzero cost, tripping the breaker before the first trade
            # ever gets a chance to close and permanently blocking it.
            _, sells = db.trade_counts_since(window_hours)
            cost, cost_is_real = db.actual_cost_since(window_hours)
            profit = db.realised_pnl_since(window_hours)
            newly_tripped = sells > 0 and cost > profit
            if newly_tripped != _cost_breaker["tripped"]:
                _cost_breaker["tripped"] = newly_tripped
                label = "estimated" if not cost_is_real else "billed"
                if newly_tripped:
                    log.warning(f"COST BREAKER TRIPPED: 7-day {label} spend ${cost:.2f} > "
                                f"7-day realised profit ${profit:.2f} - blocking new positions")
                    telegram_client.notify_cost_breaker(True, cost, profit, cost_is_real)
                else:
                    log.info(f"cost breaker cleared: 7-day {label} spend ${cost:.2f} <= "
                             f"7-day realised profit ${profit:.2f}")
                    telegram_client.notify_cost_breaker(False, cost, profit, cost_is_real)
    except Exception as e:
        log.error(f"cost breaker check failed: {e}")

    # --- sanity check: does the ledger's total match what Alpaca actually holds? ---
    try:
        held_total = sum(
            float(p["qty"]) * float(p["last_price"] or p["avg_entry_price"] or 0)
            for p in positions
        )
        ledger_total = (sum(float(a["current_balance"]) for a in agents)
                         + float(db.get_pool_balance()) + held_total)
        account = alpaca_client.get_account()
        drift = abs(ledger_total - account["portfolio_value"])
        if drift > 1.0:
            log.warning(f"LEDGER DRIFT: ledger={ledger_total} alpaca={account['portfolio_value']} drift={drift}")
    except Exception as e:
        log.error(f"reconciliation sanity check failed: {e}")


def bootstrap():
    """Runs once at Controller startup. If no agents exist yet, reads the REAL Alpaca
    account balance and splits ALL of it evenly across initial_pod_count agents -
    not min_capital each with the remainder left as unaccounted broker cash the
    ledger has no row for. min_capital itself stays at the configured tier floor
    (it's what sets each agent's cull threshold), separate from how much cash it
    actually starts with. Safe to run on every restart - it's a no-op once any
    agent exists."""
    if db.agent_count() > 0:
        log.info("agents already exist in the ledger, skipping auto-bootstrap")
        return

    cfg = tier_config.load()
    n = cfg["initial_pod_count"]
    floor = cfg["min_capital"]

    try:
        account = alpaca_client.get_account()
    except Exception as e:
        log.error(f"bootstrap: could not read Alpaca account balance, skipping: {e}")
        return

    available = account["cash"]
    needed = floor * n
    if available < needed:
        log.warning(f"bootstrap: account has ${available:.2f} but needs ${needed:.2f} "
                    f"for {n} agents at ${floor:.2f} each - not seeding anything")
        return

    per_pod = available / n
    classes = tier_config.enabled_asset_classes(cfg)
    log.info(f"bootstrap: account has ${available:.2f}, seeding {n} agents at ${per_pod:.2f} each "
             f"(floor ${floor:.2f}) across {classes}")
    for i in range(1, n + 1):
        name = f"agent-{i:03d}"
        # Round-robin across whatever is enabled. One class enabled = every agent
        # gets it; both enabled = agents alternate, giving the 50/50 split.
        asset_class = classes[(i - 1) % len(classes)]
        strategy = {"asset_class": asset_class}
        # Give each starting agent its configured style, so a fresh account
        # starts with the same matchup instead of everyone defaulting to momentum.
        styles = cfg.get("initial_agent_styles") or []
        if i <= len(styles) and styles[i - 1]:
            strategy["style"] = styles[i - 1]
        try:
            db.create_agent(name, min_capital=floor, max_capital=cfg["max_capital"],
                             strategy=strategy, initial_balance=per_pod)
            k8s_client.spawn_agent_pod(name, strategy)
            log.info(f"bootstrap: created {name} trading {asset_class} with ${per_pod:.2f}")
        except Exception as e:
            log.error(f"bootstrap: failed to create {name}, continuing with remaining agents: {e}")


def sync_api_costs():
    """Pull REAL spend from Anthropic rather than estimating it from tokens, and
    refresh the USD->AUD rate. Both degrade gracefully: no admin key means the
    dashboard keeps showing its token-based estimate, clearly labelled as one."""
    cfg = tier_config.load()

    rate, live = anthropic_admin.fetch_usd_to_aud(fallback=cfg["usd_aud_fallback_rate"])
    try:
        db.upsert_fx_rate("USDAUD", rate, live)
    except Exception as e:
        log.error(f"could not store FX rate: {e}")

    if not anthropic_admin.is_enabled():
        log.info("no ANTHROPIC_ADMIN_KEY set - spend will stay an estimate from token counts")
        return

    rows = anthropic_admin.fetch_cost_report(days=cfg["cost_report_days"])
    for r in rows:
        try:
            db.upsert_api_cost(r["date"], r["usd"])
        except Exception as e:
            log.error(f"could not store cost for {r['date']}: {e}")
    if rows:
        total = sum(r["usd"] for r in rows)
        log.info(f"cost report: {len(rows)} days, ${total:.4f} USD total "
                 f"(${total * rate:.2f} AUD at {rate:.4f})")


def regime_asset_classes(cfg):
    """Markets whose brake is scored hourly: the enabled ones, plus stocks
    whenever crypto agents may fall back to shares."""
    classes = tier_config.enabled_asset_classes(cfg)
    if "crypto" in classes and "stocks" not in classes and cfg.get("stocks_fallback_enabled", True):
        classes = classes + ["stocks"]
    return classes


def refresh_regime():
    """Scores the broad market so agents can size down (or stop) when the tide
    turns. Pure arithmetic on bars we already fetch - no model calls, no extra
    API keys. Failure here is non-fatal: no reading means no opinion, and the
    system trades as it would have anyway."""
    cfg = tier_config.load()
    for ac in regime_asset_classes(cfg):
        try:
            r = market_regime.compute(ac)
            # A lift is defined in one place (db.brake_lifted_at) so the
            # message below can never disagree with what the cool-down does.
            brake_was_on = (cfg.get("regime_filter_enabled", True)
                            and r["regime"] in ("neutral", "risk-on")
                            and db.brake_lifted_at(ac) is None)
            # Who is cooling off right now, measured BEFORE this reading lands
            # - once it does, a lift clears them all and the list is empty.
            cooling = {}
            if brake_was_on:
                for a in db.list_active_agents():
                    syms = {x for x in cooling_off_symbols(a["id"], ac, cfg)
                            if symbol_asset_class(x) == ac}
                    if syms:
                        cooling[a["name"]] = sorted(syms)
            db.record_regime(ac, r["score"], r["regime"], r["components"])
            if brake_was_on and db.brake_lifted_at(ac) is not None:
                log.info(f"market brake lifted [{ac}]: {r['regime']} - cool-downs cleared: {cooling}")
                telegram_client.notify_brake_lifted(r["score"], r["regime"], cooling)
            log.info(f"regime [{ac}]: {r['score']}/100 = {r['regime']} "
                     f"(exposure {market_regime.exposure_multiplier(r['score'], cfg):.0%})")
        except Exception as e:
            log.error(f"regime scoring failed for {ac}: {e}")


def run_discovery_scan():
    """Runs on its own schedule, independent of agent count or agent cycle timing -
    so having 2 agents (or 20) doesn't multiply how often the real market gets scanned."""
    cfg = tier_config.load()
    if not cfg["stocks_enabled"]:
        return  # crypto ranks its own universe directly; no scan history needed
    try:
        candidates = alpaca_client.discover_candidates(min_price=cfg["min_price_floor"])
        batch_id = db.record_market_scan(candidates)
        log.info(f"discovery scan {batch_id}: {len(candidates)} candidates recorded")
    except Exception as e:
        log.error(f"discovery scan failed: {e}")


def _status_snapshot():
    """Gathers the data for the scheduled daily summary - framed around the
    last 24 hours, since that's what a daily digest is for. See
    _live_status_snapshot() for the differently-framed on-demand /status
    reply. Pure read - never touches the ledger."""
    agents = db.list_active_agents()
    positions = db.list_open_positions()

    held_value = sum(
        float(p["qty"]) * float(p["last_price"] or p["avg_entry_price"] or 0)
        for p in positions
    )
    total_now = (sum(float(a["current_balance"]) for a in agents)
                 + float(db.get_pool_balance()) + held_value)
    total_24h_ago = db.equity_total_hours_ago(24)
    buys, sells = db.trade_counts_since(24)
    realised_pnl_24h = db.realised_pnl_since(24)

    asset_classes = {db.agent_asset_class(a) for a in agents}
    if "crypto" in asset_classes and tier_config.load().get("stocks_fallback_enabled", True):
        asset_classes.add("stocks")
    regime_lines = []
    # Only mention the market brake when it's actually switched on - its
    # "not buying anything new" note is false while it's off.
    for ac in (sorted(asset_classes) if tier_config.load().get("regime_filter_enabled", True) else []):
        row = db.latest_regime(ac)
        if row:
            regime_lines.append(telegram_client.regime_line(ac.capitalize(), row["score"], row["regime"]))

    agents_data = []
    for a in agents:
        agent_positions = []
        for p in positions:
            if p["agent_name"] != a["name"]:
                continue
            entry = float(p["avg_entry_price"] or 0)
            last = float(p["last_price"] or entry)
            pnl_pct = ((last - entry) / entry * 100) if entry else 0.0
            agent_positions.append({"symbol": p["symbol"], "pnl_pct": pnl_pct})
        agents_data.append({
            "name": a["name"],
            "style": db.agent_style(a),
            "king": a["name"] == db.current_king(),
            "balance": float(a["current_balance"]),
            "positions": agent_positions,
        })

    return total_now, total_24h_ago, buys, sells, realised_pnl_24h, regime_lines, agents_data


# --- daily competition --------------------------------------------------------
# The owner's design (Dec 2026): agents compete to grow their own money the most
# each day. The day's winner is king for the next day and gets bigger buys plus
# a crown on Telegram and in its instructions. Scoring is plain arithmetic on
# the ledger - no model calls. See competition_* in tier_config.

def agent_total_value(agent):
    return float(agent["current_balance"]) + db.agent_position_value(agent["id"])


def agent_position_pct(agent_name, cfg):
    """The share of its capital this agent may put into a single buy today."""
    if not cfg.get("competition_enabled", False):
        return cfg["max_position_pct"]
    king = db.current_king()
    if king is None:
        return cfg["max_position_pct"]
    if agent_name != king:
        return cfg["competition_challenger_position_pct"]
    # Each further day in a row the king wins adds a little more room.
    streak = db.competition_record(king)[1]
    pct = cfg["competition_king_position_pct"] + cfg.get("competition_king_streak_bonus_pct", 0) * max(streak - 1, 0)
    return min(pct, cfg.get("max_single_coin_pct", 1.0))


def competition_standing(agent_name, cfg):
    """What an agent is told about the competition on each heartbeat."""
    if not cfg.get("competition_enabled", False):
        return None
    baselines = db.competition_baselines()
    today = {}
    for a in db.list_active_agents():
        base = baselines.get(a["name"])
        if base and base[0] > 0:
            today[a["name"]] = round((agent_total_value(a) - base[0]) / base[0] * 100, 2)
    king = db.current_king()
    return {
        "king": king,
        "you_are_king": king == agent_name,
        "king_streak": db.competition_record(king)[1] if king else 0,
        "today_pct": today,
        "goal_pct": cfg["competition_goal_pct"],
        "your_buy_pct": agent_position_pct(agent_name, cfg),
    }


def score_competition():
    """Ends the current competition day: scores every agent against its value
    at the start of the day, crowns the winner, announces it, and starts the
    next day from everyone's current value. If a night was missed (host off),
    the day simply ran long - the stored start value keeps the maths honest."""
    cfg = tier_config.load()
    if not cfg.get("competition_enabled", False):
        return
    baselines = db.competition_baselines()
    agents = db.list_active_agents()
    rows, hours = [], None
    for a in agents:
        end = agent_total_value(a)
        base = baselines.get(a["name"])
        if base and base[0] > 0:
            rows.append([a["name"], base[0], end, (end - base[0]) / base[0] * 100, False])
            hours = (datetime.now(timezone.utc) - base[1]).total_seconds() / 3600
    if rows:
        max(rows, key=lambda r: r[3])[4] = True
        db.record_competition_day(datetime.now(timezone.utc), [tuple(r) for r in rows])
        styles = {a["name"]: db.agent_style(a) for a in agents}
        records = {r[0]: db.competition_record(r[0]) for r in rows}
        winner = max(rows, key=lambda r: r[3])[0]
        telegram_client.notify_competition(
            sorted(rows, key=lambda r: -r[3]), styles, records, cfg, hours or 24,
            king_buy_pct=agent_position_pct(winner, cfg))
    for a in agents:
        db.set_competition_baseline(a["name"], agent_total_value(a))


def brake_update():
    """Every few hours: where the market brake stands and where the money is
    (owner's request - "nothing has happened" is easier to sit through when
    you can see why). Reads the stored hourly reading; makes no new fetches."""
    cfg = tier_config.load()
    if not cfg.get("regime_filter_enabled", True):
        return
    hours = int(cfg.get("brake_update_every_hours", 6))
    try:
        for ac in tier_config.enabled_asset_classes(cfg):
            row = db.latest_regime(ac)
            if not row:
                continue
            prev = db.regime_hours_ago(ac, hours)
            agents = []
            open_pos = db.list_open_positions()
            for a in db.list_active_agents():
                if db.agent_asset_class(a) != ac:
                    continue
                coins = sorted(p["symbol"] for p in open_pos if p["agent_name"] == a["name"])
                agents.append((a["name"], float(a["current_balance"]),
                               float(db.agent_position_value(a["id"]) or 0), coins))
            stock_row = (db.latest_regime("stocks")
                         if ac == "crypto" and "stocks" in regime_asset_classes(cfg)
                         and not cfg["stocks_enabled"] else None)
            telegram_client.notify_brake_update(
                row["score"], row["regime"], row["components"] or {},
                prev["score"] if prev else None, hours,
                cfg.get("regime_risk_off_threshold", 40), cfg.get("regime_risk_on_threshold", 70),
                agents,
                stock_score=stock_row["score"] if stock_row else None,
                stock_regime=stock_row["regime"] if stock_row else None,
                park_symbol=cfg.get("park_symbol", "BOXX"))
    except Exception as e:
        log.error(f"brake update failed: {e}")


def daily_summary():
    """Fires once a day via a cron job, timed to the owner's own active-hours
    config rather than a fixed clock time."""
    try:
        score_competition()
    except Exception as e:
        log.error(f"competition scoring failed: {e}")
    try:
        telegram_client.notify_daily_summary(*_status_snapshot())
    except Exception as e:
        log.error(f"daily summary failed: {e}")


def _live_status_snapshot():
    """Data for an on-demand /status reply - framed around performance since
    this run started and what's held right now, not a rolling 24h window."""
    cfg = tier_config.load()
    agents = db.list_active_agents()
    positions = db.list_open_positions()

    held_value = sum(
        float(p["qty"]) * float(p["last_price"] or p["avg_entry_price"] or 0)
        for p in positions
    )
    pool_balance = float(db.get_pool_balance())
    total_now = sum(float(a["current_balance"]) for a in agents) + pool_balance + held_value
    total_at_start = db.equity_total_at_earliest()

    asset_classes = {db.agent_asset_class(a) for a in agents}
    if "crypto" in asset_classes and tier_config.load().get("stocks_fallback_enabled", True):
        asset_classes.add("stocks")
    regime_lines = []
    # Only mention the market brake when it's actually switched on - its
    # "not buying anything new" note is false while it's off.
    for ac in (sorted(asset_classes) if tier_config.load().get("regime_filter_enabled", True) else []):
        row = db.latest_regime(ac)
        if row:
            regime_lines.append(telegram_client.regime_line(ac.capitalize(), row["score"], row["regime"]))

    agents_data = []
    for a in agents:
        agent_positions = []
        invested = 0.0
        for p in positions:
            if p["agent_name"] != a["name"]:
                continue
            pos_asset_class = symbol_asset_class(p["symbol"])
            entry = float(p["avg_entry_price"] or 0)
            last = float(p["last_price"] or entry)
            qty = float(p["qty"])
            hwm = float(p["high_water_mark"] or 0)
            pnl_pct = ((last - entry) / entry * 100) if entry else 0.0
            pnl_dollar = (last - entry) * qty if entry else 0.0
            stop_price, stop_pct, profit_locked = compute_stop(
                entry, last, qty, hwm, p["stop_loss_pct"], pos_asset_class, cfg
            )
            room_to_stop_pct = ((last - stop_price) / last * 100) if last else 0.0
            tp_price = take_profit_price(entry, qty, pos_asset_class, cfg)
            agent_positions.append({
                "symbol": p["symbol"], "pnl_pct": pnl_pct, "pnl_dollar": pnl_dollar,
                "stop_price": stop_price, "stop_pct": stop_pct,
                "room_to_stop_pct": room_to_stop_pct, "profit_locked": profit_locked,
                "target_dollar": cfg.get("crypto_take_profit_usd", 0) if tp_price else 0,
                "to_target_dollar": (cfg.get("crypto_take_profit_usd", 0) - pnl_dollar) if tp_price else 0,
            })
            invested += qty * last
        agents_data.append({
            "name": a["name"],
            "style": db.agent_style(a),
            "king": a["name"] == db.current_king(),
            "cash": float(a["current_balance"]),
            "invested": invested,
            "positions": agent_positions,
        })

    return total_now, total_at_start, pool_balance, regime_lines, agents_data


def poll_telegram_commands():
    """Checks for a /status message and replies with a live snapshot - a
    check-in you can trigger any time, not a copy of the scheduled daily
    digest. Only ever replies to the one configured chat_id; a message from
    anyone else is silently ignored."""
    try:
        for chat_id, text in telegram_client.get_updates():
            if chat_id != telegram_client.CHAT_ID:
                continue
            command = text.strip().split()[0].split("@")[0].lower() if text.strip() else ""
            if command == "/status":
                telegram_client.notify_status(*_live_status_snapshot())
        offset = telegram_client.get_last_update_id()
        if offset is not None:
            db.set_telegram_offset(offset)
    except Exception as e:
        log.error(f"telegram command poll failed: {e}")


if __name__ == "__main__":
    cfg = tier_config.load()
    db.ensure_usage_table()
    db.ensure_positions_table()
    db.ensure_market_scans_table()
    db.ensure_equity_snapshots_table()
    db.ensure_api_costs_table()
    db.ensure_regime_table()
    db.ensure_decisions_table()
    db.ensure_shortlist_cache_table()
    db.ensure_telegram_state_table()
    db.ensure_trades_columns()
    db.ensure_numeric_precision()
    db.ensure_competition_tables()
    saved_offset = db.get_telegram_offset()
    if saved_offset is not None:
        # Resume from where the last pod left off - a redeploy shouldn't
        # look like a fresh bot start and silently swallow a command sent
        # around the restart. See telegram_client.set_last_update_id().
        telegram_client.set_last_update_id(saved_offset)
    bootstrap()
    # Start the first competition day now for any agent without a baseline,
    # rather than waiting until the first nightly scoring to begin counting.
    _bases = db.competition_baselines()
    for _a in db.list_active_agents():
        if _a["name"] not in _bases:
            db.set_competition_baseline(_a["name"], agent_total_value(_a))
    # Without this, APScheduler's own internal clock defaults to UTC - the log
    # LINE prefix would say AEST (via _BrisbaneFormatter above) while anything
    # APScheduler prints itself, like "next run at: ... UTC" inside a job
    # message, stays in UTC. Same mismatch fixed at its actual source instead
    # of two clocks disagreeing in the same line.
    scheduler = BackgroundScheduler(timezone="Australia/Brisbane")
    # The scheduler now has an explicit timezone (AEST), so a NAIVE datetime
    # passed as next_run_time gets localized as if it were already AEST rather
    # than treated as UTC - and the container's system clock is UTC, so
    # datetime.now() here would silently be read as 10 hours in the past,
    # every restart. Must be timezone-aware to mean what it says: right now.
    right_now = datetime.now(ZoneInfo("Australia/Brisbane"))
    scheduler.add_job(sync_orders, "interval", seconds=cfg["order_sync_interval_seconds"],
                       next_run_time=right_now)
    scheduler.add_job(reconcile, "interval", seconds=cfg["reconcile_interval_seconds"])
    scheduler.add_job(enforce_exits, "interval", seconds=cfg["exit_check_interval_seconds"],
                       next_run_time=right_now)
    # Every 5 min: park idle cash while both brakes are on, unpark when one lifts.
    scheduler.add_job(manage_parked_cash, "interval", seconds=300, coalesce=True, max_instances=1)
    scheduler.add_job(refresh_regime, "interval", seconds=cfg["regime_refresh_seconds"],
                       next_run_time=right_now)
    scheduler.add_job(sync_api_costs, "interval", seconds=cfg["cost_sync_interval_seconds"],
                       next_run_time=right_now)
    scheduler.add_job(run_discovery_scan, "interval", seconds=cfg["discovery_interval_seconds"],
                       next_run_time=right_now)  # also fire immediately on startup, not just after the first interval
    # Once a day, right as the owner's active hours end - reuses the same
    # timezone/hour config crypto pacing already uses, so it lands as he's
    # wrapping up rather than at an arbitrary clock time.
    scheduler.add_job(daily_summary, "cron", hour=cfg["crypto_active_end_hour"], minute=0,
                       timezone=cfg["crypto_timezone"])
    # Market-brake update every few hours at fixed Brisbane times. A grace
    # window so a computer that was asleep at send time still gets it on wake
    # (APScheduler's default is 1 second, i.e. silently skipped).
    every = int(cfg.get("brake_update_every_hours", 6))
    if every > 0:
        scheduler.add_job(brake_update, "cron", hour=f"*/{every}", minute=0,
                           timezone=cfg["crypto_timezone"], misfire_grace_time=3600, coalesce=True)
    # Long-polls Telegram for commands. Interval must leave real margin over
    # the long-poll timeout inside get_updates() (8s) - a normal call can
    # legitimately take close to that long even with nothing wrong, and a
    # 15s/10s split left almost none. Under a brief network hiccup one call
    # ran long, and every following tick got skipped by APScheduler's
    # max_instances=1 guard rather than queuing - stacking up for ~20 minutes
    # before the next one finally got a turn. 25s/8s leaves real breathing room.
    scheduler.add_job(poll_telegram_commands, "interval", seconds=25, next_run_time=right_now)
    scheduler.start()
    app.run(host="0.0.0.0", port=8080)
