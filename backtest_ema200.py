
import csv
import time
import requests
from datetime import datetime, timezone
from bisect import bisect_right

# ============================================================
# SHADOW HYBRID EMA BACKTEST
# 4H trend filter + 1H entry
# ============================================================

BASE_URL = "https://api.toobit.com"
SYMBOL = "ADAUSDT"

INTERVAL_1H = "1h"
INTERVAL_4H = "4h"

HOUR_MS = 60 * 60 * 1000
FOUR_HOURS_MS = 4 * HOUR_MS

LOOKBACK_DAYS = 1095
WARMUP_DAYS = 100

# Toobit maximum is 1000. Use 900 per request.
REQUEST_LIMIT = 900

EMA_TREND = 200
EMA_TREND_SLOPE_BARS = 5
EMA_ENTRY = 50

VOLUME_PERIOD = 20
ATR_PERIOD = 14

PULLBACK_BAND = 0.005
ATR_STOP_BUFFER = 0.20
RISK_REWARD = 2.0

FEE_RATE = 0.001
OUTPUT_FILE = "ema200_trades.csv"

REQUEST_TIMEOUT = 30
MAX_RETRIES = 5

session = requests.Session()
session.headers.update({
    "User-Agent": "Shadow-Hybrid-EMA-Backtest/2.0"
})


# ============================================================
# API REQUEST
# ============================================================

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
                        reset_ms = int(reset)
                        now_ms = int(time.time() * 1000)

                        if reset_ms > now_ms:
                            wait_seconds = min(
                                180,
                                max(2, (reset_ms - now_ms) / 1000)
                            )
                    except ValueError:
                        pass

                print(
                    f"API rate limit. Waiting "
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


# ============================================================
# DOWNLOAD HISTORICAL CANDLES IN SMALL TIME WINDOWS
# ============================================================

def download_klines(interval, interval_ms, start_ms, end_ms):

    url = BASE_URL + "/quote/v1/klines"

    all_rows = []

    current_start = start_ms
    chunk_duration = REQUEST_LIMIT * interval_ms

    request_number = 0

    while current_start < end_ms:

        chunk_end = min(
            current_start + chunk_duration - 1,
            end_ms
        )

        params = {
            "symbol": SYMBOL,
            "interval": interval,
            "startTime": current_start,
            "endTime": chunk_end,
            "limit": REQUEST_LIMIT
        }

        data = get_json(url, params)

        if not isinstance(data, list):
            raise RuntimeError(
                f"Unexpected {interval} API response: {data}"
            )

        request_number += 1

        if len(data) > REQUEST_LIMIT:
            raise RuntimeError(
                f"API returned more than {REQUEST_LIMIT} candles."
            )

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

                if (
                    candle["time"] < start_ms
                    or candle["time"] > end_ms
                ):
                    continue

                if (
                    candle["open"] <= 0
                    or candle["high"] <= 0
                    or candle["low"] <= 0
                    or candle["close"] <= 0
                    or candle["volume"] < 0
                ):
                    continue

                if candle["high"] < candle["low"]:
                    continue

                all_rows.append(candle)

            except (ValueError, TypeError, IndexError):
                continue

        print(
            f"{interval}: request {request_number}, "
            f"received {len(data)}, "
            f"valid total {len(all_rows)}"
        )

        # Move to the next non-overlapping time window.
        current_start = chunk_end + 1

        time.sleep(0.15)

    # Remove duplicate candle timestamps.
    unique = {}

    for candle in all_rows:
        unique[candle["time"]] = candle

    result = sorted(
        unique.values(),
        key=lambda item: item["time"]
    )

    # Remove candles that have not fully closed.
    now_ms = int(time.time() * 1000)

    result = [
        candle for candle in result
        if candle["time"] + interval_ms <= now_ms
    ]

    return result


# ============================================================
# INDICATORS
# ============================================================

def calculate_ema(values, period):

    result = [None] * len(values)

    if len(values) < period:
        return result

    # SMA seed for EMA initialization.
    previous = sum(values[:period]) / period
    result[period - 1] = previous

    multiplier = 2 / (period + 1)

    for i in range(period, len(values)):

        previous = (
            values[i] * multiplier
            + previous * (1 - multiplier)
        )

        result[i] = previous

    return result


def calculate_atr(candles, period):

    result = [None] * len(candles)
    true_ranges = [None] * len(candles)

    for i in range(1, len(candles)):

        high = candles[i]["high"]
        low = candles[i]["low"]
        previous_close = candles[i - 1]["close"]

        true_ranges[i] = max(
            high - low,
            abs(high - previous_close),
            abs(low - previous_close)
        )

    if len(candles) <= period:
        return result

    initial = true_ranges[1:period + 1]

    if any(value is None for value in initial):
        return result

    previous_atr = sum(initial) / period
    result[period] = previous_atr

    for i in range(period + 1, len(candles)):

        previous_atr = (
            previous_atr * (period - 1)
            + true_ranges[i]
        ) / period

        result[i] = previous_atr

    return result


# ============================================================
# 4H TREND FILTER
# ============================================================

def trend_is_bullish(index, candles_4h, ema_4h):

    if index < EMA_TREND + EMA_TREND_SLOPE_BARS:
        return False

    current_ema = ema_4h[index]
    old_ema = ema_4h[index - EMA_TREND_SLOPE_BARS]

    if current_ema is None or old_ema is None:
        return False

    close_price = candles_4h[index]["close"]

    return (
        close_price > current_ema
        and current_ema > old_ema
    )


# ============================================================
# MAP 1H CANDLES TO THE LAST FULLY CLOSED 4H CANDLE
# ============================================================

def build_4h_mapping(candles_1h, candles_4h):

    four_hour_close_times = [
        candle["time"] + FOUR_HOURS_MS
        for candle in candles_4h
    ]

    mapping = []

    for candle in candles_1h:

        one_hour_close_time = candle["time"] + HOUR_MS

        index = bisect_right(
            four_hour_close_times,
            one_hour_close_time
        ) - 1

        mapping.append(index)

    return mapping


# ============================================================
# BACKTEST ENGINE
# ============================================================

def run_backtest(candles_1h, candles_4h, test_start_ms):

    closes_1h = [
        candle["close"] for candle in candles_1h
    ]

    closes_4h = [
        candle["close"] for candle in candles_4h
    ]

    ema50 = calculate_ema(closes_1h, EMA_ENTRY)
    ema200_4h = calculate_ema(closes_4h, EMA_TREND)
    atr14 = calculate_atr(candles_1h, ATR_PERIOD)

    mapping = build_4h_mapping(
        candles_1h,
        candles_4h
    )

    trades = []

    stats = {
        "candles_checked": 0,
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

        # Only count signals inside the requested test period.
        signal_close_time = candle["time"] + HOUR_MS

        if signal_close_time < test_start_ms:
            i += 1
            continue

        stats["candles_checked"] += 1

        # -----------------------------------------------
        # 1. 4H trend filter
        # -----------------------------------------------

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

        # -----------------------------------------------
        # 2. Pullback near 1H EMA50
        # -----------------------------------------------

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

        # -----------------------------------------------
        # 3. Bullish confirmation candle
        # -----------------------------------------------

        bullish_ok = (
            candle["close"] > candle["open"]
            and candle["close"] > current_ema50
        )

        if not bullish_ok:
            i += 1
            continue

        stats["bullish_pass"] += 1

        # -----------------------------------------------
        # 4. Volume greater than previous 20-bar average
        # -----------------------------------------------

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

        if candle["volume"] <= average_volume:
            i += 1
            continue

        stats["volume_pass"] += 1

        # -----------------------------------------------
        # 5. Entry at next candle open
        # -----------------------------------------------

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

        target = entry + risk * RISK_REWARD

        stats["valid_entries"] += 1

        # -----------------------------------------------
        # 6. Simulate trade until stop or target
        # -----------------------------------------------

        exit_price = None
        exit_reason = None
        exit_index = None

        for j in range(entry_index, len(candles_1h)):

            future = candles_1h[j]

            # Gap below stop: assume execution at open.
            if future["open"] <= stop:

                exit_price = future["open"]
                exit_reason = "STOP_GAP"
                exit_index = j
                break

            stop_hit = future["low"] <= stop
            target_hit = future["high"] >= target

            # Conservative handling when both are touched.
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

        # Ignore unfinished trades at the end of history.
        if exit_price is None:
            break

        # -----------------------------------------------
        # 7. Fees and returns
        # -----------------------------------------------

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
            f"Trade {len(trades)} | "
            f"{exit_reason} | "
            f"Net: {net_return:.2f}%"
        )

        # Do not open overlapping trades.
        i = exit_index + 1

    return trades, stats


# ============================================================
# SAVE CSV
# ============================================================

CSV_FIELDS = [
    "entry_time",
    "exit_time",
    "entry",
    "stop",
    "target",
    "exit",
    "result",
    "gross_return_percent",
    "net_return_percent",
    "risk_percent",
    "bars_held"
]


def save_trades(trades):

    with open(
        OUTPUT_FILE,
        "w",
        newline="",
        encoding="utf-8-sig"
    ) as file:

        writer = csv.DictWriter(
            file,
            fieldnames=CSV_FIELDS
        )

        writer.writeheader()
        writer.writerows(trades)

    print(f"\nCSV saved: {OUTPUT_FILE}")


# ============================================================
# PERFORMANCE REPORT
# ============================================================

def print_report(trades, stats, candles_1h):

    print("\n" + "=" * 60)
    print("SHADOW HYBRID EMA BACKTEST REPORT")
    print("=" * 60)

    print(f"Symbol: {SYMBOL}")
    print("Strategy: 4H trend + 1H entry")
    print(f"Completed trades: {len(trades)}")

    if candles_1h:
        first_time = datetime.fromtimestamp(
            candles_1h[0]["time"] / 1000,
            timezone.utc
        )

        last_time = datetime.fromtimestamp(
            candles_1h[-1]["time"] / 1000,
            timezone.utc
        )

        print(f"Downloaded data: {first_time} to {last_time}")

    print("\nSignal diagnostics:")

    for key, value in stats.items():
        print(f"{key}: {value}")

    if not trades:
        print("\nNo completed trades.")
        print("=" * 60)
        return

    wins = [
        trade for trade in trades
        if trade["net_return_percent"] > 0
    ]

    losses = [
        trade for trade in trades
        if trade["net_return_percent"] <= 0
    ]

    win_rate = len(wins) / len(trades) * 100

    gross_profit = sum(
        trade["net_return_percent"]
        for trade in wins
    )

    gross_loss = abs(sum(
        trade["net_return_percent"]
        for trade in losses
    ))

    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    elif gross_profit > 0:
        profit_factor = float("inf")
    else:
        profit_factor = 0

    average_win = (
        sum(x["net_return_percent"] for x in wins) / len(wins)
        if wins else 0
    )

    average_loss = (
        sum(x["net_return_percent"] for x in losses) / len(losses)
        if losses else 0
    )

    # Compound returns and calculate drawdown.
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

    compounded_return = (equity - 1) * 100

    sum_returns = sum(
        trade["net_return_percent"]
        for trade in trades
    )

    print("\nPerformance:")
    print(f"Wins: {len(wins)}")
    print(f"Losses: {len(losses)}")
    print(f"Win rate: {win_rate:.2f}%")
    print(f"Average win: {average_win:.2f}%")
    print(f"Average loss: {average_loss:.2f}%")
    print(f"Profit factor: {profit_factor:.3f}")
    print(f"Sum of net trade returns: {sum_returns:.2f}%")
    print(f"Compounded return: {compounded_return:.2f}%")
    print(f"Maximum drawdown: {max_drawdown:.2f}%")

    print("\nAssumptions:")
    print(f"Fee per side: {FEE_RATE * 100:.2f}%")
    print("Slippage: not included")
    print("Position sizing: 100% of equity per trade")
    print("Same-candle stop/target: stop counted first")
    print("=" * 60)


# ============================================================
# MAIN
# ============================================================

def main():

    print("=" * 60)
    print("SHADOW HYBRID EMA BACKTEST")
    print("=" * 60)

    now_ms = int(time.time() * 1000)

    test_start_ms = (
        now_ms - LOOKBACK_DAYS * 24 * HOUR_MS
    )

    download_start_ms = (
        test_start_ms - WARMUP_DAYS * 24 * HOUR_MS
    )

    print("\nDownloading 1H candles...")

    candles_1h = download_klines(
        INTERVAL_1H,
        HOUR_MS,
        download_start_ms,
        now_ms
    )

    print(
        f"\nTotal 1H candles: {len(candles_1h)}"
    )

    print("\nDownloading 4H candles...")

    candles_4h = download_klines(
        INTERVAL_4H,
        FOUR_HOURS_MS,
        download_start_ms,
        now_ms
    )

    print(
        f"\nTotal 4H candles: {len(candles_4h)}"
    )

    # Minimum data checks.
    if len(candles_1h) < 1000:
        raise RuntimeError(
            "Not enough 1H candles. "
            "Check API history availability and pagination."
        )

    if len(candles_4h) < 300:
        raise RuntimeError(
            "Not enough 4H candles for EMA200."
        )

    # Detect major gaps in downloaded data.
    gaps_1h = 0

    for i in range(1, len(candles_1h)):
        if (
            candles_1h[i]["time"]
            - candles_1h[i - 1]["time"]
        ) > HOUR_MS:
            gaps_1h += 1

    gaps_4h = 0

    for i in range(1, len(candles_4h)):
        if (
            candles_4h[i]["time"]
            - candles_4h[i - 1]["time"]
        ) > FOUR_HOURS_MS:
            gaps_4h += 1

    print("\nData quality:")
    print(f"1H gaps: {gaps_1h}")
    print(f"4H gaps: {gaps_4h}")

    print("\nRunning backtest...")

    trades, stats = run_backtest(
        candles_1h,
        candles_4h,
        test_start_ms
    )

    save_trades(trades)

    print_report(
        trades,
        stats,
        candles_1h
    )


if __name__ == "__main__":
    main()
