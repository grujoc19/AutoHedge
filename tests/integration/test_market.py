"""Public Binance aggTrade contract with entirely offline stream fixtures."""

import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from websockets.exceptions import InvalidProxyStatus

from autohedge.market import (
    ENDPOINT,
    StreamError,
    TradeStore,
    collect,
    main,
    parse_trade,
)

NOW = 1_700_000_000_000
SYMBOL = "BTCUSDT"


def frame(**changes):
    data = {
        "e": "aggTrade",
        "s": SYMBOL,
        "a": 20,
        "f": 100,
        "l": 101,
        "T": NOW - 30,
        "E": NOW - 10,
        "m": False,
        "M": True,
        "p": "60000.12345678",
        "q": "0.00001000",
    }
    return json.dumps(data | changes)


def socket_fixture(*messages):
    socket = MagicMock()
    socket.__enter__.return_value.recv.side_effect = messages
    return socket


class TradeTests(unittest.TestCase):
    def test_exact_decimal_values_and_buyer_maker_means_taker_sell(
        self,
    ):
        trade = parse_trade(frame(), SYMBOL, NOW)
        self.assertEqual(trade.price, "60000.12345678")
        self.assertEqual(trade.quantity, "0.00001000")
        self.assertEqual(trade.taker_side, "buy")
        self.assertEqual(
            parse_trade(frame(m=True), SYMBOL, NOW).taker_side, "sell"
        )
        self.assertEqual((trade.first_id, trade.last_id), (100, 101))
        self.assertEqual(
            (trade.trade_ms, trade.event_ms, trade.received_ms),
            (NOW - 30, NOW - 10, NOW),
        )

    def test_wrong_stream_and_malformed_data_rejected(self):
        for raw in [
            "[]",
            "bad",
            "{}",
            frame(e="trade"),
            frame(s="ETHUSDT"),
            frame(a=True),
            frame(a=2**63),
            frame(p="NaN"),
            frame(p="1e4"),
            frame(q="0"),
            frame(q=-3),
            frame(m=1),
            frame(f=105),
            frame(T=NOW),
        ]:
            with (
                self.subTest(raw=raw),
                self.assertRaisesRegex(StreamError, "invalid_trade"),
            ):
                parse_trade(raw, SYMBOL, NOW)

    def test_inactive_and_skewed_data_rejected(self):
        with self.assertRaisesRegex(StreamError, "stale_trade"):
            parse_trade(frame(), SYMBOL, NOW + 30000)
        with self.assertRaisesRegex(StreamError, "clock_skew"):
            parse_trade(frame(), SYMBOL, NOW - 6000)


class StreamTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "market.sqlite3"
        self.store = TradeStore(self.path)
        self.addCleanup(self.store.close)
        clock = patch(
            "autohedge.market.time.time_ns",
            return_value=NOW * 1_000_000,
        )
        clock.start()
        self.addCleanup(clock.stop)

    def test_replay_deduplication_and_gap_after_restart(self):
        original = parse_trade(frame(), SYMBOL, NOW)
        self.assertEqual(self.store.save(original), 0)
        self.store.close()
        with closing(TradeStore(self.path)) as db:
            self.assertIsNone(
                db.save(parse_trade(frame(), SYMBOL, NOW + 200))
            )
            self.assertEqual(
                db.recent(SYMBOL, 5, as_of_ms=NOW - 1), []
            )
            self.assertEqual(
                db.recent(SYMBOL, 5, as_of_ms=NOW), [original]
            )
            self.assertEqual(
                db.save(parse_trade(frame(a=23), SYMBOL, NOW + 300)),
                2,
            )
            self.assertEqual(
                db.save(
                    parse_trade(frame(s="ETHUSDT"), "ETHUSDT", NOW)
                ),
                0,
            )
            self.assertEqual(
                len(db.recent(SYMBOL, 10, as_of_ms=NOW + 500)), 2
            )

    def test_reconnect_after_shutdown_timeout_and_stale_trade(self):
        events = io.StringIO()
        with (
            patch(
                "autohedge.market.connect",
                side_effect=[
                    socket_fixture(
                        frame(), frame(e="serverShutdown")
                    ),
                    socket_fixture(TimeoutError()),
                    socket_fixture(frame(T=NOW - 60000)),
                    socket_fixture(frame(), frame(a=22)),
                ],
            ) as connect,
            patch("autohedge.market.time.sleep") as sleep,
            redirect_stderr(events),
        ):
            result = list(collect("btcusdt", self.store, 2))
        self.assertEqual([t.aggregate_id for t in result], [20, 22])
        self.assertEqual(
            [c.args[0] for c in sleep.call_args_list], [1, 2, 4]
        )
        self.assertEqual(
            connect.call_args.args[0], f"{ENDPOINT}/btcusdt@aggTrade"
        )
        last = json.loads(events.getvalue().splitlines()[-1])
        self.assertEqual(last["event"], "gap")
        self.assertEqual(last["missing_ids"], 1)

    def test_denial_is_terminal(self):
        error = InvalidProxyStatus(SimpleNamespace(status_code=403))
        with (
            patch(
                "autohedge.market.connect", side_effect=error
            ) as connect,
            self.assertRaisesRegex(StreamError, "HTTP 403"),
        ):
            list(collect(SYMBOL, self.store, 1))
        connect.assert_called_once()

    def test_reconnects_are_bounded(self):
        with (
            patch(
                "autohedge.market.connect", side_effect=TimeoutError()
            ) as connect,
            patch("autohedge.market.time.sleep") as sleep,
            redirect_stderr(io.StringIO()),
            self.assertRaisesRegex(StreamError, "TimeoutError"),
        ):
            list(collect(SYMBOL, self.store, None))
        self.assertEqual(connect.call_count, 6)
        self.assertEqual(
            [c.args[0] for c in sleep.call_args_list],
            [1, 2, 4, 8, 16],
        )
        self.assertFalse(self.store.recent(SYMBOL, 10))

    def test_cli_inspection_is_offline(self):
        output = io.StringIO()
        args = ["--db", str(self.path)]
        with (
            patch(
                "autohedge.market.connect",
                return_value=socket_fixture(frame()),
            ) as connect,
            redirect_stdout(output),
        ):
            self.assertEqual(main(args), 0)
            self.assertEqual(main([*args, "--latest", "1"]), 0)
        connect.assert_called_once()
        live, stored = map(json.loads, output.getvalue().splitlines())
        self.assertEqual(live, stored)

    def test_flow_cli_replays_closed_windows_offline(self):
        end = NOW // 30_000 * 30_000
        start = end - 180_000
        times = (
            [start - 1]
            + [start + i * 30_000 for i in range(6)]
            + [end]
        )
        for i, t in enumerate(times):
            raw = frame(a=i, T=t, E=t, q="3" if i == 6 else "1")
            self.store.save(parse_trade(raw, SYMBOL, t))
        args = ["--db", str(self.path), "--check-flow"]
        output = io.StringIO()
        with (
            patch("autohedge.market.connect") as connect,
            redirect_stdout(output),
        ):
            self.assertEqual(main(args), 0)
            self.assertEqual(main([*args, "--as-of-ms", str(NOW)]), 0)
            self.assertEqual(
                main(
                    [
                        *args,
                        "--volume-multiple",
                        "4",
                        "--taker-pct",
                        "90",
                    ]
                ),
                0,
            )
            self.assertEqual(
                main([*args, "--as-of-ms", str(end - 1)]), 1
            )
            connect.assert_not_called()
        live, replay, custom, early = map(
            json.loads, output.getvalue().splitlines()
        )
        self.assertEqual(live, replay)
        self.assertEqual(live["alerts"], ["volume_spike"])
        self.assertEqual(custom["status"], "normal")
        self.assertEqual(custom["taker_pct"], 90)
        self.assertEqual(early["status"], "unavailable")
        with (
            closing(TradeStore(self.path, read_only=True)) as reader,
            self.assertRaises(sqlite3.OperationalError),
        ):
            reader.save(parse_trade(frame(), SYMBOL, NOW))

    def test_flow_cli_does_not_create_missing_db(self):
        missing = self.path.with_name("missing.db")
        with (
            patch("autohedge.market.connect") as connect,
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(
                main(["--db", str(missing), "--check-flow"]), 1
            )
            connect.assert_not_called()
        self.assertFalse(missing.exists())

    def test_invalid_cli_selection_rejected_before_connection(self):
        with (
            patch("autohedge.market.connect") as connect,
            redirect_stderr(io.StringIO()),
        ):
            for args in (
                ["--symbol", "BTC/USDT"],
                ["--limit", "0"],
                ["--check-flow", "--watch"],
                ["--check-flow", "--latest", "1"],
                ["--check-flow", "--limit", "1"],
                ["--as-of-ms", "1"],
                ["--volume-multiple", "2"],
                ["--taker-pct", "75"],
                ["--check-flow", "--volume-multiple", "1"],
                ["--check-flow", "--taker-pct", "50"],
                ["--check-flow", "--as-of-ms", "-1"],
                ["--watch", "--latest", "1"],
            ):
                with self.assertRaises(SystemExit):
                    main(args)
            connect.assert_not_called()
