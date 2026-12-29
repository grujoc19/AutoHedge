"""Replay Binance daily archives to measure what follows a flow alert."""

import argparse
import csv
import io
import json
import math
import re
import sys
import zipfile
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
from hashlib import sha256
from pathlib import Path
from statistics import fmean, stdev
from typing import NamedTuple

import httpx

from autohedge.flow import (
    BASELINE_SIZE,
    WINDOW_MS,
    check_thresholds,
    flow_alerts,
)
from autohedge.market import IDLE_SECONDS, _symbol

# The bucket behind https://data.binance.vision
ARCHIVE = (
    "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
    "/data/spot/daily/aggTrades"
)
MAX_BYTES = 512 * 1024 * 1024
DAY_MS = 86_400_000
IDLE_MS = IDLE_SECONDS * 1000
HORIZONS = (60, 300, 900, 3600)
SIDES = {"buy_pressure": 1, "sell_pressure": -1}


class ArchiveError(Exception):
    """A daily archive is missing, damaged or unreadable."""


class HistoricalTrade(NamedTuple):
    aggregate_id: int
    price: float
    quantity: Decimal
    taker_buy: bool
    trade_ms: int


@dataclass
class _Window:
    index: int
    volume: Decimal = Decimal(0)
    buys: Decimal = Decimal(0)
    trades: int = 0
    intact: bool = True


@dataclass
class Observation:
    """One evaluable window. Prices stay None when no timely trade follows."""

    end_ms: int
    known_ms: int
    alerts: list[str]
    entry: float | None = None
    exits: list[float | None] = field(
        default_factory=lambda: [None] * len(HORIZONS)
    )


def _name(symbol: str, day: date) -> str:
    return f"{symbol}-aggTrades-{day.isoformat()}"


def _expected_digest(path: Path) -> str:
    match = re.fullmatch(
        r"([0-9a-f]{64})\s+(\S+)\s*",
        path.read_text(encoding="ascii", errors="replace"),
    )
    if not match or match[2] != path.name.removesuffix(".CHECKSUM"):
        raise ArchiveError(f"invalid_checksum_file {path.name}")
    return match[1]


def verify(directory: Path, symbol: str, day: date) -> Path:
    """Return the local archive after checking it against its checksum."""
    path = directory / f"{_name(symbol, day)}.zip"
    checksum = path.with_name(path.name + ".CHECKSUM")
    if not path.is_file() or not checksum.is_file():
        raise ArchiveError(f"missing_archive {path.name}")
    digest = sha256()
    with path.open("rb") as file:
        while chunk := file.read(1024 * 1024):
            digest.update(chunk)
    if digest.hexdigest() != _expected_digest(checksum):
        raise ArchiveError(f"checksum_mismatch {path.name}")
    return path


def _download(client: httpx.Client, url: str, target: Path):
    partial = target.with_name(target.name + ".part")
    try:
        with (
            client.stream(
                "GET", url, follow_redirects=False, timeout=30
            ) as response,
            partial.open("wb") as file,
        ):
            if response.status_code != 200:
                raise ArchiveError(
                    f"HTTP {response.status_code} {target.name}"
                )
            size = 0
            for chunk in response.iter_bytes(1024 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise ArchiveError(
                        f"archive_too_large {target.name}"
                    )
                file.write(chunk)
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)


def download(
    client: httpx.Client, directory: Path, symbol: str, day: date
):
    """Fetch only missing files. Verification happens before each replay."""
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    name = f"{_name(symbol, day)}.zip"
    for filename in (name + ".CHECKSUM", name):
        target = directory / filename
        if not target.exists():
            _download(
                client, f"{ARCHIVE}/{symbol}/{filename}", target
            )


def read_trades(path: Path, day: date) -> Iterator[HistoricalTrade]:
    """Stream one archive. Binance uses microseconds from 2025 onward."""
    start = int(
        datetime(
            day.year, day.month, day.day, tzinfo=timezone.utc
        ).timestamp()
        * 1000
    )
    divisor = 1000 if day.year >= 2025 else 1
    try:
        with (
            zipfile.ZipFile(path) as archive,
            archive.open(path.stem + ".csv") as raw,
            io.TextIOWrapper(
                raw, encoding="ascii", newline=""
            ) as text,
        ):
            for row in csv.reader(text):
                price, quantity = float(row[1]), Decimal(row[2])
                trade_ms = int(row[5]) // divisor
                if (
                    not 0 < price < math.inf
                    or not quantity.is_finite()
                    or quantity <= 0
                    or not start <= trade_ms < start + DAY_MS
                    or row[6] not in ("True", "False")
                ):
                    raise ValueError("Invalid trade")
                yield HistoricalTrade(
                    int(row[0]),
                    price,
                    quantity,
                    row[6] == "False",
                    trade_ms,
                )
    except (
        ValueError,
        IndexError,
        KeyError,
        InvalidOperation,
        EOFError,
        OSError,
        zipfile.BadZipFile,
    ) as exc:
        raise ArchiveError(f"invalid_archive {path.name}") from exc


def replay(
    trades: Iterable[HistoricalTrade],
    *,
    volume_multiple: int = 3,
    taker_pct: int = 80,
    latency_ms: int = 1000,
) -> list[Observation]:
    """Apply the live rule in trade order and price each outcome afterwards.

    A window becomes known with the first trade after its end, as in the live
    check. The entry uses the first trade at least latency_ms later. Exits
    count from that same target time.
    """
    check_thresholds(volume_multiple, taker_pct)
    if type(latency_ms) is not int or not 0 <= latency_ms <= 60_000:
        raise ValueError("Expected a latency from 0 to 60000 ms")
    observations: list[Observation] = []
    windows: deque[_Window] = deque(maxlen=BASELINE_SIZE + 1)
    offsets = (0, *(seconds * 1000 for seconds in HORIZONS))
    pending = [deque() for _ in offsets]
    next_due = math.inf
    previous = None
    with localcontext() as ctx:
        ctx.prec = 96
        for trade in trades:
            now = trade.trade_ms
            if now >= next_due:
                next_due = math.inf
                for slot, queue in enumerate(pending):
                    while queue and queue[0][0] <= now:
                        due, item = queue.popleft()
                        if now - due > IDLE_MS:
                            continue
                        if slot:
                            item.exits[slot - 1] = trade.price
                        else:
                            item.entry = trade.price
                    if queue:
                        next_due = min(next_due, queue[0][0])

            linked = (
                previous is not None
                and trade.aggregate_id == previous.aggregate_id + 1
                and 0 <= now - previous.trade_ms <= IDLE_MS
            )
            index = now // WINDOW_MS
            if not windows or index != windows[-1].index:
                if (
                    linked
                    and len(windows) == BASELINE_SIZE + 1
                    and all(w.intact for w in windows)
                    and windows[-1].index - windows[0].index
                    == BASELINE_SIZE
                ):
                    last = windows[-1]
                    item = Observation(
                        end_ms=(last.index + 1) * WINDOW_MS,
                        known_ms=now,
                        alerts=flow_alerts(
                            [w.volume for w in windows],
                            last.buys,
                            last.trades,
                            volume_multiple=volume_multiple,
                            taker_pct=taker_pct,
                        ),
                    )
                    observations.append(item)
                    for offset, queue in zip(
                        offsets, pending, strict=True
                    ):
                        due = now + latency_ms + offset
                        queue.append((due, item))
                        next_due = min(next_due, due)
                windows.append(_Window(index))
            window = windows[-1]
            window.volume += trade.quantity
            if trade.taker_buy:
                window.buys += trade.quantity
            window.trades += 1
            window.intact &= linked
            previous = trade
    return observations


def _move(item: Observation, slot: int) -> float | None:
    """Price change in basis points from entry to one horizon."""
    if item.entry is None or item.exits[slot] is None:
        return None
    return (item.exits[slot] / item.entry - 1) * 10_000


def _mean(values: list[float]) -> dict:
    """Mean with a normal-approximation 95% interval."""
    if not values:
        return {"mean_bps": None, "ci95_bps": None}
    mean = fmean(values)
    interval = None
    if len(values) > 1:
        margin = 1.96 * stdev(values) / math.sqrt(len(values))
        interval = [round(mean - margin, 3), round(mean + margin, 3)]
    return {"mean_bps": round(mean, 3), "ci95_bps": interval}


def summarize(
    observations: list[Observation],
    *,
    fee_bps: float = 10,
    slippage_bps: float = 1,
) -> dict:
    """Keep alerts whose holding periods do not overlap, per rule and horizon."""
    if not all(
        math.isfinite(x) and 0 <= x <= 1000
        for x in (fee_bps, slippage_bps)
    ):
        raise ValueError("Expected costs from 0 to 1000 bps per side")
    cost = 2 * (fee_bps + slippage_bps)
    baseline = {}
    pressure = {side: {} for side in SIDES}
    spikes = {}
    for slot, seconds in enumerate(HORIZONS):
        moves = [
            (item, move)
            for item in observations
            if (move := _move(item, slot)) is not None
        ]

        def separate(alert, moves=moves, seconds=seconds):
            free = 0
            for item, move in moves:
                if alert in item.alerts and item.known_ms >= free:
                    free = item.known_ms + seconds * 1000
                    yield move

        every = [move for _, move in moves]
        drift = fmean(every) if every else None
        typical = fmean(map(abs, every)) if every else None
        baseline[str(seconds)] = {
            "windows": len(every),
            "mean_bps": None if drift is None else round(drift, 3),
            "mean_abs_bps": None
            if typical is None
            else round(typical, 3),
        }
        for side, sign in SIDES.items():
            gross = [sign * move for move in separate(side)]
            stats = _mean(gross)
            pressure[side][str(seconds)] = {
                "trades": len(gross),
                **stats,
                "excess_bps": round(fmean(gross) - sign * drift, 3)
                if gross
                else None,
                "net_bps": round(fmean(gross) - cost, 3)
                if gross
                else None,
                "hit_rate": round(
                    sum(move > 0 for move in gross) / len(gross), 4
                )
                if gross
                else None,
                "net_hit_rate": round(
                    sum(move > cost for move in gross) / len(gross), 4
                )
                if gross
                else None,
            }
        sizes = [abs(move) for move in separate("volume_spike")]
        spikes[str(seconds)] = {
            "events": len(sizes),
            "mean_abs_bps": round(fmean(sizes), 3) if sizes else None,
            "ratio_to_baseline": round(fmean(sizes) / typical, 3)
            if sizes and typical
            else None,
        }
    return {
        "round_trip_cost_bps": cost,
        "alert_windows": {
            name: sum(name in item.alerts for item in observations)
            for name in ("volume_spike", *SIDES)
        },
        "baseline": baseline,
        "pressure": pressure,
        "volume_spike": spikes,
    }


def evaluate(
    directory: Path,
    symbol: str,
    start: date,
    end: date,
    *,
    volume_multiple: int = 3,
    taker_pct: int = 80,
    latency_ms: int = 1000,
    fee_bps: float = 10,
    slippage_bps: float = 1,
) -> dict:
    """Evaluate an inclusive range of UTC days from local archives."""
    symbol = _symbol(symbol)
    if end < start:
        raise ValueError("The end date precedes the start date")
    days = [
        start + timedelta(days=n)
        for n in range((end - start).days + 1)
    ]
    # Check all inputs first. A missing day must not shorten the sample.
    paths = [verify(directory, symbol, day) for day in days]
    observations = replay(
        (
            trade
            for path, day in zip(paths, days, strict=True)
            for trade in read_trades(path, day)
        ),
        volume_multiple=volume_multiple,
        taker_pct=taker_pct,
        latency_ms=latency_ms,
    )
    windows = len(days) * DAY_MS // WINDOW_MS
    return {
        "schema_version": 1,
        "rule": "binance_spot_flow_v1",
        "symbol": symbol,
        "start": start.isoformat(),
        "end_inclusive": end.isoformat(),
        "volume_multiple": volume_multiple,
        "taker_pct": taker_pct,
        "latency_ms": latency_ms,
        "fee_bps": fee_bps,
        "slippage_bps": slippage_bps,
        "windows": windows,
        "evaluated_windows": len(observations),
        **summarize(
            observations, fee_bps=fee_bps, slippage_bps=slippage_bps
        ),
    }


def _cell(value) -> str:
    if value is None:
        return "-"
    if isinstance(value, list):
        return f"[{value[0]:.2f}, {value[1]:.2f}]"
    return f"{value:.2f}" if isinstance(value, float) else str(value)


def render(report: dict) -> str:
    counts = report["alert_windows"]
    lines = [
        f"{report['symbol']} {report['start']} to {report['end_inclusive']} (UTC)",
        f"Windows evaluated: {report['evaluated_windows']} of {report['windows']}",
        "Alert windows: "
        + ", ".join(f"{name} {n}" for name, n in counts.items()),
        f"Assumed round-trip cost: {report['round_trip_cost_bps']:g} bps. "
        "Moves in basis points (1 bp = 0.01%).",
        "",
        f"{'alert':<14}{'horizon':>8}{'trades':>8}{'gross':>9}"
        f"{'95% interval':>18}{'excess':>9}{'net':>9}{'hit rate':>10}",
    ]
    for side, horizons in report["pressure"].items():
        for seconds, row in horizons.items():
            lines.append(
                f"{side:<14}{seconds + 's':>8}{row['trades']:>8}"
                f"{_cell(row['mean_bps']):>9}{_cell(row['ci95_bps']):>18}"
                f"{_cell(row['excess_bps']):>9}{_cell(row['net_bps']):>9}"
                f"{_cell(row['hit_rate']):>10}"
            )
    lines += [
        "",
        f"{'volume_spike':<14}{'horizon':>8}{'events':>8}"
        f"{'abs move':>10}{'all windows':>13}{'ratio':>8}",
    ]
    for seconds, row in report["volume_spike"].items():
        typical = report["baseline"][seconds]["mean_abs_bps"]
        lines.append(
            f"{'':<14}{seconds + 's':>8}{row['events']:>8}"
            f"{_cell(row['mean_abs_bps']):>10}{_cell(typical):>13}"
            f"{_cell(row['ratio_to_baseline']):>8}"
        )
    return "\n".join(lines)


def main(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="autohedge evaluate",
        description="Measure price moves after Binance flow alerts on official daily archives.",
    )
    parser.add_argument("--symbol", type=_symbol, default="BTCUSDT")
    parser.add_argument(
        "--start",
        type=date.fromisoformat,
        required=True,
        help="First UTC day, YYYY-MM-DD.",
    )
    parser.add_argument(
        "--end",
        type=date.fromisoformat,
        help="Last UTC day, inclusive (default: the start day).",
    )
    parser.add_argument(
        "--data",
        type=Path,
        default=Path(".autohedge/binance"),
        help="Directory for daily archives.",
    )
    parser.add_argument(
        "--download",
        action="store_true",
        help="Fetch missing archives. Otherwise no network is used.",
    )
    parser.add_argument("--volume-multiple", type=int, default=3)
    parser.add_argument("--taker-pct", type=int, default=80)
    parser.add_argument(
        "--latency-ms",
        type=int,
        default=1000,
        help="Delay from detection to simulated entry (default 1000).",
    )
    parser.add_argument(
        "--fee-bps",
        type=float,
        default=10,
        help="Fee per side in basis points (default 10).",
    )
    parser.add_argument(
        "--slippage-bps",
        type=float,
        default=1,
        help="Slippage per side in basis points (default 1).",
    )
    parser.add_argument(
        "--format", choices=("json", "text"), default="json"
    )
    options = parser.parse_args(args)
    end = options.end or options.start
    directory = options.data.expanduser()
    settings = {
        "volume_multiple": options.volume_multiple,
        "taker_pct": options.taker_pct,
        "latency_ms": options.latency_ms,
    }
    costs = {
        "fee_bps": options.fee_bps,
        "slippage_bps": options.slippage_bps,
    }
    try:
        # Reject bad settings before any download.
        if end < options.start:
            raise ValueError("The end date precedes the start date")
        replay((), **settings)
        summarize([], **costs)
    except ValueError as exc:
        parser.error(str(exc))
    try:
        if options.download:
            with httpx.Client() as client:
                for n in range((end - options.start).days + 1):
                    download(
                        client,
                        directory,
                        options.symbol,
                        options.start + timedelta(days=n),
                    )
        report = evaluate(
            directory,
            options.symbol,
            options.start,
            end,
            **settings,
            **costs,
        )
    except KeyboardInterrupt:
        return 130
    except (ArchiveError, httpx.HTTPError, OSError) as exc:
        reason = (
            str(exc)
            if isinstance(exc, ArchiveError)
            else type(exc).__name__
        )
        print(
            json.dumps({"event": "stopped", "reason": reason}),
            file=sys.stderr,
        )
        return 1
    print(
        json.dumps(report)
        if options.format == "json"
        else render(report)
    )
    return 0
