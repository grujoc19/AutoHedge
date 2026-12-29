"""Reproducible, offline Binance volume and taker-side checks."""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from autohedge.flow import assess_flow
from autohedge.market import Trade, TradeStore

END = 1_800_000_000_000
START = END - 180_000
SYMBOL = "BTCUSDT"


def sample(
    current=("24", "1", "1", "1", "3"),
    sides=("buy", "sell", "sell", "sell", "sell"),
    previous=("1000", "9", "10", "11", "1"),
):
    """Include two huge boundary trades that must never enter the sums."""
    rows = []

    def add(t, quantity, side):
        i = len(rows)
        rows.append(
            Trade(
                SYMBOL,
                i,
                i,
                i,
                "50000",
                quantity,
                side,
                t,
                t + 1,
                t + 2,
            )
        )

    add(START - 1, "9999", "buy")
    for i, qty in enumerate(previous):
        add(START + i * 30_000, qty, "buy")
    for i, (qty, side) in enumerate(zip(current, sides, strict=True)):
        add(END - 30_000 + i, qty, side)
    add(END, "9999", "sell")
    return rows


class FlowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = TradeStore(Path(directory.name) / "flow.sqlite3")
        self.addCleanup(self.store.close)

    def evaluate(self, rows, **options):
        for trade in rows:
            self.store.save(trade)
        return assess_flow(
            self.store, "btcusdt", as_of_ms=END + 2, **options
        )

    def test_exact_thresholds_volume_weighted_despite_more_sells(
        self,
    ):
        rows = sample()
        other = [
            replace(t, symbol="ETHUSDT", quantity="1000")
            for t in rows
        ]
        result = self.evaluate(other + rows + rows)
        self.assertEqual(result["status"], "alert")
        self.assertEqual(
            result["alerts"], ["volume_spike", "buy_pressure"]
        )
        self.assertEqual(
            result["aggregate_counts"], [1, 1, 1, 1, 1, 5]
        )
        self.assertEqual(
            result["base_volumes"],
            ["1000", "9", "10", "11", "1", "30"],
        )
        self.assertEqual(result["taker_buy_pct"], "80.000000")
        self.assertEqual(result["volume_ratio"], "3.000000")
        self.assertEqual(
            (result["left_anchor_id"], result["right_anchor_id"]),
            (0, 11),
        )
        self.assertEqual(
            self.evaluate([], volume_multiple=4, taker_pct=81)[
                "status"
            ],
            "normal",
        )

    def test_sell_pressure_without_spike(self):
        result = self.evaluate(
            sample(current=["2"] * 5, sides=["buy"] + ["sell"] * 4)
        )
        self.assertEqual(result["alerts"], ["sell_pressure"])
        self.assertEqual(result["taker_sell_base"], "8")

    def test_tiny_volume_cannot_trigger_pressure(self):
        result = self.evaluate(
            sample(current=["1"] * 5, sides=["buy"] * 5)
        )
        self.assertEqual(result["alerts"], [])

    def test_one_aggressive_order_is_only_a_volume_spike(self):
        result = self.evaluate(sample(current=["40"], sides=["sell"]))
        self.assertEqual(result["alerts"], ["volume_spike"])

    def test_compare_decimals_before_rounding(self):
        result = self.evaluate(
            sample(
                current=[
                    "23.999999999999999999999999",
                    "1",
                    "1",
                    "1",
                    "3",
                ]
            )
        )
        self.assertEqual(result["volume_ratio"], "3.000000")
        self.assertEqual(result["status"], "normal")

    def test_cutoff_requires_receipt_and_event_and_replays_unchanged(
        self,
    ):
        rows = sample()
        self.evaluate(rows)
        for t in (END, END + 1):
            result = assess_flow(self.store, SYMBOL, as_of_ms=t)
            self.assertEqual(result["reason"], "missing_end_coverage")
        before = self.evaluate([])
        self.store.save(
            replace(
                rows[-1],
                aggregate_id=12,
                trade_ms=END + 3,
                event_ms=END + 4,
                received_ms=END + 5,
            )
        )
        self.assertEqual(self.evaluate([]), before)
        self.assertEqual(
            assess_flow(self.store, SYMBOL, as_of_ms=END + 31_000)[
                "status"
            ],
            "unavailable",
        )

    def test_future_exchange_event_omitted_even_if_received(self):
        rows = sample()
        rows[-1] = replace(rows[-1], event_ms=END + 3)
        self.assertEqual(
            self.evaluate(rows)["reason"], "missing_end_coverage"
        )

    def test_missing_id_then_late_receipt_cannot_change_past(self):
        rows = sample()
        late = rows.pop(10)
        report = self.evaluate(rows)
        self.assertEqual(report["reason"], "aggregate_id_gap")
        self.assertEqual(
            self.evaluate([replace(late, received_ms=END + 3)]),
            report,
        )
        self.assertEqual(
            assess_flow(self.store, SYMBOL, as_of_ms=END + 3)[
                "status"
            ],
            "alert",
        )

    def test_abstain_on_gaps_invalid_trades_and_incomplete_windows(
        self,
    ):
        for issue, reason in [
            ("left", "insufficient_history"),
            ("right", "missing_end_coverage"),
            ("gap", "trade_time_gap"),
            ("side", "invalid_trade"),
            ("qty", "invalid_trade"),
        ]:
            with self.subTest(issue=issue):
                self.store.db.execute(
                    "DELETE FROM binance_agg_trades"
                )
                self.store.db.commit()
                rows = sample()
                if issue == "left":
                    rows.pop(0)
                elif issue == "right":
                    rows.pop()
                elif issue == "gap":
                    rows[2] = replace(
                        rows[2], trade_ms=rows[2].trade_ms + 1
                    )
                elif issue == "side":
                    rows[7] = replace(rows[7], taker_side="unknown")
                else:
                    rows[7] = replace(rows[7], quantity="NaN")
                report = self.evaluate(rows)
                self.assertEqual(report["status"], "unavailable")
                self.assertEqual(report["reason"], reason)
                self.assertNotIn("alerts", report)

    def test_invalid_thresholds_rejected(self):
        for options in (
            {"volume_multiple": 1},
            {"volume_multiple": 2.5},
            {"taker_pct": 50},
            {"taker_pct": 101},
        ):
            with (
                self.subTest(options=options),
                self.assertRaises(ValueError),
            ):
                self.evaluate([], **options)
