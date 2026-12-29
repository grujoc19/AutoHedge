"""Read-only Binance Spot aggregate trade ingestion and local replay."""

import argparse
import json
import re
import sqlite3
import sys
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import asdict, dataclass
from decimal import Decimal
from pathlib import Path

from websockets.exceptions import (
    InvalidProxyStatus,
    InvalidStatus,
    WebSocketException,
)
from websockets.sync.client import connect

ENDPOINT = "wss://data-stream.binance.vision/ws"
IDLE_SECONDS = 30
MAX_RETRIES = 5
MAX_CLOCK_SKEW_MS = 5000


class StreamError(Exception):
    """The stream cannot provide a reliable new trade."""


def _symbol(value: str) -> str:
    if not re.fullmatch(r"[a-zA-Z0-9]{2,30}", value):
        raise argparse.ArgumentTypeError(
            "Expected an alphanumeric Spot symbol"
        )
    return value.upper()


def _integer(value: object) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("Invalid trade ID or time")
    return value


def _amount(value: object) -> str:
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[0-9]{1,24}(?:\.[0-9]{1,24})?", value)
        or Decimal(value) <= 0
    ):
        raise ValueError("Invalid positive decimal")
    return value


@dataclass(frozen=True)
class Trade:
    symbol: str
    aggregate_id: int
    first_id: int
    last_id: int
    price: str
    quantity: str
    taker_side: str
    trade_ms: int
    event_ms: int
    received_ms: int


def parse_trade(
    raw: str | bytes, symbol: str, received_ms: int
) -> Trade:
    """Parse a single raw aggTrade frame. Times are UTC Unix milliseconds."""
    try:
        msg = json.loads(raw)
        if not isinstance(msg, dict):
            raise TypeError("Expected an object")
        if msg.get("e") == "serverShutdown":
            raise StreamError("server_shutdown")
        if msg["e"] != "aggTrade" or msg["s"] != symbol:
            raise ValueError("Unexpected event or symbol")
        if not isinstance(msg["m"], bool):
            raise TypeError("Invalid maker flag")
        trade = Trade(
            symbol=symbol,
            aggregate_id=_integer(msg["a"]),
            first_id=_integer(msg["f"]),
            last_id=_integer(msg["l"]),
            price=_amount(msg["p"]),
            quantity=_amount(msg["q"]),
            taker_side="sell" if msg["m"] else "buy",
            trade_ms=_integer(msg["T"]),
            event_ms=_integer(msg["E"]),
            received_ms=_integer(received_ms),
        )
        if (
            trade.first_id > trade.last_id
            or trade.trade_ms > trade.event_ms
        ):
            raise ValueError("Invalid event ordering")
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise StreamError("invalid_trade") from exc
    if trade.received_ms - trade.trade_ms > IDLE_SECONDS * 1000:
        raise StreamError("stale_trade")
    if trade.event_ms - trade.received_ms > MAX_CLOCK_SKEW_MS:
        raise StreamError("clock_skew")
    return trade


class TradeStore:
    """Local trade storage with ordering and IDs scoped to a symbol."""

    def __init__(self, path: Path, *, read_only: bool = False):
        if read_only:
            self.db = sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=10,
            )
            self.db.row_factory = sqlite3.Row
            return
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            PRAGMA synchronous=NORMAL;
            CREATE TABLE IF NOT EXISTS binance_agg_trades (
                symbol TEXT NOT NULL, aggregate_id INTEGER NOT NULL,
                first_id INTEGER NOT NULL, last_id INTEGER NOT NULL,
                price TEXT NOT NULL, quantity TEXT NOT NULL, taker_side TEXT NOT NULL,
                trade_ms INTEGER NOT NULL, event_ms INTEGER NOT NULL, received_ms INTEGER NOT NULL,
                PRIMARY KEY(symbol, aggregate_id)
            );
            CREATE INDEX IF NOT EXISTS received_trades ON binance_agg_trades
                (symbol, received_ms, aggregate_id);
        """)

    def close(self):
        self.db.close()

    def save(self, trade: Trade) -> int | None:
        """Return the size of an observed forward gap, or None for a duplicate."""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            previous = self.db.execute(
                "SELECT MAX(aggregate_id) FROM binance_agg_trades WHERE symbol=?",
                (trade.symbol,),
            ).fetchone()[0]
            inserted = self.db.execute(
                """
                INSERT INTO binance_agg_trades VALUES(
                    :symbol, :aggregate_id, :first_id, :last_id,
                    :price, :quantity, :taker_side, :trade_ms, :event_ms, :received_ms
                ) ON CONFLICT(symbol, aggregate_id) DO NOTHING
            """,
                asdict(trade),
            )
            if not inserted.rowcount:
                return None
        return (
            0
            if previous is None
            else max(0, trade.aggregate_id - previous - 1)
        )

    def interval(
        self, symbol: str, *, start_ms: int, as_of_ms: int
    ) -> Iterator[Trade]:
        """Stream trades in exchange order, using only data known by the cutoff."""
        start = _integer(start_ms)
        cutoff = _integer(as_of_ms)
        # Reuse the receipt index, allowing the same clock skew as ingestion.
        rows = self.db.execute(
            """
            SELECT * FROM binance_agg_trades
            WHERE symbol=? AND received_ms BETWEEN ? AND ?
              AND event_ms <= ? AND trade_ms BETWEEN ? AND ?
            ORDER BY trade_ms, aggregate_id
            """,
            (
                _symbol(symbol),
                start - MAX_CLOCK_SKEW_MS,
                cutoff,
                cutoff,
                start,
                cutoff,
            ),
        )
        for row in rows:
            yield Trade(**row)

    def recent(
        self, symbol: str, limit: int, *, as_of_ms: int | None = None
    ) -> list[Trade]:
        if limit < 1:
            raise ValueError("Expected a positive limit")
        cutoff = (
            _integer(as_of_ms)
            if as_of_ms is not None
            else time.time_ns() // 1_000_000
        )
        rows = self.db.execute(
            """
            SELECT * FROM binance_agg_trades
            WHERE symbol=? AND received_ms <= ? AND event_ms <= ?
            ORDER BY received_ms DESC, aggregate_id DESC LIMIT ?
        """,
            (_symbol(symbol), cutoff, cutoff, limit),
        )
        return [Trade(**row) for row in rows]


def _notice(event: str, **fields):
    print(
        json.dumps({"event": event, **fields}),
        file=sys.stderr,
        flush=True,
    )


def collect(symbol: str, store: TradeStore, limit: int | None):
    """Yield newly persisted trades. Never request user data or send orders."""
    symbol = _symbol(symbol)
    url = f"{ENDPOINT}/{symbol.lower()}@aggTrade"
    failures = 0
    count = 0
    while limit is None or count < limit:
        try:
            with connect(
                url,
                open_timeout=10,
                close_timeout=3,
                max_size=16384,
                ping_interval=None,
            ) as ws:
                started = time.monotonic()
                while True:
                    raw = ws.recv(timeout=IDLE_SECONDS)
                    trade = parse_trade(
                        raw, symbol, time.time_ns() // 1_000_000
                    )
                    gap = store.save(trade)
                    if gap is None:
                        continue
                    if gap:
                        _notice(
                            "gap",
                            symbol=symbol,
                            before=trade.aggregate_id,
                            missing_ids=gap,
                        )
                    if time.monotonic() - started >= 60:
                        failures = 0
                    count += 1
                    yield trade
                    if count == limit:
                        return
        except (WebSocketException, OSError, StreamError) as exc:
            if (
                isinstance(exc, (InvalidProxyStatus, InvalidStatus))
                and 400 <= exc.response.status_code < 500
            ):
                raise StreamError(
                    f"HTTP {exc.response.status_code}"
                ) from exc
            reason = (
                str(exc)
                if isinstance(exc, StreamError)
                else type(exc).__name__
            )
            if failures >= MAX_RETRIES:
                raise StreamError(reason) from exc
            delay = 2**failures
            failures += 1
            _notice(
                "reconnect",
                symbol=symbol,
                reason=reason,
                delay_seconds=delay,
            )
            time.sleep(delay)


def _volume_multiple(value: str) -> int:
    result = int(value)
    if not 2 <= result <= 1000:
        raise argparse.ArgumentTypeError(
            "Expected a multiple from 2 to 1000"
        )
    return result


def _cutoff(value: str) -> int:
    return _integer(int(value))


def main(args: list[str]) -> int:
    from autohedge.news.context import (
        add_news_options,
        emit_report,
        validate_news_options,
    )

    parser = argparse.ArgumentParser(
        prog="autohedge market",
        description="Collect public Binance Spot aggregate trades.",
    )
    parser.add_argument("--symbol", type=_symbol, default="BTCUSDT")
    parser.add_argument(
        "--db", type=Path, default=Path(".autohedge/market.sqlite3")
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--limit",
        type=int,
        help="Stop after N new records (default 1).",
    )
    mode.add_argument(
        "--watch",
        action="store_true",
        help="Collect until interrupted or retries are exhausted.",
    )
    mode.add_argument(
        "--latest",
        type=int,
        help="Read N local records without a network connection.",
    )
    mode.add_argument(
        "--check-flow",
        action="store_true",
        help="Screen six completed 30-second windows of local trades offline.",
    )
    parser.add_argument(
        "--as-of-ms",
        type=_cutoff,
        help="Replay at a UTC Unix millisecond cutoff.",
    )
    parser.add_argument(
        "--volume-multiple",
        type=_volume_multiple,
        metavar="N",
        help="Volume multiple of the median (2–1000, default 3).",
    )
    parser.add_argument(
        "--taker-pct",
        type=int,
        choices=range(51, 101),
        metavar="PCT",
        help="Dominant taker volume share (51–100, default 80).",
    )
    add_news_options(parser)
    options = parser.parse_args(args)
    validate_news_options(
        parser, options, checking=options.check_flow
    )
    if not options.check_flow and any(
        value is not None
        for value in (
            options.as_of_ms,
            options.volume_multiple,
            options.taker_pct,
        )
    ):
        parser.error("Flow options require --check-flow")
    if any(
        count is not None and count < 1
        for count in (options.limit, options.latest)
    ):
        parser.error("Counts must be positive")
    try:
        if options.check_flow:
            from autohedge.flow import assess_flow

            cutoff = options.as_of_ms
            if cutoff is None:
                cutoff = time.time_ns() // 1_000_000
            with closing(
                TradeStore(options.db.expanduser(), read_only=True)
            ) as store:
                report = assess_flow(
                    store,
                    options.symbol,
                    as_of_ms=cutoff,
                    volume_multiple=options.volume_multiple or 3,
                    taker_pct=options.taker_pct or 80,
                )
            return emit_report(report, options)
        with closing(TradeStore(options.db.expanduser())) as store:
            if options.latest:
                trades = store.recent(options.symbol, options.latest)
            else:
                trades = collect(
                    options.symbol,
                    store,
                    None if options.watch else options.limit or 1,
                )
            for trade in trades:
                print(json.dumps(asdict(trade)), flush=True)
        return 0
    except KeyboardInterrupt:
        return 130
    except (StreamError, OSError, sqlite3.Error) as exc:
        _notice(
            "stopped",
            symbol=options.symbol,
            reason=str(exc)
            if isinstance(exc, StreamError)
            else type(exc).__name__,
        )
        return 1
