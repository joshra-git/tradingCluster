"""
Day-by-day replay of one agent against real historical daily prices, using
the production functions for everything deterministic:
  - candidate ranking   major_coins.rank_by_momentum (via strategy.momentum)
  - market regime       market_regime.score_from_closes / exposure_multiplier
  - sizing & vetoes     risk.validate_proposal (25% of total capital, dip-buy
                        guardrail, daily loss limit)
  - exits               risk.compute_stop (trailing stop + profit give-back
                        guard) and risk.take_profit_price ($10 take-profit)
strategy.py stands in for Claude's judgement.

Simplifications, stated plainly rather than hidden:
- One agent, not the spawn/cull population.
- Buys fill at the day's close (the decision is made after seeing the day).
- Daily bars only, so the order of the day's high and low is unknown. Exits
  are resolved pessimistically and in this order:
    1. if the day's low reaches the stop set by YESTERDAY's peak -> sold at
       that stop (assumed to happen before any rise, even if the high would
       also have hit the take-profit);
    2. otherwise if the day's high reaches the take-profit -> sold there;
    3. otherwise the peak is raised to the day's high, and if the day closes
       below the stop that new peak implies, it's sold at that stop - the
       close is by definition after the high, so the price must have fallen
       through the stop on the way down.
  The real system checks every 60 seconds; this is coarser and leans against
  the strategy, not for it.
- The 24h guardrail uses a daily approximation: change = today's close vs
  yesterday's, pullback = today's close vs today's high.
- Trading costs are charged on every buy and sell at cost_per_side_pct
  (Alpaca's 0.25% taker fee plus about half the typical bid/ask gap). Alpaca
  charges that fee on the paper account too, so the default is what BOTH
  paper and live should look like; cost_per_side_pct=0 is a what-if only.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "controller"))
# major_coins/market_regime transitively import alpaca_client, whose module
# code builds client objects from these env vars. Only pure functions are used
# here, never a network call, so placeholders keep the backtester standalone.
os.environ.setdefault("ALPACA_API_KEY", "backtester-placeholder")
os.environ.setdefault("ALPACA_SECRET_KEY", "backtester-placeholder")

import market_regime  # noqa: E402
import risk           # noqa: E402
import tier_config    # noqa: E402

import strategy  # noqa: E402

# Settings the backtest needs that production doesn't have, plus the live
# values where the ConfigMap differs from tier_config.DEFAULTS.
BACKTEST_DEFAULTS = {
    "stop_pct": 7.5,                       # median stop Claude actually sets on live buys
    "cost_per_side_pct": 0.40,             # 0.25% fee + ~0.15% half-spread
    "crypto_min_pullback_from_high_pct": 1,  # live ConfigMap value
}


class Backtest:
    def __init__(self, price_data, start_date, end_date, strategy_name="momentum",
                 initial_cash=499.0, cfg_overrides=None):
        """price_data: {symbol: [(date_str, close, high, low), ...]}, oldest first."""
        self.price_data = price_data
        self.dates = sorted({d for rows in price_data.values() for d, *_ in rows
                              if start_date.isoformat() <= d <= end_date.isoformat()})
        self.cfg = {**tier_config.DEFAULTS, **BACKTEST_DEFAULTS, **(cfg_overrides or {})}
        self.pick = strategy.STRATEGIES[strategy_name]
        self.initial_cash = initial_cash
        self.cash = initial_cash
        self.positions = {}   # symbol -> {qty, entry, hwm, cost}
        self.equity_curve = []
        self.trade_log = []
        self.days_fully_in_cash = 0
        self._idx = {s: {d: i for i, (d, *_r) in enumerate(rows)} for s, rows in price_data.items()}

    def _history(self, s, d):
        i = self._idx[s].get(d)
        return None if i is None else self.price_data[s][:i + 1]

    def _sell(self, d, s, price, reason):
        p = self.positions.pop(s)
        c = self.cfg["cost_per_side_pct"] / 100
        proceeds = p["qty"] * price * (1 - c)
        self.cash += proceeds
        pnl = proceeds - p["cost"]
        self.trade_log.append({"date": d, "side": "sell", "symbol": s, "qty": p["qty"],
                               "price": price, "pnl": pnl, "reason": reason})
        return pnl

    def _check_exits(self, d):
        realised = 0.0
        cfg = self.cfg
        for s in list(self.positions):
            h = self._history(s, d)
            if not h:
                continue
            p = self.positions[s]
            # Like live (app._crypto_exit_price): exits are judged on what a
            # sale would really return per coin - market price minus costs -
            # against the cost-inclusive entry. Thresholds come back in that
            # "net" space; _sell() takes a market price, so divide by (1 - c).
            c = cfg["cost_per_side_pct"] / 100
            close, high, low = (x * (1 - c) for x in h[-1][1:4])
            stop, _, _ = risk.compute_stop(p["entry"], p["entry"], p["qty"], p["hwm"],
                                           cfg["stop_pct"], "crypto", cfg)
            tp = risk.take_profit_price(p["entry"], p["qty"], "crypto", cfg)
            if low <= stop:
                realised += self._sell(d, s, min(stop, high) / (1 - c), "stop")
                continue
            if tp is not None and high >= tp:
                realised += self._sell(d, s, tp / (1 - c), "take profit")
                continue
            p["hwm"] = max(p["hwm"], high)
            stop, _, locked = risk.compute_stop(p["entry"], close, p["qty"], p["hwm"],
                                                cfg["stop_pct"], "crypto", cfg)
            if close <= stop:
                realised += self._sell(d, s, stop / (1 - c), "give-back guard" if locked else "stop")
        return realised

    def _held_value(self, d):
        total = 0.0
        for s, p in self.positions.items():
            h = self._history(s, d)
            total += p["qty"] * (h[-1][1] if h else p["entry"])
        return total

    def run(self):
        anchor = market_regime.CRYPTO_ANCHOR
        symbols = list(self.price_data)
        max_slots = max(1, round(1 / self.cfg["max_position_pct"]))
        c = self.cfg["cost_per_side_pct"] / 100

        for d in self.dates:
            todays_pnl = self._check_exits(d)

            anchor_h = self._history(anchor, d) or []
            regime = market_regime.score_from_closes(
                anchor, [r[1] for r in anchor_h[-260:]],
                {s: [r[1] for r in (self._history(s, d) or [])[-60:]] for s in symbols})
            mult = (market_regime.exposure_multiplier(regime["score"], self.cfg)
                    if self.cfg.get("regime_filter_enabled", True) else 1.0)

            if mult > 0 and len(self.positions) < max_slots:
                history = {s: h for s in symbols if (h := self._history(s, d))}
                scaled = {**self.cfg, "max_position_pct": self.cfg["max_position_pct"] * mult}
                for s in self.pick(history, self.cfg):
                    if len(self.positions) >= max_slots:
                        break
                    if s in self.positions:
                        continue
                    rows = history[s]
                    _, close, high, _low = rows[-1]
                    prev = rows[-2][1] if len(rows) > 1 else close
                    stats = {"change_24h_pct": (close - prev) / prev * 100,
                             "pullback_from_high_pct": (high - close) / high * 100}
                    equity = self.cash + self._held_value(d)
                    proposal = {"symbol": s, "side": "buy", "asset_class": "crypto",
                                "qty": equity / close, "stop_loss_pct": self.cfg["stop_pct"],
                                "ref_price": close, "stats_24h": stats}
                    ok, _why, qty = risk.validate_proposal(
                        {"current_balance": self.cash, "position_value": self._held_value(d)},
                        proposal, scaled, todays_pnl=todays_pnl,
                        account_day_trade_count=0, claimed_symbols=[])
                    spend = qty * close * (1 + c) if ok else 0
                    if not ok or qty <= 0 or spend < self.cfg["min_cash_to_act"] or spend > self.cash:
                        continue
                    self.cash -= spend
                    # entry is cost per coin INCLUDING the buying cost, as live books it.
                    self.positions[s] = {"qty": qty, "entry": spend / qty, "hwm": spend / qty,
                                         "cost": spend}
                    self.trade_log.append({"date": d, "side": "buy", "symbol": s, "qty": qty,
                                           "price": close, "pnl": None, "reason": None})

            if not self.positions:
                self.days_fully_in_cash += 1
            self.equity_curve.append((d, self.cash + self._held_value(d)))

        # Close anything still open at the last price so results compare fairly.
        last = self.dates[-1] if self.dates else None
        for s in list(self.positions):
            h = self._history(s, last)
            if h:
                self._sell(last, s, h[-1][1], "end of test")
        if self.equity_curve:
            self.equity_curve[-1] = (last, self.cash)
        return self.equity_curve, self.trade_log
