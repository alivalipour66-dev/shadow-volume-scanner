
import csv
import time
import requests
from datetime import datetime, timezone
from bisect import bisect_right

# =========================================================
# HYBRID EMA STRATEGY BACKTEST
# 4H trend filter + 1H entry
# =========================================================

BASE_URL = "https://api.toobit.com"

SYMBOL = "ADAUSDT"

INTERVAL_1H = "1h"
INTERVAL_4H = "4h"

LOOKBACK_DAYS = 1095
LIMIT = 1000

EMA_TREND = 200
EMA_TREND_SLOPE_BARS = 5
EMA_ENTRY = 50

VOLUME_PERIOD = 20
ATR_PERIOD = 14

PULLBACK_BAND = 0.005       # 0.5%
ATR_STOP_BUFFER = 0.20

RISK_REWARD = 2.0
FEE_RATE = 0.001            # 0.1% per side

REQUEST_TIMEOUT = 30
MAX_RETRIES = 5

OUTPUT_FILE = "ema200_trades.csv"


# =========================================================
# HTTP
# =========================================================

session = requests.Session()
session.headers.update({
    "User-Agent": "Shadow-EMA-Backtest/1.0"
})


def get_json(url, params=None):
    for attempt in range(MAX_RETRIES):
        try:
            response = session.get(
                url,
                params=params,
                timeout=REQUEST_TIMEOUT
            )

            if response.status_code == 429:
                reset = response.headers.get(
                    "X-Api-Limit-Reset-Timestamp"
                )

                wait_seconds = 30

                if reset:
                    try:
                        reset_value = int(reset)
                        now_ms = int(time.time() * 1000)

                        if reset_value > now_ms:
                            wait_seconds = max(
                                2,
                                min(120, (reset_value - now_ms) / 1000)
                            )
                    except ValueError:
                        pass

                print(
                    f"Rate limit received. Waiting "
                    f"{wait_seconds:.0f} seconds..."
                )
                time.sleep(wait_seconds)
                continue

            response.raise_for_status()
            return response.json()

        except requests.RequestException as error:
            if attempt == MAX_RETRIES - 1:
                raise RuntimeError(
                    f"API request failed: {error}"
                )

            wait_seconds = 2 ** attempt
            print(
                f"Request error: {error}. "
                f"Retrying in {wait_seconds}s..."
            )
            time.sleep(wait_seconds)

    raise RuntimeError("Maximum API retries exceeded.")


# =========================================================
# DOWNLOAD HISTORICAL CANDLES
# =========================================================

def download_klines(interval, interval_ms, start_ms, end_ms):

    url = BASE_URL + "/quote/v1/klines"

    all_rows = []
    current_start = start_ms

    while current_start < end_ms:

        params = {
            "symbol": SYMBOL,
            "interval": interval,
            "startTime": current_start,
            "endTime": end_ms,
            "limit": LIMIT
        }

        data = get_json(url, params)

        if not isinstance(data, list):
            raise RuntimeError(
                f"Unexpected API response for {interval}: {data}"
            )

        if not data:
            break

        valid_rows = []

        for row in data:
            if not isinstance(row, list) or len(row) < 6:
                continue

            try:
                candle = {
                    "time": int(row[0]),
                    "open": float(row[1]),
                    "high": float(row[2]),
                    "low": float(row[3]),
                    "close": float(row[4]),
                    "volume": float(row[5])
                }

                if candle["close"] <= 0:
                    continue

                valid_rows.append(candle)

            except (ValueError, TypeError):
                continue

        if not valid_rows:
            break

        all_rows.extend(valid_rows)

        last_time = max(x["time"] for x in valid_rows)
        next_start = last_time + interval_ms

        if next_start <= current_start:
            raise RuntimeError(
                f"Pagination did not advance for {interval}."
            )

        current_start = next_start

        print(
            f"{interval}: downloaded "
            f"{len(all_rows)} candles..."
        )

        if len(data) < LIMIT:
            break

        time.sleep(0.15)

    # Remove duplicates and sort
    unique = {}

    for candle in all_rows:
        unique[candle["time"]] = candle

    result = sorted(
        unique.values(),
        key=lambda x: x["time"]
    )

    # Only fully closed candles
    now_ms = int(time.time() * 1000)

    result = [
        candle for candle in result
        if candle["time"] + interval_ms <= now_ms
    ]

    return result


# =========================================================
# INDICATORS
# =========================================================

def calculate_ema(values, period):

    result = [None] * len(values)

    if len(values) < period:
        return result

    seed = sum(values[:period]) / period
    result[period - 1] = seed

    multiplier = 2 / (period + 1)
    previous = seed

    for i in range(period, len(values)):

        current = (
            values[i] * multiplier
            + previous * (1 - multiplier)
        )

        result[i] = current
        previous = current

    return result


def calculate_atr(candles, period):

    true_ranges = [None] * len(candles)

    for i in range(1, len(candles)):

        high = candles[i]["high"]
        low = candles[i]["low"]
        previous_close = candles[i - 1]["close"]

        tr = max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close)
        )

        true_ranges[i] = tr

    atr = [None] * len(candles)

    if len(candles) <= period:
        return atr

    first_values = true_ranges[1:period + 1]

    if any(x is None for x in first_values):
        return atr

    previous_atr = sum(first_values) / period
    atr[period] = previous_atr

    for i in range(period + 1, len(candles)):

        previous_atr = (
            previous_atr * (period - 1)
            + true_ranges[i]
        ) / period

        atr[i] = previous_atr

    return atr


# =========================================================
# TREND FILTER: 4H
# =========================================================

def trend_is_bullish(index, candles_4h, ema_4h):

    if index < EMA_TREND + EMA_TREND_SLOPE_BARS:
        return False

    current_ema = ema_4h[index]
    old_ema = ema_4h[index - EMA_TREND_SLOPE_BARS]

    if current_ema is None or old_ema is None:
        return False

    candle_close = candles_4h[index]["close"]

    return (
        candle_close > current_ema
        and current_ema > old_ema
    )


# =========================================================
# MAP EACH 1H SIGNAL TO LAST CLOSED 4H CANDLE
# =========================================================

def build_4h_mapping(candles_1h, candles_4h):

    four_hour_close_times = [
        candle["time"] + 4 * 60 * 60 * 1000
        for candle in candles_4h
    ]

    mapping = []

    for candle in candles_1h:

        signal_close_time = (
            candle["time"] + 60 * 60 * 1000
        )

        index = bisect_right(
            four_hour_close_times,
            signal_close_time
        ) - 1

        mapping.append(index)

    return mapping


# =========================================================
# BACKTEST
# =========================================================

def run_backtest(candles_1h, candles_4h):

    closes_1h = [x["close"] for x in candles_1h]
    closes_4h = [x["close"] for x in candles_4h]

    ema50 = calculate_ema(closes_1h, EMA_ENTRY)
    ema200_4h = calculate_ema(closes_4h, EMA_TREND)

    atr14 = calculate_atr(candles_1h, ATR_PERIOD)

    mapping = build_4h_mapping(
        candles_1h,
        candles_4h
    )

    trades = []

    stats = {
        "trend_pass": 0,
        "pullback_pass": 0,
        "bullish_pass": 0,
        "volume_pass": 0,
        "valid_entries": 0,
        "invalid_stops": 0
    }

    i = max(
        EMA_ENTRY,
        VOLUME_PERIOD,
        ATR_PERIOD + 1,
        10
    )

    while i < len(candles_1h) - 1:

        candle = candles_1h[i]

        # ---------------------------------------------
        # 1. Find the last fully closed 4H candle
        # ---------------------------------------------

        trend_index = mapping[i]

        if trend_index < 0:
            i += 1
            continue

        if not trend_is_bullish(
            trend_index,
            candles_4h,
            ema200_4h
        ):
            i += 1
            continue

        stats["trend_pass"] += 1

        # ---------------------------------------------
        # 2. EMA50 pullback
        # Low must be within +/- 0.5% of EMA50
        # ---------------------------------------------

        current_ema50 = ema50[i]

        if current_ema50 is None or current_ema50 <= 0:
            i += 1
            continue

        low_ratio = candle["low"] / current_ema50

        pullback_ok = (
            1 - PULLBACK_BAND
            <= low_ratio
            <= 1 + PULLBACK_BAND
        )

        if not pullback_ok:
            i += 1
            continue

        stats["pullback_pass"] += 1

        # ---------------------------------------------
        # 3. Bullish confirmation
        # ---------------------------------------------

        bullish_ok = (
            candle["close"] > candle["open"]
            and candle["close"] > current_ema50
        )

        if not bullish_ok:
            i += 1
            continue

        stats["bullish_pass"] += 1

        # ---------------------------------------------
        # 4. Volume confirmation
        # Compare with previous 20 candles only
        # ---------------------------------------------

        previous_volumes = [
            candles_1h[j]["volume"]
            for j in range(i - VOLUME_PERIOD, i)
        ]

        average_volume = (
            sum(previous_volumes) / VOLUME_PERIOD
        )

        if average_volume <= 0:
            i += 1
            continue

        volume_ok = (
            candle["volume"] > average_volume
        )

        if not volume_ok:
            i += 1
            continue

        stats["volume_pass"] += 1

        # ---------------------------------------------
        # 5. Entry at next candle open
        # ---------------------------------------------

        entry_index = i + 1
        entry_candle = candles_1h[entry_index]

        entry = entry_candle["open"]

        current_atr = atr14[i]

        if current_atr is None or current_atr <= 0:
            i += 1
            continue

        recent_lows = [
            candles_1h[j]["low"]
            for j in range(i - 4, i + 1)
        ]

        swing_low = min(recent_lows)

        stop = (
            swing_low
            - ATR_STOP_BUFFER * current_atr
        )

        if stop <= 0 or stop >= entry:
            stats["invalid_stops"] += 1
            i += 1
            continue

        risk = entry - stop

        target = (
            entry + risk * RISK_REWARD
        )

        stats["valid_entries"] += 1

        # ---------------------------------------------
        # 6. Simulate trade
        # ---------------------------------------------

        exit_price = None
        exit_time = None
        exit_reason = None
        exit_index = None

        for j in range(entry_index, len(candles_1h)):

            future = candles_1h[j]

            # Gap below stop: execute at candle open
            if future["open"] <= stop:

                exit_price = future["open"]
                exit_reason = "STOP_GAP"
                exit_index = j
                break

            # Stop and target both touched:
            # conservative assumption = stop first
            stop_hit = future["low"] <= stop
            target_hit = future["high"] >= target

            if stop_hit and target_hit:

                exit_price = stop
                exit_reason = "LOSS_BOTH_TOUCHED"
                exit_index = j
                break

            if stop_hit:

                exit_price = stop
                exit_reason = "LOSS"
                exit_index = j
                break

            if target_hit:

                exit_price = target
                exit_reason = "WIN"
                exit_index = j
                break

        # No completed exit before end of data
        if exit_price is None:
            break

        # ---------------------------------------------
        # 7. Fees and net return
        # ---------------------------------------------

        gross_return = (
            exit_price / entry - 1
        ) * 100

        net_return = (
            (
                exit_price * (1 - FEE_RATE)
            ) / (
                entry * (1 + FEE_RATE)
            ) - 1
        ) * 100

        risk_percent = (
            risk / entry
        ) * 100

        trade = {
            "entry_time": datetime.fromtimestamp(
                entry_candle["time"] / 1000,
                timezone.utc
            ).strftime("%Y-%m-%d %H:%M"),

            "exit_time": datetime.fromtimestamp(
                candles_1h[exit_index]["time"] / 1000,
                timezone.utc
            ).strftime("%Y-%m-%d %H:%M"),

            "entry": round(entry, 8),
            "stop": round(stop, 8),
            "target": round(target, 8),
            "exit": round(exit_price, 8),

            "result": exit_reason,
            "gross_return_percent": round(gross_return, 4),
            "net_return_percent": round(net_return, 4),
            "risk_percent": round(risk_percent, 4),

            "bars_held": exit_index - entry_index
        }

        trades.append(trade)

        print(
            f"Trade {len(trades)}: "
            f"{exit_reason} | "
            f"Net: {net_return:.2f}%"
        )

        # No overlapping trades
        i = exit_index + 1

    return trades, stats


# =========================================================
# SAVE CSV
# =========================================================

def save_trades(trades):

    if not trades:
        print("No completed trades. CSV will not be created.")
        return

    fieldnames = list(trades[0].keys())

    with open(
        OUTPUT_FILE,
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=fieldnames
        )

        writer.writeheader()
        writer.writerows(trades)

    print(f"\nCSV saved: {OUTPUT_FILE}")


# =========================================================
# PERFORMANCE REPORT
# =========================================================

def print_report(trades, stats):

    print("\n" + "=" * 55)
    print("SHADOW HYBRID EMA BACKTEST REPORT")
    print("=" * 55)

    print(f"Symbol: {SYMBOL}")
    print(f"Strategy: 4H trend + 1H entry")
    print(f"Completed trades: {len(trades)}")

    print("\nSignal diagnostics:")
    for key, value in stats.items():
        print(f"{key}: {value}")

    if not trades:
        print("\nNo completed trades.")
        return

    wins = [
        x for x in trades
        if x["net_return_percent"] > 0
    ]

    losses = [
        x for x in trades
        if x["net_return_percent"] <= 0
    ]

    win_rate = (
        len(wins) / len(trades)
    ) * 100

    total_net = sum(
        x["net_return_percent"]
        for x in trades
    )

    gross_profit = sum(
        x["net_return_percent"]
        for x in wins
    )

    gross_loss = abs(sum(
        x["net_return_percent"]
        for x in losses
    ))

    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    else:
        profit_factor = float("inf")

    equity = 1.0
    peak = 1.0
    max_drawdown = 0.0

    for trade in trades:

        equity *= (
            1 + trade["net_return_percent"] / 100
        )

        peak = max(peak, equity)

        drawdown = (
            (peak - equity) / peak
        ) * 100

        max_drawdown = max(
            max_drawdown,
            drawdown
        )

    compounded_return = (
        equity - 1
    ) * 100

    average_win = (
        sum(x["net_return_percent"] for x in wins)
        / len(wins)
        if wins else 0
    )

    average_loss = (
        sum(x["net_return_percent"] for x in losses)
        / len(losses)
        if losses else 0
    )

    print("\nPerformance:")
    print(f"Wins: {len(wins)}")
    print(f"Losses: {len(losses)}")
    print(f"Win rate: {win_rate:.2f}%")
    print(f"Average win: {average_win:.2f}%")
    print(f"Average loss: {average_loss:.2f}%")
    print(f"Profit factor: {profit_factor:.3f}")
    print(f"Sum of net trade returns: {total_net:.2f}%")
    print(f"Compounded net return: {compounded_return:.2f}%")
    print(f"Maximum drawdown: {max_drawdown:.2f}%")

    print("\nImportant:")
    print("Returns assume full capital per trade.")
    print("No slippage is included.")
    print("Fees are estimated at 0.1% per side.")
    print("=" * 55)


# =========================================================
# MAIN
# =========================================================

def main():

    print("=" * 55)
    print("SHADOW HYBRID EMA BACKTEST")
    print("=" * 55)

    now_ms = int(time.time() * 1000)

    start_ms = (
        now_ms - LOOKBACK_DAYS * 24 * 60 * 60 * 1000
    )

    print("\nDownloading 1H candles...")

    candles_1h = download_klines(
        INTERVAL_1H,
        60 * 60 * 1000,
        start_ms,
        now_ms
    )

    print(
        f"1H candles received: {len(candles_1h)}"
    )

    print("\nDownloading 4H candles...")

    candles_4h = download_klines(
        INTERVAL_4H,
        4 * 60 * 60 * 1000,
        start_ms,
        now_ms
    )

    print(
        f"4H candles received: {len(candles_4h)}"
    )

    if len(candles_1h) < 1000:
        raise RuntimeError(
            "Not enough 1H candles for a reliable test."
        )

    if len(candles_4h) < 300:
        raise RuntimeError(
            "Not enough 4H candles for EMA200."
        )

    print("\nData period:")
    print(
        datetime.fromtimestamp(
            candles_1h[0]["time"] / 1000,
            timezone.utc
        )
    )
    print(
        datetime.fromtimestamp(
            candles_1h[-1]["time"] / 1000,
            timezone.utc
        )
    )

    trades, stats = run_backtest(
        candles_1h,
        candles_4h
    )

    save_trades(trades)
    print_report(trades, stats)


if __name__ == "__main__":
    main()
