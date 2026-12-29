"""DEX Screener fixtures, real HTTPX request building and SQLite replay."""

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import httpx

from autohedge.dex import (
    MAX_BYTES,
    SnapshotError,
    SnapshotStore,
    fetch,
    main,
    parse_snapshot,
)

PAIR = "0x" + "Ab" * 20
SOL = "So11111111111111111111111111111111111111112"
NOW = 1_800_000_000_000
ARGS = ["--chain", "ethereum", "--pair", PAIR]


def payload(**changes):
    row = {
        "chainId": "ethereum",
        "pairAddress": PAIR,
        "dexId": "uniswap",
        "baseToken": {"address": "0x" + "12" * 20},
        "quoteToken": {"address": "0x" + "34" * 20},
        "priceNative": "0.001000",
        "priceUsd": "0.0000000000000000123456789",
        "txns": {"m5": {"buys": 4, "sells": 0}},
        "volume": {"m5": 0, "h24": 150.25},
        "priceChange": {"m5": -2.05},
        "liquidity": {"usd": 4321.09},
    }
    return json.dumps({"pairs": [row | changes]}).encode()


class SnapshotTests(unittest.TestCase):
    def test_numeric_precision_and_missing_metrics(self):
        raw = payload().replace(
            b"4321.09", b"4321.091234567890123456"
        )
        item = parse_snapshot(raw, "ethereum", PAIR, NOW)
        self.assertEqual(item.pair, PAIR.lower())
        self.assertEqual(
            item.liquidity_usd, "4321.091234567890123456"
        )
        self.assertEqual(
            item.price_usd, "0.0000000000000000123456789"
        )
        self.assertEqual(item.price_native, "0.001000")
        self.assertEqual(item.change_pct_m5, "-2.05")
        self.assertEqual(item.volume_m5, "0")
        self.assertEqual(item.sells_m5, 0)
        sparse = parse_snapshot(
            payload(
                liquidity=None, priceUsd=None, txns={}, volume={}
            ),
            "ethereum",
            PAIR,
            NOW,
        )
        self.assertIsNone(sparse.liquidity_usd)
        self.assertIsNone(sparse.price_usd)
        self.assertIsNone(sparse.buys_m5)
        self.assertIsNone(sparse.volume_m5)

    def test_pair_identity_and_case_sensitive_base58(self):
        raw = payload(
            chainId="solana",
            pairAddress=SOL,
            baseToken={"address": "A" * 44},
            quoteToken={"address": "B" * 44},
        )
        self.assertEqual(
            parse_snapshot(raw, "solana", SOL, NOW).pair, SOL
        )
        for chain, pair in [
            ("solana", SOL.lower()),
            ("ethereum", SOL),
            ("solana", PAIR),
        ]:
            with (
                self.subTest(chain=chain, pair=pair),
                self.assertRaises(SnapshotError),
            ):
                parse_snapshot(raw, chain, pair, NOW)

    def test_invalid_prices_counts_and_structure(self):
        for changes in [
            {"priceNative": "0"},
            {"priceUsd": "1e9999"},
            {"priceUsd": "NaN"},
            {"liquidity": {"usd": -1}},
            {"volume": {"h24": float("inf")}},
            {"txns": {"m5": {"buys": True}}},
            {"txns": {"m5": {"sells": -2}}},
            {"volume": []},
            {"baseToken": None},
            {"dexId": "a/b"},
            {"baseToken": {"address": "0x" + "34" * 20}},
        ]:
            with (
                self.subTest(changes=changes),
                self.assertRaises(SnapshotError),
            ):
                parse_snapshot(
                    payload(**changes), "ethereum", PAIR, NOW
                )
        for raw in [
            b"bad",
            b"[]",
            b'{"pairs":null}',
            b'{"pairs":[]}',
            b'{"pairs":[{},{}]}',
        ]:
            with self.assertRaises(SnapshotError):
                parse_snapshot(raw, "ethereum", PAIR, NOW)


class CollectorTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "dex.sqlite3"
        self.args = [*ARGS, "--db", str(self.db)]

    def test_replay_by_receipt_chain_and_pool_across_restart(self):
        item = parse_snapshot(payload(), "ethereum", PAIR, NOW)
        later = parse_snapshot(payload(), "ethereum", PAIR, NOW + 1)
        with closing(SnapshotStore(self.db)) as store:
            store.save(item)
            store.save(later)
        with closing(SnapshotStore(self.db)) as store:
            self.assertEqual(
                store.recent(
                    "ethereum", PAIR.lower(), 2, as_of_ms=NOW + 1
                ),
                [later, item],
            )
            self.assertEqual(
                store.recent("ethereum", PAIR, 2, as_of_ms=NOW),
                [item],
            )
            self.assertEqual(
                store.recent("ethereum", PAIR, 2, as_of_ms=NOW - 1),
                [],
            )
            self.assertEqual(
                store.recent("base", PAIR, 2, as_of_ms=NOW), []
            )
            self.assertEqual(
                store.recent(
                    "ethereum", "0x" + "99" * 20, 2, as_of_ms=NOW
                ),
                [],
            )
            with self.assertRaises(ValueError):
                store.recent("ethereum", PAIR, 2, as_of_ms=True)

    def test_one_request_then_offline_replay(self):
        calls = []

        def respond(request):
            calls.append(str(request.url))
            self.assertEqual(request.method, "GET")
            self.assertEqual(
                request.headers["accept-encoding"], "identity"
            )
            self.assertNotIn("authorization", request.headers)
            return httpx.Response(200, content=payload())

        client = httpx.Client(transport=httpx.MockTransport(respond))
        output = io.StringIO()
        with (
            patch(
                "autohedge.dex.httpx.Client", return_value=client
            ) as factory,
            redirect_stdout(output),
        ):
            self.assertEqual(main(self.args), 0)
            self.assertEqual(main([*self.args, "--latest", "1"]), 0)
        factory.assert_called_once()
        self.assertEqual(
            calls,
            [
                "https://api.dexscreener.com/latest/dex/pairs/ethereum/"
                + PAIR.lower()
            ],
        )
        live, stored = map(json.loads, output.getvalue().splitlines())
        self.assertEqual(live, stored)

    def test_safety_limits_and_no_redirects(self):
        for response in [
            httpx.Response(
                302, headers={"Location": "https://example.org"}
            ),
            httpx.Response(200, content=b" " * (MAX_BYTES + 1)),
            httpx.Response(
                200,
                headers={"content-encoding": "unknown"},
                content=payload(),
            ),
        ]:
            with (
                httpx.Client(
                    transport=httpx.MockTransport(
                        lambda req, result=response: result
                    ),
                    follow_redirects=True,
                ) as client,
                self.assertRaises(SnapshotError),
            ):
                fetch(client, "ethereum", PAIR)

    def test_watch_stops_on_rate_limit_without_reusing_old_data(self):
        responses = [
            httpx.Response(200, content=payload()),
            httpx.Response(429, text="private response"),
        ]
        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda req: responses.pop(0)
            )
        )
        output, error = io.StringIO(), io.StringIO()
        with (
            patch("autohedge.dex.httpx.Client", return_value=client),
            patch("autohedge.dex.time.sleep") as sleep,
            redirect_stdout(output),
            redirect_stderr(error),
        ):
            self.assertEqual(main([*self.args, "--watch", "60"]), 1)
        sleep.assert_called_once_with(60)
        self.assertEqual(len(output.getvalue().splitlines()), 1)
        self.assertEqual(
            json.loads(error.getvalue()),
            {"event": "stopped", "reason": "HTTP 429"},
        )
        with closing(SnapshotStore(self.db)) as store:
            self.assertEqual(
                len(store.recent("ethereum", PAIR, 10)), 1
            )

    def test_no_invalid_snapshot_saved(self):
        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(
                    200, content=payload(chainId="base")
                )
            )
        )
        with (
            patch("autohedge.dex.httpx.Client", return_value=client),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(main(self.args), 1)
        with closing(SnapshotStore(self.db)) as store:
            self.assertEqual(store.recent("ethereum", PAIR, 10), [])

    def test_offline_liquidity_replay_and_read_only_database(self):
        with closing(SnapshotStore(self.db)) as store:
            for i in range(6):
                raw = payload(
                    liquidity={"usd": 75 if i == 0 else 100}
                )
                store.save(
                    parse_snapshot(
                        raw, "ethereum", PAIR, NOW - i * 60_000
                    )
                )
        with (
            closing(SnapshotStore(self.db, read_only=True)) as reader,
            self.assertRaises(sqlite3.OperationalError),
        ):
            reader.save(
                parse_snapshot(payload(), "ethereum", PAIR, NOW + 1)
            )
        output = io.StringIO()
        args = [*self.args, "--check-liquidity"]
        with (
            patch("autohedge.dex.httpx.Client") as factory,
            patch(
                "autohedge.dex.time.time_ns",
                return_value=NOW * 1_000_000,
            ),
            redirect_stdout(output),
        ):
            self.assertEqual(main(args), 0)
            self.assertEqual(
                main(
                    [
                        *args,
                        "--drop-pct",
                        "26",
                        "--as-of-ms",
                        str(NOW),
                    ]
                ),
                0,
            )
            self.assertEqual(
                main([*args, "--as-of-ms", str(NOW - 1)]), 1
            )
            factory.assert_not_called()
        reports = list(
            map(json.loads, output.getvalue().splitlines())
        )
        self.assertEqual(
            [r["status"] for r in reports],
            ["alert", "normal", "unavailable"],
        )
        self.assertEqual(reports[1]["threshold_pct"], 26)
        self.assertEqual(reports[2]["reason"], "insufficient_history")

    def test_missing_liquidity_database_is_not_created(self):
        with (
            redirect_stderr(io.StringIO()),
            patch("autohedge.dex.httpx.Client") as factory,
        ):
            self.assertEqual(
                main([*self.args, "--check-liquidity"]), 1
            )
            factory.assert_not_called()
        self.assertFalse(self.db.exists())

    def test_invalid_options_rejected_locally(self):
        with (
            patch("autohedge.dex.httpx.Client") as factory,
            redirect_stderr(io.StringIO()),
        ):
            for args in [
                ["--chain", "../example"],
                ["--pair", PAIR + "?foo"],
                ["--latest", "0"],
                ["--as-of-ms", str(NOW)],
                ["--drop-pct", "25"],
                ["--check-liquidity", "--drop-pct", "0"],
                ["--check-liquidity", "--as-of-ms", "-1"],
                ["--check-liquidity", "--watch", "60"],
                ["--check-liquidity", "--latest", "1"],
                ["--watch", "29"],
                ["--watch", "60", "--latest", "2"],
            ]:
                with (
                    self.subTest(args=args),
                    self.assertRaises(SystemExit),
                ):
                    main([*self.args, *args])
            factory.assert_not_called()
        self.assertFalse(self.db.exists())
