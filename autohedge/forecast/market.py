"""Public candles for many Binance Spot pairs. No account or order endpoints."""

import json
import math
import re
from typing import NamedTuple

import httpx

API = "https://data-api.binance.vision/api/v3"
MAX_BYTES = 8 * 1024 * 1024
MINUTE_MS = 60_000
BAR_MS = 15 * MINUTE_MS
DAY_MS = 86_400_000
# A later first trade means the pair was halted at the target time.
MAX_PRICE_DELAY_MS = 5 * MINUTE_MS

# Quote-like or metal-backed assets carry no crypto event risk of their own.
EXCLUDED = frozenset(
    "USDC FDUSD TUSD BUSD USDP DAI USDS USDE USD1 RLUSD XUSD BFUSD PYUSD "
    "EUR EURI AEUR GBP TRY BRL PAXG XAUT WBTC WBETH BNSOL USDD USTC U".split()
)


class MarketError(Exception):
    """Candles or prices are unavailable. Never contains response bodies."""


class Candle(NamedTuple):
    open_ms: int
    open: float
    close: float
    volume: float
    taker_buy: float


def _positive(value: object) -> float:
    number = float(value)
    if not 0 < number < math.inf:
        raise ValueError("Expected a positive price")
    return number


def _volume(value: object) -> float:
    number = float(value)
    if not 0 <= number < math.inf:
        raise ValueError("Expected a nonnegative volume")
    return number


def parse_candles(rows: object) -> list[Candle]:
    """Volumes are in the quote asset, comparable across pairs."""
    try:
        candles = [
            Candle(
                int(row[0]),
                _positive(row[1]),
                _positive(row[4]),
                _volume(row[7]),
                _volume(row[10]),
            )
            for row in rows
        ]
    except (TypeError, ValueError, IndexError, KeyError) as exc:
        raise MarketError("invalid_candles") from exc
    if any(
        later.open_ms <= earlier.open_ms
        for earlier, later in zip(candles, candles[1:], strict=False)
    ):
        raise MarketError("invalid_candles")
    return candles


def fetch_json(
    client: httpx.Client, url: str, params: dict
) -> object:
    """One public GET request without redirects or retries."""
    try:
        with client.stream(
            "GET",
            url,
            params=params,
            follow_redirects=False,
            timeout=15,
        ) as response:
            if response.status_code != 200:
                raise MarketError(f"HTTP {response.status_code}")
            body = bytearray()
            for chunk in response.iter_bytes(65536):
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    raise MarketError("response_too_large")
        return json.loads(body)
    except httpx.HTTPError as exc:
        raise MarketError(type(exc).__name__) from exc
    except (ValueError, RecursionError) as exc:
        raise MarketError("invalid_json") from exc


class BinanceCandles:
    """The market data source. Tests and replays supply the same methods."""

    def __init__(self, client: httpx.Client):
        self.client = client

    def _get(self, path: str, **params) -> object:
        return fetch_json(self.client, f"{API}/{path}", params)

    def symbols(
        self, limit: int | None, min_volume: float = 0
    ) -> list[str]:
        """The most traded USDT pairs of the past 24 hours."""
        rows = self._get("ticker/24hr", type="MINI")
        ranked = []
        try:
            for row in rows:
                symbol = row["symbol"]
                if (
                    re.fullmatch(r"[A-Z0-9]{2,26}USDT", symbol)
                    and symbol.removesuffix("USDT") not in EXCLUDED
                ):
                    ranked.append(
                        (_volume(row["quoteVolume"]), symbol)
                    )
        except (TypeError, ValueError, KeyError) as exc:
            raise MarketError("invalid_ticker") from exc
        ranked.sort(reverse=True)
        return [
            symbol
            for volume, symbol in ranked[:limit]
            if volume >= min_volume
        ]

    def bars(
        self, symbol: str, interval: str, limit: int, now_ms: int
    ) -> list[Candle]:
        """Candles that closed before now. The running candle is dropped."""
        size = {"15m": BAR_MS, "1d": DAY_MS}[interval]
        rows = self._get(
            "klines",
            symbol=symbol,
            interval=interval,
            limit=limit,
            endTime=now_ms // size * size - 1,
        )
        return [
            c
            for c in parse_candles(rows)
            if c.open_ms + size <= now_ms
        ]

    def price_at(self, symbol: str, at_ms: int) -> float | None:
        """Open of the first minute at or after a full minute.

        None means no data yet. A late first trade raises LookupError.
        """
        candles = parse_candles(
            self._get(
                "klines",
                symbol=symbol,
                interval="1m",
                limit=1,
                startTime=at_ms,
            )
        )
        if not candles:
            return None
        if not 0 <= candles[0].open_ms - at_ms <= MAX_PRICE_DELAY_MS:
            raise LookupError("No timely price")
        return candles[0].open
