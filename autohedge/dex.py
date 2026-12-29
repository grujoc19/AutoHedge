"""Public DEX Screener pair snapshots with receipt-time replay."""

import argparse
import json
import re
import sqlite3
import sys
import time
from contextlib import closing
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

import httpx

API = "https://api.dexscreener.com/latest/dex/pairs"
MAX_BYTES = 512 * 1024


class SnapshotError(ValueError):
    """Safe diagnostics without remote response content."""


def _chain(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", value):
        raise SnapshotError("invalid_chain")
    return value


def _address(value: str) -> str:
    if not isinstance(value, str):
        raise SnapshotError("invalid_address")
    if re.fullmatch(r"0x[0-9a-fA-F]{40}", value):
        return value.lower()
    if re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]{32,44}", value):
        return value
    raise SnapshotError("invalid_address")


def _number(value, *, signed=False) -> str | None:
    if value is None:
        return None
    raw = str(value)
    if not re.fullmatch(
        r"-?[0-9]{1,60}(?:\.[0-9]{1,60})?(?:[eE][+-]?[0-9]{1,3})?",
        raw,
    ):
        raise SnapshotError("invalid_number")
    number = Decimal(raw)
    if abs(number.adjusted()) > 60 or (not signed and number < 0):
        raise SnapshotError("invalid_number")
    return format(number, "f")


def _timestamp(value: int) -> int:
    if type(value) is not int or not 0 <= value < 2**63:
        raise SnapshotError("invalid_timestamp")
    return value


def _count(value) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value < 2**63:
        raise SnapshotError("invalid_count")
    return value


def _group(obj: dict, key: str) -> dict:
    value = obj.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise SnapshotError("invalid_group")
    return value


@dataclass(frozen=True)
class Snapshot:
    chain: str
    pair: str
    received_ms: int
    dex: str
    base_address: str
    quote_address: str
    price_native: str
    price_usd: str | None
    liquidity_usd: str | None
    volume_m5: str | None
    volume_h24: str | None
    change_pct_m5: str | None
    buys_m5: int | None
    sells_m5: int | None


def parse_snapshot(
    body: bytes, chain: str, pair: str, received_ms: int
) -> Snapshot:
    """Require the requested pool. Missing metrics stay unknown."""
    try:
        data = json.loads(body, parse_float=Decimal)
        pairs = data["pairs"]
        if (
            not isinstance(pairs, list)
            or len(pairs) != 1
            or not isinstance(pairs[0], dict)
        ):
            raise SnapshotError("expected_one_pair")
        row = pairs[0]
        if row["chainId"] != _chain(chain) or _address(
            row["pairAddress"]
        ) != _address(pair):
            raise SnapshotError("unexpected_pair")
        dex = row["dexId"]
        if not isinstance(dex, str) or not re.fullmatch(
            r"[a-zA-Z0-9._-]{1,80}", dex
        ):
            raise SnapshotError("invalid_dex")
        base = _address(row["baseToken"]["address"])
        quote = _address(row["quoteToken"]["address"])
        if base == quote:
            raise SnapshotError("identical_tokens")
        native = _number(row["priceNative"])
        usd = _number(row.get("priceUsd"))
        if (
            native is None
            or Decimal(native) <= 0
            or (usd is not None and Decimal(usd) <= 0)
        ):
            raise SnapshotError("invalid_price")
        volume = _group(row, "volume")
        counts = _group(_group(row, "txns"), "m5")
        return Snapshot(
            chain=chain,
            pair=_address(pair),
            received_ms=_timestamp(received_ms),
            dex=dex,
            base_address=base,
            quote_address=quote,
            price_native=native,
            price_usd=usd,
            liquidity_usd=_number(
                _group(row, "liquidity").get("usd")
            ),
            volume_m5=_number(volume.get("m5")),
            volume_h24=_number(volume.get("h24")),
            change_pct_m5=_number(
                _group(row, "priceChange").get("m5"), signed=True
            ),
            buys_m5=_count(counts.get("buys")),
            sells_m5=_count(counts.get("sells")),
        )
    except SnapshotError:
        raise
    except (
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
        InvalidOperation,
    ) as exc:
        raise SnapshotError("invalid_response") from exc


def fetch(client: httpx.Client, chain: str, pair: str) -> Snapshot:
    url = f"{API}/{_chain(chain)}/{_address(pair)}"
    with client.stream(
        "GET",
        url,
        headers={"Accept-Encoding": "identity"},
        follow_redirects=False,
        timeout=15,
    ) as response:
        if response.status_code != 200:
            raise SnapshotError(f"HTTP {response.status_code}")
        if (
            response.headers.get(
                "content-encoding", "identity"
            ).lower()
            != "identity"
        ):
            raise SnapshotError("unsupported_encoding")
        body = bytearray()
        for chunk in response.iter_bytes(chunk_size=65536):
            if len(body) + len(chunk) > MAX_BYTES:
                raise SnapshotError("response_too_large")
            body.extend(chunk)
        return parse_snapshot(
            bytes(body), chain, pair, time.time_ns() // 1_000_000
        )


class SnapshotStore:
    """Keep distinct observations even if all rolling metrics are unchanged."""

    def __init__(self, path: Path, *, read_only: bool = False):
        if read_only:
            self.db = sqlite3.connect(
                path.resolve().as_uri() + "?mode=ro",
                uri=True,
                timeout=10,
            )
            return
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=10)
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS dex_snapshots (
                chain TEXT NOT NULL, pair TEXT NOT NULL, received_ms INTEGER NOT NULL,
                dex TEXT NOT NULL, base_address TEXT NOT NULL, quote_address TEXT NOT NULL,
                price_native TEXT NOT NULL, price_usd TEXT, liquidity_usd TEXT,
                volume_m5 TEXT, volume_h24 TEXT, change_pct_m5 TEXT,
                buys_m5 INTEGER, sells_m5 INTEGER,
                PRIMARY KEY (chain, pair, received_ms)
            );
        """)

    def close(self):
        self.db.close()

    def save(self, item: Snapshot):
        with self.db:
            self.db.execute(
                """
                INSERT INTO dex_snapshots VALUES (
                  :chain, :pair, :received_ms, :dex, :base_address, :quote_address,
                  :price_native, :price_usd, :liquidity_usd, :volume_m5, :volume_h24,
                  :change_pct_m5, :buys_m5, :sells_m5
                )
            """,
                asdict(item),
            )

    def recent(
        self,
        chain: str,
        pair: str,
        limit: int,
        *,
        as_of_ms: int | None = None,
    ) -> list[Snapshot]:
        if limit < 1:
            raise ValueError("Expected a positive limit")
        cutoff = (
            time.time_ns() // 1_000_000
            if as_of_ms is None
            else _timestamp(as_of_ms)
        )
        rows = self.db.execute(
            """
            SELECT * FROM dex_snapshots
            WHERE chain = ? AND pair = ? AND received_ms <= ?
            ORDER BY received_ms DESC LIMIT ?
        """,
            (_chain(chain), _address(pair), cutoff, limit),
        )
        return [Snapshot(*row) for row in rows]


def _timestamp_arg(value: str) -> int:
    return _timestamp(int(value))


def main(args: list[str]) -> int:
    from autohedge.news.context import (
        add_news_options,
        emit_report,
        validate_news_options,
    )

    parser = argparse.ArgumentParser(
        prog="autohedge dex",
        description="Collect one public DEX Screener pool snapshot.",
    )
    parser.add_argument("--chain", required=True, type=_chain)
    parser.add_argument(
        "--pair",
        required=True,
        type=_address,
        help="Pool address on the specified chain.",
    )
    parser.add_argument(
        "--db", type=Path, default=Path(".autohedge/dex.sqlite3")
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--watch",
        type=int,
        metavar="SECONDS",
        help="Repeat every 30 seconds or longer.",
    )
    mode.add_argument(
        "--latest",
        type=int,
        metavar="N",
        help="Read N local snapshots offline.",
    )
    mode.add_argument(
        "--check-liquidity",
        action="store_true",
        help="Compare the latest local USD liquidity to the previous five readings.",
    )
    parser.add_argument(
        "--as-of-ms",
        type=_timestamp_arg,
        help="Replay the check at this UTC Unix millisecond.",
    )
    parser.add_argument(
        "--drop-pct",
        type=int,
        choices=range(1, 101),
        metavar="PCT",
        help="Alert on a drop of 1–100 percent (default 20).",
    )
    add_news_options(parser)
    options = parser.parse_args(args)
    validate_news_options(
        parser, options, checking=options.check_liquidity
    )
    if not options.check_liquidity and (
        options.as_of_ms is not None or options.drop_pct is not None
    ):
        parser.error(
            "--as-of-ms and --drop-pct require --check-liquidity"
        )
    if options.watch is not None and not 30 <= options.watch <= 86400:
        parser.error("--watch must be between 30 and 86400 seconds")
    if (
        options.latest is not None
        and not 1 <= options.latest <= 10000
    ):
        parser.error("--latest must be between 1 and 10000")
    try:
        with closing(
            SnapshotStore(
                options.db.expanduser(),
                read_only=options.check_liquidity,
            )
        ) as store:
            if options.check_liquidity:
                from autohedge.liquidity import (
                    DEFAULT_DROP_PCT,
                    assess_liquidity,
                )

                cutoff = options.as_of_ms
                if cutoff is None:
                    cutoff = time.time_ns() // 1_000_000
                report = assess_liquidity(
                    store,
                    options.chain,
                    options.pair,
                    as_of_ms=cutoff,
                    drop_pct=options.drop_pct or DEFAULT_DROP_PCT,
                )
                return emit_report(report, options)
            if options.latest:
                for item in store.recent(
                    options.chain, options.pair, options.latest
                ):
                    print(json.dumps(asdict(item)))
                return 0
            with httpx.Client() as client:
                while True:
                    item = fetch(client, options.chain, options.pair)
                    store.save(item)
                    print(json.dumps(asdict(item)), flush=True)
                    if options.watch is None:
                        return 0
                    time.sleep(options.watch)
    except KeyboardInterrupt:
        return 130
    except (
        SnapshotError,
        httpx.HTTPError,
        OSError,
        sqlite3.Error,
    ) as exc:
        reason = (
            str(exc)
            if isinstance(exc, SnapshotError)
            else type(exc).__name__
        )
        print(
            json.dumps({"event": "stopped", "reason": reason}),
            file=sys.stderr,
        )
        return 1
