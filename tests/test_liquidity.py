"""Deterministic liquidity screening against local DEX history."""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from autohedge.dex import Snapshot, SnapshotStore
from autohedge.liquidity import assess_liquidity

NOW = 1_800_000_000_000
PAIR = "0x" + "ab" * 20
ITEM = Snapshot(
    chain="ethereum",
    pair=PAIR,
    received_ms=NOW,
    dex="uniswap",
    base_address="0x" + "01" * 20,
    quote_address="0x" + "02" * 20,
    price_native="1",
    price_usd="1",
    liquidity_usd="100",
    volume_m5=None,
    volume_h24=None,
    change_pct_m5=None,
    buys_m5=None,
    sells_m5=None,
)


class LiquidityTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = SnapshotStore(
            Path(directory.name) / "test.sqlite3"
        )
        self.addCleanup(self.store.close)

    def history(self, values, interval=60_000):
        for i, value in enumerate(values):
            self.store.save(
                replace(
                    ITEM,
                    received_ms=NOW - i * interval,
                    liquidity_usd=value,
                )
            )

    def check_at(self, cutoff=NOW, threshold=20):
        return assess_liquidity(
            self.store,
            "ethereum",
            PAIR,
            as_of_ms=cutoff,
            drop_pct=threshold,
        )

    def test_exact_threshold_and_prior_median_exclude_current_and_future(
        self,
    ):
        self.history(["80", "10", "90", "100", "110", "9000"])
        self.store.save(
            replace(
                ITEM, received_ms=NOW + 60_000, liquidity_usd="9999"
            )
        )
        self.store.save(
            replace(ITEM, chain="base", liquidity_usd="1000")
        )
        self.store.save(
            replace(ITEM, pair="0x" + "33" * 20, liquidity_usd="1")
        )
        report = self.check_at()
        self.assertEqual(report["status"], "alert")
        self.assertEqual(report["median_usd"], "100")
        self.assertEqual(report["change_pct"], "-20.000000")
        self.assertEqual(
            report["received_ms"],
            [NOW - i * 60_000 for i in range(6)],
        )
        self.assertEqual(
            self.check_at(threshold=21)["status"], "normal"
        )
        self.assertEqual(
            self.check_at(NOW - 1)["reason"], "insufficient_history"
        )
        self.assertEqual(
            self.check_at(NOW + 60_000)["status"], "normal"
        )

    def test_threshold_uses_unrounded_decimal(self):
        self.history(
            ["80.000000000000000000000000000000001"] + ["100"] * 5
        )
        self.assertEqual(self.check_at()["status"], "normal")

    def test_observed_zero_triggers_complete_drop(self):
        self.history(["0"] + ["100"] * 5, interval=30_000)
        report = self.check_at(threshold=100)
        self.assertEqual(report["status"], "alert")
        self.assertEqual(report["change_pct"], "-100.000000")

    def test_missing_or_invalid_values_never_alert(self):
        for value, reason in [
            (None, "missing_liquidity"),
            ("-1", "invalid_liquidity"),
            ("NaN", "invalid_liquidity"),
            ("none", "invalid_liquidity"),
        ]:
            for pos in (0, 3):
                with self.subTest(value=value, pos=pos):
                    self.store.db.execute("DELETE FROM dex_snapshots")
                    values = ["1"] + ["100"] * 5
                    values[pos] = value
                    self.history(values)
                    result = self.check_at()
                    self.assertEqual(result["status"], "unavailable")
                    self.assertEqual(result["reason"], reason)

    def test_zero_median_unavailable(self):
        self.history(["0"] * 6)
        self.assertEqual(self.check_at()["reason"], "zero_baseline")

    def test_age_and_gap_boundaries(self):
        self.history(["100"] * 6, interval=120_000)
        self.assertEqual(
            self.check_at(NOW + 120_000)["status"], "normal"
        )
        self.assertEqual(
            self.check_at(NOW + 120_001)["reason"], "stale_snapshot"
        )
        for interval in (29_999, 120_001):
            with self.subTest(interval=interval):
                self.store.save(
                    replace(ITEM, received_ms=NOW + interval)
                )
                self.assertEqual(
                    self.check_at(NOW + interval)["reason"],
                    "irregular_sampling",
                )
                self.store.db.execute(
                    "DELETE FROM dex_snapshots WHERE received_ms>?",
                    (NOW,),
                )

    def test_different_pool_metadata_abstains(self):
        self.history(["1"] + ["100"] * 4)
        self.store.save(
            replace(ITEM, received_ms=NOW - 300_000, dex="other")
        )
        self.assertEqual(
            self.check_at()["reason"], "pool_identity_changed"
        )

    def test_bad_parameters_rejected(self):
        for threshold in (0, 101, False, 10.5):
            with (
                self.subTest(threshold=threshold),
                self.assertRaises(ValueError),
            ):
                self.check_at(threshold=threshold)
        with self.assertRaises(ValueError):
            self.check_at(-1)
