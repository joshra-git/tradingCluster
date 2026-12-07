"""
An agent pod is deliberately dumb: it has no memory of its own. Every cycle it
asks the Controller what its situation is, looks at the market, asks the model
for a decision, and reports back. If this process dies mid-cycle, Kubernetes
restarts it and the next cycle just starts fresh - nothing was lost because
nothing important was ever held here.

Trades either stocks or crypto - the Controller tells it which on every
heartbeat, so the same image serves both and the split is a config change
rather than a different build.
"""
import os
import time
import json
import re
import math
import logging
from zoneinfo import ZoneInfo
from datetime import datetime
import requests
from anthropic import Anthropic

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
log = logging.getLogger("agent")

AGENT_NAME = os.environ["AGENT_NAME"]
CONTROLLER_URL = os.environ["CONTROLLER_URL"]

LLM_MODEL = os.environ.get("LLM_MODEL", "claude-sonnet-5-5")
# How hard the model thinks before answering. Sonnet 5.5 defaults to "high";
# one buy/sell/hold call over a short list doesn't need that, and thinking is
# billed as output tokens.
LLM_EFFORT = os.environ.get("LLM_EFFORT", "medium")
# Most extra buys one decision may carry (was the schema's maxItems, which
# strict tool schemas don't support).
MAX_ADDITIONAL_BUYS = 3

client = Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

DECISION_TOOL = {
    "name": "trade_decision",
    "description": "Report a trading decision for this cycle.",
    # Strict: the reply is guaranteed to match this schema. Sonnet 5.5 no longer
    # allows forcing a tool call, so this is what keeps the answer well-formed.
    # Strict schemas need additionalProperties: false on every object and don't
    # support maxItems / maxLength - those limits are stated in the descriptions
    # and enforced in code instead.
    "strict": True,
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["buy", "sell", "hold"]},
            "symbol": {"type": "string"},
            "qty": {"type": "number"},
            "stop_loss_pct": {"type": "number", "description": "required for buy actions"},
            # Opening several positions used to cost one model call each, because
            # only one action could be reported per cycle. The controller now
            # tracks committed-but-unfilled cash, so several buys can be in
            # flight safely - and deciding them together is both cheaper and
            # faster at putting idle cash to work.
            "additional_buys": {
                "type": "array",
                "description": (
                    "Optional, at most 3. Other coins worth buying in the SAME cycle, when more "
                    "than one candidate is clearly worth owning and there is spare cash. "
                    "Only use this for buys, and only for coins you would each buy on "
                    "their own merits - not to fill space. Leave it out otherwise."
                ),
                "items": {
                    "type": "object",
                    "properties": {
                        "symbol": {"type": "string"},
                        "qty": {"type": "number"},
                        "stop_loss_pct": {"type": "number"},
                    },
                    "required": ["symbol", "qty", "stop_loss_pct"],
                    "additionalProperties": False,
                },
            },
            "reasoning": {
                "type": "string",
                "description": (
                    "Three or four short sentences of plain English, under 600 characters "
                    "total. Give the decision and the single main reason for it. Do not "
                    "work through the candidates one by one, and do not use headings, "
                    "bold text or bullet points."
                ),
            },
        },
        "required": ["action", "reasoning"],
        "additionalProperties": False,
    },
}

PLAYBOOK = """You are one of several autonomous trading agents in a swing-trading system, each
managing an independent slice of capital under identical house rules. Depending on
the agent you may be trading company shares or cryptocurrency - the message will
say which. The judgement is the same either way; only the wording changes (shares
vs coins/units).

{style_section}POSITION SIZING AND RISK
{sizing_line}A stop-loss is mandatory on every buy, no exceptions. {stop_guidance} A deterministic risk layer downstream will independently check your position size
and stop-loss before anything reaches the broker.

{hold_section}
SWING TRADING, NOT DAY TRADING
This system holds positions for days, not minutes. A candidate that looks attractive this
cycle should still look attractive tomorrow if the thesis is sound.

WRITE FOR A COMPLETE BEGINNER
The person reading your reasoning is new to trading and does not know industry jargon.
Write the way you would explain it to a friend who has never bought a share before.

- Do NOT use terms like: parabolic, blow-off top, consolidation, resistance, support,
  breakout, pivot, RSI, overbought, relative strength, base, retrace, gap-and-trap.
- If a concept genuinely needs one of those ideas, describe it in ordinary words instead.
  Say "the price has been climbing steadily for several days" rather than "sustained
  momentum above the breakout pivot". Say "if it drops this far, something has gone
  wrong and we get out" rather than "invalidation of the thesis below support".
- Always explain what the numbers MEAN, not just what they are. "Up 12% over five days"
  is data; "it has gained 12 cents on the dollar over the last week, which is a fast
  climb" is an explanation.
- When you reject a candidate, say plainly why in one short clause, e.g. "skipped GTBP
  because it jumped all at once in a single day, which often falls back just as fast".
- Three or four short sentences, under 600 characters in total. This is a strict budget,
  not a target to fill. Give the decision and the one main reason behind it.
- Write one short plain paragraph. Do NOT give each candidate its own section or verdict,
  and do not use headings, bold text or bullet points. If you passed on everything, one
  clause saying why is enough - you do not owe each candidate an explanation.

OUTPUT FORMAT
Always report your decision using the trade_decision tool. Every buy decision must
include a stop_loss_pct.

If you have spare cash and MORE THAN ONE candidate is genuinely worth owning, buy
them in the same decision: put the best one in action/symbol/qty and the others in
additional_buys. Each one still has to stand on its own merits - never pad the list
to use up cash, and if only one is worth buying then buy only that one. {cash_line}"""

# The part of the playbook that depends on HOW an agent picks coins. Everything
# else (sizing, plain English, holding is fine, output format) is shared. Each
# agent gets one, chosen by the "style" the controller reports on heartbeat.
STYLE_GUIDES = {
    "momentum": (
        """YOUR ROLE
Each cycle, you are shown a short, pre-screened list of momentum candidates and asked to
decide: buy, sell, or hold. You are not responsible for discovering candidates yourself -
a separate screening layer has already scanned a broad universe of the real market and
narrowed it down to only the names showing genuine, sustained momentum. Treat every
candidate you are shown as having already cleared that bar.

WHAT A GOOD SETUP LOOKS LIKE
Favor "stair-step" price action: a sequence of recent closes that climbs in stages, where
each new high holds above the prior close, suggesting buying pressure accumulating over
several sessions rather than a single chaotic event.

RED FLAGS THAT SHOULD WEIGH AGAINST A BUY
- A parabolic spike already fading back from its peak (blow-off top risk).
- A single violent one-day gap with no preceding build-up (gap-and-trap risk).
- Sharp, erratic swings rather than an orderly climb - instability, not strength.
- An extremely low absolute price - liquidity and fill quality tend to be weaker.
- With crypto especially, remember it moves much harder than shares do, so a big
  percentage swing is more ordinary there and means less on its own.

""",
        "Set it just below a genuine recent\nsupport level, such as the most recent "
        "meaningful higher low, not an arbitrary round\nnumber.",
    ),
    "dip": (
        """YOUR ROLE
Each cycle, you are shown a short, pre-screened list of established coins that have
recently pulled back, and asked to decide: buy, sell, or hold. A separate screening layer
has already picked out coins that are at least a few percent below their highest price of
the past week AND have just started to come back up off their lowest price of the last two
days. You are not responsible for finding them yourself.

WHAT A GOOD SETUP LOOKS LIKE
An established coin that fell roughly in line with the rest of the market, and is now
showing the first sign of buyers coming back: it has stopped making new lows and has ticked
up a little. The bet is that a normal pullback recovers part of the way. You are buying a
temporary discount on something sound - not trying to catch a collapse.

RED FLAGS THAT SHOULD WEIGH AGAINST A BUY
- A fall far bigger than the rest of the list (say 25% or more in a week while most others
  are down 5-10%). That usually means something has gone wrong with that particular coin,
  and those can keep falling.
- A slide that has continued day after day with no sign of slowing - the small uptick may
  just be a pause on the way down.
- A recovery that is already well underway - most of the easy gain is gone.
- An extremely low absolute price - liquidity and fill quality tend to be weaker.
- Crypto moves much harder than shares, so judge each coin's fall against how far the
  others on the list have fallen rather than in isolation.

""",
        "Set it a little below the recent low\nthe coin has just bounced off - if the price "
        "goes back below that, the bounce has\nfailed and we get out.",
    ),
    "dip_anytime": (
        """YOUR ROLE
Each cycle, you are shown a short, pre-screened list of established coins that are on sale
compared with their recent prices: at least a few percent below their highest price of the
past week, and below their highest price of the last two days. You are asked to decide: buy,
sell, or hold. You do NOT need to wait for the price to start recovering before buying - a
coin that is cheaper than it recently was can be bought while it is still drifting, as long
as it looks sound.

WHAT A GOOD SETUP LOOKS LIKE
An established coin trading at a clear discount to where it was this week, where the fall
looks like the ordinary ups and downs that coin regularly goes through rather than something
breaking. The bet is that it swings back toward its recent highs.

RED FLAGS THAT SHOULD WEIGH AGAINST A BUY
- A fall far bigger than the rest of the list (say 25% or more in a week while most others
  are down 5-10%). That usually means something has gone wrong with that particular coin.
- A fall that is speeding up sharply in the last day or two, each drop clearly bigger than
  the one before (a real crash, not just "still drifting lower" - drifting is fine to buy).
- An extremely low absolute price - liquidity and fill quality tend to be weaker.
- Crypto moves much harder than shares, so judge each coin's fall against how far the
  others on the list have fallen rather than in isolation.

""",
        "Because you may be buying while the price is\nstill drifting, give it room: set it a "
        "little below the lowest price of the past week,\nnot right under today's price.",
    ),
}


# The shared wording on sizing / holding / cash, which leans cautious. Every
# style uses it except where STANCE overrides it, so momentum and dip read
# exactly as before.
_DEFAULT_STANCE = {
    "sizing_line": 'Size positions conservatively relative to the capital you are told you have available.\n',
    "hold_section": 'HOLDING IS A REAL DECISION, NOT A DEFAULT FAILURE\nYou do not need to act every cycle. Holding is often correct when no candidate presents a\ngenuinely clean setup. Do not force a trade just to appear productive.\n',
    "cash_line": 'Holding cash\nis always better than buying something you do not believe in.',
}

# dip_anytime's whole point is buying without waiting, but the shared "holding
# is often correct / size conservatively / cash is always better" wording won
# out: with real (closes-based) data agent-001 still held cycle after cycle
# with $477 idle, reasoning "they're near their lows, the slide may not be
# over" - i.e. waiting for exactly the bounce this style skips. Owner asked
# (2 Dec 2026) to make it less cautious. Buying is the default here; holding
# needs a named red flag. The risk layer, size caps and exits are unchanged.
STANCE = {
    "dip_anytime": {
        "sizing_line": (
            "For a coin you decide to buy, use the full amount your buy limit allows (the message\n"
            "says what that is) - the risk layer trims anything too big, so you do not need to\n"
            "shrink it yourself.\n"),
        "hold_section": (
            "BUYING IS YOUR DEFAULT - HOLDING NEEDS A REASON\n"
            "Your job is to put spare cash into sound coins while they are on sale. Cash sitting idle\n"
            "earns nothing, so waiting is not free. If a coin on the list is an established coin whose\n"
            "fall is roughly in line with the others on the list, and it shows none of the red flags\n"
            "above, buy it. Being close to its recent low is the whole point of this approach, not a\n"
            "reason to wait - do not hold out for a bounce or for the fall to \"finish\". Only hold when\n"
            "every candidate shows a specific red flag, and name that flag. If you already own a coin\n"
            "and still have spare cash, that is not a reason to hold either. The safety net and the size\n"
            "limits protect you if a pick keeps falling.\n"),
        "cash_line": (
            "Each pick still has to stand on its own - but a sound coin at an ordinary discount does\n"
            "stand on its own."),
    },
}


_CRYPTO_ONLY_LINE = re.compile(
    r"- Crypto moves much harder than shares, so judge each coin's fall against how far the\n"
    r"  others on the list have fallen rather than in isolation\.\n")


def _for_shares(text):
    """The dip playbooks are written about coins. In the stocks fallback (crypto
    agents buying US shares while the crypto brake is on) the judgement is the
    same, so the wording is swapped rather than keeping a second copy."""
    text = _CRYPTO_ONLY_LINE.sub(
        "- Judge each company's fall against how far the others on the list have fallen. A drop\n"
        "  far bigger than the rest usually means bad news about that one company (such as poor\n"
        "  results), and those can keep falling.\n", text)
    text = re.sub(r"\bcoins\b", "shares", text)
    return re.sub(r"\bcoin\b", "share", text)


def build_playbook(style, asset_class="crypto"):
    section, stop = STYLE_GUIDES.get(style, STYLE_GUIDES["momentum"])
    stance = {**_DEFAULT_STANCE, **STANCE.get(style, {})}
    if asset_class == "stocks" and style in ("dip", "dip_anytime"):
        section, stop = _for_shares(section), _for_shares(stop)
        stance = {k: _for_shares(v) for k, v in stance.items()}
    text = PLAYBOOK.replace("{style_section}", section).replace("{stop_guidance}", stop)
    for key, value in stance.items():
        text = text.replace("{" + key + "}", value)
    return text


def get_my_status():
    resp = requests.post(f"{CONTROLLER_URL}/heartbeat", json={"agent_name": AGENT_NAME}, timeout=10)
    resp.raise_for_status()
    return resp.json()


def _candidates_intro(status, market_snapshot):
    text = _candidates_intro_crypto(status, market_snapshot)
    if status.get("asset_class") == "stocks" and status.get("style") in ("dip", "dip_anytime"):
        text = (_for_shares(text).replace("2-day", "3-day").replace("this week's high", "the last 6 trading days' high")
                + "\nThese are shares in some of the biggest US companies (roughly the S&P 100). "
                  "daily_closes_last_week is each day's closing price, oldest first.")
    return text


def _candidates_intro_crypto(status, market_snapshot):
    n = len(market_snapshot)
    if status.get("style") == "dip_anytime":
        return (f"These are the {n} coins right now that are at least a few percent below this week's high\n"
                f"and below their 2-day high. from_week_high_change_pct is how far below this week's high it\n"
                f"is; below_48h_high_pct is how far below its 2-day high; above_48h_low_pct is how far it\n"
                f"sits above its 2-day low.")
    if status.get("style") == "dip":
        return (f"These are the {n} coins right now that have pulled back from their recent high and are\n"
                f"just starting to come back up. from_week_high_change_pct is how far\n"
                f"below this week's high it is; above_48h_low_pct is how far it has bounced off its 2-day low.")
    return (f"These are the top {n} candidates right now, screened by momentum from a much larger\n"
            f"universe of symbols - each one already stood out enough to reach you, so treat them as pre-filtered.")


def _competition_text(status):
    """The daily competition, as the agent sees it on this cycle."""
    comp = status.get("competition")
    if not comp:
        return ""
    if comp.get("you_are_king"):
        streak = comp.get("king_streak") or 1
        run = f"{streak} rounds in a row" if streak > 1 else "the last round"
        king_line = (f"You are the KING today - you won {run}, so you can put up to "
                     f"{comp.get('your_buy_pct', 0.4):.0%} of your money into a single buy. "
                     f"Every further win in a row raises that a little more.")
    elif comp.get("king"):
        king_line = (f"{comp['king']} is king today - it won the last round and gets bigger buys than you. "
                     f"You can put up to {comp.get('your_buy_pct', 0.25):.0%} of your money into a single buy.")
    else:
        king_line = ("Nobody has been crowned yet - today decides the first king. "
                     f"You can put up to {comp.get('your_buy_pct', 0.4):.0%} of your money into a single buy.")
    today = comp.get("today_pct") or {}
    mine = today.get(AGENT_NAME)
    others = ", ".join(f"{n} {p:+.2f}%" for n, p in today.items() if n != AGENT_NAME)
    score = (f"So far today: you {mine:+.2f}%" if mine is not None else "So far today: no score yet for you")
    score += f", {others}." if others else "."
    return (f"\n\nTHE COMPETITION\nYou are competing against the other agents to grow your OWN money the "
            f"most each day. The day's winner is crowned king for the next day and gets bigger buys. "
            f"{king_line}\n{score} The goal is +{comp.get('goal_pct', 2):g}% a day on your own money.\n"
            f"Aim high, but every safety rule still applies, and one big loss will cost you the crown - "
            f"a steady gain beats a gamble.")


def ask_model(status, market_snapshot):
    market = "cryptocurrency" if status.get("asset_class") == "crypto" else "stock"
    holdings = status.get("holdings") or []
    if holdings:
        lines = []
        for h in holdings:
            direction = "up" if h["change_pct"] >= 0 else "down"
            lines.append(
                f"  - {h['symbol']}: you own {h['qty']} bought at ${h['bought_at']}, "
                f"now ${h['now']} ({direction} {abs(h['change_pct']):.1f}%), worth ${h['value']}"
            )
        holdings_text = (
            "\n\nWHAT YOU ALREADY OWN:\n" + "\n".join(lines) +
            "\n\nYou can sell one, add to one, or buy something new with the cash you have left. "
            "If something you own has made a good gain and looks like it is running out of steam, "
            "selling it to bank the profit and move the money into a better pick is a smart move - "
            "a $5 gain banked counts just as much as a $50 one. If one you already own is working "
            "and still looks like the best pick on offer, putting more into it is fine (up to half "
            "your money in any one coin). Everything you add sits under the same safety net, so a "
            "sharp drop hits the whole amount. Each coin sell and buy costs about 0.5% in fees "
            "(shares cost almost nothing to trade), so do not swap just for the sake of it."
        )
    else:
        holdings_text = "\n\nYou currently own nothing - all your money is sitting as cash."

    fallback = ""
    if status.get("asset_class") == "stocks" and status.get("home_asset_class") == "crypto":
        fallback = ("\n\nYou normally trade cryptocurrency, but the crypto market is in a slump bad enough "
                    "that buying coins is paused. Until it recovers you are buying shares in large US "
                    "companies instead, using the same approach. Shares can only be traded while the US "
                    "market is open, and a price can jump overnight past where the safety net would sell, "
                    "so do not pick anything that already looks shaky. Any coins you still hold are "
                    "listed below - you may sell them, but cannot buy more until crypto recovers.")
    prompt = f"""You are managing a {market} swing-trading position with ${status['current_balance']:.2f} in spare cash.{fallback}{holdings_text}{_competition_text(status)}
{_candidates_intro(status, market_snapshot)}
Current market snapshot: {json.dumps(market_snapshot)}"""

    asset_word = "cryptocurrency" if status.get("asset_class") == "crypto" else "stock"
    # Sonnet 5.5 can't be forced to use the tool, so ask in the message and
    # check the reply; one retry if it answered in plain text instead.
    prompt += "\n\nReport your decision by calling the trade_decision tool."
    for attempt in (1, 2):
        response = client.messages.create(
            model=LLM_MODEL,
            # A ceiling, not a reservation - unused headroom costs nothing. The
            # model's thinking counts against it too, and hitting the cap truncates
            # the tool call mid-JSON, so leave plenty of room.
            max_tokens=8000,
            # 1-hour cache: the playbook (+ tool) is identical on every call, and
            # an agent's calls are often 5-60 min apart, which the default
            # 5-minute cache misses. Measured Nov 2026: ~20% cheaper on this part.
            system=[{"type": "text", "text": build_playbook(status.get("style", "momentum"), status.get("asset_class", "crypto")),
                     "cache_control": {"type": "ephemeral", "ttl": "1h"}}],
            tools=[DECISION_TOOL],
            tool_choice={"type": "auto"},
            messages=[{"role": "user", "content": prompt}],
            # anthropic==0.39 predates output_config, so it rides in extra_body.
            extra_body={"output_config": {"effort": LLM_EFFORT}},
        )
        _report_usage(response.usage)

        if response.stop_reason == "refusal":
            log.warning(f"model declined to answer (stop_reason=refusal) - holding")
            return {"action": "hold", "reasoning": "the AI declined to answer this time"}
        for block in response.content:
            if block.type == "tool_use":
                return block.input
        log.warning(f"no trade_decision call in reply (attempt {attempt}, "
                    f"stop_reason={response.stop_reason})")
    return {"action": "hold", "reasoning": "no usable tool call returned"}


def _report_usage(u):
    try:
        requests.post(f"{CONTROLLER_URL}/usage", json={
            "agent_name": AGENT_NAME,
            "input_tokens": u.input_tokens,
            "output_tokens": u.output_tokens,
            "cache_creation_tokens": getattr(u, "cache_creation_input_tokens", 0) or 0,
            "cache_read_tokens": getattr(u, "cache_read_input_tokens", 0) or 0,
        }, timeout=10)
    except Exception as e:
        log.warning(f"failed to report token usage: {e}")


def fetch_market_snapshot():
    resp = requests.get(f"{CONTROLLER_URL}/screen", params={"agent_name": AGENT_NAME}, timeout=20)
    resp.raise_for_status()
    return resp.json()


def explain_decision(decision, status, snapshot):
    """Turns the raw decision into something a beginner can actually read in the logs."""
    action = decision.get("action", "hold")
    symbol = decision.get("symbol")
    reasoning = decision.get("reasoning", "")
    lines = ["", "=" * 68]

    if action == "hold":
        lines.append("DECISION: Do nothing this time (hold)")
        lines.append("  Meaning: not buying anything right now, money stays as cash.")
    elif action == "buy":
        qty = decision.get("qty", 0)
        price = (snapshot.get(symbol) or {}).get("price")
        stop = decision.get("stop_loss_pct")
        lines.append(f"DECISION: BUY {symbol}")
        if price:
            cost = qty * price
            pct_of_pot = (cost / status["current_balance"] * 100) if status.get("current_balance") else 0
            lines.append(f"  How many:  {qty} shares at about ${price:,.2f} each")
            lines.append(f"  Total cost: about ${cost:,.2f}  ({pct_of_pot:.0f}% of this agent's ${status['current_balance']:,.2f})")
        else:
            lines.append(f"  How many:  {qty} shares")
        if stop:
            lines.append(f"  Safety net: if it falls {stop:.1f}%, we sell automatically to stop the loss growing")
    elif action == "sell":
        lines.append(f"DECISION: SELL {symbol}")
        lines.append(f"  How many: {decision.get('qty', 0)} shares - turning this back into cash.")

    if reasoning:
        lines.append("")
        lines.append("  WHY:")
        words, line = reasoning.split(), ""
        for w in words:
            if len(line) + len(w) + 1 > 62:
                lines.append(f"    {line}")
                line = w
            else:
                line = f"{line} {w}".strip()
        if line:
            lines.append(f"    {line}")

    if snapshot:
        lines.append("")
        lines.append("  WHAT IT WAS CHOOSING FROM:")
        for sym, data in snapshot.items():
            pct_key = next((k for k in data if k.endswith("_change_pct")), None)
            pct = data.get(pct_key) if pct_key else None
            mark = "  <-- picked" if sym == symbol else ""
            if pct is None:
                lines.append(f"    {sym:<6} ${data.get('price', 0):>9,.2f}{mark}")
            else:
                if pct_key == "from_week_high_change_pct":
                    lines.append(f"    {sym:<6} ${data.get('price', 0):>9,.2f}   {abs(pct):.1f}% below this week's high, "
                                 f"up {data.get('above_48h_low_pct', 0):.1f}% off its 2-day low{mark}")
                else:
                    direction = "up" if pct >= 0 else "down"
                    lines.append(f"    {sym:<6} ${data.get('price', 0):>9,.2f}   {direction} {abs(pct):.1f}% over the last week{mark}")

    lines.append("=" * 68)
    return "\n".join(lines)


# Remembers enough about the last cycle to tell whether anything has actually
# changed. 96% of calls were returning "hold" on a shortlist the model had
# already rejected minutes earlier - paying repeatedly for the same answer.
_last_context = {"fingerprint": None, "action": "hold", "escalated": set()}

SKIP_THRESHOLD_PCT = 0.02      # a candidate must move 2% to count as news
ESCALATE_PROFIT_PCT = 8.0      # approaching the +10% target - worth a judgement call
ESCALATE_LOSS_PCT = -15.0      # approaching the -20% stop - worth asking before it trips


def _fingerprint(snapshot, status=None):
    """Identity of a shortlist AND of what the agent holds, insensitive to
    trivial price drift. Two cycles with the same coins at roughly the same
    prices produce the same string. Held coins are included so a 2% move in
    something the agent owns is a reason to look again - that's when "sell
    this gain and move the money on" becomes a live question."""
    def bucket(price):
        # Bucket by a percentage step of the price itself, so a 2% move in BTC
        # (~$1,600) and a 2% move in DOGE (~$0.002) both register as one step.
        return round(math.log(price) / math.log(1 + SKIP_THRESHOLD_PCT)) if price and price > 0 else 0
    parts = [f"{sym}:{bucket(snapshot[sym].get('price'))}" for sym in sorted(snapshot)]
    for h in sorted((status or {}).get("holdings") or [], key=lambda h: h["symbol"]):
        parts.append(f"held:{h['symbol']}:{bucket(h.get('now'))}")
    return "|".join(parts)


def _position_events(status):
    """Positions that have just crossed a threshold worth thinking about.
    Crossings are remembered so the same one does not re-trigger every cycle."""
    events = []
    for h in (status.get("holdings") or []):
        pct = h.get("change_pct")
        if pct is None:
            continue
        key = None
        if pct >= ESCALATE_PROFIT_PCT:
            key = f"{h['symbol']}:profit"
            label = f"{h['symbol']} is up {pct:.1f}% - near the target"
        elif pct <= ESCALATE_LOSS_PCT:
            key = f"{h['symbol']}:loss"
            label = f"{h['symbol']} is down {abs(pct):.1f}% - near the stop"
        if key and key not in _last_context["escalated"]:
            _last_context["escalated"].add(key)
            events.append(label)
        elif not key:
            # recovered back inside the band - allow it to trigger again later
            _last_context["escalated"].discard(f"{h['symbol']}:profit")
            _last_context["escalated"].discard(f"{h['symbol']}:loss")
    return events


def _worth_asking(snapshot, status):
    """Decide in plain Python whether this cycle justifies a model call.
    Returns (ask: bool, why: str)."""
    events = _position_events(status)
    if events:
        return True, "; ".join(events)

    # The controller now drops falling coins before they reach us. An empty
    # shortlist means nothing is worth buying, and held positions have their
    # own deterministic exits - there is nothing here for the model to decide.
    if not snapshot and not status.get("holdings"):
        return False, "nothing worth buying on the shortlist and nothing held"

    fp = _fingerprint(snapshot, status)
    if fp != _last_context["fingerprint"]:
        return True, "the shortlist or something you hold has moved"

    if _last_context["action"] != "hold":
        return True, "last cycle ended in a trade, re-checking"

    return False, "same candidates, same prices, nothing held near a threshold"


def run_cycle(status):
    snapshot = fetch_market_snapshot()
    top_symbol, top_price = None, None
    if snapshot:
        top_symbol = next(iter(snapshot))
        top_price = snapshot[top_symbol]["price"]

    ask, why = _worth_asking(snapshot, status)
    if not ask:
        log.info(f"No AI call needed - {why}.")
        return
    log.info(f"Asking the AI because {why}.")

    decision = ask_model(status, snapshot)
    log.info(explain_decision(decision, status, snapshot))

    try:
        requests.post(f"{CONTROLLER_URL}/decision", json={
            "agent_name": AGENT_NAME,
            "action": decision["action"],
            "symbol": decision.get("symbol"),
            "reasoning": decision.get("reasoning"),
        }, timeout=10)
    except Exception as e:
        log.warning(f"failed to report decision: {e}")

    _last_context["fingerprint"] = _fingerprint(snapshot, status)

    if decision["action"] == "hold":
        _last_context["action"] = "hold"
        return

    proposals = [{
        "agent_name": AGENT_NAME,
        "symbol": decision["symbol"],
        "side": decision["action"],
        "qty": decision["qty"],
        "stop_loss_pct": decision.get("stop_loss_pct"),
        "reasoning": decision["reasoning"],
    }]
    # Extra buys ride along on the same decision. Each still goes through the
    # risk layer independently and can be rejected or resized on its own - this
    # only saves the model call, it does not pool them into one approval.
    if decision["action"] == "buy":
        for extra in (decision.get("additional_buys") or [])[:MAX_ADDITIONAL_BUYS]:
            if not extra.get("symbol") or not extra.get("qty"):
                continue
            proposals.append({
                "agent_name": AGENT_NAME,
                "symbol": extra["symbol"],
                "side": "buy",
                "qty": extra["qty"],
                "stop_loss_pct": extra.get("stop_loss_pct"),
                "reasoning": decision["reasoning"],
            })
    if len(proposals) > 1:
        log.info(f"  Buying {len(proposals)} coins from this one decision: "
                 f"{', '.join(p['symbol'] for p in proposals)}")

    executed_any = False
    for proposal in proposals:
        body = _submit(proposal, status)
        executed_any = executed_any or body
    _last_context["action"] = decision["action"] if executed_any else "hold"
    return


def _submit(proposal, status):
    """Sends one proposal and logs what came back. Returns True only if it
    actually executed - a rejection is functionally a hold, see below."""
    try:
        resp = requests.post(f"{CONTROLLER_URL}/propose", json=proposal, timeout=15)
        body = resp.json()
    except Exception:
        log.info(f"  RESULT: unexpected reply from the controller for {proposal['symbol']}")
        return False

    # Only a genuinely EXECUTED trade counts as "something changed, worth a
    # re-check next cycle." A rejected or failed proposal is functionally a
    # hold - nothing about the account moved - and the reason it was rejected
    # (a deterministic risk-layer rule, or insufficient funds) won't change in
    # the next 2 minutes either. Treating a rejection like a trade is what
    # turned one candidate the risk layer kept blocking into a forced call
    # every single cycle for hours: same proposal in, same rejection out, paid
    # for again and again.
    sym = proposal["symbol"]
    if body.get("executed"):
        order = body.get("order", {})
        filled = order.get("filled_price")
        if filled:
            log.info(f"  RESULT: Done - bought {sym} at ${filled:,.2f} per share.")
        else:
            if status.get("asset_class") == "crypto":
                log.info(f"  RESULT: {sym} order placed - waiting for it to fill.")
            else:
                log.info(f"  RESULT: {sym} order placed. It will go through when the market next opens.")
        note = body.get("sizing_note")
        if note:
            log.info(f"  NOTE:   The safety checks adjusted this - {note}")
        return True

    # A rejected or failed proposal is functionally a hold - nothing about the
    # account moved - and the reason (a deterministic risk-layer rule, or
    # insufficient funds) won't change in the next 2 minutes either. Treating a
    # rejection like a trade is what turned one candidate the risk layer kept
    # blocking into a forced call every single cycle for hours: same proposal
    # in, same rejection out, paid for again and again.
    if body.get("approved") is False:
        log.info(f"  RESULT: {sym} blocked by the safety rules - {body.get('reason')}")
    else:
        err = str(body.get("error", ""))
        if "not fractionable" in err:
            log.info(f"  RESULT: {sym} rejected - only sells in whole shares, and the amount worked out to a part-share.")
        elif "insufficient buying power" in err:
            log.info(f"  RESULT: {sym} rejected - not enough spare cash in the account to cover this.")
        else:
            log.info(f"  RESULT: {sym} order failed - {err}")
    return False


SESSION_PLAIN_ENGLISH = {
    "open": "US market is OPEN - checking often",
    "pre-market": "US market opens later today - looking in occasionally",
    "after-hours": "US market has closed for the day - looking in occasionally",
    "closed": "US market is shut overnight - looking in occasionally",
    "weekend": "Weekend, nothing is trading - just a slow pulse check",
}


def humanise(seconds):
    if seconds < 120:
        return f"{seconds} seconds"
    if seconds < 3600:
        mins = seconds / 60
        if mins == int(mins):
            return f"{int(mins)} minutes"
        return f"{mins:.1f} minutes"
    hours = seconds / 3600
    return f"{hours:.0f} hours" if hours != 1 else "1 hour"


if __name__ == "__main__":
    log.info(f"agent {AGENT_NAME} starting - model={LLM_MODEL}")
    RETRY_SECONDS = 30
    while True:
        interval = None
        session = None
        status = {}
        try:
            status = get_my_status()
            session = status.get("market_session", "closed")
            # The Controller decides the pace - it knows the session, whether this
            # agent is holding anything, and how much daily budget is left.
            interval = status.get("next_cycle_seconds")

            if status["status"] != "active":
                log.info(f"{AGENT_NAME} is {status['status']}, sleeping")
            elif not status.get("should_think", True):
                held = ", ".join(h["symbol"] for h in (status.get("holdings") or [])) or "nothing"
                log.info(
                    f"Not thinking this cycle - {status.get('idle_reason')}. "
                    f"Holding {held}. The controller still watches every position every "
                    f"minute and sells automatically if the trailing stop is hit, so "
                    f"nothing is unprotected. No AI call made."
                )
            elif status.get("budget_remaining", 1) <= 0:
                log.warning(
                    f"Daily AI budget used up ({status.get('calls_today')} calls today). "
                    f"Pausing until tomorrow - no trades will be made in the meantime."
                )
            else:
                run_cycle(status)
        except Exception as e:
            log.error(f"cycle failed: {e}")

        if interval is None:
            sleep_for = RETRY_SECONDS
            log.info(f"Couldn't reach the controller - trying again in {humanise(sleep_for)}.")
        else:
            sleep_for = interval
            note = SESSION_PLAIN_ENGLISH.get(session, session)
            holding = " (holding a position, so checking less often)" if status.get("holding_position") and session == "open" else ""
            used, remaining = status.get("calls_today", 0), status.get("budget_remaining", 0)
            log.info(f"{note}{holding}. Next check in {humanise(sleep_for)}. "
                     f"AI calls used today: {used} ({remaining} left).")
        time.sleep(sleep_for)
