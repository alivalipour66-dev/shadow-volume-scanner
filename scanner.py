
import os
import time
import requests

TOOBIT = "https://api.toobit.com"
COINGECKO = "https://api.coingecko.com/api/v3"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

RATIO_LIMIT = 2.0
DAYS_TO_AVERAGE = 7
TIMEOUT = 20

session = requests.Session()
session.headers.update({
    "User-Agent": "ShadowVolumeScanner/1.0"
})


def get_json(url, params=None):
    response = session.get(
        url,
        params=params,
        timeout=TIMEOUT
    )
    response.raise_for_status()
    return response.json()


def send_telegram(message):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise RuntimeError(
            "Telegram secrets are not configured."
        )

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

    print("Telegram status:", response.status_code)
    print("Telegram response:", response.text)

    response.raise_for_status()


def load_spot_tickers():
    info = get_json(
        f"{TOOBIT}/api/v1/exchangeInfo"
    )

    symbols = info.get("symbols", [])

    spot_pairs = {
        item["symbol"]
        for item in symbols
        if item.get("status") == "TRADING"
        and item.get("quoteAsset") == "USDT"
        and item.get("symbol")
    }

    tickers = get_json(
        f"{TOOBIT}/quote/v1/ticker/24hr"
    )

    if isinstance(tickers, dict):
        tickers = [tickers]

    return [
        ticker
        for ticker in tickers
        if ticker.get("s") in spot_pairs
    ]


def load_global_market_data():
    coins = []

    for page in range(1, 5):
        data = get_json(
            f"{COINGECKO}/coins/markets",
            params={
                "vs_currency": "usd",
                "order": "volume_desc",
                "per_page": 250,
                "page": page,
                "sparkline": "false"
            }
        )

        coins.extend(data)
        time.sleep(1)

    by_symbol = {}

    for coin in coins:
        symbol = coin.get("symbol", "").upper()

        if not symbol:
            continue

        by_symbol.setdefault(
            symbol, []
        ).append(coin)

    return {
        symbol: items[0]
        for symbol, items in by_symbol.items()
        if len(items) == 1
    }


def get_volume_spike(symbol, current_volume):
    candles = get_json(
        f"{TOOBIT}/quote/v1/klines",
        params={
            "symbol": symbol,
            "interval": "1d",
            "limit": DAYS_TO_AVERAGE + 1
        }
    )

    completed = candles[:-1]

    if not completed:
        return None

    daily_volumes = [
        float(candle[7])
        for candle in completed[-DAYS_TO_AVERAGE:]
    ]

    if not daily_volumes:
        return None

    average = sum(daily_volumes) / len(daily_volumes)

    if average <= 0:
        return None

    return current_volume / average


def main():
    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise RuntimeError(
            "Set TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."
        )

    print("Loading Toobit Spot markets...")

    tickers = load_spot_tickers()

    print("Loading global market data...")

    global_data = load_global_market_data()

    alerts = []

    for ticker in tickers:
        symbol = ticker.get("s", "")

        base = (
            symbol[:-4]
            if symbol.endswith("USDT")
            else ""
        )

        coin = global_data.get(base)

        if not coin:
            continue

        market_cap = coin.get("market_cap") or 0
        global_volume = coin.get("total_volume") or 0

        if market_cap <= 0:
            continue

        ratio = global_volume / market_cap

        if ratio < RATIO_LIMIT:
            continue

        try:
            current_volume = float(
                ticker.get("qv", 0)
            )

            price_change = float(
                ticker.get("pcp", 0)
            )

            spike = get_volume_spike(
                symbol,
                current_volume
            )

            if spike is None:
                spike_text = "Not available"
            else:
                spike_text = f"{spike:.2f}x"

            message = (
                f"🔔 Shadow Volume Scanner\n\n"
                f"Coin: {base}\n"
                f"Pair: {symbol}\n"
                f"Global Volume / Market Cap: {ratio:.2f}x\n"
                f"24h Price Change: {price_change:.2f}%\n"
                f"Toobit 24h Volume: {current_volume:,.2f} USDT\n"
                f"Volume vs 7-day average: {spike_text}\n\n"
                f"⚠️ This is a volume alert, not a buy signal."
            )

            alerts.append(message)

        except Exception as error:
            print(f"Skipped {symbol}: {error}")

        time.sleep(0.15)

    if alerts:
        for alert in alerts:
            send_telegram(alert)
            time.sleep(1)

        print(f"Sent {len(alerts)} alert(s).")

    else:
        print("No matching coins found.")

    print("Scan completed.")


if __name__ == "__main__":
    main()
