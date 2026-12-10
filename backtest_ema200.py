
import csv
import time
import requests
from datetime import datetime, timezone

# ==========================================
# SHADOW EMA200 BACKTEST - VERSION 2.0
# Market: Toobit Spot
# Symbol: ADAUSDT
# Timeframe: 4h
# Target: At least 50 completed trades
# ==========================================

BASE_URL = "https://api.toobit.com"
SYMBOL = "ADAUSDT"
INTERVAL = "4h"

LIMIT = 1000
MAX_CANDLES = 50000
MAX_PAGES = 60
TARGET_TRADES = 50

EXTENSION_PERCENT = 0.10
RETEST_PERCENT = 0.01
STOP_LOSS_PERCENT = 0.10
TAKE_PROFIT_PERCENT = 0.20

# Estimated fee per side: 0.1%
FEE_RATE = 0.001

CANDLE_MS = 4 * 60 * 60 * 1000
OUTPUT_FILE = "ema200_trades.csv"


def get_json_with_retry(url, params):
    for attempt in range(6):
        try:
            response = requests.get(
                url,
                params=params,
                timeout=30
            )

            if response.status_code == 429:
                reset = response.headers.get(
                    "X-Api-Limit-Reset-Timestamp"
                )
                retry_after = response.headers.get("Retry-After")

                if reset:
                    reset_value = float(reset)
                    if reset_value < 1_000_000_000_000:
                        reset_value *= 1000

                    wait = max(
                        1,
                        (reset_value - time.time() * 1000) / 1000
                    )
                elif retry_after:
                    wait = float(retry_after)
                else:
                    wait = min(15 * (2 ** attempt), 120)

                print(f"Rate limit. Waiting {wait:.1f} seconds...")
                time.sleep(wait)
                continue

            response.raise_for_status()
            return response.json()

        except Exception as exc:
            if attempt == 5:
                raise RuntimeError(
                    f"API request failed: {exc}"
                )

            wait = min(5 * (2 ** attempt), 60)
            print(f"Request error: {exc}")
            print(f"Retrying in {wait} seconds...")
            time.sleep(wait)

    raise RuntimeError("API request failed after retries")


def get_candles():
    url = BASE_URL + "/quote/v1/klines"

    end_time = int(time.time() * 1000)
    all_candles = {}

    print("Downloading historical candles...")
    print("Fetching data in batches of 1000...")

    for page in range(MAX_PAGES):

        params = {
            "symbol": SYMBOL,
            "interval": INTERVAL,
            "limit": LIMIT,
            "endTime": end_time
        }

        data = get_json_with_retry(url, params)

        if not isinstance(data, list) or not data:
            print("No more historical candles returned.")
            break

        page_candles = []

        for row in data:
            if len(row) < 5:
                continue

            try:
                candle = {
                    "time": int(row[0]),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4])
                }

                page_candles.append(candle)

            except (ValueError, TypeError):
                continue

        if not page_candles:
            break

        page_candles.sort(key=lambda x: x["time"])

        previous_count = len(all_candles)

        for candle in page_candles:
            all_candles[candle["time"]] = candle

        oldest_time = min(
            candle["time"] for candle in page_candles
        )

        new_count = len(all_candles) - previous_count

        print(
            f"Page {page + 1}: "
            f"{len(page_candles)} candles | "
            f"Total: {len(all_candles)}"
        )

        if new_count == 0:
            print("No older candles found. Stopping.")
            break

        if len(all_candles) >= MAX_CANDLES:
            print("Maximum candle limit reached.")
            break

        if oldest_time >= end_time:
            print("Historical pagination stopped: no progress.")
            break

        end_time = oldest_time - 1

        if len(data) < LIMIT:
            print("Reached the beginning of available history.")
            break

        time.sleep(0.25)

    candles = sorted(
        all_candles.values(),
        key=lambda x: x["time"]
    )

    # Remove currently forming candle
    now_ms = int(time.time() * 1000)

    candles = [
        c for c in candles
        if c["time"] + CANDLE_MS <= now_ms
    ]

    if len(candles) < 250:
        raise RuntimeError(
            f"Not enough historical candles: {len(candles)}"
        )

    print(f"\nTotal completed candles: {len(candles)}")

    first_date = datetime.fromtimestamp(
        candles[0]["time"] / 1000,
        timezone.utc
    )

    last_date = datetime.fromtimestamp(
        candles[-1]["time"] / 1000,
        timezone.utc
    )

    print(f"History starts: {first_date}")
    print(f"History ends:   {last_date}")

    return candles


def calculate_ema(values, period=200):
    multiplier = 2 / (period + 1)

    ema = []
    current = values[0]
    ema.append(current)

    for value in values[1:]:
        current = (
            value * multiplier
            + current * (1 - multiplier)
        )
        ema.append(current)

    return ema


def format_time(timestamp):
    return datetime.fromtimestamp(
        timestamp / 1000,
        timezone.utc
    ).strftime("%Y-%m-%d %H:%M")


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

        # 1. Wait for a close at least 10% above EMA200
        if not armed:

            if candle["close"] >= ema * (
                1 + EXTENSION_PERCENT
            ):
                armed = True
                extension_index = i

            i += 1
            continue

        # 2. Wait for EMA200 retest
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

        # 3. Entry at next candle open
        entry_index = i + 1
        entry = candles[entry_index]["open"]

        stop = entry * (1 - STOP_LOSS_PERCENT)
        target = entry * (1 + TAKE_PROFIT_PERCENT)

        result = "OPEN"
        exit_price = candles[-1]["close"]
        exit_index = len(candles) - 1

        # 4. Monitor trade until stop or target
        for j in range(entry_index, len(candles)):

            future = candles[j]

            hit_stop = future["low"] <= stop
            hit_target = future["high"] >= target

            # Conservative rule:
            # If both hit in one candle, count as LOSS.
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

        # Calculate return after estimated entry/exit fees
        net_return = (
            (exit_price / entry)
            * (1 - FEE_RATE)
            / (1 + FEE_RATE)
        ) - 1

        trade = {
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
        }

        trades.append(trade)

        print(
            f"Trade {len(trades)}: "
            f"{result} | "
            f"Return: {trade['net_return_percent']}%"
        )

        # No overlapping trades
        armed = False
        extension_index = None

        if result == "OPEN":
            break

        i = exit_index + 1

    return trades


def save_trades(trades):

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

    print(f"\nCSV saved: {OUTPUT_FILE}")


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

    print("\n" + "=" * 50)
    print("SHADOW EMA200 BACKTEST - REPORT")
    print("=" * 50)

    print(f"Symbol: {SYMBOL}")
    print(f"Timeframe: {INTERVAL}")
    print(f"Historical candles: {candle_count}")
    print(f"Target completed trades: {TARGET_TRADES}")
    print(f"Completed trades: {count}")
    print(f"Wins: {len(wins)}")
    print(f"Losses: {len(losses)}")

    if count:

        win_rate = len(wins) / count * 100

        returns = [
            t["net_return_percent"]
            for t in completed
        ]

        total_simple = sum(returns)

        equity = 1.0
        peak = 1.0
        max_drawdown = 0.0

        for trade_return in returns:

            equity *= 1 + trade_return / 100

            peak = max(peak, equity)

            drawdown = (peak - equity) / peak

            max_drawdown = max(
                max_drawdown,
                drawdown
            )

        compound_return = (equity - 1) * 100

        average_return = sum(returns) / count

        gross_profit = sum(
            t["net_return_percent"]
            for t in wins
        )

        gross_loss = abs(sum(
            t["net_return_percent"]
            for t in losses
        ))

        if gross_loss > 0:
            profit_factor = gross_profit / gross_loss
        elif gross_profit > 0:
            profit_factor = float("inf")
        else:
            profit_factor = 0

        print(f"\nWin rate: {win_rate:.2f}%")
        print(f"Simple sum of returns: {total_simple:.2f}%")
        print(f"Compounded return: {compound_return:.2f}%")
        print(f"Average return/trade: {average_return:.3f}%")
        print(f"Profit factor: {profit_factor:.3f}")
        print(f"Maximum drawdown: {max_drawdown * 100:.2f}%")

    else:
        print("\nNo completed trades found.")

    open_trades = [
        t for t in trades
        if t["result"] == "OPEN"
    ]

    if open_trades:
        print("\nAn unfinished trade remains.")
        print(open_trades[-1])

    if count >= TARGET_TRADES:
        print(
            f"\nTARGET ACHIEVED: "
            f"{count} completed trades."
        )
    else:
        print(
            f"\nTARGET NOT REACHED: "
            f"Only {count} completed trades."
        )
        print(
            "More historical data or another market "
            "may be needed."
        )

    print("=" * 50)


def main():

    print("Starting EMA200 historical backtest...")
    print(f"Target: At least {TARGET_TRADES} trades")

    candles = get_candles()

    print("\nCalculating EMA200...")
    print("Testing strategy...")

    trades = backtest(candles)

    save_trades(trades)

    print_report(trades, len(candles))


if __name__ == "__main__":
    main()
