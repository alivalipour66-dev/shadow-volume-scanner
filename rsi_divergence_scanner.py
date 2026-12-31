
import os
import json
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
COINGECKO_URL = "https://api.coingecko.com/api/v3"

TIMEFRAME = "4h"
CANDLE_INTERVAL_MS = 4 * 60 * 60 * 1000
CANDLE_LIMIT = 200

RSI_PERIOD = 14

PIVOT_LEFT = 3
PIVOT_RIGHT = 3

MIN_GAP = 5
MAX_GAP = 30

MIN_PRICE_LOWER_LOW = 1.0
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
    "User-Agent": "RSI-Divergence-Scanner/2.0"
})


def api_get(url, params=None):

    response = session.get(
        url,
        params=params,
        timeout=30
    )

    response.raise_for_status()

    return response.json()


# =========================================================
# TOOBIT API
# =========================================================

def toobit_get(path, params=None):

    return api_get(
        BASE_URL + path,
        params
    )


def get_server_time():

    data = toobit_get("/api/v1/time")

    return int(data["serverTime"])


# =========================================================
# GET ACTIVE SPOT USDT SYMBOLS
# =========================================================

def get_symbols():

    data = toobit_get("/api/v1/exchangeInfo")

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

    data = toobit_get(
        "/quote/v1/klines",
        params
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

    first = pivots[-2]
    second = pivots[-1]

    gap = second["index"] - first["index"]

    if not MIN_GAP <= gap <= MAX_GAP:
        return None

    latest_index = len(candles) - 1

    pivot_age = latest_index - second["index"]

    if pivot_age > MAX_PIVOT_AGE:
        return None

    price_drop_percent = (
        (first["price"] - second["price"])
        / first["price"]
    ) * 100

    if price_drop_percent < MIN_PRICE_LOWER_LOW:
        return None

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
# COINGECKO MARKET DATA
# =========================================================

_coin_list_cache = None
_market_data_cache = {}


def get_coingecko_coin_list():

    global _coin_list_cache

    if _coin_list_cache is not None:
        return _coin_list_cache

    logger.info("Downloading CoinGecko coin list")

    data = api_get(
        COINGECKO_URL + "/coins/list",
        params={
            "include_platform": "false"
        }
    )

    if not isinstance(data, list):
        raise ValueError("Invalid CoinGecko coin list")

    _coin_list_cache = data

    logger.info(
        "CoinGecko coin list loaded: %s",
        len(data)
    )

    return _coin_list_cache


def get_market_data(symbol):

    base_symbol = symbol[:-4].upper()

    if base_symbol in _market_data_cache:
        return _market_data_cache[base_symbol]

    coins = get_coingecko_coin_list()

    matches = [
        coin for coin in coins
        if coin.get("symbol", "").upper() == base_symbol
    ]

    # Avoid incorrect data when multiple coins share a symbol
    if len(matches) != 1:

        logger.warning(
            "CoinGecko symbol is missing or ambiguous: %s (%s matches)",
            base_symbol,
            len(matches)
        )

        _market_data_cache[base_symbol] = None

        return None

    coin_id = matches[0].get("id")

    if not coin_id:
        return None

    data = api_get(
        COINGECKO_URL + "/coins/markets",
        params={
            "vs_currency": "usd",
            "ids": coin_id,
            "per_page": 1,
            "page": 1
        }
    )

    if not isinstance(data, list) or len(data) != 1:
        return None

    coin = data[0]

    price = coin.get("current_price")
    market_cap = coin.get("market_cap")

    if price is None or market_cap is None:
        return None

    if price <= 0 or market_cap <= 0:
        return None

    result = {
        "price": float(price),
        "market_cap": float(market_cap)
    }

    _market_data_cache[base_symbol] = result

    return result


# =========================================================
# FORMATTING MARKET VALUES
# =========================================================

def format_usd(value):

    if value >= 1_000_000_000_000:
        return f"${value / 1_000_000_000_000:.2f}T"

    if value >= 1_000_000_000:
        return f"${value / 1_000_000_000:.2f}B"

    if value >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"

    if value >= 1_000:
        return f"${value:,.2f}"

    if value >= 1:
        return f"${value:,.4f}"

    return f"${value:.8f}"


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

def format_signal(symbol, market_data):

    base_symbol = symbol[:-4].upper()

    price = format_usd(market_data["price"])

    market_cap = format_usd(market_data["market_cap"])

    return (
        "🟢 <b>RSI BULLISH DIVERGENCE 4H</b>\n\n"
        f"Coin: <b>{base_symbol}</b>\n"
        f"Market Cap: <b>{market_cap}</b>\n"
        f"Price: <b>{price}</b>"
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
    skipped_market_data = 0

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

                market_data = get_market_data(result_symbol)

                if market_data is None:

                    skipped_market_data += 1

                    logger.warning(
                        "Signal skipped due to missing or ambiguous market data: %s",
                        result_symbol
                    )

                    continue

                message = format_signal(
                    result_symbol,
                    market_data
                )

                send_telegram(message)

                sent_signals.add(signal_id)

                state["sent_signals"] = sorted(
                    sent_signals
                )

                save_state(state)

                found += 1

                logger.info(
                    "New RSI bullish divergence sent: %s",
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
    logger.info("Skipped market data: %s", skipped_market_data)
    logger.info("New signals sent: %s", found)
    logger.info("--------------------------------")

    if errors:
        logger.warning(
            "%s symbols could not be fully checked. "
            "They must not be treated as signal-free.",
            errors
        )


if __name__ == "__main__":
    main()
