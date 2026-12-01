"""
Compares strategies across several consecutive, non-overlapping historical
windows, so a result never gets trusted off one lucky (or unlucky) stretch of
history. A single-window result has already fooled this project once: an 8%
stop looked like a clear win on one window and lost in 3 of the other 4.

Every variant runs with trading costs charged unless its name says "if
trading were free" - those exist only to show how much costs matter. The paper
account DOES charge Alpaca's fee, so the with-costs rows are what both paper
and live results should be compared against. "Just hold Bitcoin" is included as a yardstick: a strategy that
can't beat doing nothing clever isn't earning its complexity.
"""
import argparse
import os
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "controller"))
os.environ.setdefault("ALPACA_API_KEY", "backtester-placeholder")
os.environ.setdefault("ALPACA_SECRET_KEY", "backtester-placeholder")

import major_coins  # noqa: E402

import data     # noqa: E402
import engine   # noqa: E402
import report   # noqa: E402

# (strategy, config overrides). Keep this list short - every extra variant is
# another chance for one to win by luck and look like an edge.
VARIANTS = {
    "momentum (live today)":        ("momentum", {}),
    "dip: 5% off high, 1-4% bounce": ("dip", {}),
    "dip: 8% off high, 1-4% bounce": ("dip", {"dip_min_drop_pct": 8}),
    "dip: 3% off high, 1-4% bounce": ("dip", {"dip_min_drop_pct": 3}),
    "momentum, if trading were free": ("momentum", {"cost_per_side_pct": 0}),
    "dip 5%, if trading were free":  ("dip", {"cost_per_side_pct": 0}),
}


def hold_btc(price_data, w_start, w_end):
    rows = [r for r in price_data.get("BTC/USD", []) if w_start.isoformat() <= r[0] <= w_end.isoformat()]
    return (rows[-1][1] - rows[0][1]) / rows[0][1] * 100 if len(rows) > 1 else 0.0


def main():
    parser = argparse.ArgumentParser(description="Compare strategies across multiple historical windows.")
    parser.add_argument("--window-days", type=int, default=60, help="length of each test window")
    parser.add_argument("--windows", type=int, default=6, help="how many consecutive windows to test")
    parser.add_argument("--cash", type=float, default=580.0, help="starting cash (one agent's share)")
    args = parser.parse_args()

    lookback_buffer = 260  # history needed before the first window for the 200-day average
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    start = end - timedelta(days=args.window_days * args.windows + lookback_buffer)

    symbols = list(major_coins.MAJOR_COINS)
    print(f"Fetching/caching {len(symbols)} coins, {start.date()} to {end.date()}...")
    price_data = data.fetch_daily_clean(symbols, start, end)
    missing = [s for s in symbols if not price_data.get(s)]
    print(f"Got data for {len(symbols) - len(missing)}/{len(symbols)} coins"
          + (f" (none for {', '.join(missing)})" if missing else "") + "\n")

    windows = []
    for i in range(args.windows):
        w_end = end - timedelta(days=args.window_days * (args.windows - 1 - i))
        windows.append(((w_end - timedelta(days=args.window_days)).date(), w_end.date()))

    results = {}
    for name, (strat, overrides) in VARIANTS.items():
        results[name] = []
        for w_start, w_end in windows:
            bt = engine.Backtest(price_data, w_start, w_end, strategy_name=strat,
                                 initial_cash=args.cash, cfg_overrides=overrides)
            curve, log = bt.run()
            s = report.summarize(curve, log, args.cash)
            s["days_in_cash_pct"] = bt.days_fully_in_cash / max(len(curve), 1) * 100
            results[name].append(s)

    w = 32
    print("RETURN PER WINDOW (each window is a separate 60-day stretch)")
    print("Strategy".ljust(w) + "".join(f"W{i + 1}".rjust(8) for i in range(args.windows))
          + "Avg".rjust(8) + "  Won")
    print("-" * (w + 8 * args.windows + 14))
    for name, ss in results.items():
        r = [s.get("total_return_pct", 0) for s in ss]
        print(name.ljust(w) + "".join(f"{x:+.1f}%".rjust(8) for x in r)
              + f"{sum(r) / len(r):+.1f}%".rjust(8) + f"  {sum(x > 0 for x in r)}/{len(r)}")
    btc = [hold_btc(price_data, a, b) for a, b in windows]
    print("just hold Bitcoin".ljust(w) + "".join(f"{x:+.1f}%".rjust(8) for x in btc)
          + f"{sum(btc) / len(btc):+.1f}%".rjust(8) + f"  {sum(x > 0 for x in btc)}/{len(btc)}")

    print()
    print("HOW IT TRADED (totals / averages across all windows)")
    print("Strategy".ljust(w) + "Trades".rjust(8) + "Win%".rjust(7) + "AvgWin".rjust(9)
          + "AvgLoss".rjust(9) + "WorstDip".rjust(10) + "  Days all-cash")
    for name, ss in results.items():
        n = len(ss)
        trades = sum(s.get("num_trades", 0) for s in ss)
        wins = sum(s.get("num_trades", 0) * s.get("win_rate_pct", 0) / 100 for s in ss)
        avg = lambda k: sum(s.get(k, 0) for s in ss) / n
        print(name.ljust(w) + f"{trades}".rjust(8) + f"{wins / trades * 100 if trades else 0:.0f}%".rjust(7)
              + f"${avg('avg_win'):.2f}".rjust(9) + f"${avg('avg_loss'):.2f}".rjust(9)
              + f"-{max(s.get('max_drawdown_pct', 0) for s in ss):.1f}%".rjust(10)
              + f"  {avg('days_in_cash_pct'):.0f}%")

    print()
    print("Windows tested (oldest to newest):")
    for i, (a, b) in enumerate(windows):
        print(f"  W{i + 1}: {a} to {b}   (Bitcoin {btc[i]:+.1f}%)")
    print()
    print("Read across the rows, not down one column. A strategy that only wins in")
    print("one window is luck, not an edge.")


if __name__ == "__main__":
    main()
