# CLAUDE.md — trading desk project

Context for anyone (human or model) picking this up. Read this before changing
anything: several decisions here look arbitrary but were made deliberately, and
several bugs were expensive to find.

---

## What this is

A self-managing trading system. A population of AI agents each own a slice of
capital, decide what to buy, and multiply or die based on results.

The core idea: **capital that proves itself gets more capital; capital that
fails gets reclaimed.** Everything else serves that.

The owner is in **Brisbane, Australia** and is **new to trading**. Two things
follow from that, and they shape a lot of decisions:

- Timezone matters. US market hours are the middle of his night, which is why
  crypto became attractive — it trades while he is awake to watch it.
- Explanations must be in plain English. The agent prompt explicitly bans
  trading jargon. Do not "improve" that by making it more technical.

---

## Architecture

```
Agent pods (N)          stateless; ask the Controller, call Claude, propose
      |
      v
Controller (1 replica)  the ONLY writer. Holds all credentials.
      |                 Enforces risk. Spawns/culls agents. Runs exits.
      v
Postgres                the ledger. Single source of truth.
      ^
      |
Dashboard               read-only. No broker credentials at all.
```

### Why the Controller is a single replica

It is the single writer to both Postgres and the broker. Two replicas would
reintroduce double-spend races on the same real money. **Do not scale it.**

### Why agents are stateless

An agent holds nothing in memory that matters. Every cycle it asks the
Controller "what is my balance, what do I hold, what should I look at". If the
pod dies mid-cycle, a fresh one picks up from the ledger with nothing lost.

### Why agents cannot reach Postgres or Alpaca

NetworkPolicy blocks it at the network layer, not just by convention. Agents
have only an `ANTHROPIC_API_KEY` and can reach the Controller. If an agent pod
were compromised, it could not touch money or data directly.

---

## The decision flow

1. **Discovery** (Controller, every 15 min, stocks only) — Alpaca's screener
   returns market-wide gainers, losers, most-actives. Warrants/rights tickers
   and sub-$5 prices are filtered out. Results land in `market_scans`.
2. **Persistence filter** — only symbols appearing in ≥2 of the last 3 scans
   survive. Kills single-scan noise.
3. **Shortlist** — survivors ranked by 5-day momentum, top 5 go forward.
   *Crypto skips steps 1–2 entirely*. With `crypto_universe_mode: major`
   (the default) it ranks a fixed list of established coins in
   `controller/major_coins.py` (25 coins as of Dec 2026, all tradable — the
   10 Alpaca doesn't list were pruned, MATIC/MKR were swapped for their
   rebrands POL/SKY, RENDER was removed because its orders never filled) —
   this exists because Alpaca's movers screener returns whatever spiked
   hardest today, which is how PEPE and HYPE kept reaching the shortlist. Set
   it to anything else to fall back to the movers path.
   Before Claude ever sees the shortlist, more filters run in `/screen`
   itself: symbols another agent already holds are dropped (only while
   `enforce_diversification` is on - currently off), anything the spike
   guardrail would reject is dropped, symbols whose orders repeatedly never
   fill are dropped (`db.nonexecutable_symbols()`), and for momentum agents
   coins that are down over the window are dropped. All exist because a
   candidate that's guaranteed to be rejected downstream used to keep
   reaching Claude and burning a paid call for a rejection that was already
   knowable for free; see "Cost control" below.
   **Dip-style agents get a different shortlist entirely** (see "Agent styles"
   below): `major_coins.screen_dips()` instead of the momentum ranking, and the
   falling-coin filter is skipped for them.
4. **Judgement** — the agent sends the shortlist plus its own holdings to
   Claude, which returns buy/sell/hold with reasoning and a mandatory stop-loss.

### Agent styles (added Oct 2026)

Each agent has a `style` in its `strategy` JSONB (`db.agent_style()`,
default `momentum`). Three exist:
- **momentum** — buy established coins climbing steadily over
  `trend_window_days`. The original approach. Sits in cash through
  downtrends by design.
- **dip** — buy established coins at least `dip_min_drop_pct` (code default 5%;
  **live ConfigMap sets 3%**, the owner's call) below their
  7-day high that have bounced `dip_bounce_min_pct`–`dip_bounce_max_pct`
  (1–4%) off their 48-hour low. Selection rule is the pure
  `major_coins.rank_by_dip()`, shared with the backtester; live feeds it
  hourly bars (a true 48h), the backtester approximates with daily bars.

- **dip_anytime** — the owner's rule: at least `dip_min_drop_pct` below the
  7-day high and below the 48-hour high, **no wait for a bounce**
  (`rank_by_dip(..., require_bounce=False)`). More upside in sharp rebounds,
  worse when a fall keeps going.
  **Its prompt makes buying the default** (`agent.STANCE["dip_anytime"]`,
  owner's request 2 Dec 2026): the shared "size conservatively / holding is
  often correct / cash is always better" wording made it hold cycle after
  cycle with $477 idle, reasoning "near its low, the slide may not be over" -
  waiting for the very bounce this style skips. Now: use the full buy limit,
  hold only when every candidate shows a named red flag. First decision after
  the change bought LINK + AVAX. Other styles' prompts are byte-identical
  (`_DEFAULT_STANCE`). Every risk rail is unchanged.

Clean-data backtest of the live config (Dec 2026, brake on, fees): dip
−3.8% avg per 60 days (1 of 6 windows positive), dip_anytime −8.7% (0 of 6),
Bitcoin −4.6%. Neither has a demonstrated edge; numbers quoted before Nov
2026 were inflated by bad price data (see gotchas).

The style decides the shortlist (`/screen`), and the agent's system prompt:
`agent.build_playbook(style)` swaps in a style-specific role / good-setup /
red-flags section and stop-loss guidance; everything else (sizing, plain
English, output format) is shared. The momentum playbook is byte-identical to
the pre-styles one. Every safety rail (risk layer, exits, regime brake,
take-profit, give-back guard) is identical for both. Heartbeat reports
`style`; Telegram labels agents "(buys climbers)" / "(buys dips)". Only
momentum agents write the dashboard's `shortlist_cache` (one cache table, so
two styles would make it flip). Pool-spawned agents get no style → momentum.

Current assignment: **agent-001 dip_anytime, agent-002 dip** - set at
bootstrap from `initial_agent_styles` in the ConfigMap, so a fresh account
keeps the matchup. agent-001 started as momentum and was moved because its
money sat idle through the downtrend. The live competition between the two is
the only way to see whether Claude's judgement adds anything on top of a
rule - the backtester can't measure that.

### Daily competition (added Dec 2026, owner's design)

Agents compete to grow their **own** money the most each day. All scoring is
Python on the ledger - no model calls.
- **Scoring:** `score_competition()` runs inside the nightly `daily_summary()`
  cron (`crypto_active_end_hour`, 10pm Brisbane). Each agent's total value
  (cash + holdings at `last_price`) vs its `competition_baseline` → % for the
  round, stored in `competition_days`; best % is crowned (`won`), then every
  baseline resets to the current value. A missed night (host off) just makes
  that round longer - the Telegram message says so. Baselines for new agents
  are seeded at Controller startup. Pool topups/spawns moving capital
  mid-round would distort the % - rare, not corrected for.
- **King's prize:** buying room plus bragging rights, no money moves between
  agents. `agent_position_pct()` gives the king
  `competition_king_position_pct` (0.40) and everyone else
  `competition_challenger_position_pct` (0.25) as `max_position_pct` (before
  the regime multiplier); before the first crown everyone gets the normal
  `max_position_pct`. **Streak bonus:** each further consecutive win adds
  `competition_king_streak_bonus_pct` (0.02) to the king's cap - 40%, 42%,
  44%... capped at `max_single_coin_pct` (50%, reached after 6 in a row), since
  a bigger single buy would break the per-coin limit anyway. Losing a round
  drops it straight to the challenger rate. Crown (👑) shown in Telegram labels; nightly scoreboard
  via `telegram_client.notify_competition()`.
- **The agents know the score:** heartbeat returns `competition` (king, each
  agent's % today, goal); `agent._competition_text()` adds it to every Claude
  prompt, including the owner's +`competition_goal_pct` (2%) a day goal with
  "every safety rule still applies... a steady gain beats a gamble". 2%/day is
  not a realistic rate (≈1,400x a year compounded; nothing backtested comes
  near) - it is the owner's stretch goal, kept in the prompt at his request.
- **Selling to move on:** prompt now says banking a gain and moving the money
  to a better pick is a smart move ("$5 banked counts as much as $50"), with
  the ~0.5% fee per swap as the brake on churn. `cycle_holding_seconds` cut
  3600 → 900, and `agent._fingerprint()` now includes held coins (2% price
  buckets), so an agent re-asks Claude when something it owns moves, not
  only when the shortlist changes.
- **Per-coin cap:** `max_single_coin_pct` (0.50) in `risk.validate_proposal()`
  - total held in one coin may not exceed half the agent's capital; buys are
  trimmed to fit or refused. Added because `max_position_pct` caps each order,
  not the total, and agent-001 had built 85% of its money into BCH.

### Stocks fallback and cash parking (added 7 Dec 2026, owner's design)

Crypto is the priority; shares fill in while crypto is bad.
- **Switching:** `app.active_asset_class()` - a crypto agent *buys* US shares
  while the latest crypto brake reading is a genuine `risk-off` (a failed
  read keeps it on crypto), and switches back the moment it lifts. Its home
  class in `strategy` never changes. Shares already held are **kept** after
  switching back (owner's choice) until their exits or Claude sell them.
- **Everything about a holding goes by its symbol, not the agent:**
  `app.symbol_asset_class()` ("/" = crypto). Fills, fees, exits, `/status`.
- **Universe:** `safe_universe.SP100` (~100 biggest US companies; BK isn't on
  Alpaca), not the movers list. Dip styles use `safe_universe.screen_dips()`:
  the same pure `rank_by_dip()` fed from daily **closes** (week high = last 6
  closes, "48h" = last 3). Agent prompts swap coin -> share wording via
  `agent._for_shares()` (crypto prompts byte-identical, cache kept) plus a
  note that crypto is paused and shares only trade in US hours.
- **Obeys the stock brake** (owner's call): the stock regime is scored hourly
  whenever the fallback is on (`regime_asset_classes()`). Shares get the same
  exits as coins ($10 take-profit, give-back guard, trailing stop) but are
  only judged while the US market is open; no fee. Fractional shares
  (all S&P 100 names are fractionable). `/propose` refuses share orders
  outside US hours and buys in the non-active market.
- **Cash parking** (`manage_parked_cash()`, every 5 min, US hours only):
  while **both** brakes read risk-off, each agent's spare cash (≥ $50, 99.5%
  of it) buys `park_symbol` (**BOXX**); when either reads neutral/risk-on it is
  sold. Never sold the same New York day it was bought (day trade). BOXX, not
  SGOV: Alpaca paper never credits dividends, and SGOV pays its interest as
  dividends; BOXX grows in price. No stop/target on it; hidden from the
  agents' holdings; `/propose` refuses it. Telegram: "parked"/"unparked".
  Catch: if crypto lifts while the US market is shut, parked cash only frees
  at the next US open (12:30am Brisbane).
- **PDT:** `db.stock_day_trade_count()` (same-stock buy+sell on one NY day,
  account-wide) replaced `account_day_trade_count()` for this check - the old
  one counted every filled trade, crypto included, so it was always ≥3 and
  would have blocked every share buy. Alpaca's `daytrade_count` is None on
  paper. Exits aren't PDT-checked; a rejected same-day stock exit retries.
- The 6-hourly brake update shows the stock brake and what it means.

5. **Risk layer** (`controller/risk.py`) — deterministic vetoes. Claude
   proposes; this decides. **Never put an LLM call in this file.**
6. **Execution** — Controller submits to Alpaca. Only the Controller ever does.

### Risk checks, in order

| Check | Rule |
| --- | --- |
| Stop-loss | Mandatory on every buy, and between `min_stop_loss_pct`–`max_stop_loss_pct` (1–25%). The range check exists because Claude once sent 0.07 (7% written as a fraction) - a trailing stop that sells on the next tick. |
| Diversification | If another agent holds this symbol, blocked. One agent per name. **Off since late Oct 2026** (`enforce_diversification: false` in the ConfigMap, owner's call) so differently-styled agents each pick freely — both agents can now hold the same coin, which doubles exposure to it. |
| Dip-buy guardrail (crypto) | Won't buy something already up more than `crypto_max_24h_runup_pct` (10%) in 24h without at least `crypto_min_pullback_from_high_pct` pullback from that high. **Both conditions together** (`risk.spiked_without_pullback()`, shared with the `/screen` pre-filter) — the two used to be checked independently, which blocked every coin within 1% of its daily high, i.e. every steady climber. Enforced here as the real backstop; also pre-filtered out of the shortlist in `/screen` so it doesn't cost a call to find out. |
| Position size | Each buy at most `max_position_pct` (**0.40** since late Oct 2026, was 0.25) of the agent's total capital, capped at its cash, scaled by the market regime multiplier (neutral halves it). It caps each *order*, not the total per coin: agents can add to a position, and the prompt now says adding to a pick that's working is fine. |
| Per-coin cap | Total held in one coin ≤ `max_single_coin_pct` (50%) of the agent's capital; buys trimmed to fit or refused. |
| Stop-out cool-down | A coin this agent's trailing stop / stop-loss sold in the last `stop_out_cooldown_hours` (24) can't be bought back - unless the market brake has come good since, which clears every cool-down. Also dropped from its `/screen` shortlist so it costs no call. |
| Committed cash | Several buys may be in flight at once; unfilled buys' `trades.est_cost` is subtracted from the balance before sizing (`db.agent_pending_buy_value`). Replaced a blunt one-order-in-flight rule. |
| Whole shares | Stocks round **down** to whole shares; crypto allows fractions |
| Daily loss | Agent halts for the day past `max_daily_loss_pct` |
| PDT | Account-wide day-trade limit. **Skipped for crypto** (no PDT rule) |
| Cost-vs-profit (live only) | See "Cost control" below — a live account whose trailing 7-day Claude spend exceeds its trailing 7-day realised profit gets new positions blocked outright until that turns around. Inert on paper by design. |

### Capital scaling (the backbone — do not redesign)

- Agent starts at `min_capital`.
- Balance crosses `max_capital` → Controller spawns a sibling seeded at
  `min_capital`, debited from the parent. Parent keeps running with the rest.
- Balance drops below `min_capital * cull_floor_fraction` → agent culled,
  remaining balance returns to `unallocated_pool`.
- Injected capital only goes to agents with a positive rolling P&L trend.

`max_capital` is **per agent, not per account**, and it's stored on each
agent's row (`agents.max_capital`) - changing the ConfigMap only affects
agents created afterwards; existing ones need an `UPDATE agents`. The check
is on **cash**, not total value, so an agent that sells everything can cross
it without having grown. **Raised 500 → 800 on 4 Dec 2026** for exactly that:
bootstrap gave each agent $606, and when agent-002 went to cash ($579) it
tried to split despite being ~$27 down. That also exposed a Decimal - float
crash in `db.spawn_sibling_transaction()` (rolled back, so no money moved,
but it failed every minute for 13 hours) - fixed; the split had never once
run successfully before.

### Exits (crypto): take-profit, give-back guard, trailing stop

All three live in `risk.py` as pure functions (`take_profit_price()`,
`compute_stop()`), called by `enforce_exits()` every 60s, by the `/status`
snapshot, and by the backtester - one definition, so the three can't drift.

**All three judge crypto on real money** (since 1 Dec 2026):
`app._crypto_exit_price()` prices each coin at the live **bid** minus the
0.25% selling fee (`risk.sellable_price()`), against an entry price that
already includes the buying fee (`fill_effect()`). That value is also stored
as `positions.last_price` and the high-water mark, so `/status`, the daily
summary, competition scoring and the agents' prompts all show what a sale
would really return. Before this, exits used Alpaca's position price (the
last trade - ~1% above the bid on LTC, and can sit unchanged for minutes)
with no selling fee, so a "$10 take-profit" banked about $7-9. A missing
bid, or one >5% below the screen price, falls back to screen price minus
the fee. The backtester mirrors it (exits on price × (1 − cost), entry
cost-inclusive); on clean data it moved the 6-window averages ~+0.5%.

Whichever fires first:

1. **Take-profit** - sell once unrealised profit reaches
   `crypto_take_profit_usd` (**$10**). Dollar-denominated because the owner
   thinks in dollars. Clean-data backtest (Nov 2026): smaller targets are
   *worse* - $3/$5 win ~60% of trades but average ~$1.70-3.60 after fees
   against ~$10 average losses. A fixed target also caps big winners.
2. **Give-back guard** - once a position's **peak** profit
   (`(hwm - entry) * qty`) has crossed `crypto_profit_lock_trigger_usd` ($5),
   the sell floor rises so it keeps at least `crypto_profit_keep_pct` (50%)
   of that peak. Measured against the *profit*, not the position: the
   original version tightened the price trail to 4%, which on an $89
   position allowed $3.50 of give-back - more than a $1.78 gain. Reason
   prefix `"profit lock:"`. It only ever raises the floor.
3. **Trailing stop** - `stop_loss_pct` below the highest price since entry
   (`positions.high_water_mark`). Claude sets the % on every buy (median
   7.5%, must be 1-25%); `crypto_stop_loss_pct` (12%) is only the fallback.

`crypto_take_profit_pct` (a % target) is dead config - only read when
`trailing_stop_enabled` is off, which it isn't.

**Known flaws, not yet fixed:** (a) adding to a position keeps the old peak,
so peak profit = (old peak − new blended entry) × *all* coins, including ones
bought after the peak - inflates the "gain" the guard protects; (b) once, on
26 Oct 2026, the guard sold agent-001's FIL "protecting a $6.52 gain" FIL
never reached while held (max $0.9314 vs implied peak ~$0.954); the peak
matched agent-002's earlier peak in the same coin and the source wasn't
found. Low dollar impact so far.

### Position quantity is reconciled against the broker before every exit check

`enforce_exits()` compares each ledger position's qty against what Alpaca
actually holds (`alpaca_client.broker_position_qtys()`) before running any
stop-loss logic, via `_reconcile_position_qty()`. Two cases:
- **Gone entirely** (closed outside the Controller — the owner sold manually
  from the Alpaca dashboard) → credited to the agent at today's price (not
  the actual external fill price, which isn't recorded) and cleared from the
  ledger, with a Telegram notification explaining what happened.
- **Partially short** (rounding drift) → the ledger qty is trued down to
  what's actually there. This used to fire on almost every buy - it was
  Alpaca's 0.25% fee taken in coins - until `fill_effect()` started booking
  the coins actually received.
- **Several gone at once** is reconciled too (it used to be refused as "must
  be a bad broker read", which blocked eight genuine sales for days and let
  the ledger drift $964). The real protection is upstream:
  `broker_position_qtys()` returns `None` on a failed read, so a failed read
  can't look like a flat account. A multi-close logs a loud warning.

Without this, a manually-sold position leaves `enforce_exits()` trying to
sell a quantity that doesn't exist, forever, failing with "insufficient
balance" every single pass until someone notices and fixes it by hand — which
is exactly what was happening before this existed. This only ever adjusts the
ledger; it never places an order at the broker itself.

### Exits are deterministic, not AI

`enforce_exits()` runs every 60s in the Controller. It prices every open
position and sells on stop-loss or take-profit. This deliberately does **not**
involve Claude — a stop-loss that depends on an API call succeeding is not a
stop-loss. Claude can still choose to sell earlier for its own reasons.

**But it only runs while the host is on.** Nothing is held at the broker. The
host was off for 28 days (26 Oct - 23 Nov 2026) and again for ~4 days in late
Nov; positions with 5.5-11% stops were sold 27-50% down on restart. Fix before
real money: broker-held stop orders (Alpaca supports stop-limit for crypto)
and/or an always-on host.

---

## Market regime filter

`controller/market_regime.py` scores the broad market 0-100 every hour and
scales how much agents may deploy. Pure arithmetic on bars already fetched —
no model calls, no extra API keys, no external services.

Four components, 25 points each:
1. Anchor (BTC/USD for crypto, SPY for stocks) vs its 200-day average
2. Anchor vs its 50-day average
3. Breadth — how many coins/stocks in the universe are above their own 50-day
   average. An anchor holding up while everything else falls is a narrow,
   fragile market, and the anchor alone cannot show that.
4. 20-day direction of the anchor

The scoring of "above vs below an average" is deliberately asymmetric: below a
**rising** average scores 8 (a pullback in an uptrend), above a **falling** one
scores 12 (a bounce in a downtrend). The second is the more dangerous place to
be buying, so it is not rewarded as if it were strength.

| Score | Regime | Effect |
| --- | --- | --- |
| 70-100 | risk-on | full position sizes |
| 40-69 | neutral | half position sizes |
| 0-39 | risk-off | no new positions |

Risk-off blocks **new entries only**. Existing holdings are untouched and their
stop-losses keep running — the filter can never force a sale, and a missing or
failed regime reading yields a multiplier of 1.0 rather than silently halting
everything. Failing open is correct here: the brake exists to reduce exposure
in bad conditions, not to stop trading whenever a data fetch hiccups.

Thresholds live in the ConfigMap (`regime_risk_on_threshold`,
`regime_risk_off_threshold`, `regime_neutral_multiplier`) and the whole thing
switches off with `regime_filter_enabled: false`. No override mechanism by
design — a brake you can disable whenever it is inconvenient is not a brake.

**Backtested on clean data (30 Nov 2026):** for the dip strategies it cuts
losses roughly by two-thirds (dip_anytime −8.7% on vs −26.0% off per 60 days;
dip −3.8% vs −17.2%; on beat off in 11 of 12 window/strategy pairs). It does
not make either strategy profitable. **Back on since 3 Dec 2026** (it was
off 30 Nov - 3 Dec) - see "Current state". While it's off, Telegram omits
the "market mood" line.

## Cost control

Claude API calls cost money, so pacing is deliberate. The Controller decides
the interval and hands it to the agent on each heartbeat — agents do not
compute their own pacing.

**Stocks** follow the US session: 90s when open, 10 min otherwise, 1 hour on
weekends.
**Crypto** has no session and, as of this pass, **no owner-waking-hours gating
either** — it thinks on the same cadence around the clock
(`cycle_crypto_active_seconds`, 2 min, whether hunting). The original design
paced crypto to the owner's waking hours specifically so trading happened
while he could watch it; that reasoning got weaker once Telegram notifications
(see below) made "watching it happen" available regardless of when a trade
actually fires, and the owner explicitly chose 24/7-same-cadence over keeping
the quiet-hours gate. `crypto_timezone` and `crypto_active_end_hour` still
exist in config, but now only to time the once-daily Telegram summary — not
to decide whether to think. This raised real per-day Claude spend
meaningfully; see the cost-vs-profit breaker below, which now guards the
other side of that trade-off.

**Hunting vs holding is the core pacing split.** An agent with deployable cash
is hunting and looks every `cycle_hunting_seconds` (stocks 90s) /
`cycle_crypto_active_seconds` (crypto 2 min) — a good entry is time-sensitive
and missing it costs more than the call. An agent without cash to deploy
looks every `cycle_holding_seconds` (**15 min** since Dec 2026, was 1h) so it
can sell a good gain and move the money on (competition); it still only
*calls Claude* when `_worth_asking()` sees a change. An agent that can't buy
(brake, cost breaker, no cash) **and holds nothing** doesn't think at all -
it used to ask Claude hourly, Claude chose a buy, the brake rejected it.
**While the brake reads risk-off, no agent thinks at all, holdings or not**
(`pause_ai_while_brake_on`, default true, owner's call 5 Dec 2026): selling is
covered without the AI by `enforce_exits()`, so the only thing given up is
Claude choosing to sell early. Agents keep heartbeating (free) every
`cycle_holding_seconds` and resume normal pacing within one interval of the
brake lifting. Before this, an agent holding coins through risk-off still
asked every 15 min (~3-4 calls/hour), and Claude sometimes proposed buys the
brake then rejected.
Market shut (stocks only now) = zero calls.

**Before a hunting cycle even calls Claude, `agent.py`'s `_worth_asking()`
decides in plain Python whether it's worth paying for.** It asks again only
if: a held position just crossed a profit/loss threshold worth a judgement
call, the fingerprint has genuinely moved (price buckets shifted by more than
`SKIP_THRESHOLD_PCT`, 2% - covering the shortlist **and the coins it holds**,
so a held coin moving 2% is a reason to look again), or the **previous cycle actually
executed a trade**. That last condition used to read "the previous cycle
*proposed* a trade" — which meant a rejected proposal looked identical to an
executed one and forced a guaranteed re-ask next cycle. If Claude kept
proposing the same candidate (which it did — a fast-climbing coin stays the
#1 momentum pick), that's an unbounded loop: propose, get rejected by a
deterministic rule that isn't going to change in 2 minutes, forced re-ask,
repeat. One incident burned roughly 150 of a day's ~230 calls on the exact
same rejected proposal for one coin, for nearly 4 hours straight, before being
caught. Fixed by only counting an **executed** trade as "something changed" —
a rejected or failed proposal now falls back to normal fingerprint-based
gating like anything else. If `_worth_asking()` looks like it isn't
suppressing much, check for this pattern again before assuming the pre-filter
itself is broken.

**Agents only think when a decision is possible.** `market_hours.should_think()`
returns False when the stock market is shut, or when the agent is fully
invested (any asset class). Both cases would be paying the model to tell you
something the database already knows.

**The biggest cost lever is `can_act`.** A fully invested agent has no decision
to make — exits are enforced deterministically without any model call — so the
Controller tells it to stop thinking until it has `min_cash_to_act` deployable
again. Do not remove it. `can_act` is also now false when the market regime is
risk-off, or (live only) when the cost-vs-profit breaker below is tripped.

`daily_call_budget` caps total calls/day across all agents. It was originally
a Gemini free-tier limit; now it is a **cost circuit breaker**. Keep it — a
crash-looping agent could otherwise run up a real bill overnight.

### Cost-vs-profit circuit breaker (live accounts only)

Nothing tied actual Claude spend to actual trading performance until this
existed — `daily_call_budget` is a call-count ceiling, not a dollar-vs-profit
comparison, and `weekly_cost_target_aud` was declared in config but never
wired to anything. `reconcile()` now computes, once per 60s pass:
trailing-7-day **realised** profit only (`db.realised_pnl_since()` — not
unrealised gains on open positions, which could still evaporate) against
trailing-7-day actual cost (`db.actual_cost_since()` — real billed USD from
`api_costs` when available, else the same token estimate the dashboard uses).

- **Paper never trips this.** Testing at a net cost while tuning the balance
  is explicitly fine — the owner said so directly. Gated on
  `not alpaca_client.PAPER`.
- **Needs at least one closed trade in the window before it evaluates at all.**
  Without this, day one of going live has $0 realised profit against any
  nonzero cost, which would trip the breaker before the very first live trade
  ever got a chance to close — permanently deadlocking the system before it
  could trade at all.
- When tripped, **only new positions are blocked** — same shape as the regime
  brake. Nothing is sold, nothing already held is touched, stop-losses keep
  running. Enforced in **two** places, matching the regime brake's own
  pattern: `heartbeat()`'s `can_act` (slows how often the agent is asked) AND
  a hard reject inside `/propose` itself (`_cost_breaker["tripped"]`) —
  `can_act` alone only changes cadence, it does not stop a buy that reaches
  `/propose` anyway during a slower holding-mode check-in. Skipping the
  second one would make this a rate limiter, not the guarantee it's for.
- Telegram alert on the transition in either direction (tripped / cleared),
  not spammed every pass — state tracked in the module-level `_cost_breaker`
  dict, recomputed fresh on every Controller restart (a safe default, not a
  risky one, since a restart mid-trip just re-evaluates from real data on the
  next reconcile pass rather than trusting stale in-memory state).

---

## Cost tracking

`controller/anthropic_admin.py` pulls **real billed spend** from Anthropic's
Usage & Cost Admin API every 6 hours, stored in `api_costs`. This needs an
`ANTHROPIC_ADMIN_KEY` (an `sk-ant-admin...` key, different from the inference
key) and an **organisation** — the Admin API does not exist for individual
accounts. Without the key everything falls back to a token-based estimate,
clearly labelled as such on the dashboard.

Anthropic bills in USD. The AUD figure uses a USD→AUD rate fetched daily from
Frankfurter (free, keyless, ECB-backed), stored in `fx_rates`, falling back to
`usd_aud_fallback_rate` if unreachable. The dashboard marks a fallback rate so a
stale number is never mistaken for a live one.

## Telegram notifications

`controller/telegram_client.py` — plain-English push notifications, added so
the owner doesn't have to keep checking the Alpaca dashboard. Needs
`TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` (both optional secret keys); if
either is missing, every function in the module is a silent no-op — a bad
token must never be able to break a trade or crash the Controller.

- **Kept short (owner's request, Dec 2026):** every message is the key facts
  only - a buy is "agent-001 bought BCH: $96.70 / auto-sells if it drops to
  $X"; a sell is "+$/−$ (%)" plus "got $ · held N hours · cause". Claude's
  reasoning is no longer appended (it's in the agent logs and `decisions`).
  The market-brake "mood" line is omitted while `regime_filter_enabled` is
  off, since its "not buying anything new" note would be false.
- **Fill notifications** — wired into all three places money actually moves
  (`/propose`, `sync_orders()`, `enforce_exits()`), including the automatic
  position-reconciliation close described above. Buys: cost, buy price, the
  stop's starting price and %. Sells: $/% gain-or-loss, proceeds, time held,
  and for automatic exits a few-word cause from `_SHORT_CAUSE` (a categorical
  match on the reason prefix, not a re-derivation of the numbers — so the
  message can't say something different from what actually happened).
- **Market brake update** (owner's request, 5 Dec 2026) - `brake_update()`
  every `brake_update_every_hours` (6; 0 = off) at fixed Brisbane times
  (midnight, 6am, noon, 6pm): score vs the 40 needed, change since the last
  update, the four checks in plain numbers (`market_regime` now stores
  `_200d_pct`, `_50d_pct`, `_breadth_above`, `_momentum_pct` etc. as unscored
  `_` keys), and each agent's cash/coins. Reads the stored hourly reading - no
  new fetches. `misfire_grace_time=3600` so a computer that slept through the
  send time still gets it on wake. Skipped while the brake is switched off.
  Also shows a **top-3 shadow check** (owner's idea, 5 Dec 2026): BTC, ETH,
  XRP each "good" above its own 50-day average; 3/3 full, 2/3 half, 0-1 no
  buying. Display only - stored as `_top3` in `market_regime.components`,
  never scored. Backtest (six 60-day windows): average better than the BTC
  anchor (dip -3.3% vs -3.9%, dip_anytime -3.7% vs -7.7%, worst drop ~-14%
  vs ~-24%) but the gain is almost all the Oct-Nov 2026 crash window; same
  or worse in 4 of the other 5. Watch it live before switching.
- **Daily summary** — a cron job (`daily_summary()`) timed to
  `crypto_active_end_hour`/`crypto_timezone`, framed around the last 24 hours:
  one-line total + 24h change, buys/sells with realised P&L, one line per
  agent with its coins' %. Preceded by the competition scoreboard
  (`score_competition()` runs first in the same job).
- **`/status` on demand** — the Controller long-polls `getUpdates` every ~25s
  (each call itself long-polls Telegram for up to 8s, so this isn't
  hammering the API) and replies only to the one configured `chat_id` — a
  message from anyone else is silently ignored, so even a leaked bot username
  can't be used to query trading status. Deliberately a **different** frame
  than the daily summary, not a copy of it: performance **since this run
  started** (`db.equity_total_at_earliest()`, the earliest equity snapshot per
  agent — a ledger reset zeroes this cleanly since it truncates
  `equity_snapshots` too) rather than a rolling 24h window. A `<pre>` table
  per agent (Telegram's HTML has no real table; monospace is the only way
  columns line up) with each coin's profit so far and how much more it needs
  to hit the $10 take-profit (`risk.take_profit_price()`), `*` where the
  give-back guard has engaged, 👑 next to the king.
  On a genuinely first-ever startup (no persisted offset in `telegram_state`),
  any backlog of messages sent before the bot existed is drained and
  discarded, not replied to. On every subsequent restart, the polling offset
  resumes from `db.get_telegram_offset()`/`set_telegram_offset()` instead of
  resetting - see the gotcha below, this used to silently eat a `/status`
  sent around any ordinary redeploy, not just a real first start.
- All outbound text goes through `html.escape()` before insertion — Claude's
  own reasoning is free-form enough that a stray `<` or `&` would otherwise
  break the HTML formatting Telegram expects, or get the whole message
  silently rejected.
- Every message notes paper vs live (`IS_PAPER`, mirrors `alpaca_client.PAPER`)
  so a notification can never misleadingly claim "not real money" once live.

## Database

| Table | Holds |
| --- | --- |
| `agents` | name, status, balance, min/max capital, parent, `strategy` JSONB (contains `asset_class`) |
| `trades` | every proposal incl. rejected ones, with reasoning and fill price |
| `positions` | current holdings per agent/symbol, plus `last_price`/`high_water_mark` for the dashboard and trailing stop |
| `decisions` | every decision incl. holds — this is what the UI reads |
| `capital_events` | every dollar moved between agents/pool, incl. `pool_topup`, `external_close_reconciled`, `reconciliation_credit` event types added for the fixes below |
| `unallocated_pool` | single row, uncommitted cash |
| `api_usage` | tokens per call, for burn tracking |
| `equity_snapshots` | per-agent value over time, for the detail page chart and for `/status`'s "since this run started" baseline |
| `market_scans` | discovery results (stocks only) |
| `shortlist_cache` | latest computed shortlist, so the dashboard can read it without triggering its own broker calls |
| `api_costs` | real billed USD per day from the Admin API |
| `fx_rates` | USD→AUD rate, with a flag for whether it is live or fallback |
| `market_regime` | hourly regime score, label and component breakdown |
| `competition_baseline` | each agent's value at the start of the current competition round |
| `competition_days` | every finished round: start/end value, %, `won` |
| `telegram_state` | last handled Telegram update id (survives restarts) |

`trades.est_cost` (expected cost at proposal time) is what makes concurrent
buys safe. Prices and quantities are `NUMERIC(28,12)` (see gotchas).

Tables are created/migrated at Controller startup via `ensure_*_table()`
functions using `CREATE TABLE IF NOT EXISTS` / `ADD COLUMN IF NOT EXISTS`.
Add new columns that way, not with a migration tool.

---

## Hard-won gotchas

These cost hours. Do not rediscover them.

**Alpaca's daily bars contain fake highs, and they made every early backtest
look profitable.** YFI's daily highs ran 27-49% above its close day after day
(normal closes and lows) - bad prints on a thin coin, not trading. Any exit
that sells "at the high" (take-profit, the give-back guard) booked profit at
prices that never traded: ~$250 of one 60-day window's $247 profit was YFI
fiction. `backtester/data.fetch_daily_clean()` now rebuilds daily bars from
HOURLY bars (high = highest hourly close, low = lowest hourly low) and
`sweep.py` / `run.py` use it. **Every backtest number recorded before Nov 2026
was inflated by this.** On clean data (Nov 2026, six 60-day windows, fees,
40% sizing, 3% dip): the live setup ($10 take-profit) averaged −8.2%
(dip_anytime, 0/6 windows positive) and −3.6% (dip, 1/6); smaller take-profits
were worse still ($3: −13.6% / −9.4%, 0/6); "no target, keep 70% once up $3"
averaged positive only because one rebound window (+52% / +75%) carried it -
2/6 windows positive. Bitcoin itself: −4.3%. No tested rule has a reliable edge.

**Live hourly bars have the same fake prints - use closes, not highs/lows.**
`screen_dips()` built week/48h highs and lows from hourly bar highs/lows. On
2 Dec 2026 that made 10 of 25 coins look 11-38% below their week high when
they were 2-6% down (CRV "-38.5%" while trading in a 7% band). The
deepest-first shortlist was mostly fakes, Claude correctly called them
"something has gone wrong", and agent-001 held 116 times in 12h with $477
idle. Both `screen_dips()` and `get_crypto_24h_stats()` (spike guardrail) now
use hourly closes. If agents hold for "odd data" reasons, compare the
shortlist's `from_week_high_change_pct` against `daily_prices_last_week`.

**The stop-losses only exist while the computer is on.** Every exit lives in
the Controller's 60-second loop - nothing is held at the broker. The host was
off for 28 days (26 Oct - 23 Nov 2026) while the market fell ~23%; positions
with 5.5-11% stops were held unprotected and sold on restart at 27-50% below
their peaks: −$274 actual vs roughly −$60 to −$100 had the stops run. Before
real money: either broker-held stop orders (Alpaca supports stop-limit for
crypto) or an always-on host.

**The paper account charges Alpaca's 0.25% crypto fee - it just never says
so.** `accrued_fees` stays 0 on paper, which for weeks was read as "paper is
free". It isn't: on a buy Alpaca delivers 0.25% fewer coins (pay for 66.807
FIL, hold 66.640); on a sell it takes 0.25% of the USD proceeds. The fees show
up only as `CFEE` account activities ("Coin Pair Transaction Fee"). Every
"ledger qty > broker qty, truing down" log line was this fee. The ledger used
to book gross figures, over-crediting cash on every sale; `app.fill_effect()`
now books buys at coins received (entry price = cash spent / coins held) and
sells net of the fee, so cash, holdings and realised P&L all include it. Paper
results are therefore already realistic about fees and spread.

**Prices were stored to 4 decimal places.** `positions` / `trades` used
`NUMERIC(14,4)`; SHIB at $0.0000105 would have stored an entry price of 0,
and `enforce_exits()` skips positions with a zero entry - no stop, no
take-profit. Widened to `NUMERIC(28,12)` by `db.ensure_numeric_precision()`
at startup, before any sub-cent coin was ever bought.

**"The agents aren't buying" has had three different causes, none of them the
agents.** In order: a stuck order holding the one-order-in-flight slot; a
ledger that thought $964 was still invested when it was really idle cash; and
a falling market where every one of 25 coins was down over 5 days, so the
momentum playbook correctly held — 398 times in 22 hours, every call paid for.
Check in this order before touching prompts or the shortlist: pending orders
(`db.agent_pending_buy_value`), ledger vs broker positions, then the actual
`decisions` reasoning and the shortlist's `_change_pct` values. The momentum
ranking always returns a "top N" even when all N are falling; the
`crypto_require_positive_trend` pre-filter now drops those so the agent
doesn't pay to be told no. A momentum strategy sitting in cash through a
downtrend is the strategy working, not failing.

**A helper that returned `{}` on failure invented ~$900 of cash that did not
exist.** `broker_position_qtys()` caught any API error and returned an empty
dict. `_reconcile_position_qty()` correctly treats a symbol's *absence* from
that dict as "the broker holds none of it — closed externally, credit the
agent and clear the row", because a fully-closed position is exactly why a
symbol wouldn't be a key. Those two reasonable behaviours combine into a
catastrophe: one failed broker read makes **every** open position look
simultaneously closed, crediting each agent the full market value of
positions the broker is still holding, and deleting the ledger's record of
them. It fired twice in one day (3 positions written off in one minute, then
5 in the next occurrence) and stayed invisible because the credit is
value-neutral *at that instant* — total drift barely moved, so nothing looked
wrong. It only surfaced when the owner noticed his buying power ($453) was
far below what the ledger claimed the agents held ($700).
The fix: `broker_position_qtys()` returns **None**, never `{}`, when the read
fails. A second guard - refusing to reconcile if more than one position
vanished in a pass - was added too, then **removed** a month later: the owner
sold eight positions in batches and the guard refused to believe any of them,
every pass, for days, while the ledger drifted $964. A guard that can never be
satisfied isn't safe, it's stuck. General principle for this codebase: a failure mode that is
indistinguishable from a legitimate state is worse than an exception. Fail
open only where open is genuinely safe (the regime filter's 1.0 multiplier);
never where "no data" and "nothing there" mean opposite things about money.

**"Quoted by Alpaca" is not "executable on Alpaca", and one unfillable order
strands an entire agent's cash indefinitely.** RENDER/USD passed every check
the code could make before being added to `major_coins.py`: present in
`list_crypto_symbols()`, 216 days of historical daily bars, a live quoted
bid/ask spread of 0.446%. It still never executed — a market order sat in
`new` for ~50 minutes with zero fill while every other symbol in the universe
filled 100% of the time. Because `/propose` then allowed only one order in
flight per agent (since replaced by committed-cash tracking, which keeps the
same no-double-spend guarantee), that one stuck order silently blocked *every* subsequent buy from
agent-002, stranding ~$500 of its cash while Claude re-decided to buy the same
coin seven times in 45 minutes and got jammed each time. It presented as
"the agents aren't deploying their capital", not as an order bug.
`sync_orders()` now cancels any order still unresolved after
`order_stale_timeout_seconds` (300) and marks it failed, because a crypto
market order fills in seconds or not at all. Two lessons: tradability can only
truly be confirmed by an order that actually fills, so the timeout — not a
curated list — is the real defence; and when capital looks idle, check
`db.agent_pending_buys()` before assuming it's an allocation or sizing bug.

**Every code redeploy looked exactly like the bot's first-ever start to the
Telegram poller, silently eating a `/status` sent around it.**
`telegram_client._last_update_id` lived only in memory, reset to `None` on
every pod restart - indistinguishable from a genuinely new bot. `get_updates()`
deliberately drains and discards any backlog on that first call so it never
replies to messages sent before the pod existed, which is correct for a real
first start but wrong for an ordinary redeploy: during active development
(several restarts an hour) it meant `/status` looked "stuck" any time it was
sent in the narrow window around a restart - not broken, just eaten by design
for the wrong reason. Fixed by persisting the offset to Postgres
(`telegram_state`, `db.get_telegram_offset()`/`set_telegram_offset()`) and
loading it at startup before the poller's first call - only a table with no
saved row (an actual first-ever start) still drains silently now.

**ConfigMap volume sync lags ~60s.** Applying a ConfigMap does not immediately
change what the pod reads. Always verify with
`kubectl -n trading exec deploy/controller -- cat /etc/trading-config/config.yaml`
before concluding a change did not work. Restarting the pod *before* the sync
completes makes it read the old values.

**The dashboard port drifts.** The app's `app.run(port=...)`, the Dockerfile
`EXPOSE`, and the k8s Service must all agree (currently **8095**). This broke
repeatedly because older copies of `dashboard.py` had 8090. Symptom:
port-forward connects then errors with "connection refused" *inside* the pod.

**Alpaca paper account reset invalidates the API keys.** There is no API to
reset a paper account — dashboard only. After a reset, patch the secret with
new keys or everything 401s. `reset-cluster.sh` handles the aftermath
(rewritten Dec 2026): prompts for the keys with hidden input, verifies them
against Alpaca and checks the new cash covers `min_capital × initial_pod_count`
before touching anything, stops controller + agents, patches the secret,
truncates the account-specific tables via `psql` in `postgres-0` (keeps Claude
spend history, regime/FX history and the Telegram offset), then starts the
controller so `bootstrap()` re-creates agents with `initial_agent_styles`. It
deliberately never touches the ConfigMap - the old version overwrote it with a
stale copy. `reset-to-500.sh` is an older one-off with that same flaw; don't
use it.

**Alpaca screener is stocks-only.** No crypto movers/most-actives endpoint.
Hence the different crypto path.

**In zsh, `$c:latest` is not `<c>:latest`.** zsh reads `:l` as a
"lowercase" modifier, so `for c in agent controller; do docker build -t
trading-$c:latest ...` tags `trading-agentatest` - the build "succeeds",
`kind load` and the rollout run, and the pods keep the old image. Write
`trading-${c}:latest`. Verify a deploy by checking the startup log line
(`model=...`) or grepping the file inside the image, not by the build output.

**Crypto quantities must be rounded DOWN to 6 decimals.** Alpaca takes crypto
qty to 6 dp and rejects a sell for more than is held. `validate_proposal()`
used `round(qty, 6)` and exits sent the ledger's 12-dp qty - both asked for
5.563031 LTC against 5.563030566 held ("insufficient balance"), so every exit
on that position would have failed every pass. `risk._floor6()` and
`submit_market_order()` now floor; the ledger drops the leftover crumb.

**Alpaca's position P/L is not what a sale returns.** Cost basis = fill price
× coins held, so it omits the buying fee; it prices at the last trade (can be
stale); and it ignores the selling fee. Proved 1 Dec 2026: screen +$2.97 on
LTC, actual sale −$0.36. Exits use `app._crypto_exit_price()` for this reason.

**Crypto orders need `TimeInForce.GTC`.** `DAY` is invalid for a 24/7 market.

**Many stocks are not fractionable.** Position sizing must `int()` down for
stocks. Crypto is fine fractional. This caused repeated "asset X is not
fractionable" rejections.

**PDT rule.** Under $25k, more than 3 day-trades in 5 rolling days gets the
account flagged. Applies to stocks only. At this account size it is always
relevant.

**Leftover positions silently eat buying power.** `TRUNCATE`-ing our tables
does not sell anything at the broker. Wiping the ledger while positions are
open leaves the account margined with no record of why. Always
`close_all_positions()` first, or reset the paper account.

**Alpaca orders do not fill synchronously.** `submit_order()` returns
`pending_new` with no fill price; the fill lands moments later. `sync_orders()`
polls for this every 20s and is what actually moves the ledger. Before it
existed, balances never decremented (one agent bought 3x its allocation),
positions were never recorded, and **stop-losses could never fire** because
`enforce_exits()` iterates open positions and the table was always empty. Never
assume a submitted order is a completed one.

**Jinja escapes HTML entities inside `{{ }}`.** Use the literal character
(`−`) not `&minus;` in expressions.

**WSL + Windows:** never move a `.git` folder through Explorer — it injects
`:Zone.Identifier` files that corrupt refs. Clone fresh on each machine.

**A Postgres `NUMERIC` comes back as `Decimal`, and `Decimal + float` raises
`TypeError`.** `db.get_pool_balance()` (and similarly-typed getters) return a
raw `Decimal` unless the caller casts it. APScheduler runs each scheduled job
in its own try/except, so a crash in one job (`reconcile()`, say) doesn't
crash the pod or even stop the *other* jobs — it just logs "raised an
exception" and silently skips that job's work forever, every single pass. A
missing `float()` cast broke `reconcile()` (cull checks, pool distribution,
equity snapshots, the drift monitor — everything in that function) for **7+
hours overnight** before being noticed, precisely because nothing else looked
broken. If something ledger-adjacent seems to have "just stopped happening,"
check for a raised-and-silently-caught scheduler exception before assuming
it's a logic bug.

**Giving `BackgroundScheduler` an explicit timezone changes how naive
datetimes are interpreted.** `next_run_time=datetime.now()` (used on several
jobs to fire immediately at startup) returns a *naive* value — and the
container's system clock is UTC, so that naive value silently *is* UTC, just
unlabelled. Once the scheduler has an explicit `timezone="Australia/Brisbane"`
(added so log lines stop mixing AEST prefixes with UTC-embedded APScheduler
text), it reads a naive datetime as if it were *already* AEST — silently
shifting every startup job 10 hours into the past on every single restart,
which showed up as a "Run time of job ... was missed by 4:00:00" warning.
Fix: pass a timezone-aware datetime (`datetime.now(ZoneInfo("Australia/Brisbane"))`),
never a naive one, anywhere the scheduler itself has an explicit timezone.

**A dict keyed by the broker's raw symbol format never matches a lookup by
ledger format.** Alpaca crypto positions come back as `"ADAUSD"` (no
separator); every ledger table uses `"ADA/USD"`. `broker_position_prices()`
was written specifically to fix stops firing at the wrong level from a
single-exchange IEX quote, but it keyed its returned dict by the broker's raw
symbol while every caller looked it up by ledger symbol — a guaranteed miss,
silently falling back to the exact IEX price it was written to avoid. It had
never actually been doing anything since the day it was added. Any function
that both reads broker data by symbol *and* gets looked up by ledger-format
symbol needs the same `_ledger_symbol()` normalization
(`alpaca_client._ledger_symbol()`) — don't assume Alpaca's wire format matches
what's stored in Postgres just because a symbol string "looks" the same at a
glance.

**A position closed outside the Controller (sold manually from the Alpaca
dashboard) desyncs the ledger silently, and `enforce_exits()` will retry it
forever.** Not a hypothetical — happened twice in one session (AVAX, then
GRT). The ledger has no way to learn a position is gone except by checking;
`enforce_exits()` now does this every pass via `_reconcile_position_qty()`
(see "Position quantity is reconciled..." above) before running any stop
logic. If "insufficient balance" errors repeat every single pass for the same
symbol, this is almost certainly why — check `alpaca_client.trading_client.get_all_positions()`
against the ledger's `positions` table directly rather than assuming it's a
sizing bug.

---

## Current state

- **Fresh paper account since 1 Dec 2026** (old one retired; `reset-cluster.sh`
  run), started at $1,213.00 split $606.50 / $606.50. agent-001
  `dip_anytime`, agent-002 `dip`, daily competition running.
- Trading **crypto** (`stocks_enabled: false`) from the 25 coins in
  `controller/major_coins.py`, **falling back to S&P 100 shares while the
  crypto brake is on** and parking cash in BOXX when both brakes are on (see
  "Stocks fallback" above; on 7 Dec 2026 both read risk-off: crypto 0, stocks 28). Flip both `stocks_enabled` and
  `crypto_enabled` true for a 50/50 split across agents.
- Using **Claude Sonnet 5.5** (`claude-sonnet-5-5`, since 1 Dec 2026) at
  `effort: medium` (`LLM_EFFORT`). Same $2/$10 per Mtok as Sonnet 5, which it
  replaced; cache reads are half the price ($0.10). History: Sonnet 4.6
  ($3/$15) → Sonnet 5 → 5.5. Gemini was tried first and abandoned: its free
  tier for newer Flash models is **20 requests/day**, not 1500.
  Sonnet 5.5 differences that shaped `agent.ask_model()`:
  - **It rejects forced tool use** (`tool_choice` `tool`/`any` → 400). The
    call uses `auto`, the prompt says "Report your decision by calling the
    trade_decision tool", and the code retries once if no tool call comes
    back. `strict: true` on `DECISION_TOOL` keeps the answer schema-valid,
    which needs `additionalProperties: false` on every object and **no**
    `maxItems`/`maxLength` (unsupported in strict schemas) — so the 3-extra-buy
    cap is `MAX_ADDITIONAL_BUYS` in code and the 600-char reasoning limit is
    in the descriptions + playbook only.
  - `stop_reason == "refusal"` is checked before reading the reply → hold.
  - The agent SDK is pinned at `anthropic==0.39.0`, which predates
    `output_config`, so effort goes via `extra_body`. Upgrading the SDK is
    fine but test one real call after.
- **Prompt cache uses the 1-hour TTL** (`"ttl": "1h"` on the system block;
  tools + playbook ≈ 2.2k tokens, cached per style). Measured on Nov 2026
  traffic: same-agent calls were ≤5 min apart only 55% of the time but ≤60
  min 78%, so the default 5-minute cache kept expiring. 1-hour writes cost
  2x input instead of 1.25x but far fewer of them happen; net ~20% cheaper on
  the cached part. Pricing constants in `controller/db.py` and
  `dashboard/dashboard.py` assume 1-hour writes ($4/Mtok). Check
  `api_usage.cache_read_tokens` after any prompt change — a broken cache
  fails silently, it just costs more.
- Agent reasoning is asked to stay under 600 characters (tool description
  plus a hard instruction in the playbook; not enforced). This replaced
  multi-paragraph per-candidate essays that were driving output tokens (and
  cost) far higher than the "3-4 short sentences" the prompt always asked for.
- `min_capital: 250`, `max_capital: 800` (was 500 until 4 Dec 2026), 2 agents at bootstrap. Bootstrap now
  divides *all* available broker cash evenly across the initial agents
  (`available / n`) rather than seeding each at a fixed `min_capital` and
  leaving the remainder with no ledger row at all — that remainder was real
  broker cash the ledger simply didn't know existed.
- Ongoing idle pool cash (from culls, injections, or reconciliation credits)
  no longer waits to accumulate a full `min_capital` before a lump-sum spawn.
  `reconcile()` now targets `floor(total_capital / min_capital)` agents,
  spawning a new one (funded directly from the pool via
  `db.spawn_from_pool_transaction()` — never by debiting an existing agent's
  own trading balance, which is what the old code was actually doing despite
  decrementing the pool number alongside it) once the total clears another
  whole share, and tops up agents that aren't currently losing with whatever's
  left over rather than letting it sit unused.
- Crypto exits: $10 take-profit, give-back guard (keep 50% of a $5+ peak),
  trailing stop at the % Claude sets - see "Exits" above.
- Sizing: `max_position_pct` 0.40 per buy (competition: king 0.40 + 0.02 per
  extra consecutive win, challenger 0.25), `max_single_coin_pct` 0.50.
- `enforce_diversification` is **false** in the live ConfigMap (late Oct
  2026) — agents may hold the same coin. It has flipped before; check the
  live ConfigMap before trusting this.
- **Regime filter back ON** (`regime_filter_enabled: true`, 3 Dec 2026,
  owner's call). It was off 30 Nov - 3 Dec; on 2-3 Dec, with it off and
  dip_anytime told to buy by default, a crash (BTC −9% in 24h, all 25 coins
  down) produced seven trailing-stop exits for −$47 in a day, including ETH
  bought back an hour after being stopped out. That is also why the
  **stop-out cool-down** exists (`stop_out_cooldown_hours`, 24): after a
  trailing stop / stop-loss sells a coin, that agent can't buy it back for
  24h - hidden from its `/screen` shortlist and refused in `/propose`
  (`db.recent_stop_out_symbols()`). Per agent; take-profit and profit-lock
  sells don't count. **When the brake comes good, every cool-down clears**
  (owner's rule, so a recovered coin isn't missed): stop-outs from before
  `db.brake_lifted_at()` - the first genuine neutral/risk-on reading after
  the last risk-off one; an `unknown` (failed read) doesn't count - are
  ignored, and Telegram sends "Market brake lifted" listing the coins back on
  the list (`refresh_regime()`). History of the switch-off: it had read 0/100 for a week (BTC
  −18.5% over 20 days, 0 of 25 coins above their 50-day average), and Claude
  was choosing buys hourly only for the brake to reject them. Clean-data
  backtest (30 Nov 2026, live config, six 60-day windows) came back the same
  day and strongly favours the brake: dip_anytime −8.7% avg with it on vs
  −26.0% off (worst drop −25% vs −51%); dip −3.8% vs −17.2% (−23% vs −41%).
  On beat off in 11 of 12 window/strategy pairs; in the most recent window
  brake-off lost 49% / 38%. "Half size in risk-off" lands in between. The
  brake does not make either strategy profitable - it limits the damage.
- Crypto no longer has owner-waking-hours quiet cadence — same pacing 24/7.
  See "Cost control" above for why, and for the cost-vs-profit breaker that
  now guards the other side of that trade-off on a live account.
- Telegram notifications live (buy/sell fills, daily summary, on-demand
  `/status`) — see "Telegram notifications" above.
- A standalone backtester exists (`backtester/`) — see below. On clean data,
  no strategy tested has a reliable edge.
- Telegram messages are key facts only (owner's request) - see above.
- Main dashboard is dark-themed; the agent detail page (`/agent/<name>`) uses
  the light **Modernist** design system. They do not match visually.

## Backtester

`backtester/` — a standalone, offline replay of the deterministic scaffolding
(candidate selection, market regime, position sizing, exits, fees) against
real historical Alpaca prices - **rebuilt from hourly bars**
(`data.fetch_daily_clean()`), because Alpaca's daily bars carry fake highs. Deliberately outside `controller/`: no Kubernetes, no
Postgres, no broker credentials, no Claude calls, run with
`../.venv/bin/python3 run.py` or `sweep.py`.

- **Reuses the actual production functions**, not reimplementations —
  `major_coins.rank_by_momentum()`, `market_regime.score_from_closes()`,
  `risk.validate_proposal()` (sizing, guardrail, daily-loss halt), and the
  exit maths `risk.compute_stop()` / `risk.take_profit_price()` (moved out of
  `app.py` into `risk.py` for exactly this reason; `app.py` re-exports them).
  A backtest result measuring different logic than what runs live would be
  worse than no backtester at all.
- **Does not replay Claude's judgement.** Re-running Claude against a year of
  history costs real money per run and isn't reproducible. `strategy.py`
  stands in simple rules — `momentum` (top climbers, falling coins dropped),
  `dip` and `dip_anytime` (both via the production `rank_by_dip()`) — to test
  whether a selection rule plus the scaffolding has any
  edge on its own. Not a claim about what Claude would have picked.
- **Models what live does:** up to `1/max_position_pct` positions at once,
  each sized at `max_position_pct` of total capital; $10 take-profit, profit
  give-back guard and trailing stop (7.5% — the median Claude sets live);
  regime brake; and trading costs (`cost_per_side_pct`, default 0.40% = 0.25%
  taker fee + ~half the typical spread). Paper charges the fee too, so the
  with-cost numbers are what paper *and* live should look like;
  `cost_per_side_pct: 0` is a what-if only. Not modelled: the competition's
  king/challenger sizing, the per-coin cap (it never adds to a position).
- **Known limitations, stated in the code, not hidden**: daily bars, so the
  order of a day's high and low is unknown — exits are resolved
  pessimistically (stop before take-profit on a day that touches both); buys
  fill at the day's close; the 24h guardrail uses a daily approximation.
- **Results on clean data (Nov-Dec 2026, six 60-day windows, fees, live
  config):** dip −3.8% avg per 60 days (1 of 6 windows positive),
  dip_anytime −8.7% (0 of 6), Bitcoin −4.6%. Take-profit $3/$5 worse than
  $10. "No target, keep 70% once up $3" averages positive only because one
  rebound window carries it (2 of 6). Market brake on vs off: on wins 11 of
  12. **The October results (dip +2.4% to +4.9%) were inflated by fake daily
  highs and should not be quoted.**
- `sweep.py` runs several config variants across multiple non-overlapping
  historical windows and prints a comparison table — built specifically
  because a single-window result already caught itself lying once: an 8%
  stop looked like a clear win on one window (+7.4%) and turned out to be one
  lucky window carrying the average (lost in 3 of 4 windows tested). Judge
  any variant by how many windows it wins, not by its average.
- `git status` note: `backtester/data_cache/` (fetched historical bars, JSON,
  gitignored) is disposable and safe to delete; re-fetches and re-caches on
  next run.

## Known gaps / next work

Roughly in priority order.

1. **Stops only run while the host is on** - the most expensive gap so far
   (see "Exits are deterministic"). Broker-held stop-limit orders and/or an
   always-on host.
2. **Give-back guard flaws** (see "Exits"): adding to a position keeps the
   old peak; one unexplained phantom peak (FIL, 26 Oct 2026).
3. **No self-healing for missing agent pods.** If an agent Deployment is
   deleted, the ledger still lists the agent but nothing recreates the pod.
   `k8s_client.pod_exists()` exists and is unused — wire it into `reconcile()`.
   This has bitten us more than once.
4. **`min_price_floor` only applies to the movers list**, not most-actives, so
   sub-$5 stocks still reach the shortlist (FTFT at $3.29 did).
5. **CLAUDE.md and README drift.** Both were brought up to date on 1 Dec
   2026; check `controller/` for anything newer before trusting them.
6. **Stale log wording.** Crypto orders log "will go through when the market
   next opens" — crypto never closes. Also "quiet." reads oddly; should be
   "outside your active hours".
7. **Dashboard/detail page theme mismatch** (dark vs light).
8. **No cleanup on growing tables.** `decisions`, `market_scans`,
   `equity_snapshots` grow forever. `prune_equity_snapshots()` exists but is
   never called.
9. **Correlation is only per-symbol.** Two agents can hold INTC and AMD — both
   semiconductors — which is one bet wearing two hats.
10. **No market-holiday awareness.** Thanksgiving looks like a normal weekday.
11. **Backtester can't judge Claude.** It now models costs, multiple
   positions and every live exit rule, but replaying real logged Claude
   decisions (Phase 5) still needs months more of live `decisions` history.
   Until then a live paper A/B between differently-styled agents is the only
   way to measure Claude's judgement on top of a rule.
12. **Pool-spawned agents get no style.**
   Pool-spawned agents default to momentum. If the A/B settles on a winner,
   decide how spawns should pick a style rather than leaving the default.
   Also: Flask's `jsonify` sorts shortlist keys alphabetically, so the ranking
   order never reaches the agent - Claude sees the numbers, not the rank.
13. **Time-of-day analysis is possible but unbuilt.** All the data is being
   collected; nothing queries it yet. Crypto does not write to `market_scans`
   at all, which would need fixing first.
14. **Limit orders instead of market orders** - maker fee 0.15% vs taker
   0.25%, and no spread crossed. Deferred to go-live.
15. **`weekly_cost_target_aud` is declared in config but wired to nothing.**
   An absolute weekly spending ceiling, distinct from the cost-vs-profit
   breaker above (which is relative to actual profit, not a fixed number).
   Discussed, deliberately not built yet — the owner deferred it.

---

## Things that are deliberate — do not "fix"

- Controller at 1 replica.
- Risk layer contains no LLM call.
- Agents hold no durable state.
- Dashboard has no broker credentials.
- Plain-English agent prompt with banned jargon list.
- The spawn/cull capital mechanism (owner explicitly wants this kept).
- Holding is a valid, common outcome. Agents choosing not to trade is correct
  behaviour, not a bug.
- The cost-vs-profit circuit breaker only ever enforces on a live account,
  never paper. The owner explicitly said running at a net cost on paper while
  tuning the balance is fine — don't add a paper-side version of this "to be
  safe," that defeats the point of testing.
- New capital (pool topups) only ever goes to agents that aren't currently
  losing, never to a currently-losing one to "even things out." Don't add a
  path that moves money away from a winning agent's own earned balance to
  equalise agents — that's a different, unrequested feature and it directly
  contradicts "capital that proves itself gets more capital."

---

## Operations

```bash
# deploy everything (never touches existing secrets)
./run-all.sh

# rebuild one component
docker build -t trading-controller:latest ./controller
kind load docker-image trading-controller:latest --name trading
kubectl -n trading rollout restart deployment/controller

# watch
kubectl -n trading logs -f deploy/controller
kubectl -n trading logs -f -l app=trading-agent
kubectl -n trading port-forward svc/dashboard 8091:8095   # -> localhost:8091

# inspect state
kubectl -n trading exec deploy/controller -- python3 -c "
import db
for a in db.list_active_agents(): print(a['name'], a['current_balance'])"

# what the broker actually thinks
kubectl -n trading exec deploy/controller -- python3 -c "
import alpaca_client
acct = alpaca_client.trading_client.get_account()
print('cash', acct.cash, 'buying power', acct.buying_power)
for p in alpaca_client.trading_client.get_all_positions(): print(p.symbol, p.qty, p.unrealized_pl)"

# change config (takes ~60s to reach the pod, no restart needed)
kubectl -n trading get configmap trading-tier-config -o jsonpath='{.data.config\.yaml}' > /tmp/cfg.yaml
# edit /tmp/cfg.yaml
kubectl -n trading create configmap trading-tier-config --from-file=config.yaml=/tmp/cfg.yaml --dry-run=client -o yaml | kubectl apply -f -

# backtester (standalone, no cluster needed - see "Backtester" above)
cd backtester
../.venv/bin/python3 run.py --days 365 --cash 499
../.venv/bin/python3 sweep.py --window-days 60 --windows 4
```

Secrets in `trading-secrets`: `ALPACA_API_KEY`, `ALPACA_SECRET_KEY`,
`ANTHROPIC_API_KEY`, `POSTGRES_PASSWORD` (required); `ANTHROPIC_ADMIN_KEY`
(optional, real billed-cost tracking); `TELEGRAM_BOT_TOKEN` /
`TELEGRAM_CHAT_ID` (optional, both-or-neither, notifications). All the
optional ones are `optional: true` in the Deployment's secretKeyRef — a
missing key degrades gracefully (token-based cost estimate; notifications
become a silent no-op) rather than crashing the pod.

---

## A note on expectations

The owner has asked about getting to "almost 0% chance of loss". That is not
achievable and chasing it makes the system worse — it pushes toward larger
positions on higher conviction, which is how accounts blow up. Professional
quant funds run 50–60% win rates and profit because winners outsize losers.

The risk layer is worth more than any improvement to the prediction side,
precisely because it assumes being wrong. If asked to loosen stop-losses or
remove position caps to chase returns, say so plainly.

This runs on a **paper account**. Before anything touches real money, the
account-vs-ledger reconciliation needs to be trustworthy — it has drifted
several times already.
