
import os
import json
import time
import requests

from pathlib import Path
from datetime import datetime, timezone


# ==========================================
# GREEN HAMMER SCANNER 1.0
# TOOBIT SPOT - 4H
# ==========================================

TOOBIT = "https://api.toobit.com"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

INTERVAL = "4h"

BODY_MAX_RATIO = 0.25
LOWER_WICK_MIN_BODY = 2.0
UPPER_WICK_MAX_BODY = 0.30

TIMEOUT = 20
STATE_FILE = Path("hammer_state.json")

session = requests.Session()
session.headers.update({
    "User-Agent": "GreenHammerScanner/1.0"
})


# ==========================================
# TIME
# ==========================================

def utc_now():
    return datetime.now(timezone.utc)


def today_utc():
    return utc_now().strftime("%Y-%m-%d")


# ==========================================
# STATE / DUPLICATE CONTROL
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

        state.setdefault("last_candle_by_symbol", {})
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

            if response.status_code == 429:
                time.sleep(10 * (attempt + 1))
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
# TOOBIT SPOT MARKETS
# ==========================================

def load_spot_symbols():

    info = get_json(
        f"{TOOBIT}/api/v1/exchangeInfo"
    )

    symbols = []

    for item in info.get("symbols", []):

        if (
            item.get("status") == "TRADING"
            and item.get("quoteAsset") == "USDT"
            and item.get("symbol")
        ):

            symbols.append(item["symbol"])

    return sorted(set(symbols))


# ==========================================
# GET 4H CANDLES
# ==========================================

def get_4h_candles(symbol):

    return get_json(
        f"{TOOBIT}/quote/v1/klines",
        params={
            "symbol": symbol,
            "interval": INTERVAL,
            "limit": 3
        }
    )


# ==========================================
# GREEN HAMMER DETECTION
# ==========================================

def detect_green_hammer(candle):

    if len(candle) < 5:
        return None

    open_time = int(candle[0])

    open_price = float(candle[1])
    high_price = float(candle[2])
    low_price = float(candle[3])
    close_price = float(candle[4])

    # Only green candles
    if close_price <= open_price:
        return None

    total_range = high_price - low_price
    body = close_price - open_price

    if total_range <= 0 or body <= 0:
        return None

    lower_wick = open_price - low_price
    upper_wick = high_price - close_price

    # Body must be small
    if body / total_range > BODY_MAX_RATIO:
        return None

    # Lower shadow must be long
    if lower_wick < body * LOWER_WICK_MIN_BODY:
        return None

    # Upper shadow must be short
    if upper_wick > body * UPPER_WICK_MAX_BODY:
        return None

    return {
        "open_time": open_time,
        "open": open_price,
        "high": high_price,
        "low": low_price,
        "close": close_price,
        "body_percent": body / total_range * 100,
        "lower_body_ratio": lower_wick / body,
        "upper_body_ratio": upper_wick / body
    }


# ==========================================
# MESSAGE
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
        f"Market: TOOBIT SPOT\n"
        f"Timeframe: 4H\n\n"

        f"🕯 CANDLE DATA\n"
        f"Open: {candle['open']:.12g}\n"
        f"High: {candle['high']:.12g}\n"
        f"Low: {candle['low']:.12g}\n"
        f"Close: {candle['close']:.12g}\n\n"

        f"📊 PATTERN DATA\n"
        f"Body / Range: "
        f"{candle['body_percent']:.2f}%\n"

        f"Lower Wick / Body: "
        f"{candle['lower_body_ratio']:.2f}x\n"

        f"Upper Wick / Body: "
        f"{candle['upper_body_ratio']:.2f}x\n\n"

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

    now = utc_now()

    # Existing workflow runs hourly.
    # Hammer scanner only runs at 4H boundaries.
    if now.hour % 4 != 0:
        print("Not a 4H scan boundary. Skipping.")
        return

    state = load_state()

    print("Loading Toobit Spot markets...")

    symbols = load_spot_symbols()

    print("Spot USDT pairs:", len(symbols))

    now_ms = int(now.timestamp() * 1000)
    four_hours_ms = 4 * 60 * 60 * 1000

    sent = 0
    detected = 0
    errors = 0

    for symbol in symbols:

        try:

            candles = get_4h_candles(symbol)

            if not isinstance(candles, list):
                continue

            # Only completed candles
            completed = [
                c for c in candles
                if len(c) >= 5
                and int(c[0]) + four_hours_ms <= now_ms
            ]

            if not completed:
                continue

            candle = completed[-1]

            pattern = detect_green_hammer(candle)

            if pattern is None:
                continue

            detected += 1

            candle_id = str(pattern["open_time"])

            previous = state[
                "last_candle_by_symbol"
            ].get(symbol)

            if previous == candle_id:
                continue

            number = int(state["next_number"])

            message = format_message(
                number,
                symbol,
                pattern
            )

            send_telegram(message)

            # Save only after successful Telegram delivery
            state["last_candle_by_symbol"][symbol] = candle_id
            state["next_number"] = number + 1

            save_state(state)

            sent += 1

            print(
                f"GREEN HAMMER SENT: "
                f"{symbol} #{number:03d}"
            )

            time.sleep(0.15)

        except Exception as exc:

            errors += 1

            print(
                f"Error for {symbol}: {exc}"
            )

        time.sleep(0.06)

    save_state(state)

    print("--------------------------------")
    print("GREEN HAMMER SCAN COMPLETED")
    print("Markets:", len(symbols))
    print("Patterns detected:", detected)
    print("Messages sent:", sent)
    print("Errors:", errors)
    print("--------------------------------")


if __name__ == "__main__":
    main()
