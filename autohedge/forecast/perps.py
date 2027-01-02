"""Paper shorts on OKX X-Perps without leverage. Public data only.

X-Perps are cash-settled futures with funding that OKX Europe offers to
retail clients in the EEA. There are no account or order endpoints here.
"""

import math
import re
from dataclasses import dataclass

import httpx

from autohedge.forecast.market import (
    DAY_MS,
    MINUTE_MS,
    MarketError,
    fetch_json,
)

API = "https://www.okx.com/api/v5"
PAGE_MINUTES = 100
# The assumed slippage is too optimistic for contracts that hardly trade.
MIN_VOLUME = 250_000
# A larger gap to the spot price suggests another asset with the same ticker.
MAX_PRICE_GAP = 0.03
# OKX keeps three months of funding payments. Older ones would count as zero.
MAX_AGE_MS = 80 * DAY_MS


class UnknownContract(Exception):
    """The exchange no longer knows this contract."""


@dataclass(frozen=True)
class Contract:
    instrument: str
    # Expected funding that a short pays until the exit. Income counts as zero.
    funding_cost_bps: float


@dataclass(frozen=True)
class ShortResult:
    entry_price: float
    exit_price: float
    closed_ms: int
    stopped: bool
    # Positive when the short received it.
    funding_bps: float

    @property
    def gross_bps(self) -> float:
        return (
            1 - self.exit_price / self.entry_price
        ) * 10_000 + self.funding_bps


def _number(value: object) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Expected a finite number")
    return number


def _price(value: object) -> float:
    number = _number(value)
    if number <= 0:
        raise ValueError("Expected a positive price")
    return number


class OkxPerps:
    def __init__(self, client: httpx.Client):
        self.client = client

    def _get(self, path: str, **params) -> list:
        body = fetch_json(self.client, f"{API}/{path}", params)
        if not isinstance(body, dict):
            raise MarketError("invalid_okx_response")
        if body.get("code") == "51001":
            raise UnknownContract
        if body.get("code") != "0" or not isinstance(
            body.get("data"), list
        ):
            raise MarketError("okx_error")
        return body["data"]

    def quote(
        self,
        symbol: str,
        spot_price: float,
        *,
        now_ms: int,
        horizon_ms: int,
        max_spread_bps: float,
    ) -> Contract | None:
        """A liquid contract on this asset, or None."""
        base = symbol.removesuffix("USDT")
        exit_ms = now_ms + horizon_ms
        try:
            matches = sorted(
                (int(row["expTime"]), row["instId"])
                for row in self._get(
                    "public/instruments", instType="FUTURES"
                )
                if row["ruleType"] == "xperp"
                and row["state"] == "live"
                # Category 1 is crypto. Others are stocks and commodities.
                and row["instCategory"] == "1"
                and row["uly"] == f"{base}-USD"
                and int(row["expTime"]) > exit_ms + DAY_MS
            )
            if not matches:
                return None
            instrument = matches[0][1]
            if not re.fullmatch(r"[A-Z0-9_-]{1,60}", instrument):
                raise ValueError("Unexpected contract name")
            (ticker,) = self._get("market/ticker", instId=instrument)
            bid, ask = (
                _price(ticker["bidPx"]),
                _price(ticker["askPx"]),
            )
            middle = (bid + ask) / 2
            if (
                (ask - bid) / middle * 10_000 > max_spread_bps
                or _number(ticker["volCcy24h"]) * middle < MIN_VOLUME
                or abs(middle / spot_price - 1) > MAX_PRICE_GAP
            ):
                return None
            (funding,) = self._get(
                "public/funding-rate", instId=instrument
            )
            due = int(funding["fundingTime"])
            interval = int(funding["nextFundingTime"]) - due
            if interval <= 0:
                raise ValueError("Invalid funding interval")
            # The current estimate stands in for later payments.
            payments = max(0, (exit_ms - due) // interval + 1)
            rate = _number(funding["fundingRate"])
        except UnknownContract:
            return None
        except (TypeError, ValueError, KeyError) as exc:
            raise MarketError("invalid_okx_response") from exc
        return Contract(
            instrument, max(0.0, -rate * payments * 10_000)
        )

    def _minutes(
        self, instrument: str, start_ms: int, end_ms: int
    ) -> dict[int, tuple[float, float, float]] | None:
        """Open, high and close of the mark price for every minute."""
        found = {}
        size = PAGE_MINUTES * MINUTE_MS
        for start in range(start_ms, end_ms + 1, size):
            # Both limits are exclusive.
            for row in self._get(
                "market/history-mark-price-candles",
                instId=instrument,
                bar="1m",
                before=start - 1,
                after=min(start + size, end_ms + MINUTE_MS),
                limit=PAGE_MINUTES,
            ):
                found[int(row[0])] = (
                    _price(row[1]),
                    _price(row[2]),
                    _price(row[4]),
                )
        complete = all(
            at in found
            for at in range(start_ms, end_ms + 1, MINUTE_MS)
        )
        return found if complete else None

    def _funding(
        self, instrument: str, start_ms: int, end_ms: int
    ) -> float | None:
        """Sum of the payments after the entry and up to the exit."""
        (now,) = self._get("public/funding-rate", instId=instrument)
        if int(now["fundingTime"]) <= end_ms:
            return None
        if int(now["fundingTime"]) - start_ms > MAX_AGE_MS:
            raise UnknownContract
        rates = {
            int(row["fundingTime"]): _number(row["realizedRate"])
            for row in self._get(
                "public/funding-rate-history",
                instId=instrument,
                before=start_ms,
                after=end_ms + 1,
                limit=100,
            )
        }
        last = int(now["prevFundingTime"] or 0)
        if start_ms < last <= end_ms and last not in rates:
            return None
        return sum(
            rate
            for at, rate in rates.items()
            if start_ms < at <= end_ms
        )

    def result(
        self,
        instrument: str,
        entry_ms: int,
        exit_ms: int,
        stop_pct: float,
    ) -> ShortResult | None:
        """Replay a short minute by minute. None means no data yet.

        An expired contract or a too old trade raises UnknownContract.
        """
        try:
            minutes = self._minutes(instrument, entry_ms, exit_ms)
            if minutes is None:
                return None
            entry = minutes[entry_ms][0]
            stop = entry * (1 + stop_pct / 100)
            price, closed_ms, stopped = (
                minutes[exit_ms][0],
                exit_ms,
                False,
            )
            for at in range(entry_ms, exit_ms, MINUTE_MS):
                opened, high, closed = minutes[at]
                if high >= stop:
                    # A stop is no guaranteed price. Assume the worse one.
                    price = max(stop, opened, closed)
                    closed_ms, stopped = at + MINUTE_MS, True
                    break
            funding = self._funding(instrument, entry_ms, closed_ms)
        except (TypeError, ValueError, KeyError, IndexError) as exc:
            raise MarketError("invalid_okx_response") from exc
        if funding is None:
            return None
        return ShortResult(
            entry, price, closed_ms, stopped, funding * 10_000
        )
