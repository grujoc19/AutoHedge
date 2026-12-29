"""Accounting tests run without Swarms, network access or live prices."""

import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from unittest.mock import patch

from autohedge import BudgetError
from autohedge.costs import SCALE, Ledger, Pricing


class LedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        env = patch.dict(
            os.environ,
            {
                "AUTOHEDGE_USAGE_DB": f"{directory.name}/ledger.sqlite3",
                "AUTOHEDGE_DAILY_USD": "1.00",
                "AUTOHEDGE_MONTHLY_USD": "2",
            },
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        self.ledger = Ledger()

    def test_limit_format_cannot_silently_disable_budget(self):
        for bad in ("", "NaN", "-1", "inf", "0.0000000001", "1e2"):
            with (
                patch.dict(os.environ, {"AUTOHEDGE_DAILY_USD": bad}),
                self.assertRaises(ValueError),
            ):
                Ledger()

    def test_atomic_reservations_across_connections(self):
        def reserve(agent):
            try:
                Ledger().reserve(str(agent), "example", SCALE // 2)
            except BudgetError:
                return False
            return True

        with ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(sum(pool.map(reserve, range(8))), 2)
        self.assertEqual(len(self.ledger.summary()), 2)

    def test_utc_day_and_month_rollover(self):
        def reserve(day):
            with patch("autohedge.costs.utc_day", return_value=day):
                self.ledger.reserve("risk", "example", SCALE)

        reserve("2025-01-29")
        with self.assertRaisesRegex(BudgetError, "daily"):
            reserve("2025-01-29")
        reserve("2025-01-30")
        with self.assertRaisesRegex(BudgetError, "monthly"):
            reserve("2025-01-31")
        reserve("2025-02-01")

    def test_settlement_and_incomplete_charges(self):
        rates = Pricing(Decimal("0.001"), Decimal("0.002"), 100)
        row = self.ledger.reserve("agent", "model", SCALE)
        self.ledger.finish(row, 10, 5, rates)
        self.assertEqual(
            self.ledger.summary()[0]["usd"], "0.020000000"
        )
        row = Ledger().reserve("risk", "model", 980_000_000)
        self.ledger.finish(row, 0, 0, rates)
        with self.assertRaises(BudgetError):
            Ledger().reserve("agent", "model", 1)
        self.assertEqual(
            self.ledger.summary()[1]["state"], "unconfirmed"
        )

    def test_unknown_price_blocks_paid_calls_but_not_free_local_models(
        self,
    ):
        with self.assertRaises(BudgetError):
            self.ledger.reserve("risk", "unknown", None)
        with patch.dict(os.environ, {}, clear=True):
            os.environ["AUTOHEDGE_USAGE_DB"] = str(self.ledger.path)
            ledger = Ledger()
            row = ledger.reserve("risk", "unknown", None)
            ledger.finish(row, 100, 10, None)
        self.assertIsNone(self.ledger.summary()[0]["usd"])
        with self.assertRaises(BudgetError):
            self.ledger.reserve("risk", "known", 1)
        self.ledger.reserve("risk", "local", 0)
