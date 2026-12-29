"""Historical replay of the flow rule. Synthetic archives, no network."""

import io
import json
import random
import tempfile
import unittest
import zipfile
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import httpx

from autohedge.evaluate import (
    ArchiveError,
    HistoricalTrade,
    Observation,
    download,
    evaluate,
    main,
    read_trades,
    replay,
    summarize,
    verify,
)
from autohedge.flow import assess_flow
from autohedge.market import Trade, TradeStore

DAY = date(2026, 1, 5)
START = 1_767_571_200_000
WINDOW = 30_000


def trade(i, t, price=100.0, quantity="1", buy=True):
    return HistoricalTrade(i, price, Decimal(quantity), buy, t)


def spike(price_after=100.0):
    """A quiet lead-in, one buy-dominated window, then steady trades."""
    rows = [(START - 1, 100.0, "1", True)]
    rows += [
        (START + n * WINDOW, 100.0, "10", n % 2 == 0)
        for n in range(5)
    ]
    rows += [
        (START + 5 * WINDOW + n, 100.0, "10", True) for n in range(5)
    ]
    rows += [
        (START + 6 * WINDOW + n * 1000, price_after, "1", n % 2 == 0)
        for n in range(400)
    ]
    return [
        trade(i, t, price, quantity, buy)
        for i, (t, price, quantity, buy) in enumerate(rows)
    ]


def write_archive(directory, day, rows, *, symbol="BTCUSDT"):
    name = f"{symbol}-aggTrades-{day.isoformat()}"
    path = Path(directory) / f"{name}.zip"
    scale = 1000 if day.year >= 2025 else 1
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"{name}.csv",
            "".join(
                f"{r.aggregate_id},{r.price},{r.quantity},1,1,"
                f"{r.trade_ms * scale},{not r.taker_buy},True\n"
                for r in rows
            ),
        )
    digest = sha256(path.read_bytes()).hexdigest()
    path.with_name(path.name + ".CHECKSUM").write_text(
        f"{digest}  {path.name}\n"
    )
    return path


class ReplayTests(unittest.TestCase):
    def test_matches_live_check_on_irregular_trades(self):
        """Same availability and alerts as assess_flow at every boundary."""
        rng = random.Random(7)
        rows, now, number = [], START, 0
        while now < START + 400 * WINDOW:
            now += rng.choice((0, 5, 400, 2500, 9000, 9000))
            if rng.random() < 0.002:
                now += 31_000
            number += 2 if rng.random() < 0.002 else 1
            rows.append(
                trade(
                    number,
                    now,
                    quantity=str(rng.choice((1, 1, 2, 3, 25))),
                    buy=rng.random() < 0.7,
                )
            )
        found = {item.end_ms: item for item in replay(rows)}
        with tempfile.TemporaryDirectory() as directory:
            with closing(
                TradeStore(Path(directory) / "db.sqlite3")
            ) as store:
                for r in rows:
                    store.save(
                        Trade(
                            "BTCUSDT",
                            r.aggregate_id,
                            1,
                            1,
                            "100",
                            str(r.quantity),
                            "buy" if r.taker_buy else "sell",
                            r.trade_ms,
                            r.trade_ms,
                            r.trade_ms,
                        )
                    )
                statuses = set()
                for end in range(START, START + 400 * WINDOW, WINDOW):
                    live = assess_flow(
                        store, "BTCUSDT", as_of_ms=end + WINDOW - 1
                    )
                    statuses.add(live["status"])
                    item = found.get(end)
                    self.assertEqual(
                        live["status"] == "unavailable", item is None
                    )
                    if item:
                        self.assertEqual(live["alerts"], item.alerts)
        self.assertEqual(statuses, {"alert", "normal", "unavailable"})

    def test_entry_waits_for_confirmation_and_latency(self):
        rows = spike()
        # Any trade before the target time must not influence the entry.
        rows = [
            r._replace(price=100 + (r.trade_ms - START) / 1e6)
            for r in rows
        ]
        item = replay(rows, latency_ms=1500)[0]
        end = START + 6 * WINDOW
        self.assertEqual(item.end_ms, end)
        self.assertEqual(item.known_ms, end)
        self.assertEqual(
            item.alerts, ["volume_spike", "buy_pressure"]
        )
        self.assertAlmostEqual(item.entry, 100 + 182_000 / 1e6)
        self.assertAlmostEqual(item.exits[0], 100 + 242_000 / 1e6)

    def test_later_trades_never_change_a_signal(self):
        rows = spike()
        full = replay(rows)[0]
        cut = replay(rows[:12])[0]
        self.assertEqual(
            (cut.end_ms, cut.known_ms, cut.alerts),
            (full.end_ms, full.known_ms, full.alerts),
        )
        self.assertIsNone(cut.entry)

    def test_late_prices_stay_unknown(self):
        rows = spike()[:12]
        last = rows[-1]
        rows.append(
            trade(last.aggregate_id + 1, last.trade_ms + 40_000)
        )
        self.assertIsNone(replay(rows)[0].entry)

    def test_invalid_settings_rejected(self):
        for options in (
            {"volume_multiple": 1},
            {"taker_pct": 50},
            {"latency_ms": -1},
        ):
            with (
                self.subTest(options=options),
                self.assertRaises(ValueError),
            ):
                replay([], **options)


class SummaryTests(unittest.TestCase):
    def item(self, second, alerts, exit_price):
        at = START + second * 1000
        return Observation(
            at, at, alerts, 100.0, [exit_price, None, None, None]
        )

    def test_overlaps_direction_drift_and_costs(self):
        report = summarize(
            [
                self.item(0, ["buy_pressure"], 101.0),
                self.item(30, ["buy_pressure"], 150.0),
                self.item(60, ["buy_pressure"], 100.0),
                self.item(90, ["sell_pressure"], 99.0),
                self.item(120, [], 100.0),
            ],
            fee_bps=10,
            slippage_bps=5,
        )
        buy = report["pressure"]["buy_pressure"]["60"]
        self.assertEqual(buy["trades"], 2)
        self.assertEqual(buy["mean_bps"], 50)
        self.assertEqual(buy["net_bps"], 20)
        self.assertEqual(buy["excess_bps"], -950)
        self.assertEqual(buy["hit_rate"], 0.5)
        self.assertEqual(
            report["pressure"]["sell_pressure"]["60"]["mean_bps"], 100
        )
        self.assertIsNone(
            report["pressure"]["sell_pressure"]["60"]["ci95_bps"]
        )
        self.assertEqual(report["alert_windows"]["buy_pressure"], 3)

    def test_empty_sample_reports_unknown(self):
        report = summarize([])
        row = report["pressure"]["buy_pressure"]["300"]
        self.assertEqual(row["trades"], 0)
        self.assertIsNone(row["mean_bps"])
        self.assertIsNone(row["net_bps"])

    def test_invalid_costs_rejected(self):
        for cost in (-1, float("nan"), 1001):
            with self.assertRaises(ValueError):
                summarize([], fee_bps=cost)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)

    def test_timestamp_units_and_taker_side(self):
        for day, start in (
            (DAY, START),
            (date(2024, 1, 5), 1_704_412_800_000),
        ):
            rows = [
                trade(1, start + 5),
                trade(2, start + 6, buy=False),
            ]
            path = write_archive(self.path, day, rows)
            self.assertEqual(list(read_trades(path, day)), rows)

    def test_missing_or_damaged_archive_stops_the_run(self):
        rows = [r for r in spike() if r.trade_ms >= START]
        path = write_archive(self.path, DAY, rows)
        with self.assertRaisesRegex(ArchiveError, "missing_archive"):
            evaluate(self.path, "BTCUSDT", DAY, date(2026, 1, 6))
        path.write_bytes(path.read_bytes() + b"x")
        with self.assertRaisesRegex(
            ArchiveError, "checksum_mismatch"
        ):
            verify(self.path, "BTCUSDT", DAY)
        path.with_name(path.name + ".CHECKSUM").write_bytes(b"\xff")
        with self.assertRaisesRegex(
            ArchiveError, "invalid_checksum_file"
        ):
            verify(self.path, "BTCUSDT", DAY)

    def test_rows_outside_the_day_or_malformed_rejected(self):
        for row in (
            trade(1, START - 1),
            trade(1, START, price=float("nan")),
            trade(1, START, quantity="0"),
        ):
            path = write_archive(self.path, DAY, [row])
            with (
                self.subTest(row=row),
                self.assertRaisesRegex(
                    ArchiveError, "invalid_archive"
                ),
            ):
                list(read_trades(path, DAY))

    def test_sample_continues_across_midnight(self):
        """The day before supplies the trade ahead of the first window."""
        rows = spike()
        before = date(2026, 1, 4)
        write_archive(self.path, before, rows[:1])
        write_archive(self.path, DAY, rows[1:])
        report = evaluate(self.path, "btcusdt", before, DAY)
        self.assertEqual(report["windows"], 5760)
        self.assertEqual(report["alert_windows"]["buy_pressure"], 1)
        alone = evaluate(self.path, "BTCUSDT", DAY, DAY)
        self.assertEqual(alone["alert_windows"]["buy_pressure"], 0)

    def test_download_keeps_no_partial_files(self):
        source = write_archive(self.path, DAY, spike()[1:])
        served = {f.name: f.read_bytes() for f in self.path.iterdir()}
        requests = []

        def respond(request):
            name = request.url.path.rsplit("/", 1)[1]
            requests.append(name)
            return httpx.Response(200, content=served[name])

        target = self.path / "target"
        transport = httpx.MockTransport(respond)
        with httpx.Client(transport=transport) as client:
            download(client, target, "BTCUSDT", DAY)
            download(client, target, "BTCUSDT", DAY)
        self.assertEqual(len(requests), 2)
        self.assertEqual(
            verify(target, "BTCUSDT", DAY).read_bytes(),
            source.read_bytes(),
        )

        empty = self.path / "empty"
        missing = httpx.MockTransport(lambda _: httpx.Response(404))
        with (
            httpx.Client(transport=missing) as client,
            self.assertRaisesRegex(ArchiveError, "HTTP 404"),
        ):
            download(client, empty, "BTCUSDT", DAY)
        self.assertEqual(list(empty.iterdir()), [])


class CliTests(unittest.TestCase):
    def test_offline_by_default_with_json_and_text(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("autohedge.evaluate.httpx.Client") as client,
        ):
            write_archive(directory, DAY, spike(101.0)[1:])
            args = ["--start", DAY.isoformat(), "--data", directory]
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(args), 0)
            report = json.loads(out.getvalue())
            self.assertEqual(report["round_trip_cost_bps"], 22)
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main([*args, "--format", "text"]), 0)
            self.assertIn("buy_pressure", out.getvalue())

            err = io.StringIO()
            with redirect_stderr(err):
                code = main(
                    ["--start", "2026-01-06", "--data", directory]
                )
            self.assertEqual(code, 1)
            self.assertIn("missing_archive", err.getvalue())
            client.assert_not_called()

    def test_bad_settings_rejected_before_download(self):
        with (
            patch("autohedge.evaluate.httpx.Client") as client,
            redirect_stderr(io.StringIO()),
        ):
            for extra in (
                ["--end", "2026-01-01"],
                ["--taker-pct", "50"],
                ["--volume-multiple", "1"],
                ["--latency-ms", "-1"],
                ["--fee-bps", "nan"],
                ["--symbol", "BTC/USDT"],
            ):
                with (
                    self.subTest(extra=extra),
                    self.assertRaises(SystemExit),
                ):
                    main(
                        [
                            "--start",
                            DAY.isoformat(),
                            "--download",
                            *extra,
                        ]
                    )
            client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
