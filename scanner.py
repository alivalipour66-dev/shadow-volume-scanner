
import os
import json
import time
import requests

from pathlib import Path
from datetime import datetime, timezone

TOOBIT = "https://api.toobit.com"
COINGECKO = "https://api.coingecko.com/api/v3"
DEXSCREENER = "https://api.dexscreener.com"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

RATIO_LIMIT = 2.0
DAYS_TO_AVERAGE = 7
MAX_ONCHAIN_CHECKS = 10
MIN_POOL_LIQUIDITY_USD = 10000
TIMEOUT = 25

STATE_FILE = Path("scanner_state.json")

NETWORKS = {
    "ethereum": "ethereum",
    "binance-smart-chain": "bsc",
    "solana": "solana"
}

session = requests.Session()
session.headers.update({
    "User-Agent": "ShadowVolumeScanner/2.1"
})


def get_json(url, params=None):
    response = session.get(
        url,
        params=params,
        timeout=TIMEOUT
    )
    response.raise_for_status()
    return response.json()


def today_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def load_state():
    today = today_utc()

    default = {
        "date": today,
        "next_number": 1,
        "signals": {},
        "platform_cache": {}
    }

    if not STATE_FILE.exists():
        return default

    try:
        with STATE_FILE.open("r", encoding="utf-8") as file:
            state = json.load(file)

        if not isinstance(state, dict):
            return default

        if state.get("date") != today:
            state["date"] = today
            state["next_number"] = 1
            state["signals"] = {}

        state.setdefault("next_number", 1)
        state.setdefault("signals", {})
        state.setdefault("platform_cache", {})

        return state

    except Exception as error:
        print("State loading error:", error)
        return default


def save_state(state):
    temporary = Path("scanner_state.tmp")

    with temporary.open("w", encoding="utf-8") as file:
        json.dump(
            state,
            file,
            ensure_ascii=False,
            indent=2
        )

    temporary.replace(STATE_FILE)


def send_telegram(message):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets are missing.")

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
        raise RuntimeError("Telegram did not accept the message.")


def load_spot_tickers():
    info = get_json(
        f"{TOOBIT}/api/v1/exchangeInfo"
    )

    spot_pairs = {
        item["symbol"]
        for item in info.get("symbols", [])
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
        item for item in tickers
        if item.get("s") in spot_pairs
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

        if symbol:
            by_symbol.setdefault(symbol, []).append(coin)

    # Exclude ambiguous symbols to reduce incorrect matching.
    return {
        symbol: items[0]
        for symbol, items in by_symbol.items()
        if len(items) == 1
    }


def get_volume_statistics(symbol, current_volume):
    daily = get_json(
        f"{TOOBIT}/quote/v1/klines",
        params={
            "symbol": symbol,
            "interval": "1d",
            "limit": DAYS_TO_AVERAGE + 1
        }
    )

    completed_daily = daily[:-1]

    daily_average = None
    daily_spike = None

    if completed_daily:
        volumes = [
            float(candle[7])
            for candle in completed_daily[-DAYS_TO_AVERAGE:]
        ]

        if volumes:
            daily_average = sum(volumes) / len(volumes)

            if daily_average > 0:
                daily_spike = current_volume / daily_average

    hourly = get_json(
        f"{TOOBIT}/quote/v1/klines",
        params={
            "symbol": symbol,
            "interval": "1h",
            "limit": 26
        }
    )

    completed_hourly = hourly[:-1]
    hourly_spike = None

    if len(completed_hourly) >= 25:
        last_hour_volume = float(completed_hourly[-1][7])

        previous_volumes = [
            float(candle[7])
            for candle in completed_hourly[-25:-1]
        ]

        average_hour = sum(previous_volumes) / len(previous_volumes)

        if average_hour > 0:
            hourly_spike = last_hour_volume / average_hour

    return {
        "daily_average": daily_average,
        "daily_spike": daily_spike,
        "hourly_spike": hourly_spike
    }


def get_coin_platforms(coin_id, state):
    cache = state["platform_cache"]
    cached = cache.get(coin_id)

    now = time.time()

    if cached and now - cached.get("time", 0) < 7 * 86400:
        return cached.get("platforms", {})

    data = get_json(
        f"{COINGECKO}/coins/{coin_id}",
        params={
            "localization": "false",
            "tickers": "false",
            "market_data": "false",
            "community_data": "false",
            "developer_data": "false",
            "sparkline": "false"
        }
    )

    platforms = data.get("platforms", {})

    cache[coin_id] = {
        "time": now,
        "platforms": platforms
    }

    return platforms


def get_onchain_data(coin_id, state):
    result = {
        "volume_h1": 0.0,
        "buys_h1": 0,
        "sells_h1": 0,
        "liquidity": 0.0,
        "chains": [],
        "pool_count": 0,
        "checked": True
    }

    platforms = get_coin_platforms(coin_id, state)

    for platform, dex_chain in NETWORKS.items():
        address = platforms.get(platform)

        if not address:
            continue

        try:
            pairs = get_json(
                f"{DEXSCREENER}/token-pairs/v1/"
                f"{dex_chain}/{address}"
            )

            if not isinstance(pairs, list):
                continue

            seen_pairs = set()
            chain_found = False

            for pair in pairs:
                base_token = pair.get("baseToken") or {}
                quote_token = pair.get("quoteToken") or {}

                base_address = (
                    base_token.get("address") or ""
                ).lower()

                quote_address = (
                    quote_token.get("address") or ""
                ).lower()

                target_address = address.lower()

                target_is_base = (
                    base_address == target_address
                )

                target_is_quote = (
                    quote_address == target_address
                )

                if not target_is_base and not target_is_quote:
                    continue

                pair_address = pair.get("pairAddress", "")

                if pair_address in seen_pairs:
                    continue

                seen_pairs.add(pair_address)

                liquidity = float(
                    (pair.get("liquidity") or {}).get("usd") or 0
                )

                # Ignore pools below the minimum liquidity.
                if liquidity < MIN_POOL_LIQUIDITY_USD:
                    continue

                volume = pair.get("volume") or {}
                transactions = pair.get("txns") or {}
                hour = transactions.get("h1") or {}

                buys = int(hour.get("buys") or 0)
                sells = int(hour.get("sells") or 0)

                # DEX Screener buy/sell direction is based
                # on the pair's base token.
                # Reverse it when our token is quote token.
                if target_is_quote:
                    buys, sells = sells, buys

                result["volume_h1"] += float(
                    volume.get("h1") or 0
                )

                result["buys_h1"] += buys
                result["sells_h1"] += sells
                result["liquidity"] += liquidity
                result["pool_count"] += 1

                chain_found = True

            if chain_found:
                result["chains"].append(dex_chain)

        except Exception as error:
            print(
                f"DEX error for {coin_id} on {dex_chain}:",
                error
            )

        time.sleep(0.2)

    return result


def get_metrics(ticker, coin, onchain):
    symbol = ticker.get("s", "")
    base = symbol[:-4] if symbol.endswith("USDT") else ""

    current_volume = float(ticker.get("qv") or 0)
    price_change = float(ticker.get("pcp") or 0)

    market_cap = float(coin.get("market_cap") or 0)
    global_volume = float(coin.get("total_volume") or 0)

    if market_cap <= 0:
        return None

    ratio = global_volume / market_cap

    volume_stats = get_volume_statistics(
        symbol,
        current_volume
    )

    return {
        "base": base,
        "symbol": symbol,
        "ratio": ratio,
        "price_change": price_change,
        "current_volume": current_volume,
        "daily_spike": volume_stats["daily_spike"],
        "hourly_spike": volume_stats["hourly_spike"],
        "onchain_volume_h1": onchain["volume_h1"],
        "onchain_buys_h1": onchain["buys_h1"],
        "onchain_sells_h1": onchain["sells_h1"],
        "onchain_liquidity": onchain["liquidity"],
        "chains": onchain["chains"],
        "pool_count": onchain["pool_count"],
        "onchain_checked": onchain["checked"]
    }


def materially_improved(old, new):
    thresholds = {
        "ratio": 1.20,
        "current_volume": 1.25,
        "daily_spike": 1.30,
        "hourly_spike": 1.30,
        "onchain_volume_h1": 1.30,
        "onchain_buys_h1": 1.30
    }

    for key, multiplier in thresholds.items():
        previous = old.get(key)
        current = new.get(key)

        if previous is None or current is None:
            continue

        if previous > 0 and current >= previous * multiplier:
            return True

    old_price = old.get("price_change")
    new_price = new.get("price_change")

    if old_price is not None and new_price is not None:
        if new_price >= old_price + 1.5:
            return True

    old_buys = old.get("onchain_buys_h1") or 0
    old_sells = old.get("onchain_sells_h1") or 0
    new_buys = new.get("onchain_buys_h1") or 0
    new_sells = new.get("onchain_sells_h1") or 0

    old_ratio = old_buys / max(old_sells, 1)
    new_ratio = new_buys / max(new_sells, 1)

    if new_buys >= 5 and new_ratio >= old_ratio + 0.5:
        return True

    return False


def format_message(number, metrics, update=False):
    label = "SIGNAL UPDATE" if update else "NEW SIGNAL"

    if not metrics["onchain_checked"]:
        onchain_status = "Not checked (API request limit)"
    elif metrics["pool_count"] == 0:
        onchain_status = (
            "No eligible pool with liquidity >= "
            f"${MIN_POOL_LIQUIDITY_USD:,.0f}"
        )
    else:
        onchain_status = (
            f"{metrics['pool_count']} eligible pool(s)"
        )

    chains = (
        ", ".join(metrics["chains"])
        if metrics["chains"]
        else "No eligible network found"
    )

    daily_spike = metrics["daily_spike"]
    hourly_spike = metrics["hourly_spike"]

    daily_text = (
        f"{daily_spike:.2f}x"
        if daily_spike is not None
        else "Not available"
    )

    hourly_text = (
        f"{hourly_spike:.2f}x"
        if hourly_spike is not None
        else "Not available"
    )

    return (
        f"🔔 Shadow Volume Scanner\n"
        f"{label} #{number:03d}\n\n"
        f"Coin: {metrics['base']}\n"
        f"Pair: {metrics['symbol']}\n"
        f"UTC date: {today_utc()}\n\n"
        f"🌍 GLOBAL MARKET\n"
        f"Volume / Market Cap: {metrics['ratio']:.2f}x\n"
        f"24h Price Change: {metrics['price_change']:.2f}%\n\n"
        f"📊 TOOBIT SPOT\n"
        f"24h Quote Volume: "
        f"{metrics['current_volume']:,.2f} USDT\n"
        f"24h Volume / 7-day average: {daily_text}\n"
        f"Last completed hour / prior hourly average: "
        f"{hourly_text}\n\n"
        f"🔗 ON-CHAIN DEX ACTIVITY\n"
        f"Networks: {chains}\n"
        f"Pool status: {onchain_status}\n"
        f"DEX Volume (1h): "
        f"${metrics['onchain_volume_h1']:,.2f}\n"
        f"Buy transactions (1h): "
        f"{metrics['onchain_buys_h1']}\n"
        f"Sell transactions (1h): "
        f"{metrics['onchain_sells_h1']}\n"
        f"Total eligible pool liquidity: "
        f"${metrics['onchain_liquidity']:,.2f}\n\n"
        f"⚠️ Volume activity is not a guaranteed buy signal."
    )


def main():
    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets are missing.")

    state = load_state()

    print("Loading Toobit Spot markets...")
    tickers = load_spot_tickers()

    print("Loading global CoinGecko market data...")
    global_data = load_global_market_data()

    candidates = []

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

        market_cap = float(coin.get("market_cap") or 0)
        global_volume = float(coin.get("total_volume") or 0)

        if market_cap <= 0:
            continue

        ratio = global_volume / market_cap

        if ratio >= RATIO_LIMIT:
            candidates.append((ratio, ticker, coin))

    candidates.sort(
        key=lambda item: item[0],
        reverse=True
    )

    onchain_checked = 0
    sent = 0

    for ratio, ticker, coin in candidates:
        symbol = ticker.get("s", "")
        base = symbol[:-4]

        try:
            previous = state["signals"].get(base)

            onchain = {
                "volume_h1": 0.0,
                "buys_h1": 0,
                "sells_h1": 0,
                "liquidity": 0.0,
                "chains": [],
                "pool_count": 0,
                "checked": False
            }

            if onchain_checked < MAX_ONCHAIN_CHECKS:
                onchain = get_onchain_data(
                    coin["id"],
                    state
                )
                onchain_checked += 1

            metrics = get_metrics(
                ticker,
                coin,
                onchain
            )

            if metrics is None:
                continue

            if previous is None:
                number = int(state["next_number"])
                update = False

            else:
                number = int(previous["number"])
                update = True

                if not materially_improved(
                    previous["metrics"],
                    metrics
                ):
                    continue

            message = format_message(
                number,
                metrics,
                update
            )

            send_telegram(message)

            if not update:
                state["next_number"] = number + 1

            state["signals"][base] = {
                "number": number,
                "metrics": metrics
            }

            save_state(state)
            sent += 1

            print(
                f"Sent {'update' if update else 'new signal'} "
                f"#{number:03d} for {base}"
            )

            time.sleep(1)

        except Exception as error:
            print(f"Skipped {symbol}: {error}")

    save_state(state)

    print("Candidates:", len(candidates))
    print("Messages sent:", sent)
    print("On-chain checks:", onchain_checked)
    print("Scan completed.")


if __name__ == "__main__":
    main()
