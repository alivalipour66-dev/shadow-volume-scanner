
import os
import json
import time
import math
import requests
from pathlib import Path
from datetime import datetime, timezone

# Shadow Volume Scanner 3.0
TOOBIT = "https://api.toobit.com"
COINGECKO = "https://api.coingecko.com/api/v3"
DEXSCREENER = "https://api.dexscreener.com"

TELEGRAM_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
CHAT_ID = os.getenv("TELEGRAM_CHAT_ID")

RATIO_LIMIT = 2.0
MIN_SIGNAL_SCORE = 60.0
MIN_SCORE_COVERAGE = 50.0
DAYS_TO_AVERAGE = 7
MAX_ONCHAIN_CHECKS = 10
MIN_POOL_LIQUIDITY_USD = 10000
TIMEOUT = 25

STATE_FILE = Path("scanner_state.json")

NETWORKS = {
    "ethereum": "ethereum",
    "binance-smart-chain": "bsc",
    "solana": "solana",
}

# Optional manual CoinGecko ID overrides for verified symbols.
# Example: {"ABC": "verified-coingecko-coin-id"}
COINGECKO_ID_OVERRIDES = {}

session = requests.Session()
session.headers.update({"User-Agent": "ShadowVolumeScanner/3.0"})


def get_json(url, params=None):
    response = session.get(url, params=params, timeout=TIMEOUT)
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
        "platform_cache": {},
    }

    if not STATE_FILE.exists():
        return default

    try:
        with STATE_FILE.open("r", encoding="utf-8") as f:
            state = json.load(f)

        if not isinstance(state, dict):
            return default

        if state.get("date") != today:
            state = {
                "date": today,
                "next_number": 1,
                "signals": {},
                "platform_cache": state.get("platform_cache", {}),
            }

        state.setdefault("next_number", 1)
        state.setdefault("signals", {})
        state.setdefault("platform_cache", {})
        return state

    except Exception as exc:
        print("State loading error:", exc)
        return default


def save_state(state):
    tmp = Path("scanner_state.tmp")

    with tmp.open("w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)

    tmp.replace(STATE_FILE)


def send_telegram(message):
    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets are missing.")

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"

    response = session.post(
        url,
        data={"chat_id": CHAT_ID, "text": message},
        timeout=TIMEOUT,
    )

    response.raise_for_status()

    if not response.json().get("ok"):
        raise RuntimeError("Telegram did not accept the message.")


def load_spot_tickers():
    info = get_json(f"{TOOBIT}/api/v1/exchangeInfo")

    spot_pairs = {
        item["symbol"]
        for item in info.get("symbols", [])
        if item.get("status") == "TRADING"
        and item.get("quoteAsset") == "USDT"
        and item.get("symbol")
    }

    tickers = get_json(f"{TOOBIT}/quote/v1/ticker/24hr")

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
                "sparkline": "false",
            },
        )

        coins.extend(data)
        time.sleep(1)

    grouped = {}

    for coin in coins:
        symbol = str(coin.get("symbol", "")).upper()

        if symbol:
            grouped.setdefault(symbol, []).append(coin)

    # Unique symbols reduce ambiguity but do not prove token identity.
    result = {
        symbol: items[0]
        for symbol, items in grouped.items()
        if len(items) == 1
    }

    for symbol, coin_id in COINGECKO_ID_OVERRIDES.items():
        data = get_json(
            f"{COINGECKO}/coins/{coin_id}",
            params={
                "localization": "false",
                "tickers": "false",
                "market_data": "true",
                "community_data": "false",
                "developer_data": "false",
                "sparkline": "false",
            },
        )

        md = data.get("market_data", {})

        result[symbol.upper()] = {
            "id": data.get("id"),
            "name": data.get("name"),
            "symbol": data.get("symbol"),
            "market_cap": (md.get("market_cap") or {}).get("usd"),
            "total_volume": (md.get("total_volume") or {}).get("usd"),
        }

        time.sleep(1)

    return result


def get_volume_statistics(symbol, current_volume):
    daily = get_json(
        f"{TOOBIT}/quote/v1/klines",
        params={
            "symbol": symbol,
            "interval": "1d",
            "limit": DAYS_TO_AVERAGE + 1,
        },
    )

    completed_daily = daily[:-1] if len(daily) > 1 else []
    daily_average = None
    daily_spike = None

    if completed_daily:
        volumes = [
            float(c[7])
            for c in completed_daily[-DAYS_TO_AVERAGE:]
            if len(c) > 7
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
            "limit": 26,
        },
    )

    completed_hourly = hourly[:-1] if len(hourly) > 1 else []
    hourly_spike = None

    if len(completed_hourly) >= 25:
        last_hour_volume = float(completed_hourly[-1][7])

        previous = [
            float(c[7])
            for c in completed_hourly[-25:-1]
            if len(c) > 7
        ]

        if previous:
            average_hour = sum(previous) / len(previous)

            if average_hour > 0:
                hourly_spike = last_hour_volume / average_hour

    return {
        "daily_average": daily_average,
        "daily_spike": daily_spike,
        "hourly_spike": hourly_spike,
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
            "sparkline": "false",
        },
    )

    platforms = data.get("platforms", {})

    cache[coin_id] = {
        "time": now,
        "platforms": platforms,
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
        "checked": True,
    }

    platforms = get_coin_platforms(coin_id, state)

    for platform, dex_chain in NETWORKS.items():
        address = platforms.get(platform)

        if not address:
            continue

        try:
            pairs = get_json(
                f"{DEXSCREENER}/token-pairs/v1/{dex_chain}/{address}"
            )

            if not isinstance(pairs, list):
                continue

            seen_pairs = set()
            chain_found = False

            for pair in pairs:
                base_token = pair.get("baseToken") or {}
                quote_token = pair.get("quoteToken") or {}

                base_address = str(
                    base_token.get("address") or ""
                ).lower()

                quote_address = str(
                    quote_token.get("address") or ""
                ).lower()

                target = address.lower()
                target_is_base = base_address == target
                target_is_quote = quote_address == target

                if not target_is_base and not target_is_quote:
                    continue

                pair_address = pair.get("pairAddress")

                if not pair_address or pair_address in seen_pairs:
                    continue

                seen_pairs.add(pair_address)

                liquidity = float(
                    (pair.get("liquidity") or {}).get("usd") or 0
                )

                if liquidity < MIN_POOL_LIQUIDITY_USD:
                    continue

                volume = pair.get("volume") or {}
                hour = (pair.get("txns") or {}).get("h1") or {}

                buys = int(hour.get("buys") or 0)
                sells = int(hour.get("sells") or 0)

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

        except Exception as exc:
            print(
                f"DEX error for {coin_id} on {dex_chain}:",
                exc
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

    stats = get_volume_statistics(symbol, current_volume)

    return {
        "base": base,
        "symbol": symbol,
        "coin_name": coin.get("name", base),
        "market_cap": market_cap,
        "ratio": global_volume / market_cap,
        "price_change": price_change,
        "current_volume": current_volume,
        "daily_spike": stats["daily_spike"],
        "hourly_spike": stats["hourly_spike"],
        "onchain_volume_h1": onchain["volume_h1"],
        "onchain_buys_h1": onchain["buys_h1"],
        "onchain_sells_h1": onchain["sells_h1"],
        "onchain_liquidity": onchain["liquidity"],
        "chains": onchain["chains"],
        "pool_count": onchain["pool_count"],
        "onchain_checked": onchain["checked"],
    }


def clamp(value, low=0.0, high=1.0):
    return max(low, min(high, value))


def calculate_score(metrics):
    earned = 0.0
    available = 0.0

    # Global volume / market cap: 20 points
    available += 20
    earned += 20 * clamp(
        (metrics["ratio"] - 2.0) / 4.0
    )

    # Toobit 24h volume vs 7-day average: 20 points
    if metrics["daily_spike"] is not None:
        available += 20
        earned += 20 * clamp(
            (metrics["daily_spike"] - 1.0) / 3.0
        )

    # Last completed hour vs previous 24 completed hours: 20 points
    if metrics["hourly_spike"] is not None:
        available += 20
        earned += 20 * clamp(
            (metrics["hourly_spike"] - 1.0) / 2.0
        )

    # DEX buy/sell imbalance: 15 points
    if metrics["onchain_checked"] and metrics["pool_count"] > 0:
        buys = metrics["onchain_buys_h1"]
        sells = metrics["onchain_sells_h1"]

        if buys + sells >= 10:
            available += 15
            buy_ratio = buys / max(sells, 1)
            earned += 15 * clamp(
                (buy_ratio - 0.8) / 1.2
            )

        # Eligible DEX liquidity: 15 points
        available += 15
        liquidity = metrics["onchain_liquidity"]

        liquidity_factor = (
            math.log10(
                max(liquidity, MIN_POOL_LIQUIDITY_USD)
                / MIN_POOL_LIQUIDITY_USD
            )
            / math.log10(50)
        )

        earned += 15 * clamp(liquidity_factor)

    # Price momentum: 10 points
    available += 10
    earned += 10 * clamp(
        (metrics["price_change"] + 2.0) / 7.0
    )

    score = earned / available * 100.0 if available else 0.0

    return round(score), round(available)


def materially_improved(old, new, old_score=None, new_score=None):
    thresholds = {
        "ratio": 1.20,
        "current_volume": 1.25,
        "daily_spike": 1.30,
        "hourly_spike": 1.30,
    }

    for key, multiplier in thresholds.items():
        previous = old.get(key)
        current = new.get(key)

        if (
            previous is not None
            and current is not None
            and previous > 0
            and current >= previous * multiplier
        ):
            return True

    if new.get("onchain_checked"):
        for key in (
            "onchain_volume_h1",
            "onchain_buys_h1",
            "onchain_liquidity",
        ):
            previous = old.get(key)
            current = new.get(key)

            if (
                previous is not None
                and current is not None
                and previous > 0
                and current >= previous * 1.30
            ):
                return True

        old_buys = old.get("onchain_buys_h1") or 0
        old_sells = old.get("onchain_sells_h1") or 0
        new_buys = new.get("onchain_buys_h1") or 0
        new_sells = new.get("onchain_sells_h1") or 0

        old_ratio = old_buys / max(old_sells, 1)
        new_ratio = new_buys / max(new_sells, 1)

        if new_buys >= 5 and new_ratio >= old_ratio + 0.5:
            return True

    old_price = old.get("price_change")
    new_price = new.get("price_change")

    if (
        old_price is not None
        and new_price is not None
        and new_price >= old_price + 1.5
    ):
        return True

    if (
        old_score is not None
        and new_score is not None
        and new_score >= old_score + 10
    ):
        return True

    return False

def format_money(value):
    if value >= 1_000_000_000:
        return f"${value / 1_000_000_000:,.2f}B"

    if value >= 1_000_000:
        return f"${value / 1_000_000:,.2f}M"

    if value >= 1_000:
        return f"${value / 1_000:,.2f}K"

    return f"${value:,.2f}"


def format_message(number, metrics, score, coverage, update=False):
    label = "SIGNAL UPDATE" if update else "NEW SIGNAL"

    if not metrics["onchain_checked"]:
        pool_status = "Not checked in this scan"
        chains = "Not checked"
        dex_volume = "N/A"
        buy_sell = "N/A"
        liquidity = "N/A"

    elif metrics["pool_count"] == 0:
        pool_status = (
            f"No eligible pool "
            f"(minimum ${MIN_POOL_LIQUIDITY_USD:,.0f})"
        )
        chains = "No eligible network found"
        dex_volume = "$0.00"
        buy_sell = "0 / 0"
        liquidity = "$0.00"

    else:
        pool_status = f"{metrics['pool_count']} eligible pool(s)"
        chains = ", ".join(metrics["chains"]) or "Unknown"
        dex_volume = f"${metrics['onchain_volume_h1']:,.2f}"
        buy_sell = (
            f"{metrics['onchain_buys_h1']} / "
            f"{metrics['onchain_sells_h1']}"
        )
        liquidity = f"${metrics['onchain_liquidity']:,.2f}"

    daily = (
        f"{metrics['daily_spike']:.2f}x"
        if metrics["daily_spike"] is not None
        else "N/A"
    )

    hourly = (
        f"{metrics['hourly_spike']:.2f}x"
        if metrics["hourly_spike"] is not None
        else "N/A"
    )

    if score >= 80:
        grade = "STRONG"
    elif score >= 60:
        grade = "WATCHLIST"
    else:
        grade = "BELOW THRESHOLD"

    return (
        f"🔔 Shadow Volume Scanner 3.0\n"
        f"{label} #{number:03d}\n\n"
        f"Coin: {metrics['base']} ({metrics['coin_name']})\n"
        f"Pair: {metrics['symbol']}\n"
        f"UTC date: {today_utc()}\n\n"
        f"🌍 GLOBAL MARKET\n"
        f"Market Cap: {format_money(metrics['market_cap'])}\n"
        f"Volume / Market Cap: {metrics['ratio']:.2f}x\n"
        f"24h Price Change: {metrics['price_change']:+.2f}%\n\n"
        f"📊 TOOBIT SPOT\n"
        f"24h Quote Volume: {metrics['current_volume']:,.2f} USDT\n"
        f"24h Volume / 7-day average: {daily}\n"
        f"Last completed hour / prior hourly average: {hourly}\n\n"
        f"🔗 ON-CHAIN DEX ACTIVITY\n"
        f"Networks: {chains}\n"
        f"Pool status: {pool_status}\n"
        f"DEX Volume (1h): {dex_volume}\n"
        f"Buy / Sell transactions (1h): {buy_sell}\n"
        f"Total eligible pool liquidity: {liquidity}\n\n"
        f"🎯 SIGNAL SCORE: {score}/100 ({grade})\n"
        f"Data coverage: {coverage}%\n\n"
        f"⚠️ Screening score only; not a guaranteed buy signal.\n"
        f"CoinGecko matching uses unique symbols unless manually mapped; "
        f"contract identity is not automatically verified."
    )


def main():
    if not TELEGRAM_TOKEN or not CHAT_ID:
        raise RuntimeError("Telegram secrets are missing.")

    state = load_state()

    print("Loading Toobit Spot markets...")
    tickers = load_spot_tickers()

    print("Loading CoinGecko market data...")
    global_data = load_global_market_data()

    candidates = []

    for ticker in tickers:
        symbol = ticker.get("s", "")

        if not symbol.endswith("USDT"):
            continue

        base = symbol[:-4]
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
        previous = state["signals"].get(base)

        onchain = {
            "volume_h1": 0.0,
            "buys_h1": 0,
            "sells_h1": 0,
            "liquidity": 0.0,
            "chains": [],
            "pool_count": 0,
            "checked": False,
        }

        try:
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

            # Preserve last known DEX figures in state when not checked.
            if previous and not metrics["onchain_checked"]:
                old_metrics = previous.get("metrics", {})

                for key in (
                    "onchain_volume_h1",
                    "onchain_buys_h1",
                    "onchain_sells_h1",
                    "onchain_liquidity",
                    "chains",
                    "pool_count",
                ):
                    metrics[key] = old_metrics.get(
                        key,
                        metrics[key]
                    )

            score, coverage = calculate_score(metrics)

            if score < MIN_SIGNAL_SCORE:
                continue

            if coverage < MIN_SCORE_COVERAGE:
                continue

            if previous is None:
                number = int(state["next_number"])
                update = False

            else:
                number = int(previous["number"])
                update = True

                if not materially_improved(
                    previous.get("metrics", {}),
                    metrics,
                    previous.get("score"),
                    score,
                ):
                    continue

            message = format_message(
                number,
                metrics,
                score,
                coverage,
                update
            )

            send_telegram(message)

            if not update:
                state["next_number"] = number + 1

            state["signals"][base] = {
                "number": number,
                "metrics": metrics,
                "score": score,
                "coverage": coverage,
            }

            save_state(state)
            sent += 1

            print(
                f"Sent {'update' if update else 'new signal'} "
                f"#{number:03d} for {base}; score={score}"
            )

            time.sleep(1)

        except Exception as exc:
            print(f"Skipped {symbol}: {exc}")

    save_state(state)

    print("Candidates:", len(candidates))
    print("Messages sent:", sent)
    print("On-chain checks:", onchain_checked)
    print("Scan completed.")


if __name__ == "__main__":
    main()
