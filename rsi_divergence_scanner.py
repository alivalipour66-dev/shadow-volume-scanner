
import os
import json
import time
import logging
from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry


# =========================================================
# CONFIGURATION
# =========================================================

BASE_URL = "https://api.toobit.com"

TIMEFRAME = "4h"
CANDLE_INTERVAL_MS = 4 * 60 * 60 * 1000
CANDLE_LIMIT = 200

RSI_PERIOD = 14

PIVOT_LEFT = 3
PIVOT_RIGHT = 3

MIN_GAP = 5
MAX_GAP = 30

MIN_PRICE_LOWER_LOW = 1.0       # percent
MIN_RSI_HIGHER_LOW = 5.0

MAX_PIVOT_AGE = 6

MAX_WORKERS = 4

STATE_FILE = "rsi_divergence_state.json"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")


# =========================================================
# LOGGING
# =========================================================

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s"
)

logger = logging.getLogger("RSI_DIVERGENCE")


# =========================================================
# HTTP SESSION
# =========================================================

session = requests.Session()

retry_strategy = Retry(
    total=4,
    backoff_factor=1,
    status_forcelist=[429, 500, 502, 503, 504],
    allowed_methods=["GET", "POST"]
)

adapter = HTTPAdapter(max_retries=retry_strategy)

session.mount("https://", adapter)
session.mount("http://", adapter)

session.headers.update({
    "User-Agent": "RSI-Divergence-Scanner/1.0"
})


def api_get(path, params=None):
    url = BASE_URL + path

    response = session.get(
        url,
        params=params,
        timeout=20
    )

    response.raise_for_status()

    return response.json()


# =========================================================
# SERVER TIME
# =========================================================

def get_server_time():

    data = api_get("/api/v1/time")

    return int(data["serverTime"])


# =========================================================
# GET ALL ACTIVE SPOT USDT SYMBOLS
# =========================================================

def get_symbols():

    data = api_get("/api/v1/exchangeInfo")

    symbols = []

    for item in data.get("symbols", []):

        symbol = item.get("symbol", "")
        status = item.get("status", "")
        quote_asset = item.get("quoteAsset", "")

        if (
            status == "TRADING"
            and quote_asset == "USDT"
            and symbol.endswith("USDT")
        ):
            symbols.append(symbol)

    symbols = sorted(set(symbols))

    logger.info(
        "Active Spot USDT symbols found: %s",
        len(symbols)
    )

    return symbols


# =========================================================
# GET CLOSED 4H CANDLES
# =========================================================

def get_candles(symbol, server_time):

    start_time = server_time - (
        CANDLE_LIMIT * CANDLE_INTERVAL_MS
    )

    params = {
        "symbol": symbol,
        "interval": TIMEFRAME,
        "startTime": start_time,
        "endTime": server_time,
        "limit": CANDLE_LIMIT
    }

    data = api_get(
        "/quote/v1/klines",
        params=params
    )

    if not isinstance(data, list):
        raise ValueError("Unexpected candle response")

    candles = []

    for candle in data:

        if not isinstance(candle, list) or len(candle) < 5:
            continue

        open_time = int(candle[0])

        # Ignore unfinished candles
        if open_time + CANDLE_INTERVAL_MS > server_time:
            continue

        candles.append({
            "time": open_time,
            "open": float(candle[1]),
            "high": float(candle[2]),
            "low": float(candle[3]),
            "close": float(candle[4])
        })

    candles.sort(key=lambda x: x["time"])

    return candles


# =========================================================
# WILDER RSI
# =========================================================

def calculate_rsi(closes, period=14):

    if len(closes) <= period:
        return [None] * len(closes)

    rsi = [None] * len(closes)

    gains = []
    losses = []

    for i in range(1, period + 1):

        change = closes[i] - closes[i - 1]

        gains.append(max(change, 0))
        losses.append(max(-change, 0))

    avg_gain = sum(gains) / period
    avg_loss = sum(losses) / period

    def get_value(gain, loss):

        if loss == 0:
            return 100.0

        rs = gain / loss

        return 100 - (100 / (1 + rs))

    rsi[period] = get_value(
        avg_gain,
        avg_loss
    )

    for i in range(period + 1, len(closes)):

        change = closes[i] - closes[i - 1]

        gain = max(change, 0)
        loss = max(-change, 0)

        avg_gain = (
            (avg_gain * (period - 1)) + gain
        ) / period

        avg_loss = (
            (avg_loss * (period - 1)) + loss
        ) / period

        rsi[i] = get_value(
            avg_gain,
            avg_loss
        )

    return rsi


# =========================================================
# FIND CONFIRMED SWING LOWS
# =========================================================

def find_pivot_lows(candles, rsi_values):

    pivots = []

    total = len(candles)

    for i in range(
        PIVOT_LEFT,
        total - PIVOT_RIGHT
    ):

        if rsi_values[i] is None:
            continue

        current_low = candles[i]["low"]

        left_lows = [
            candles[j]["low"]
            for j in range(i - PIVOT_LEFT, i)
        ]

        right_lows = [
            candles[j]["low"]
            for j in range(i + 1, i + PIVOT_RIGHT + 1)
        ]

        # Strict pivot: no equal or lower neighboring low
        if not all(current_low < value for value in left_lows):
            continue

        if not all(current_low < value for value in right_lows):
            continue

        pivots.append({
            "index": i,
            "time": candles[i]["time"],
            "price": current_low,
            "rsi": rsi_values[i]
        })

    return pivots


# =========================================================
# CHECK REGULAR BULLISH DIVERGENCE
# =========================================================

def detect_divergence(candles):

    if len(candles) < 60:
        return None

    closes = [
        candle["close"]
        for candle in candles
    ]

    rsi_values = calculate_rsi(
        closes,
        RSI_PERIOD
    )

    pivots = find_pivot_lows(
        candles,
        rsi_values
    )

    if len(pivots) < 2:
        return None

    # Use the latest two confirmed pivot lows
    first = pivots[-2]
    second = pivots[-1]

    gap = second["index"] - first["index"]

    if not MIN_GAP <= gap <= MAX_GAP:
        return None

    latest_index = len(candles) - 1

    pivot_age = latest_index - second["index"]

    if pivot_age > MAX_PIVOT_AGE:
        return None

    # Price must make a lower low
    price_drop_percent = (
        (first["price"] - second["price"])
        / first["price"]
    ) * 100

    if price_drop_percent < MIN_PRICE_LOWER_LOW:
        return None

    # RSI must make a higher low
    rsi_difference = second["rsi"] - first["rsi"]

    if rsi_difference < MIN_RSI_HIGHER_LOW:
        return None

    return {
        "first": first,
        "second": second,
        "gap": gap,
        "price_drop": price_drop_percent,
        "rsi_difference": rsi_difference,
        "pivot_age": pivot_age
    }


# =========================================================
# TELEGRAM
# =========================================================

def send_telegram(message):

    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Telegram secrets are missing")

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_TOKEN}/sendMessage"
    )

    response = session.post(
        url,
        json={
            "chat_id": TELEGRAM_CHAT_ID,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True
        },
        timeout=20
    )

    response.raise_for_status()

    result = response.json()

    if not result.get("ok"):
        raise RuntimeError("Telegram rejected the message")

    return True


# =========================================================
# STATE MANAGEMENT
# =========================================================

def load_state():

    if not os.path.exists(STATE_FILE):
        return {"sent_signals": []}

    with open(STATE_FILE, "r", encoding="utf-8") as file:
        data = json.load(file)

    if not isinstance(data, dict):
        raise ValueError("Invalid state file")

    if not isinstance(data.get("sent_signals"), list):
        raise ValueError("Invalid sent_signals state")

    return data


def save_state(state):

    temporary_file = STATE_FILE + ".tmp"

    with open(
        temporary_file,
        "w",
        encoding="utf-8"
    ) as file:

        json.dump(
            state,
            file,
            indent=2
        )

    os.replace(
        temporary_file,
        STATE_FILE
    )


# =========================================================
# FORMAT SIGNAL
# =========================================================

def format_signal(symbol, signal, number):

    first = signal["first"]
    second = signal["second"]

    first_date = datetime.fromtimestamp(
        first["time"] / 1000,
        tz=timezone.utc
    ).strftime("%Y-%m-%d %H:%M UTC")

    second_date = datetime.fromtimestamp(
        second["time"] / 1000,
        tz=timezone.utc
    ).strftime("%Y-%m-%d %H:%M UTC")

    return (
        "🟢 <b>RSI BULLISH DIVERGENCE 4H</b>\n"
        f"Signal #{number:03d}\n\n"
        f"Pair: <b>{symbol}</b>\n"
        "Market: TOOBIT SPOT\n"
        "Timeframe: 4H\n\n"
        "📉 <b>PRICE LOWS</b>\n"
        f"First: {first['price']:.10g}\n"
        f"Second: {second['price']:.10g}\n"
        f"Lower low: {signal['price_drop']:.2f}%\n\n"
        "📊 <b>RSI LOWS</b>\n"
        f"First RSI: {first['rsi']:.2f}\n"
        f"Second RSI: {second['rsi']:.2f}\n"
        f"Higher low: +{signal['rsi_difference']:.2f}\n\n"
        "📌 <b>CONFIRMATION</b>\n"
        f"First pivot: {first_date}\n"
        f"Second pivot: {second_date}\n"
        f"Distance: {signal['gap']} candles\n"
        f"Pivot age: {signal['pivot_age']} candles\n\n"
        "⚠️ Screening alert only. "
        "Not a guaranteed buy signal."
    )


# =========================================================
# PROCESS ONE SYMBOL
# =========================================================

def process_symbol(symbol, server_time):

    candles = get_candles(
        symbol,
        server_time
    )

    if len(candles) < 60:
        return symbol, None

    signal = detect_divergence(candles)

    return symbol, signal


# =========================================================
# MAIN SCANNER
# =========================================================

def main():

    logger.info("Starting RSI Bullish Divergence Scanner")

    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        raise RuntimeError("Telegram secrets are missing")

    state = load_state()

    sent_signals = set(
        state["sent_signals"]
    )

    server_time = get_server_time()

    symbols = get_symbols()

    if not symbols:
        raise RuntimeError("No active Spot USDT symbols found")

    found = 0
    errors = 0
    checked = 0

    with ThreadPoolExecutor(
        max_workers=MAX_WORKERS
    ) as executor:

        futures = {
            executor.submit(
                process_symbol,
                symbol,
                server_time
            ): symbol

            for symbol in symbols
        }

        for future in as_completed(futures):

            symbol = futures[future]

            try:

                result_symbol, signal = future.result()

                checked += 1

                if signal is None:
                    continue

                first_time = signal["first"]["time"]
                second_time = signal["second"]["time"]

                signal_id = (
                    f"{result_symbol}_"
                    f"{first_time}_"
                    f"{second_time}"
                )

                if signal_id in sent_signals:
                    continue

                number = len(sent_signals) + 1

                message = format_signal(
                    result_symbol,
                    signal,
                    number
                )

                send_telegram(message)

                sent_signals.add(signal_id)

                state["sent_signals"] = sorted(
                    sent_signals
                )

                save_state(state)

                found += 1

                logger.info(
                    "New bullish divergence: %s",
                    result_symbol
                )

            except Exception as error:

                errors += 1

                logger.exception(
                    "Error scanning %s: %s",
                    symbol,
                    error
                )

    logger.info("--------------------------------")
    logger.info("Scan completed")
    logger.info("Total symbols: %s", len(symbols))
    logger.info("Successfully checked: %s", checked)
    logger.info("Errors: %s", errors)
    logger.info("New signals: %s", found)
    logger.info("--------------------------------")

    if errors:
        logger.warning(
            "%s symbols could not be fully checked. "
            "They must not be treated as signal-free.",
            errors
        )


if __name__ == "__main__":
    main()
