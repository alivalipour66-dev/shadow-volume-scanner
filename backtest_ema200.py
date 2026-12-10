
import csv
import time
import requests
from datetime import datetime, timezone

# ==========================================
# SHADOW EMA200 BACKTEST V4
# ADAUSDT | 1H | TP 10% | SL 5%
# EMA200 extension: 5%
# ==========================================

BASE_URL = "https://api.toobit.com"
SYMBOL = "ADAUSDT"
INTERVAL = "1h"

LIMIT = 1000
MAX_PAGES = 60
MAX_CANDLES = 50000
TARGET_TRADES = 50

EXTENSION = 0.05
RETEST = 0.01
STOP_LOSS = 0.05
TAKE_PROFIT = 0.10

FEE_RATE = 0.001
CANDLE_MS = 60 * 60 * 1000

OUTPUT_FILE = "ema200_trades.csv"


def get_json(url, params):
    for attempt in range(6):
        try:
            response = requests.get(
                url,
                params=params,
                timeout=30
            )

            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                wait = (
                    float(retry_after)
                    if retry_after
                    else min(15 * (2 ** attempt), 120)
                )
                print(f"Rate limit. Waiting {wait}s")
                time.sleep(wait)
                continue

            response.raise_for_status()
            return response.json()

        except Exception as error:
            if attempt == 5:
                raise RuntimeError(f"API error: {error}")

            wait = min(5 * (2 ** attempt), 60)
            print(f"Request error: {error}")
            time.sleep(wait)

    raise RuntimeError("API request failed")


def format_time(timestamp):
    return datetime.fromtimestamp(
        timestamp / 1000,
        timezone.utc
    ).strftime("%Y-%m-%d %H:%M")


def get_candles():
    url = BASE_URL + "/quote/v1/klines"

    end_time = int(time.time() * 1000)
    all_candles = {}

    print("Downloading ADAUSDT 1h history...")

    for page in range(MAX_PAGES):

        params = {
            "symbol": SYMBOL,
            "interval": INTERVAL,
            "limit": LIMIT,
            "endTime": end_time
        }

        data = get_json(url, params)

        if not isinstance(data, list) or not data:
            print("No more candles.")
            break

        page_data = []

        for row in data:
            if len(row) < 5:
                continue

            try:
                page_data.append({
                    "time": int(row[0]),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4])
                })
            except (ValueError, TypeError):
                continue

        if not page_data:
            break

        page_data.sort(key=lambda x: x["time"])

        old_count = len(all_candles)

        for candle in page_data:
            all_candles[candle["time"]] = candle

        oldest = min(c["time"] for c in page_data)
        added = len(all_candles) - old_count

        print(
            f"Page {page + 1}: "
            f"{len(page_data)} candles | "
            f"Total: {len(all_candles)}"
        )

        if added == 0:
            print("No additional historical data.")
            break

        if len(all_candles) >= MAX_CANDLES:
            break

        end_time = oldest - 1

        if len(data) < LIMIT:
            print("Reached available historical data.")
            break

        time.sleep(0.25)

    candles = sorted(
        all_candles.values(),
        key=lambda x: x["time"]
    )

    now = int(time.time() * 1000)

    candles = [
        c for c in candles
        if c["time"] + CANDLE_MS <= now
    ]

    if len(candles) < 250:
        raise RuntimeError(
            f"Not enough candles: {len(candles)}"
        )

    print(f"\nTotal completed candles: {len(candles)}")
    print("First candle:", format_time(candles[0]["time"]))
    print("Last candle:", format_time(candles[-1]["time"]))

    return candles


def calculate_ema(values, period=200):
    multiplier = 2 / (period + 1)

    result = []
    current = values[0]

    for value in values:
        current = (
            value * multiplier
            + current * (1 - multiplier)
        )
        result.append(current)

    return result


def run_backtest(candles):

    closes = [c["close"] for c in candles]
    ema = calculate_ema(closes, 200)

    trades = []

    extensions = 0
    retests = 0
    confirmations = 0

    armed = False
    extension_index = None

    i = 200

    while i < len(candles) - 1:

        candle = candles[i]
        current_ema = ema[i]

        # 1. Price must close at least 5% above EMA200
        if not armed:

            if candle["close"] >= current_ema * (1 + EXTENSION):
                armed = True
                extension_index = i
                extensions += 1

            i += 1
            continue

        # 2. Price returns to EMA200 area
        touched = (
            candle["low"] <= current_ema * (1 + RETEST)
        )

        if not touched:
            i += 1
            continue

        retests += 1

        # 3. Bullish confirmation above EMA200
        bullish = (
            candle["close"] > candle["open"]
            and candle["close"] > current_ema
        )

        if not bullish:
            i += 1
            continue

        confirmations += 1

        # 4. Entry at next candle open
        entry_index = i + 1
        entry = candles[entry_index]["open"]

        stop = entry * (1 - STOP_LOSS)
        target = entry * (1 + TAKE_PROFIT)

        result = "OPEN"
        exit_price = candles[-1]["close"]
        exit_index = len(candles) - 1

        # 5. Check stop loss and take profit
        for j in range(entry_index, len(candles)):

            future = candles[j]

            hit_stop = future["low"] <= stop
            hit_target = future["high"] >= target

            # Conservative rule:
            # If both are touched in one candle, count loss.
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

        # Entry and exit fee approximation
        net_return = (
            (exit_price / entry)
            * (1 - FEE_RATE)
            / (1 + FEE_RATE)
        ) - 1

        trades.append({
            "extension_time": format_time(
                candles[extension_index]["time"]
            ),
            "entry_time": format_time(
                candles[entry_index]["time"]
            ),
            "entry": round(entry, 8),
            "stop": round(stop, 8),
            "target": round(target, 8),
            "exit": round(exit_price, 8),
            "result": result,
            "net_return_percent": round(
                net_return * 100, 3
            ),
            "bars_held": exit_index - entry_index
        })

        print(
            f"Trade {len(trades)}: "
            f"{result} | "
            f"{net_return * 100:.2f}%"
        )

        # No overlapping trades
        armed = False
        extension_index = None

        if result == "OPEN":
            break

        i = exit_index + 1

    print("\n========== SIGNAL DIAGNOSTICS ==========")
    print("5% extensions:", extensions)
    print("EMA retests:", retests)
    print("Bullish confirmations:", confirmations)
    print("Total trades:", len(trades))
    print("========================================")

    return trades


def save_csv(trades):

    fields = [
        "extension_time",
        "entry_time",
        "entry",
        "stop",
        "target",
        "exit",
        "result",
        "net_return_percent",
        "bars_held"
    ]

    with open(
        OUTPUT_FILE,
        "w",
        newline="",
        encoding="utf-8"
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=fields
        )

        writer.writeheader()
        writer.writerows(trades)

    print("\nCSV saved:", OUTPUT_FILE)


def print_report(trades, candle_count):

    completed = [
        t for t in trades
        if t["result"] in ("WIN", "LOSS")
    ]

    wins = [
        t for t in completed
        if t["result"] == "WIN"
    ]

    losses = [
        t for t in completed
        if t["result"] == "LOSS"
    ]

    count = len(completed)

    print("\n========== BACKTEST REPORT ==========")
    print("Symbol:", SYMBOL)
    print("Timeframe:", INTERVAL)
    print("Historical candles:", candle_count)
    print("Completed trades:", count)
    print("Wins:", len(wins))
    print("Losses:", len(losses))

    if count == 0:
        print("No completed trades.")
        return

    win_rate = len(wins) / count * 100

    returns = [
        t["net_return_percent"]
        for t in completed
    ]

    equity = 1.0
    peak = 1.0
    max_drawdown = 0.0

    for r in returns:

        equity *= 1 + r / 100
        peak = max(peak, equity)

        drawdown = (peak - equity) / peak

        max_drawdown = max(
            max_drawdown,
            drawdown
        )

    gross_profit = sum(
        t["net_return_percent"] for t in wins
    )

    gross_loss = abs(sum(
        t["net_return_percent"] for t in losses
    ))

    profit_factor = (
        gross_profit / gross_loss
        if gross_loss > 0
        else float("inf")
    )

    print(f"Win rate: {win_rate:.2f}%")
    print(f"Compounded return: {(equity - 1) * 100:.2f}%")
    print(f"Average return: {sum(returns) / count:.3f}%")
    print(f"Profit factor: {profit_factor:.3f}")
    print(f"Maximum drawdown: {max_drawdown * 100:.2f}%")

    if count >= TARGET_TRADES:
        print("\nTARGET ACHIEVED: 50 completed trades.")
    else:
        print(
            f"\nTARGET NOT REACHED: "
            f"{count} of {TARGET_TRADES} trades."
        )

    if any(t["result"] == "OPEN" for t in trades):
        print("An unfinished trade remains.")

    print("=====================================")


def main():

    print("SHADOW EMA200 BACKTEST V4")
    print("Symbol: ADAUSDT")
    print("Timeframe: 1h")
    print("EMA extension: 5%")
    print("Take profit: 10%")
    print("Stop loss: 5%")
    print("Target: 50 completed trades")

    candles = get_candles()

    trades = run_backtest(candles)

    save_csv(trades)

    print_report(trades, len(candles))


if __name__ == "__main__":
    main()
