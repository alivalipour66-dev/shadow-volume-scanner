
import csv
import time
import requests
from datetime import datetime, timezone

# ==========================================
# SHADOW EMA200 BACKTEST
# Strategy: +10% extension, EMA200 retest
# Market: Toobit Spot
# Version: 1.0
# ==========================================

BASE_URL = "https://api.toobit.com"
SYMBOL = "ADAUSDT"
INTERVAL = "4h"
LIMIT = 1000

EXTENSION_PERCENT = 0.10
RETEST_PERCENT = 0.01
STOP_LOSS_PERCENT = 0.10
TAKE_PROFIT_PERCENT = 0.20

# Assumed fee per side. Adjust to your actual Toobit fee.
FEE_RATE = 0.001

OUTPUT_FILE = "ema200_trades.csv"


def get_candles():
    url = BASE_URL + "/quote/v1/klines"
    params = {
        "symbol": SYMBOL,
        "interval": INTERVAL,
        "limit": LIMIT
    }

    for attempt in range(6):
        try:
            response = requests.get(
                url,
                params=params,
                timeout=30
            )

            if response.status_code == 429:
                wait = min(15 * (2 ** attempt), 120)
                print(f"Rate limited. Waiting {wait}s...")
                time.sleep(wait)
                continue

            response.raise_for_status()
            data = response.json()

            if not isinstance(data, list) or not data:
                raise RuntimeError("Invalid candle response")

            candles = []

            for row in data:
                if len(row) < 5:
                    continue

                candles.append({
                    "time": int(row[0]),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4])
                })

            candles.sort(key=lambda x: x["time"])

            # Remove the currently forming candle
            now_ms = int(time.time() * 1000)
            candles = [
                c for c in candles
                if c["time"] + 4 * 60 * 60 * 1000 <= now_ms
            ]

            if len(candles) < 250:
                raise RuntimeError("Not enough historical candles")

            return candles

        except Exception as exc:
            if attempt == 5:
                raise RuntimeError(
                    f"Could not download candles: {exc}"
                )
            time.sleep(5)

    raise RuntimeError("Candle download failed")


def calculate_ema(values, period=200):
    multiplier = 2 / (period + 1)
    ema = []
    current = values[0]

    for value in values:
        current = (value * multiplier) + (
            current * (1 - multiplier)
        )
        ema.append(current)

    return ema


def backtest(candles):
    closes = [c["close"] for c in candles]
    ema_values = calculate_ema(closes, 200)

    trades = []
    armed = False
    extension_index = None
    i = 200

    while i < len(candles) - 1:

        candle = candles[i]
        ema = ema_values[i]

        # Step 1: price must close at least 10% above EMA200
        if not armed:
            if candle["close"] >= ema * (
                1 + EXTENSION_PERCENT
            ):
                armed = True
                extension_index = i

            i += 1
            continue

        # Step 2: wait for a retest of EMA200
        touched_ema = (
            candle["low"] <= ema * (1 + RETEST_PERCENT)
        )

        bullish_confirmation = (
            candle["close"] > candle["open"]
            and candle["close"] > ema
        )

        if not (touched_ema and bullish_confirmation):
            i += 1
            continue

        # Entry at next candle open
        entry_index = i + 1
        entry = candles[entry_index]["open"]

        stop = entry * (1 - STOP_LOSS_PERCENT)
        target = entry * (1 + TAKE_PROFIT_PERCENT)

        result = "OPEN"
        exit_price = candles[-1]["close"]
        exit_index = len(candles) - 1

        # Step 3: monitor future candles
        for j in range(entry_index, len(candles)):
            future = candles[j]

            hit_stop = future["low"] <= stop
            hit_target = future["high"] >= target

            # Conservative rule: stop wins if both touched
            if hit_stop:
                result = "LOSS"
                exit_price = stop
                exit_index = j
                break

            if hit_target:
                result = "WIN"
                exit_price = target
                exit_index = j
                break

        # Net return after estimated entry and exit fees
        net_return = (
            (exit_price / entry) *
            (1 - FEE_RATE) /
            (1 + FEE_RATE)
        ) - 1

        trades.append({
            "extension_time": datetime.fromtimestamp(
                candles[extension_index]["time"] / 1000,
                timezone.utc
            ).strftime("%Y-%m-%d %H:%M"),
            "entry_time": datetime.fromtimestamp(
                candles[entry_index]["time"] / 1000,
                timezone.utc
            ).strftime("%Y-%m-%d %H:%M"),
            "entry": round(entry, 8),
            "stop": round(stop, 8),
            "target": round(target, 8),
            "exit": round(exit_price, 8),
            "result": result,
            "net_return_percent": round(net_return * 100, 3),
            "bars_held": exit_index - entry_index
        })

        # Do not open overlapping trades.
        # Wait for a new +10% extension.
        armed = False
        extension_index = None

        # If trade is still open, no future result is known.
        if result == "OPEN":
            break

        i = exit_index + 1

    return trades


def save_trades(trades):
    if not trades:
        return

    with open(
        OUTPUT_FILE,
        "w",
        newline="",
        encoding="utf-8"
    ) as file:
        writer = csv.DictWriter(
            file,
            fieldnames=list(trades[0].keys())
        )
        writer.writeheader()
        writer.writerows(trades)


def print_report(trades):
    completed = [
        t for t in trades
        if t["result"] in ("WIN", "LOSS")
    ]

    wins = [t for t in completed if t["result"] == "WIN"]
    losses = [t for t in completed if t["result"] == "LOSS"]

    count = len(completed)

    print("\n" + "=" * 45)
    print("SHADOW EMA200 BACKTEST REPORT")
    print("=" * 45)

    print(f"Symbol: {SYMBOL}")
    print(f"Timeframe: {INTERVAL}")
    print(f"Historical candles: {LIMIT}")
    print(f"Total signals: {len(trades)}")
    print(f"Completed trades: {count}")
    print(f"Wins: {len(wins)}")
    print(f"Losses: {len(losses)}")

    if count:
        win_rate = len(wins) / count * 100
        total_return = sum(
            t["net_return_percent"] for t in completed
        )

        average_return = total_return / count

        print(f"Win rate: {win_rate:.2f}%")
        print(f"Net return sum: {total_return:.2f}%")
        print(f"Average net return/trade: {average_return:.3f}%")

    else:
        print("No completed trades found.")

    open_trades = [
        t for t in trades if t["result"] == "OPEN"
    ]

    if open_trades:
        print("\nAn open trade remains:")
        print(open_trades[-1])

    print("=" * 45)
    print(f"Trade details saved to: {OUTPUT_FILE}")


def main():
    print("Downloading Toobit historical candles...")
    candles = get_candles()

    print(f"Downloaded {len(candles)} completed candles.")
    print("Calculating EMA200 and testing strategy...")

    trades = backtest(candles)

    save_trades(trades)
    print_report(trades)


if __name__ == "__main__":
    main()
