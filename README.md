# Trading desk — how this actually works

This is a Claude-driven crypto trading system that manages its own population
of "agents," each responsible for a slice of capital. It's built around one
core idea: **capital that proves itself gets more capital; capital that fails
gets reclaimed.** Everything below explains the thinking, not the
infrastructure.

> **Where it stands (Dec 2026):** paper account only. Tested honestly against
> past prices, none of its buying rules reliably makes money yet, and its
> safety nets only work while the computer running it is switched on. Read
> "Honest results so far" and "Paper vs. live" before thinking about real money.

## The basic loop

Each agent is a single, disposable process with no memory of its own. Every
cycle, it:

1. Asks the Controller "what's my balance, what do I hold, how's the
   competition going."
2. Asks the Controller for its shortlist — a handful of coins that pass its
   buying rule right now (see "Agent styles" below).
3. Hands that to Claude and asks for a decision: **buy, sell, or hold** — with
   a required stop-loss on any buy. One decision can buy up to four coins at
   once, so the agent doesn't pay for a separate Claude call per purchase.
4. Sends each decision back to the Controller as a *proposal*, not an order.

The agent never talks to the broker directly and never holds real state in
memory. If it crashes, nothing is lost — a fresh copy asks the Controller the
same questions and picks up where the ledger says it left off.

## Agent styles: three ways of picking coins

Every agent has a **style** that decides which coins it's shown:

- **Buys dips after a bounce** (`dip`) — coins at least 3% below their
  highest price of the past week that have *just started coming back*: 1–4%
  above their lowest price of the last 48 hours. Waits for a sign the fall
  has stopped.
- **Buys dips, no waiting** (`dip_anytime`) — the owner's rule: at least 3%
  below the weekly high and below the 48-hour high, without waiting for a
  bounce. Catches more of a sharp rebound, gets hurt more when a fall keeps
  going.
- **Buys climbers** (`momentum`) — the original approach: coins climbing
  steadily over the last five days. Sits in cash through any downtrend by
  design. Nobody uses it at the moment; it tested worst.

Currently agent-001 buys dips without waiting and agent-002 waits for a
bounce. Claude then judges the shortlist — told to skip coins that fell far
harder than the rest of the list, since that usually means something specific
has gone wrong with them.

## The daily competition

The agents compete to grow their **own** money the most each day. At 10pm
Brisbane time, each agent's total value (cash plus coins) is compared with the
night before; the bigger % gain is **king** for the next day.

- **The king's prize:** bigger buys. The king can put up to 40% of its money
  into a single purchase; everyone else is held to 25%. Every extra day in a
  row the king wins adds 2 more points — 42%, 44%… — up to 50%. One losing day
  drops it back to 25%. No money ever moves between agents.
- **Bragging rights:** a 👑 next to its name on Telegram, and a nightly
  scoreboard with each agent's day, who hit the goal, streaks and total wins.
- **The agents know the score.** Every time an agent asks Claude, it's told
  who's king, how both agents are doing today, and the owner's goal of +2% a
  day — with a reminder that every safety rule still applies and a big loss
  costs the crown. (2% every day would multiply money about 1,400 times in a
  year; it's a stretch goal, not something any tested rule comes near.)
- **Selling to move on.** Agents now look again whenever something they own
  moves 2%, and are told that banking a $5 gain and moving the money to a
  better pick is a good play — while remembering each swap costs about 0.5% in
  fees.

## The Controller is the only thing that can say yes

Every proposal passes through a fixed set of deterministic checks before
anything is actually sent to Alpaca:

- **Mandatory stop-loss** on every buy, and it has to be sensible: between 1%
  and 25% (a slip like "0.07" instead of "7" gets rejected rather than selling
  on the next price tick).
- **Biggest single buy** — 40% of the agent's total money normally; 25% for
  whoever isn't king once the competition has crowned someone. Halved again by
  the market brake when it's on and the market is shaky.
- **No more than half an agent's money in any one coin**, however many times
  it adds to it.
- **Never spend money that's already committed.** Several buys can be in
  flight at once, but cash promised to an order that hasn't filled yet is
  subtracted first — that's what once stopped an agent spending its money
  three times over.
- **Daily loss limit** — an agent that's down more than 10% on the day stops
  buying until tomorrow.
- **Spike guardrail** — won't buy a coin that's jumped more than 10% in 24
  hours until it has dipped back at least a little.
- **Cost-vs-profit breaker, live accounts only** — if Claude's bill over the
  last week is bigger than the realised trading profit, new buys are blocked
  until that turns around. Paper is exempt on purpose.
- *One agent per coin* used to be a rule too; it's switched off so each agent
  in the competition picks freely.

Claude decides *what* to do. This layer decides *whether it's allowed to*.
That split is deliberate — an AI should never be the last line of defence
between an idea and real money.

## Capital scaling: agents reproduce on success, die on failure

- Every agent has a **floor** (`min_capital`) and a **ceiling**
  (`max_capital`).
- **Cross the ceiling** → the Controller spawns a sibling agent funded from
  the parent. A strategy that's working gets to compound *and* multiply.
- **Drop near zero** → the agent gets culled; what's left returns to a pool.
- **Pool money** only goes to agents that aren't currently losing.

This is the one piece of logic explicitly kept fixed by request — the rules
around it change, the scaling mechanism is the backbone.

## When it sells

Selling is automatic and needs no AI, checked every 60 seconds against live
prices. Whichever of these fires first:

1. **Take-profit: up $10.** The position is sold as soon as it's $10 in
   profit. Smaller targets were tested and did worse: they win often, but
   each win is only a dollar or three after fees while each loss is about $10.
2. **Profit protection: keep at least half.** Once a position has been $5+ in
   profit, it won't be allowed to hand back more than half of its best gain.
   A coin that reached +$8 is sold if it slips back under +$4.
3. **Safety net (trailing stop).** Each buy comes with a stop Claude chooses
   (typically about 7.5%), measured down from the *highest* price since
   buying — so the sell point rises as the price does.

Claude can still choose to sell earlier for its own reasons.

**These only run while the computer is on.** Nothing is held at Alpaca's end.
In Oct–Nov 2026 the host was off for 28 days while the market fell; positions
with 6–11% safety nets were sold 27–50% down when it came back. See "Paper vs.
live."

## The market brake (currently off)

Every hour the Controller scores the crypto market out of 100: is Bitcoin
above its long-term and medium-term averages, is it rising over the last 20
days, and how many of our coins are above their own average.

- **70 or above** — normal buying
- **40 to 69** — half-sized buys
- **Below 40** — no new buys at all

It only ever blocks *new* purchases; nothing held is touched.

**The owner switched it off on 30 Nov 2026** after a week at 0/100 with Claude
wanting to buy every hour. A test on cleaned price data the same day says it
matters a lot for these dip-buying rules: with it on they lost about a third
as much, and in the most recent two months the brake-off versions roughly
halved their money. It's meant to be revisited.

## Trading only when it's worth paying for

Claude calls cost money, so the system avoids paying for answers it already
knows:

- **Agents check every 2 minutes when they have cash to spend**, and every 15
  minutes when they don't — but only *call Claude* if something actually
  changed: the shortlist moved, something they own moved 2%, or they just
  traded.
- **Nothing to decide, no call.** If buying is blocked and the agent holds
  nothing, it doesn't ask Claude at all.
- **Coins that would be rejected are filtered out first** — e.g. a coin that
  just spiked, or one whose orders keep failing to fill on Alpaca — so Claude
  never pays to consider them.
- **A daily call budget** across all agents stops a crash-looping agent from
  running up a bill overnight.

## What gets remembered

Every meaningful event is written down as it happens: every proposal (with
Claude's reasoning, including rejections), every holding, every dollar moved
between agents, every competition round, and the actual tokens used per
Claude call (or real billed spend from Anthropic, if an admin key is set).
Claude's reasoning is kept here rather than in Telegram, which only gets the
key facts.

## What it's watching

A fixed list of **25 established coins** in `controller/major_coins.py` —
BTC, ETH, SOL, XRP, DOGE, ADA, LINK, AVAX, DOT, LTC, BCH, UNI, AAVE, SHIB, CRV,
GRT, ARB, FIL, XTZ, POL, SKY, BAT, LDO, SUSHI, YFI. No meme coins: Alpaca's
"movers" list is skipped because it surfaces whatever spiked hardest today.
Coins whose orders repeatedly fail to fill (Alpaca quotes some coins it won't
actually trade) are dropped from the shortlist automatically.

Stock support still exists in the code (around 80 large companies plus index
funds) but is switched off.

## The dashboard

A read-only view with no trading credentials — it only reads the ledger. Live
Brisbane and New York clocks, every agent's balance, and a feed of trades with
full reasoning.

## Telegram: key facts only

An optional Telegram bot sends short messages when money moves:

> 🟢 **agent-001 bought BCH: $96.70**
> Bought at $273.90 · auto-sells at $253.36 (7.5% lower, rises if the price does)

> 💰 **agent-001 sold SOL: +$10.45 (+7.3%)**
> got $152.90 · held 26 hours · hit its profit target

Plus a nightly update, the competition scoreboard, and `/status` any time for
a live snapshot (total, each agent, each coin's profit and how far it has to
go to the $10 target). It only replies to the one chat you configured.

## Paper vs. live

The Controller reads a single `ALPACA_PAPER` flag to decide which Alpaca
endpoint it talks to; it's currently **paper**. Two things worth knowing:

- **The paper account charges Alpaca's real 0.25% crypto fee** — as fewer
  coins on a buy and less cash on a sale — even though the account's "fees"
  figure always shows $0. So paper results already include trading costs.
- **Not ready for real money.** Before going live: the safety nets need to
  survive the computer being off (Alpaca can hold stop orders on its side, or
  the system can run on an always-on machine), and some rule needs to show it
  can actually make money when tested honestly.

## The backtester: honest results so far

`backtester/` replays the rule-based half of the system — the buying rules,
the market brake, position sizes, every exit rule, and trading costs —
against a year of real Alpaca prices, without calling Claude. It reuses the
exact functions the live system runs, and tests every idea across six
separate 60-day stretches, because one stretch on its own has fooled this
project before.

In Nov 2026 it turned out Alpaca's daily price history contains fake spikes on
quieter coins (YFI showed daily highs 30–50% above where it actually traded),
which made **every earlier result look far better than it was.** The
backtester now rebuilds prices from hourly data. On the cleaned data:

| Rule (live settings, fees included) | Avg per 2 months | Periods it made money |
|---|---|---|
| Dips, no waiting (agent-001) | −8.7% | 0 of 6 |
| Dips after a bounce (agent-002) | −3.8% | 1 of 6 |
| Just holding Bitcoin | −4.6% | — |

Small take-profits ($3, $5) did worse than $10; the market brake helped in 11
of 12 comparisons. It can't tell you whether Claude's judgement adds anything
on top — that's what the live competition is for.

## Open ideas, discussed but not yet built

Roughly in priority order:

- **Safety nets that survive the computer being off** — stop orders held at
  Alpaca, or an always-on host. The most important gap.
- **No self-healing for missing agent pods.** If an agent's Kubernetes
  Deployment is deleted, nothing recreates it.
- **A known glitch in profit protection:** once, a position was sold "to
  protect a gain" it never actually made (the peak price used didn't match
  real trading). Also, adding to a position judges the whole thing against a
  peak from before the extra coins were bought.
- **Correlation-aware limits** — most coins move with Bitcoin, so two agents
  in different coins are often one bet.
- **Limit orders instead of market orders** — Alpaca's maker fee is lower and
  you don't pay the buy/sell price gap.
- **No cleanup on growing tables** (`decisions`, `equity_snapshots`).
- **A weekly Claude spending ceiling** (`weekly_cost_target_aud`) is in the
  config but not wired up — deliberately deferred.

# Technical architecture

Everything above is the thinking. This section is the actual infrastructure
it runs on, for reference.

## Cluster

A local Kubernetes cluster (`kind`), one namespace (`trading`) holding every
component below. It runs one environment at a time — currently paper —
chosen by the `ALPACA_PAPER` flag on the Controller and whichever Alpaca keys
are in the `Secret`.

## Components

- **Controller** — a Deployment (1 replica, deliberately never more) running
  a Flask API plus a background scheduler. It's the only thing with Alpaca
  credentials, the only thing with write access to Postgres, and — via a
  ServiceAccount with RBAC on `apps/deployments` — the only thing that can
  create or delete agent pods.
- **Agent pods** — each a Deployment (self-healing on crash), spawned
  dynamically by the Controller through the Kubernetes API rather than from
  static manifests. Each carries only an `ANTHROPIC_API_KEY` and a watchlist;
  no Alpaca credentials, no direct database access.
- **Postgres** — a StatefulSet with a PersistentVolumeClaim, auto-initialized
  from `db/schema.sql` on first boot via a mounted ConfigMap.
- **Dashboard** — a Deployment with no credentials beyond read-only Postgres
  access. No write path to anything.

## Configuration and secrets

- `trading-tier-config` (ConfigMap) is mounted as a volume, not passed as
  environment variables, specifically so it can be edited and re-applied
  without a pod restart — the Controller re-reads it every reconcile pass
  (default every 60s).
- `trading-secrets` (Secret) holds the Alpaca key pair, the Anthropic key,
  and the Postgres password. Only the Controller gets the Alpaca and
  Anthropic keys; Postgres and the dashboard get only the DB password.
  An optional Anthropic Admin key (real billed-cost tracking) and optional
  Telegram bot token + chat ID (push notifications) live here too — all
  `optional: true` in the Deployment spec, so a missing one degrades
  gracefully instead of crashing the pod.

## Networking

A default-deny NetworkPolicy covers the whole namespace, with explicit
allows layered on top: Controller ↔ Postgres, dashboard ↔ Postgres (read),
agents ↔ Controller. Agent pods have no network path to Postgres or Alpaca
at all — that boundary is enforced by the network layer itself, not just
application code. One caveat worth knowing: plain Kubernetes NetworkPolicy
can't filter by domain name, only by pod/namespace/IP — so "allowed to reach
the internet" is currently all-or-nothing per pod, not scoped to specific
external hosts. True FQDN-level filtering would need a CNI like Cilium.

## Database

The base ledger (`db/schema.sql`, applied on Postgres's first boot) holds
`agents`, `trades`, `capital_events`, `unallocated_pool`, `positions`, and
`api_usage`. The Controller has since grown several more tables at startup
via `CREATE TABLE IF NOT EXISTS` — no migration tool, just idempotent
create/alter statements run every time it boots:

| Table | Holds |
| --- | --- |
| `agents` | name, status, balance, min/max capital, parent, strategy JSON |
| `trades` | every proposal incl. rejected ones, with reasoning and fill price |
| `positions` | current holdings per agent/symbol, plus last price and high-water mark |
| `capital_events` | every dollar moved between agents/pool |
| `unallocated_pool` | single row, uncommitted cash |
| `api_usage` | tokens per call, for the token-based spend estimate |
| `decisions` | every decision incl. holds — what the dashboard reads |
| `market_scans` | discovery results (stocks only) |
| `shortlist_cache` | latest computed shortlist, so the dashboard can read it without triggering its own broker calls |
| `market_regime` | hourly regime score, label, and component breakdown |
| `api_costs` | real billed USD per day, from the Admin API |
| `fx_rates` | USD→AUD rate, flagged live or fallback |
| `equity_snapshots` | per-agent value over time, for the detail-page chart |
| `competition_baseline` | each agent's value at the start of the current competition round |
| `competition_days` | every finished round: each agent's start/end value, %, and who won |
| `telegram_state` | the last Telegram message handled, so a restart doesn't drop or repeat `/status` |

Prices and quantities are stored to 12 decimal places, so very cheap coins
(SHIB is about $0.00001) don't round down to a zero buy price.

## Images

Three images (`trading-controller`, `trading-agent`, `trading-dashboard`),
built locally and loaded directly into the `kind` cluster — no external
container registry involved. Controller listens on 8080, dashboard on
**8095** (this has drifted before — if a port-forward connects but then
refuses the connection, check `grep app.run dashboard/dashboard.py` against
the Service port first). Both are internal to the cluster and reached
locally via `kubectl port-forward`.

# Setting this up from scratch

Written for someone starting with a fresh Windows machine and no prior setup.
Follow it top to bottom; each step assumes the ones before it.

Budget about an hour, most of it waiting for downloads.

## What you're installing and why

| Thing | What it does here |
| --- | --- |
| WSL | Runs Linux inside Windows. Everything below lives in here. |
| Docker Desktop | Runs the containers. Kubernetes needs it. |
| kind | Runs a small Kubernetes cluster on your own machine. |
| kubectl | The command you use to talk to that cluster. |
| Alpaca account | The broker. Provides market data and executes trades. |
| Anthropic account | Provides Claude, which makes the trading decisions. |

Two accounts, both free to start. Alpaca's paper trading uses fake money
against real market prices — nothing here touches real money unless you
deliberately switch it over later.

---

## 1. WSL (Windows Subsystem for Linux)

Open **PowerShell as Administrator** and run:

```powershell
wsl --install
```

Restart when it asks. On first boot it will ask you to create a Linux username
and password — these are separate from your Windows login, and the password is
invisible as you type it (that's normal, keep going).

Check it worked. Open a terminal and type `wsl`, then:

```bash
lsb_release -a
```

You should see Ubuntu. From here on, **every command goes in this Linux
terminal**, not PowerShell, unless it says otherwise.

### A warning that will save you hours

Do not move project folders around using Windows Explorer once they contain a
`.git` folder. Windows attaches hidden `Zone.Identifier` markers to files, and
these corrupt git repositories in ways that are genuinely painful to unpick.
Copy files using Linux commands, or `git clone` fresh on each machine.

If you ever see `Zone.Identifier` in an error message, this is why:

```bash
find . -name "*:Zone.Identifier" -delete
```

---

## 2. Docker Desktop

Download from **docker.com/products/docker-desktop** — the **Windows** version,
even though you'll use it from Linux.

After installing, open Docker Desktop and go to
**Settings → Resources → WSL Integration**. Turn on the toggle for your Ubuntu
distro. This is easy to miss and nothing works without it.

Restart Docker Desktop, then back in your Linux terminal:

```bash
docker ps
```

You want an empty table, not a connection error. If you get
`Cannot connect to the Docker daemon`, Docker Desktop isn't running or the WSL
integration toggle is off.

Note: `sudo systemctl start docker` does **not** work here and will tell you
systemd isn't running. That's expected — Docker Desktop on the Windows side is
the daemon, there's nothing to start inside Linux.

---

## 3. kubectl and kind

```bash
# kubectl
curl -LO "https://dl.k8s.io/release/$(curl -L -s https://dl.k8s.io/release/stable.txt)/bin/linux/amd64/kubectl"
sudo install -o root -g root -m 0755 kubectl /usr/local/bin/kubectl
kubectl version --client

# kind
curl -Lo ./kind https://kind.sigs.k8s.io/dl/latest/kind-linux-amd64
chmod +x ./kind
sudo mv ./kind /usr/local/bin/kind
kind version
```

Both commands should print a version. If `kind: command not found` appears
later in a new terminal, `/usr/local/bin` isn't on your PATH — add it to
`~/.bashrc` or `~/.zshrc`.

---

## 4. Alpaca (the broker)

1. Sign up at **alpaca.markets**. Free, and you do not need to deposit
   anything to use paper trading.
2. Once in, make sure you are on the **Paper Trading** account — there's a
   toggle or account selector, usually top-left. This matters.
3. Generate API keys from the dashboard. You get a **key** and a **secret**.
   The secret is shown once, so copy both somewhere safe immediately.
4. Note your paper account's starting balance. The default is usually
   $100,000, which is far more than this system is configured for — see the
   capital settings section below.

Paper keys and live keys are entirely separate credentials. Paper keys will
not work against the live endpoint and vice versa.

**If you ever reset your paper account**, Alpaca invalidates the old API keys
and issues new ones. Everything will start failing with authentication errors
until you update them. There is no API for resetting a paper account — it's
done in their dashboard only.

---

## 5. Anthropic (Claude)

1. Sign up at **console.anthropic.com**.
2. Go to **Settings → API Keys** and create one. It starts with `sk-ant-api`.
   Copy it immediately — it is only shown once, and cannot be retrieved later.
3. Go to **Settings → Billing** and add some credit. A few dollars is plenty;
   this system costs cents per week once configured.

This is billed per use and is **separate from any Claude.ai subscription**.
Having Claude Pro does not give you API credit.

If the agents fail with "credit balance is too low", this is the fix — top up
in the Console.

### Optional: real spend tracking

If you want the dashboard to show actual billed costs rather than an estimate,
create an **Admin key** at **Settings → Admin Keys** (starts with
`sk-ant-admin`). This requires an organisation rather than an individual
account — set one up under **Settings → Organization** if the Admin Keys page
isn't there. Without it everything still works; the cost figures are just
estimated from token counts.

---

## 6. Get the project running

```bash
cd ~
git clone <your-repo-url> tradingCluster
cd tradingCluster

# create your secrets file from the template
cp k8s/01-secrets.example.yaml k8s/01-secrets.yaml
nano k8s/01-secrets.yaml
```

Fill in the four required values:

```yaml
  ALPACA_API_KEY: "your paper key"
  ALPACA_SECRET_KEY: "your paper secret"
  ANTHROPIC_API_KEY: "sk-ant-api-..."
  POSTGRES_PASSWORD: "make something up"
```

`POSTGRES_PASSWORD` is internal to your cluster — it isn't registered anywhere,
just pick something.

Two more fields in the same file are optional — leave them blank to skip:
`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` for push notifications (message
`@BotFather` on Telegram to create a bot and get a token; the file has the
full steps). Nothing breaks without them, notifications just stay off.

**Before you commit anything to git:**

```bash
echo "k8s/01-secrets.yaml" >> .gitignore
echo "*:Zone.Identifier" >> .gitignore
echo "__pycache__/" >> .gitignore
```

Once a secret is in git history, removing it later is difficult. Do this first.

Then bring everything up:

```bash
chmod +x run-all.sh deploy.sh
./run-all.sh
```

First run takes several minutes — it creates the cluster, builds three
container images, and starts everything. Subsequent runs are much faster.

---

## 7. Check it worked

```bash
kubectl -n trading get pods
```

You want `controller`, `postgres-0`, `dashboard` and at least one `agent-...`
pod, all `Running`.

```bash
kubectl -n trading logs deploy/controller --tail=30 | grep -i bootstrap
```

This should say it created agents with a starting balance. If it says
`account has $X but needs $Y`, your capital settings don't match your account
balance — see below.

Watch an agent think:

```bash
kubectl -n trading logs -f -l app=trading-agent
```

Open the dashboard (leave this running in its own terminal tab):

```bash
kubectl -n trading port-forward svc/dashboard 8091:8095
```

Then visit **http://localhost:8091** in your browser.

---

## 8. Capital and trading settings

Everything lives in `k8s/02-configmap-tiers.yaml` (code defaults are in
`controller/tier_config.py`; anything in the ConfigMap overrides them). The
ones you're most likely to touch:

```yaml
min_capital: 250              # an agent's floor (bootstrap needs min_capital x initial_pod_count in cash)
max_capital: 500              # an agent crossing this spawns a sibling
initial_pod_count: 2          # agents created on a fresh start...
initial_agent_styles: [dip_anytime, dip]   # ...and their styles, in order
max_position_pct: 0.40        # biggest single buy, as a share of the agent's money
dip_min_drop_pct: 3.0         # how far below its weekly high a coin must be
enforce_diversification: false  # true = two agents can't hold the same coin
regime_filter_enabled: false  # the market brake (see "The market brake")
```

Competition settings (`competition_king_position_pct` 0.40,
`competition_challenger_position_pct` 0.25, `competition_king_streak_bonus_pct`
0.02, `competition_goal_pct` 2.0), the per-coin limit (`max_single_coin_pct`
0.50) and the $10 take-profit (`crypto_take_profit_usd`) use the code
defaults unless you add them to the ConfigMap.

To change a setting on a running cluster:

```bash
kubectl -n trading get configmap trading-tier-config -o jsonpath='{.data.config\.yaml}' > /tmp/cfg.yaml
nano /tmp/cfg.yaml
kubectl -n trading create configmap trading-tier-config --from-file=config.yaml=/tmp/cfg.yaml --dry-run=client -o yaml | kubectl apply -f -
```

Then make the same change in `k8s/02-configmap-tiers.yaml`, or the next full
redeploy (`./run-all.sh`) will quietly put the old value back.

**Important:** changes take up to 60 seconds to reach the running pods. Verify
before assuming it didn't work:

```bash
kubectl -n trading exec deploy/controller -- cat /etc/trading-config/config.yaml
```

Restarting the Controller before that sync completes makes it read the old
values — a genuinely confusing failure mode.

---

## 9. Starting over

**With a new Alpaca paper account** (new keys), run from the project folder:

```bash
./reset-cluster.sh
```

It asks for the new key and secret (typing is hidden), checks them with Alpaca
and confirms the account has enough cash *before* changing anything, then
stops everything, saves the keys, clears the old account's records (agents,
trades, holdings, competition scores, value history), and starts back up with
fresh agents in their configured styles. It never touches your settings, and
it keeps the Claude spend history and the Telegram connection. Don't use the
older `reset-to-500.sh` — it overwrites your settings with a stale copy.

**Same account, just a clean ledger:** close any open positions first —
clearing the ledger doesn't sell anything, and untracked positions keep
using your cash:

```bash
kubectl -n trading exec deploy/controller -- python3 -c "
import alpaca_client
for r in alpaca_client.trading_client.close_all_positions(cancel_orders=True):
    print(r.symbol, r.status)
"
```

Then clear the ledger and restart:

```bash
kubectl -n trading scale deployment/controller --replicas=0
kubectl -n trading delete deployment -l app=trading-agent --ignore-not-found
kubectl -n trading exec postgres-0 -- psql -U trading -d trading -c "
  TRUNCATE agents, trades, capital_events, positions, decisions, market_scans,
           equity_snapshots, competition_baseline, competition_days, shortlist_cache
           RESTART IDENTITY CASCADE;
  UPDATE unallocated_pool SET balance = 0;"
kubectl -n trading scale deployment/controller --replicas=1
```

---

## 10. Common problems

**`Cannot connect to the Docker daemon`** — Docker Desktop isn't running, or
WSL Integration is off in its settings.

**`kind: command not found` in a new terminal** — PATH issue. Add
`/usr/local/bin` to your shell profile.

**Dashboard port-forward connects then says "connection refused"** — the port
inside the container doesn't match the Service. Check
`grep app.run dashboard/dashboard.py` matches the Service port (8095), rebuild
if not.

**Agents log "credit balance is too low"** — top up at console.anthropic.com.

**Agents log 401 or authentication errors from Alpaca** — your keys are wrong,
or you reset the paper account and they were invalidated.

**Bootstrap says "not seeding anything"** — `min_capital × initial_pod_count`
exceeds your account cash. Lower them or fund the account.

**Config changes appear to do nothing** — wait 60 seconds and check what the
pod actually has mounted, per section 8.

**No agent pods exist but the ledger lists agents** — the Controller only
creates agents when the ledger is empty. Either clear the ledger (section 9)
or spawn pods manually:

```bash
kubectl -n trading exec deploy/controller -- python3 -c "
import db, k8s_client
for a in db.list_active_agents():
    k8s_client.spawn_agent_pod(a['name'], a['strategy'])
    print('spawned', a['name'])
"
```

---

## A note before you start

This trades with fake money by default and should stay that way until you've
watched it run for several weeks and understand what it does.

It is a learning project, not a proven strategy. It can and will lose money.
The risk limits in it — stop-losses, position caps, daily loss limits — matter
more than anything else in the codebase, and loosening them to chase bigger
returns is how accounts get emptied. If the returns disappoint, that is
information about the strategy, not a reason to remove the safety rails.
