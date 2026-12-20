
import os
import json
import time
import requests

from pathlib import Path
from datetime import datetime, timezone

# ==========================================
# GREEN HAMMER SCANNER 2.2
# MEXC DATA -> TOOBIT SPOT
# DIAGNOSTIC VERSION
# ==========================================

MEXC = "https://api.mexc.com"
TOOBIT = "https://api.toobit.com"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

INTERVAL = "4h"
CANDLE_LIMIT = 3

BODY_MAX_RATIO = 0.25
LOWER_WICK_MIN_BODY = 2.0

TIMEOUT = 20
REQUEST_DELAY = 0.15

STATE_FILE = Path("hammer_state.json")

session = requests.Session()
session.headers.update({
    "User-Agent": "GreenHammerScanner/2.2"
})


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
# MEXC 4H CANDLES
# ==========================================

def get_4h_candles(symbol):

    return get_json(
        f"{MEXC}/api/v3/klines",
        params={
            "symbol": symbol,
            "interval": INTERVAL,
            "limit": CANDLE_LIMIT
        }
    )


# ==========================================
# DIAGNOSTIC CANDLE ANALYSIS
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

    lower_wick = open_price - low_price
    upper_wick = high_price - close_price

    # Small body
    if body / total_range > BODY_MAX_RATIO:
        return None

    stats["small_body"] += 1

    # Long lower wick
    if lower_wick < body * LOWER_WICK_MIN_BODY:
        return None

    stats["long_lower_wick"] += 1

    # Upper wick must be at most half of lower wick
    if upper_wick > lower_wick * 0.5:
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
        "lower_body_ratio": lower_wick / body,
        "upper_body_ratio": upper_wick / body,
        "upper_lower_ratio": upper_wick / lower_wick
    }


# ==========================================
# TELEGRAM MESSAGE
# ==========================================

def format_message(number, symbol, candle):

    candle_time = datetime.fromtimestamp(
        candle["open_time"] / 1000,
        tz=timezone.utc
    )

    return (
        f"🟢 GREEN HAMMER 4H\n"
        f"Signal #{number:03d}\n\n"

        f"Pair: {symbol}\n"
        f"Trade Market: TOOBIT SPOT\n"
        f"Candle Source: MEXC SPOT\n"
        f"Timeframe: 4H\n\n"

        f"📊 CANDLE DATA (MEXC)\n"
        f"Open: {candle['open']:.12g}\n"
        f"High: {candle['high']:.12g}\n"
        f"Low: {candle['low']:.12g}\n"
        f"Close: {candle['close']:.12g}\n"
        f"Volume: {candle['volume']:.12g}\n\n"

        f"📈 PATTERN DATA\n"
        f"Body / Range: "
        f"{candle['body_percent']:.2f}%\n"

        f"Lower Wick / Body: "
        f"{candle['lower_body_ratio']:.2f}x\n"

        f"Upper Wick / Body: "
        f"{candle['upper_body_ratio']:.2f}x\n"

        f"Upper Wick / Lower Wick: "
        f"{candle['upper_lower_ratio'] * 100:.2f}%\n\n"

        f"Candle Open (UTC): "
        f"{candle_time.strftime('%Y-%m-%d %H:%M')}\n\n"

        f"⚠️ Bullish reversal candidate. "
        f"Not a confirmed uptrend."
    )


# ==========================================
# MAIN
# ==========================================

def main():

    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets missing")

    now_ms = int(utc_now().timestamp() * 1000)

    state = load_state()
    symbols = load_common_symbols()

    stats = {
        "requested": 0,
        "fetched": 0,
        "valid": 0,
        "closed": 0,
        "green": 0,
        "small_body": 0,
        "long_lower_wick": 0,
        "hammer": 0,
        "errors": 0,
        "sent": 0
    }

    print("--------------------------------")
    print("GREEN HAMMER SCANNER 2.2")
    print("CANDLE SOURCE: MEXC")
    print("TRADE MARKET: TOOBIT SPOT")
    print("--------------------------------")

    for symbol in symbols:

        stats["requested"] += 1

        try:

            candles = get_4h_candles(symbol)

            if not isinstance(candles, list):
                print(f"Unexpected candle response: {symbol}")
                stats["errors"] += 1
                continue

            stats["fetched"] += 1

            completed = [
                c for c in candles
                if (
                    isinstance(c, list)
                    and len(c) >= 7
                    and int(c[6]) < now_ms
                )
            ]

            if not completed:
                continue

            # Analyze latest completed candle only
            candle = completed[-1]

            pattern = analyze_candle(
                candle,
                now_ms,
                stats
            )

            if pattern is None:
                continue

            candle_id = str(pattern["open_time"])
            state_key = f"MEXC:{symbol}"

            previous = state[
                "last_candle_by_symbol"
            ].get(state_key)

            if previous == candle_id:
                continue

            number = int(state["next_number"])

            message = format_message(
                number,
                symbol,
                pattern
            )

            send_telegram(message)

            state["last_candle_by_symbol"][state_key] = candle_id
            state["next_number"] = number + 1

            save_state(state)

            stats["sent"] += 1

            print(
                f"GREEN HAMMER SENT: "
                f"{symbol} #{number:03d}"
            )

        except Exception as exc:

            stats["errors"] += 1
            print(f"Error for {symbol}: {exc}")

        time.sleep(REQUEST_DELAY)

    save_state(state)

    # ======================================
    # DIAGNOSTIC REPORT
    # ======================================

    print("")
    print("================================")
    print("GREEN HAMMER DIAGNOSTIC REPORT")
    print("================================")

    print("Symbols requested:", stats["requested"])
    print("Symbols with API response:", stats["fetched"])
    print("Valid candles:", stats["valid"])
    print("Closed candles:", stats["closed"])
    print("Green candles:", stats["green"])
    print("Small body candles:", stats["small_body"])
    print("Long lower wick candles:", stats["long_lower_wick"])
    print("Complete hammer patterns:", stats["hammer"])

    print("--------------------------------")
    print("Messages sent:", stats["sent"])
    print("Errors:", stats["errors"])
    print("================================")

    print("GREEN HAMMER SCAN COMPLETED")


if __name__ == "__main__":
    main()
