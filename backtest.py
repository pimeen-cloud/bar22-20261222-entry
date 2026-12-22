#!/usr/bin/env python3
"""Offline backtest of main.py's Bot on a make.fun kit dev dataset.

Usage: python3 backtest.py <kit-dir>

Simulates the house market model approximately: orders decided on bar
k fill at bar k+1's open, moved by 5 bps slippage plus constant-product
price impact against that bar's pool depth, with a 10 bps fee. The
final position is flattened at the last close. Also reports an
equal-weight buy-and-hold over the same window for comparison.
"""

import gzip
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from main import Bot

FEE = 0.0010
SLIPPAGE = 0.0005
CAPITAL = 10000.0


def load(kit):
    manifest = json.load(open(os.path.join(kit, "dataset", "manifest.json")))
    series = {}
    for entry in manifest["symbols"]:
        rows = [
            json.loads(line)
            for line in gzip.open(os.path.join(kit, "dataset", entry["file"]), "rt")
        ]
        scale = 10 ** entry["price_scale"]
        series[entry["symbol"]] = {
            "info": entry,
            "o": [int(r["o"]) / scale for r in rows],
            "c": [int(r["c"]) / scale for r in rows],
            "c_raw": [int(r["c"]) for r in rows],
            "impact": [
                sum(1.0 / (int(d) / 1e6) for d in r["o_depth"]) for r in rows
            ],
        }
    return series


def run_bot(series, start=0, length=None):
    symbols = sorted(series)
    n = length or len(series[symbols[0]]["c"])
    hello = {
        "symbols": [
            {
                "symbol": s,
                "price_scale": series[s]["info"]["price_scale"],
                "qty_scale": series[s]["info"]["qty_scale"],
            }
            for s in symbols
        ],
        "capital": {"quote_scale": 6},
        "caps": {"max_orders_per_bar": 16, "max_weight_bps": 2500},
        "fees": {"min_notional_quote_units": "1000000"},
    }
    bot = Bot(hello)
    cash = CAPITAL
    qty = {s: 0.0 for s in symbols}  # in whole units
    trades = 0
    peak = CAPITAL
    max_dd = 0.0
    pending = []
    for i in range(start, start + n):
        for order in pending:  # fills at this bar's open
            s = order["symbol"]
            open_price = series[s]["o"][i]
            if order["side"] == "sell":
                units = int(order["qty"]) / (10 ** series[s]["info"]["qty_scale"])
                units = min(units, qty[s])
                value = units * open_price
                cash += value * (1 - SLIPPAGE - value * series[s]["impact"][i]) * (1 - FEE)
                qty[s] -= units
                trades += 1
            else:
                spend = int(order["notional_quote_units"]) / 1e6
                spend = min(spend, cash)
                if spend <= 0:
                    continue
                got = spend * (1 - FEE) / (
                    open_price * (1 + SLIPPAGE + spend * series[s]["impact"][i])
                )
                qty[s] += got
                cash -= spend
                trades += 1
        pending = []
        equity = cash + sum(qty[s] * series[s]["c"][i] for s in symbols)
        peak = max(peak, equity)
        max_dd = max(max_dd, 1 - equity / peak)
        if i == start + n - 1:
            break
        batch = {
            "seq": i - start,
            "bars": [
                {"symbol": s, "c": str(series[s]["c_raw"][i])} for s in symbols
            ],
            "account": {
                "cash_quote_units": str(int(cash * 1e6)),
                "equity_quote_units": str(int(equity * 1e6)),
                "positions": [
                    {
                        "symbol": s,
                        "qty": str(int(qty[s] * 10 ** series[s]["info"]["qty_scale"])),
                    }
                    for s in symbols
                    if qty[s] > 0
                ],
            },
        }
        pending = bot.on_batch(batch)
    last = start + n - 1
    final = cash
    for s in symbols:
        value = qty[s] * series[s]["c"][last]
        final += value * (1 - SLIPPAGE - value * series[s]["impact"][last]) * (1 - FEE)
    return final - CAPITAL, max_dd, trades


def buy_and_hold(series, start=0, length=None):
    symbols = sorted(series)
    n = length or len(series[symbols[0]]["c"])
    per = CAPITAL / len(symbols)
    total = 0.0
    for s in symbols:
        units = per * (1 - FEE) / (
            series[s]["o"][start + 1]
            * (1 + SLIPPAGE + per * series[s]["impact"][start + 1])
        )
        value = units * series[s]["c"][start + n - 1]
        total += value * (1 - SLIPPAGE - value * series[s]["impact"][start + n - 1]) * (1 - FEE)
    return total - CAPITAL


def main():
    kit = sys.argv[1]
    series = load(kit)
    bars = len(series[sorted(series)[0]]["c"])
    pnl, dd, trades = run_bot(series)
    print("dev window: %d hourly bars, capital %.0f USDC" % (bars, CAPITAL))
    print("bot         net PnL %+.2f USDC  max drawdown %.2f%%  trades %d" % (pnl, dd * 100, trades))
    print("buy-and-hold net PnL %+.2f USDC (equal weight)" % buy_and_hold(series))
    if bars >= 72:
        bot_roll, bh_roll = [], []
        for i in range(bars - 72 + 1):
            bot_roll.append(run_bot(series, i, 72)[0])
            bh_roll.append(buy_and_hold(series, i, 72))
        beat = sum(1 for a, b in zip(bot_roll, bh_roll) if a > b) / len(bot_roll)
        print(
            "rolling 72h windows (%d): bot median %+.2f, buy-and-hold median %+.2f, "
            "bot ahead in %.0f%% of windows, bot worst %+.2f"
            % (len(bot_roll), statistics.median(bot_roll), statistics.median(bh_roll), beat * 100, min(bot_roll))
        )


if __name__ == "__main__":
    main()
