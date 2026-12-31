
import os
import json
import time
import requests

from pathlib import Path
from datetime import datetime, timezone

# ==========================================
# GREEN INVERTED HAMMER SCANNER 2.5
# MEXC DATA -> TOOBIT SPOT
# TIMEFRAMES: 4H + 1D
# ==========================================

MEXC = "https://api.mexc.com"
TOOBIT = "https://api.toobit.com"
COINGECKO = "https://api.coingecko.com/api/v3"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

TIMEFRAMES = {
    "4h": "4H",
    "1d": "1D"
}

CANDLE_LIMIT = 3

# ORIGINAL HAMMER FILTERS - UNCHANGED
BODY_MAX_RATIO = 0.25
UPPER_WICK_MULTIPLIER = 5.0

TIMEOUT = 20
REQUEST_DELAY = 0.15

STATE_FILE = Path("hammer_state.json")

session = requests.Session()
session.headers.update({
    "User-Agent": "GreenInvertedHammerScanner/2.5"
})

_coin_list_cache = None
_market_data_cache = {}


# ==========================================
# TIME
# ==========================================

def utc_now():
    return datetime.now(timezone.utc)


def today_utc():
    return utc_now().strftime("%Y-%m-%d")


# ==========================================
# STATE
# ==========================================

def load_state():

    default = {
        "date": today_utc(),
        "next_number": 1,
        "last_candle_by_symbol": {}
    }

    if not STATE_FILE.exists():
        return default

    try:
        with STATE_FILE.open("r", encoding="utf-8") as f:
            state = json.load(f)

        if not isinstance(state, dict):
            return default

        if not isinstance(
            state.get("last_candle_by_symbol"), dict
        ):
            state["last_candle_by_symbol"] = {}

        state.setdefault("next_number", 1)

        if state.get("date") != today_utc():
            state["date"] = today_utc()
            state["next_number"] = 1

        return state

    except Exception as exc:
        print("State error:", exc)
        return default


def save_state(state):

    temp = Path("hammer_state.tmp")

    with temp.open("w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)

    temp.replace(STATE_FILE)


# ==========================================
# HTTP
# ==========================================

def get_json(url, params=None):

    for attempt in range(5):

        try:
            response = session.get(
                url,
                params=params,
                timeout=TIMEOUT
            )

            if response.status_code in (418, 429):
                wait = 10 * (attempt + 1)
                print(f"Rate limit. Waiting {wait}s...")
                time.sleep(wait)
                continue

            response.raise_for_status()
            return response.json()

        except requests.exceptions.RequestException:

            if attempt == 4:
                raise

            time.sleep(3 * (attempt + 1))

    raise RuntimeError("API request failed")


# ==========================================
# COINGECKO MARKET DATA
# ==========================================

def get_coingecko_coin_list():

    global _coin_list_cache

    if _coin_list_cache is not None:
        return _coin_list_cache

    print("Loading CoinGecko coin list...")

    data = get_json(
        f"{COINGECKO}/coins/list",
        params={
            "include_platform": "false"
        }
    )

    if not isinstance(data, list):
        raise ValueError("Invalid CoinGecko coin list")

    _coin_list_cache = data

    print("CoinGecko coin list loaded:", len(data))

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

    # Skip ambiguous symbols to avoid incorrect coin data
    if len(matches) != 1:

        print(
            f"Ambiguous or missing CoinGecko symbol: "
            f"{base_symbol} ({len(matches)} matches)"
        )

        _market_data_cache[base_symbol] = None
        return None

    coin_id = matches[0].get("id")

    if not coin_id:
        return None

    data = get_json(
        f"{COINGECKO}/coins/markets",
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


# ==========================================
# FORMAT USD
# ==========================================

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


# ==========================================
# TELEGRAM
# ==========================================

def send_telegram(message):

    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets missing")

    url = (
        f"https://api.telegram.org/"
        f"bot{TELEGRAM_TOKEN}/sendMessage"
    )

    response = session.post(
        url,
        data={
            "chat_id": CHAT_ID,
            "text": message
        },
        timeout=TIMEOUT
    )

    response.raise_for_status()

    if not response.json().get("ok"):
        raise RuntimeError("Telegram message failed")


# ==========================================
# TOOBIT SYMBOLS
# ==========================================

def load_toobit_symbols():

    info = get_json(
        f"{TOOBIT}/api/v1/exchangeInfo"
    )

    symbols = set()

    for item in info.get("symbols", []):

        if (
            item.get("status") == "TRADING"
            and item.get("quoteAsset") == "USDT"
            and item.get("symbol")
        ):
            symbols.add(item["symbol"])

    return symbols


# ==========================================
# MEXC SYMBOLS
# ==========================================

def load_mexc_symbols():

    info = get_json(
        f"{MEXC}/api/v3/exchangeInfo"
    )

    symbols = set()

    for item in info.get("symbols", []):

        status = item.get("status")

        if (
            item.get("quoteAsset") == "USDT"
            and item.get("symbol")
            and status in ("ENABLED", "1", 1)
            and item.get("isSpotTradingAllowed", True) is not False
        ):
            symbols.add(item["symbol"])

    return symbols


# ==========================================
# COMMON SYMBOLS
# ==========================================

def load_common_symbols():

    print("Loading Toobit Spot markets...")
    toobit_symbols = load_toobit_symbols()

    print("Loading MEXC Spot markets...")
    mexc_symbols = load_mexc_symbols()

    common = sorted(
        toobit_symbols.intersection(mexc_symbols)
    )

    print("Toobit USDT pairs:", len(toobit_symbols))
    print("MEXC USDT pairs:", len(mexc_symbols))
    print("Common USDT pairs:", len(common))

    return common


# ==========================================
# MEXC CANDLES
# ==========================================

def get_candles(symbol, interval):

    return get_json(
        f"{MEXC}/api/v3/klines",
        params={
            "symbol": symbol,
            "interval": interval,
            "limit": CANDLE_LIMIT
        }
    )


# ==========================================
# CANDLE ANALYSIS
# ORIGINAL FILTERS - UNCHANGED
# ==========================================

def analyze_candle(candle, now_ms, stats):

    if not isinstance(candle, list) or len(candle) < 7:
        return None

    stats["valid"] += 1

    try:
        open_time = int(candle[0])
        close_time = int(candle[6])

        open_price = float(candle[1])
        high_price = float(candle[2])
        low_price = float(candle[3])
        close_price = float(candle[4])
        volume = float(candle[5])

    except (ValueError, TypeError):
        return None

    # Only fully closed candles
    if close_time >= now_ms:
        return None

    stats["closed"] += 1

    # Green candle
    if close_price <= open_price:
        return None

    stats["green"] += 1

    total_range = high_price - low_price
    body = close_price - open_price

    if total_range <= 0 or body <= 0:
        return None

    upper_wick = high_price - close_price
    lower_wick = open_price - low_price

    # Small body
    if body / total_range > BODY_MAX_RATIO:
        return None

    stats["small_body"] += 1

    # Original upper wick condition
    if upper_wick < UPPER_WICK_MULTIPLIER * (
        lower_wick + body
    ):
        return None

    stats["hammer"] += 1

    return {
        "open_time": open_time,
        "open": open_price,
        "high": high_price,
        "low": low_price,
        "close": close_price,
        "volume": volume,
        "body_percent": body / total_range * 100,
        "upper_wick": upper_wick,
        "lower_wick": lower_wick,
        "body": body
    }


# ==========================================
# TELEGRAM MESSAGE
# ==========================================

def format_message(number, symbol, timeframe, market_data):

    base_symbol = symbol[:-4].upper()

    price = format_usd(market_data["price"])
    market_cap = format_usd(market_data["market_cap"])

    return (
        f"🟢 GREEN INVERTED HAMMER {timeframe}\n\n"
        f"Coin: {base_symbol}\n"
        f"Market Cap: {market_cap}\n"
        f"Price: {price}"
    )


# ==========================================
# SCAN ONE SYMBOL / TIMEFRAME
# ==========================================

def scan_symbol(symbol, interval, timeframe, state, stats):

    try:

        candles = get_candles(symbol, interval)

        if not isinstance(candles, list):
            print(
                f"Unexpected candle response: "
                f"{symbol} {timeframe}"
            )
            stats["errors"] += 1
            return

        stats["fetched"] += 1

        now_ms = int(utc_now().timestamp() * 1000)

        completed = []

        for candle in candles:

            if not isinstance(candle, list) or len(candle) < 7:
                continue

            try:
                if int(candle[6]) < now_ms:
                    completed.append(candle)

            except (ValueError, TypeError):
                continue

        if not completed:
            return

        # Analyze latest completed candle only
        candle = completed[-1]

        pattern = analyze_candle(
            candle,
            now_ms,
            stats
        )

        if pattern is None:
            return

        candle_id = str(pattern["open_time"])

        # Separate memory for each timeframe
        state_key = f"MEXC:{symbol}:{interval}"

        previous = state[
            "last_candle_by_symbol"
        ].get(state_key)

        if previous == candle_id:
            return

        # Get market data only after hammer confirmation
        market_data = get_market_data(symbol)

        if market_data is None:

            stats["market_data_skipped"] += 1

            print(
                f"Signal skipped: missing or ambiguous "
                f"market data for {symbol}"
            )

            return

        number = int(state["next_number"])

        message = format_message(
            number,
            symbol,
            timeframe,
            market_data
        )

        send_telegram(message)

        state["last_candle_by_symbol"][state_key] = candle_id
        state["next_number"] = number + 1

        save_state(state)

        stats["sent"] += 1

        print(
            f"GREEN INVERTED HAMMER SENT: "
            f"{symbol} {timeframe} #{number:03d}"
        )

    except Exception as exc:

        stats["errors"] += 1

        print(
            f"Error for {symbol} {timeframe}: {exc}"
        )


# ==========================================
# MAIN
# ==========================================

def main():

    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets missing")

    state = load_state()
    symbols = load_common_symbols()

    stats = {
        interval: {
            "requested": 0,
            "fetched": 0,
            "valid": 0,
            "closed": 0,
            "green": 0,
            "small_body": 0,
            "hammer": 0,
            "errors": 0,
            "sent": 0,
            "market_data_skipped": 0
        }
        for interval in TIMEFRAMES
    }

    print("--------------------------------")
    print("GREEN INVERTED HAMMER SCANNER 2.5")
    print("CANDLE SOURCE: MEXC")
    print("TRADE MARKET: TOOBIT SPOT")
    print("TIMEFRAMES: 4H + 1D")
    print("UPPER WICK >= 5 x (LOWER WICK + BODY)")
    print("--------------------------------")

    for symbol in symbols:

        for interval, timeframe in TIMEFRAMES.items():

            stats[interval]["requested"] += 1

            scan_symbol(
                symbol,
                interval,
                timeframe,
                state,
                stats[interval]
            )

            time.sleep(REQUEST_DELAY)

    save_state(state)

    # ======================================
    # DIAGNOSTIC REPORT
    # ======================================

    print("")
    print("================================")
    print("GREEN INVERTED HAMMER REPORT")
    print("================================")

    for interval, timeframe in TIMEFRAMES.items():

        s = stats[interval]

        print("")
        print(f"TIMEFRAME: {timeframe}")
        print("--------------------------------")

        print("Symbols requested:", s["requested"])
        print("Symbols with API response:", s["fetched"])
        print("Valid candles:", s["valid"])
        print("Closed candles:", s["closed"])
        print("Green candles:", s["green"])
        print("Small body candles:", s["small_body"])
        print("Complete inverted hammers:", s["hammer"])
        print("Messages sent:", s["sent"])
        print("Market data skipped:", s["market_data_skipped"])
        print("Errors:", s["errors"])

    print("")
    print("================================")
    print("TOTAL REPORT")
    print("================================")

    print(
        "Total signals sent:",
        sum(s["sent"] for s in stats.values())
    )

    print(
        "Total errors:",
        sum(s["errors"] for s in stats.values())
    )

    print("GREEN INVERTED HAMMER SCAN COMPLETED")


if __name__ == "__main__":
    main()
