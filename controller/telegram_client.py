"""
Push notifications via Telegram - plain-English updates on what the desk is
doing, so the owner doesn't have to keep checking the Alpaca dashboard or
decode trading jargon to know what happened.

Needs TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID. If either is missing, every
function here is a silent no-op - notifications are a convenience layer bolted
onto the fill-handling code, and a bad token must never be able to break a
trade or crash the Controller.
"""
import html
import math
import logging
import os
from datetime import datetime, timezone

import requests

log = logging.getLogger("telegram_client")

BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")
IS_PAPER = os.environ.get("ALPACA_PAPER", "true").lower() == "true"

_last_update_id = None


def get_last_update_id():
    return _last_update_id


def set_last_update_id(value):
    """Called once at Controller startup to resume from a persisted offset
    (see db.get_telegram_offset()) instead of always starting fresh - a
    redeploy is not the same event as the bot's actual first-ever start,
    and only the latter should drain-and-discard any backlog."""
    global _last_update_id
    _last_update_id = value


def get_updates(timeout=8):
    """Long-polls Telegram for messages sent TO the bot since the last call,
    returning [(chat_id, text), ...] with chat_id as a string so it compares
    cleanly against CHAT_ID (Telegram's API returns it as a JSON int, CHAT_ID
    is a string env var - a silent type mismatch here would just make every
    command look like it's from the wrong chat and get ignored).

    On the first call after the Controller starts, drains and discards
    whatever's already pending instead of replying to messages sent before
    this pod existed."""
    global _last_update_id
    if not BOT_TOKEN or not CHAT_ID:
        return []

    params = {"timeout": timeout}
    if _last_update_id is not None:
        params["offset"] = _last_update_id + 1

    try:
        # (connect, read) explicitly, not a single combined value - a DNS/
        # connection-phase hang should fail fast (5s) rather than eating into
        # the same budget as Telegram's own long-poll wait.
        resp = requests.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/getUpdates",
            params=params, timeout=(5, timeout + 7),
        )
        resp.raise_for_status()
        results = resp.json().get("result", [])
    except Exception as e:
        log.warning(f"telegram getUpdates failed: {e}")
        return []

    if not results:
        return []

    first_call = _last_update_id is None
    _last_update_id = max(u["update_id"] for u in results)
    if first_call:
        return []

    messages = []
    for u in results:
        msg = u.get("message") or {}
        text = msg.get("text")
        chat = msg.get("chat") or {}
        if text and "id" in chat:
            messages.append((str(chat["id"]), text))
    return messages


_STYLE_LABEL = {"momentum": "buys climbers", "dip": "buys dips after a bounce",
                "dip_anytime": "buys dips, no waiting"}


def _agent_label(a):
    """'agent-002 (buys dips)' - with agents on different strategies, the bare
    name tells the owner nothing about which approach is doing what."""
    label = _STYLE_LABEL.get(a.get("style"))
    crown = "\U0001F451 " if a.get("king") else ""
    return crown + _esc(f"{a['name']} ({label})" if label else a["name"])


def notify_competition(rows, styles, records, cfg, hours, king_buy_pct=None):
    """Nightly scoreboard. rows: [[name, start, end, pct, won], ...] best first.
    records: {name: (total_wins, current_streak)}."""
    goal = cfg["competition_goal_pct"]
    winner = rows[0]
    lines = ["\U0001F3C6 <b>Daily competition</b>"]
    if hours > 30:
        lines.append(f"<i>(this round ran {hours / 24:.1f} days - the system missed a night)</i>")
    lines.append("")
    for name, start, end, pct, won in rows:
        label = _agent_label({"name": name, "style": styles.get(name), "king": won})
        lines.append(f"{'<b>' if won else ''}{label}: {pct:+.2f}% "
                     f"({'+' if end >= start else '-'}${abs(end - start):,.2f}){'</b>' if won else ''}")
    lines.append("")
    hit = [r[0] for r in rows if r[3] >= goal]
    if hit:
        lines.append(f"\U0001F3AF Goal of +{goal:g}% a day: <b>made it</b> - {_esc(', '.join(hit))}!")
    else:
        lines.append(f"\U0001F3AF Goal of +{goal:g}% a day: nobody made it this round.")
    king_pct = (king_buy_pct if king_buy_pct is not None else cfg["competition_king_position_pct"]) * 100
    chal_pct = cfg["competition_challenger_position_pct"] * 100
    streak = records.get(winner[0], (0, 0))[1]
    streak_txt = f" - {streak} wins in a row, so its limit has grown" if streak > 1 else ""
    lines.append(f"\U0001F451 <b>{_esc(winner[0])}</b> is king tomorrow: it can put up to {king_pct:.0f}% "
                 f"of its money into each buy{streak_txt}. The others: {chal_pct:.0f}%.")
    tally = []
    for name, *_ in rows:
        wins, streak = records.get(name, (0, 0))
        tally.append(f"{_esc(name)} {wins} win{'s' if wins != 1 else ''}"
                     + (f" ({streak} in a row)" if streak > 1 else ""))
    lines.append("Wins so far: " + ", ".join(tally) + ".")
    lines.append("")
    lines.append(_footer())
    _send("\n".join(lines))


def _footer():
    return "<i>Paper account (practice money)</i>" if IS_PAPER else "\u26a0\ufe0f <b>LIVE account - real money</b>"


def _send(text):
    if not BOT_TOKEN or not CHAT_ID:
        return
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
            json={"chat_id": CHAT_ID, "text": text, "parse_mode": "HTML",
                  "disable_web_page_preview": True},
            timeout=10,
        )
        if resp.status_code != 200:
            log.warning(f"telegram send failed: {resp.status_code} {resp.text[:200]}")
    except Exception as e:
        log.warning(f"telegram send failed: {e}")


def _coin_name(symbol):
    """BTC/USD -> BTC. The /USD half is just noise to a beginner."""
    return html.escape(symbol.split("/")[0])


def _esc(text):
    """Everything that isn't a tag WE added - agent names, reasoning, symbols -
    gets escaped. Telegram rejects the whole message on malformed HTML, and
    Claude's own reasoning text is free-form enough that it could contain a
    stray < or & that would otherwise break the tags around it."""
    return html.escape(str(text))


def _held_duration(opened_at):
    if not opened_at:
        return None
    seconds = (datetime.now(timezone.utc) - opened_at).total_seconds()
    if seconds < 3600:
        mins = max(1, int(seconds // 60))
        return f"{mins} minute{'s' if mins != 1 else ''}"
    hours = seconds / 3600
    if hours < 48:
        h = max(1, int(hours))
        return f"{h} hour{'s' if h != 1 else ''}"
    days = int(hours // 24)
    return f"{days} day{'s' if days != 1 else ''}"


def _price(p):
    """$273.90, $0.02368, $0.00001050 - enough digits to be meaningful for
    any coin, never scientific notation."""
    if p >= 1:
        return f"${p:,.2f}"
    if p <= 0:
        return "$0"
    decimals = max(4, -math.floor(math.log10(p)) + 3)
    return f"${p:.{decimals}f}"


def notify_buy(agent_name, symbol, qty, price, balance_before, balance_after,
                stop_loss_pct=None, reasoning=None, fee_pct=0):
    coin = _coin_name(symbol)
    name = _esc(agent_name)
    cost = balance_before - balance_after
    pct = (cost / balance_before * 100) if balance_before else 0
    lines = [
        f"\U0001F7E2 <b>{name} bought {coin}</b>",
        "",
        f"\U0001F4B5 Spent: <b>${cost:,.2f}</b> ({pct:.0f}% of {name}'s cash)",
        f"\U0001F4C8 Price: {_price(price)} each, for {qty:g} {coin}",
        f"\U0001F4B0 Cash {name} has left: ${balance_after:,.2f}",
    ]
    if stop_loss_pct:
        # The stop is judged on what the coins would really fetch (live sell
        # price minus the selling fee) against what was really paid (buying
        # fee included) - see app._crypto_exit_price. So it fires when selling
        # would return stop_loss_pct% less than was spent; this is the market
        # price where that happens.
        f = fee_pct / 100
        stop = price * (1 - stop_loss_pct / 100) / (1 - f) ** 2
        lines += ["", f"\U0001F6E1 Safety net: auto-sells if the price drops to about {_price(stop)}, "
                      f"where you'd get back {stop_loss_pct:g}% less than the ${cost:,.2f} you paid. "
                      f"It rises if the price does."]
    _send("\n".join(lines))


# First matching prefix of enforce_exits()'s reason string -> a few words.
_SHORT_CAUSE = [
    ("take profit", "hit its profit target"),
    ("profit lock", "locked in a gain"),
    ("trailing stop", "safety net"),
    ("stop-loss", "safety net"),
    ("closed outside", "sold outside the system"),
]


def notify_sell(agent_name, symbol, qty, price, entry_price, balance_after,
                 is_auto_exit, opened_at=None, cause_reason=None, reasoning=None):
    coin = _coin_name(symbol)
    if entry_price:
        pnl = (price - entry_price) * qty
        pct = (price - entry_price) / entry_price * 100
        icon = "\U0001F4B0" if pnl >= 0 else "\U0001F53B"
        head = (f"{icon} <b>{_esc(agent_name)} sold {coin}: "
                f"{'+' if pnl >= 0 else '-'}${abs(pnl):,.2f} ({pct:+.1f}%)</b>")
    else:
        head = f"\U0001F53B <b>{_esc(agent_name)} sold {coin}</b>"
    details = [f"got ${qty * price:,.2f}"]
    held = _held_duration(opened_at)
    if held:
        details.append(f"held {held}")
    if is_auto_exit and cause_reason:
        cause = next((c for prefix, c in _SHORT_CAUSE if cause_reason.startswith(prefix)), None)
        if cause:
            details.append(cause)
    elif not is_auto_exit:
        details.append("agent's choice")
    _send(head + "\n" + " · ".join(details))


_REGIME_NOTE = {
    "risk-on": "trading normally",
    "neutral": "being extra careful, using smaller amounts per trade",
    "risk-off": "not buying anything new right now, just watching what's already held",
}


def regime_line(asset_class_label, score, regime):
    note = _REGIME_NOTE.get(regime, "")
    return f"\U0001F321 {asset_class_label} mood: <b>{regime}</b> ({score}/100) — {note}"


def notify_status(total_now, total_at_start, pool_balance, regime_lines, agents_data):
    """On-demand /status: how it's doing since this run started, and what's
    held right now. Kept to the key numbers."""
    if total_at_start:
        change = total_now - total_at_start
        pct = change / total_at_start * 100
        head = (f"\U0001F4CA <b>${total_now:,.2f}</b> ({'+' if change >= 0 else '-'}${abs(change):,.2f}, "
                f"{pct:+.1f}% since start)")
    else:
        head = f"\U0001F4CA <b>${total_now:,.2f}</b>"
    lines = [head, ""]
    for a in agents_data:
        lines.append(f"• {_agent_label(a)}: ${a['cash']:,.2f} cash + ${a['invested']:,.2f} in coins")

    table_lines, any_locked, target = [], False, 0
    for a in agents_data:
        if not a["positions"]:
            continue
        if table_lines:
            table_lines.append("")
        table_lines.append(_esc(a["name"]))
        table_lines.append(f"{'Coin':<6}{'Now $':>9}{'To go':>9}")
        for p in a["positions"]:
            lock_mark = "*" if p.get("profit_locked") else ""
            any_locked = any_locked or p.get("profit_locked")
            target = target or p.get("target_dollar") or 0
            to_go = f"{p.get('to_target_dollar', 0):>+9.2f}" if p.get("target_dollar") else f"{'-':>9}"
            table_lines.append(f"{_coin_name(p['symbol']):<6}{p['pnl_dollar']:>+9.2f}{to_go}{lock_mark}")
    if table_lines:
        # <pre> is Telegram's only way to get fixed-width columns that line up.
        lines += ["", "<pre>" + "\n".join(table_lines) + "</pre>"]
        legend = []
        if target:
            legend.append(f"To go = profit still needed to auto-sell at ${target:,.0f}")
        if any_locked:
            legend.append("* = gain locked in")
        if legend:
            lines.append("<i>" + ". ".join(legend) + ".</i>")
    else:
        lines += ["", "No coins held - all cash."]

    if regime_lines:
        lines += [""] + regime_lines
    if pool_balance and pool_balance > 0.01:
        lines.append(f"Unassigned cash: ${pool_balance:,.2f}")
    lines += ["", _footer()]
    _send("\n".join(lines))


def notify_daily_summary(total_now, total_24h_ago, buys, sells, realised_pnl_24h,
                          regime_lines, agents_data):
    """Nightly 24-hour digest, kept to the key numbers.
    agents_data: list of {name, balance, positions: [{symbol, pnl_pct}]}."""
    head = f"\U0001F4CA <b>Daily update: ${total_now:,.2f}</b>"
    if total_24h_ago:
        change = total_now - total_24h_ago
        head += f" ({'+' if change >= 0 else '-'}${abs(change):,.2f}, {change / total_24h_ago * 100:+.1f}% in 24h)"
    trades = f"{buys} buy{'s' if buys != 1 else ''}, {sells} sell{'s' if sells != 1 else ''}"
    if sells:
        trades += f" ({'+' if realised_pnl_24h >= 0 else '-'}${abs(realised_pnl_24h):,.2f} on sales)"
    lines = [head, trades, ""]
    for a in agents_data:
        held = ", ".join(f"{_coin_name(p['symbol'])} {p['pnl_pct']:+.1f}%" for p in a["positions"]) or "no coins"
        lines.append(f"• {_agent_label(a)}: ${a['balance']:,.2f} cash; {held}")
    if regime_lines:
        lines += [""] + regime_lines
    lines += ["", _footer()]
    _send("\n".join(lines))


def notify_brake_update(score, regime, components, prev_score, hours,
                        risk_off_below, risk_on_from, agents,
                        stock_score=None, stock_regime=None, park_symbol="BOXX"):
    """Every few hours (owner's request, 5 Dec 2026): where the market brake
    stands, what each of its four checks says, and where the money is.
    agents: [(name, cash, held_value, [coin, ...]), ...]"""
    if regime == "risk-off":
        head = (f"\U0001F6D1 <b>Market brake: ON</b> - {int(score)}/100. "
                f"Not buying anything new until it reaches {risk_off_below}.")
    elif regime == "neutral":
        head = (f"\U0001F7E1 <b>Market brake: easing</b> - {int(score)}/100. "
                f"Buying at half size ({risk_on_from}+ = full size).")
    elif regime == "risk-on":
        head = f"\U0001F7E2 <b>Market brake: OFF</b> - {int(score)}/100. Buying at full size."
    else:
        head = f"\u2754 <b>Market brake: no reading</b> - couldn't get prices; buying as normal."
    lines = [head]
    if prev_score is not None:
        diff = int(score) - int(prev_score)
        change = "no change" if diff == 0 else f"{'up' if diff > 0 else 'down'} {abs(diff)}"
        lines.append(f"{hours} hours ago: {int(prev_score)}/100 ({change}).")

    def vs_avg(pct, rising):
        if pct is None:
            return None
        side = "above" if pct >= 0 else "below"
        return f"{abs(pct):.1f}% {side} it, and that average is {'rising' if rising else 'falling'}"

    c = components or {}
    checks = [
        ("anchor_vs_200d", "Bitcoin vs its 200-day average", vs_avg(c.get("_200d_pct"), c.get("_200d_rising"))),
        ("anchor_vs_50d", "Bitcoin vs its 50-day average", vs_avg(c.get("_50d_pct"), c.get("_50d_rising"))),
        ("breadth", "Coins above their own 50-day average",
         f"{c['_breadth_above']} of {c['_breadth_total']}" if "_breadth_total" in c else None),
        ("momentum_20d", "Bitcoin over the last 20 days",
         f"{c['_momentum_pct']:+.1f}%" if "_momentum_pct" in c else None),
    ]
    if any(key in c for key, _, _ in checks):
        lines += ["", "What the brake checks (each is worth up to 25 points):"]
        for key, label, detail in checks:
            if key not in c:
                continue
            pts = int(c[key])
            mark = "\u2705" if pts >= 20 else "\u2796" if pts > 0 else "\u274C"
            lines.append(f"{mark} {label}: {detail or 'n/a'} ({pts} pts)")

    # Owner's alternative brake, shown alongside for comparison - not used.
    top3 = c.get("_top3") or []
    if len(top3) == 3:
        good = sum(1 for _, pct in top3 if pct > 0)
        verdict = {3: "would buy at full size", 2: "would buy at half size"}.get(good, "would not buy")
        marks = "  ".join(f"{_coin_name(s)} {'✅' if pct > 0 else '❌'} {pct:+.1f}%" for s, pct in top3)
        lines += ["", f"Top-3 check (just watching, not used yet): {good}/3 good - {verdict}",
                  marks, "(% = price vs its own 50-day average)"]

    # The stocks fallback (Dec 2026): while crypto's brake is on, the agents
    # buy US shares instead - if the stock market's own brake allows it.
    if stock_regime is not None:
        if regime != "risk-off":
            stock_line = "not needed - the agents are buying crypto."
        elif stock_regime == "risk-off":
            stock_line = (f"\U0001F6D1 ON too ({int(stock_score)}/100, {risk_off_below} needed), so no shares "
                          f"either - spare cash is parked in {park_symbol}, a cash fund that earns interest "
                          f"(it can only be bought or sold while the US market is open, "
                          f"12:30am-7am Brisbane).")
        elif stock_regime == "neutral":
            stock_line = f"\U0001F7E1 easing ({int(stock_score)}/100) - buying US shares at half size instead."
        elif stock_regime == "risk-on":
            stock_line = f"\U0001F7E2 OFF ({int(stock_score)}/100) - buying US shares at full size instead."
        else:
            stock_line = "no reading right now."
        lines += ["", f"\U0001F4C8 Stock market brake: {stock_line}"]

    lines.append("")
    total = 0.0
    for name, cash, held, coins in agents:
        total += cash + held
        what = (f"${cash:,.2f} cash + ${held:,.2f} in {', '.join(_coin_name(c) for c in coins)}"
                if coins else f"${cash:,.2f}, all cash")
        lines.append(f"\U0001F4B0 {_esc(name)}: {what}")
    lines.append(f"Total: ${total:,.2f}")
    if any(c != park_symbol for *_, coins in agents for c in coins):
        lines.append("Safety nets are still watching everything held.")
    if any(park_symbol in coins for *_, coins in agents):
        lines.append(f"{_esc(park_symbol)} is the parked cash - sold automatically when either brake lifts.")
    _send("\n".join(lines))


def notify_park(agent_name, side, amount, balance_after, entry_price=None, qty=None, price=None):
    """Idle cash moved into, or back out of, the cash fund (both brakes on)."""
    name = _esc(agent_name)
    if side == "buy":
        _send(f"\U0001F17F <b>{name} parked ${amount:,.2f}</b> in the cash fund while both market "
              f"brakes are on - it earns interest until either brake lifts.")
        return
    gain = ""
    if entry_price and qty and price:
        pnl = (price - entry_price) * qty
        gain = f" ({'+' if pnl >= 0 else '-'}${abs(pnl):,.2f} while parked)"
    _send(f"\u25B6\uFE0F <b>{name} unparked ${amount:,.2f}</b>{gain} - a market brake has lifted, "
          f"so the cash is free to trade again. Cash now ${balance_after:,.2f}.")


def notify_brake_lifted(score, regime, cleared):
    """The market brake has come good: buying is allowed again, and every coin
    the safety net sold during the slide gets a fresh look."""
    size = "full size" if regime == "risk-on" else "half size for now"
    lines = [f"\U0001F7E2 <b>Market brake lifted</b> - score {int(score)}/100, buying again ({size})."]
    if cleared:
        lines.append("")
        lines.append("Coins sold by the safety net are back on the list:")
        for name, syms in cleared.items():
            coins = ", ".join(html.escape(x.split("/")[0]) for x in syms)
            lines.append(f"• {html.escape(name)}: {coins}")
    _send("\n".join(lines))


def notify_cost_breaker(tripped, cost_7d, profit_7d, cost_is_real):
    label = "real billed" if cost_is_real else "estimated"
    if tripped:
        lines = [
            "\U0001F6D1 <b>Pausing new trades — Claude is costing more than it's making</b>",
            "",
            f"Last 7 days: spent ${cost_7d:,.2f} ({label}), made ${profit_7d:,.2f} in closed trades.",
            "",
            "Nothing is being sold and nothing already held is affected — "
            "this only stops new positions until the numbers turn around.",
            "This checks again automatically; no action needed unless you want to look into why.",
        ]
    else:
        lines = [
            "✅ <b>Back to normal — trading resumed</b>",
            "",
            f"Last 7 days: spent ${cost_7d:,.2f} ({label}), made ${profit_7d:,.2f} in closed trades.",
            "New positions are allowed again.",
        ]
    _send("\n".join(lines))
