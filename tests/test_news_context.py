"""News context has separate publication, receipt and market cutoffs."""

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from autohedge.news import NewsItem, NewsStore
from autohedge.news.context import news_context

END_MS = 1_800_000_000_000
END = datetime.fromtimestamp(END_MS // 1000, timezone.utc)
STEP = timedelta(microseconds=1)
FLOW = {
    "rule": "binance_spot_flow_v1",
    "status": "alert",
    "as_of_ms": END_MS + 15_000,
    "end_exclusive_ms": END_MS,
}
DEX = {
    "rule": "dex_liquidity_drop_v1",
    "status": "alert",
    "as_of_ms": END_MS + 30_000,
    "received_ms": [END_MS, END_MS - 60_000],
}


class ContextTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "news #1.sqlite3"
        self.store = NewsStore(self.path)

    def add(
        self,
        key,
        published,
        received=None,
        title="BTC update",
        summary="",
    ):
        item = NewsItem(
            key,
            "coindesk",
            key,
            "https://example.org/" + key,
            title,
            summary,
            published,
            received or published,
        )
        self.store.save("coindesk", [item], None, None)

    def test_microsecond_cutoffs_and_delayed_delivery(self):
        earliest = END - timedelta(hours=1)
        self.add("start", earliest)
        self.add("too_old", earliest - STEP, END - STEP)
        self.add("known", END - 2 * STEP, END - STEP)
        self.add("exact", END)
        self.add("future", END + STEP)
        self.add("invalid", END, END - STEP)
        flow = news_context(FLOW, self.path)
        dex = news_context(DEX, self.path)
        self.assertEqual(
            [x["source_id"] for x in flow["items"]],
            ["known", "start"],
        )
        self.assertEqual(
            [x["source_id"] for x in dex["items"]],
            ["exact", "known", "start"],
        )
        self.assertEqual(
            flow["cutoff_inclusive"], (END - STEP).isoformat()
        )
        self.assertEqual(dex["cutoff_inclusive"], END.isoformat())
        self.add("late", earliest, END + STEP)
        self.assertEqual(news_context(FLOW, self.path), flow)
        self.assertEqual(news_context(DEX, self.path), dex)

    def test_filter_before_limit_and_literal_word_boundaries(self):
        for i in range(8):
            self.add(str(i), END - STEP, title="WBTC and BTCX")
        self.add(
            "a",
            END - 2 * STEP,
            title="Big moves",
            summary="$bTc is active",
        )
        self.add("b", END - 3 * STEP, title="Rates: FED Meeting")
        self.add("c", END - 4 * STEP, title="C++ (test)")
        result = news_context(
            FLOW, self.path, terms=("BTC", "Fed meeting", "C++", ".*")
        )
        self.assertEqual(result["status"], "matched")
        self.assertEqual(
            [i["matched_terms"] for i in result["items"]],
            [["BTC"], ["Fed meeting"], ["C++"]],
        )
        self.assertFalse(result["truncated"])
        self.assertNotIn("summary", result["items"][0])

    def test_publication_order_stable_ties_and_cap(self):
        for i in range(5):
            self.add(str(i), END - 3 * STEP, END - 2 * STEP)
        self.assertFalse(news_context(FLOW, self.path)["truncated"])
        self.add("later", END - 2 * STEP, END - 2 * STEP)
        self.add("older", END - 4 * STEP, END - STEP)
        result = news_context(FLOW, self.path)
        self.assertTrue(result["truncated"])
        self.assertEqual(
            [i["source_id"] for i in result["items"]],
            ["later", "4", "3", "2", "1"],
        )

    def test_empty_window_and_no_keyword_match(self):
        self.add("old", END - timedelta(minutes=2))
        self.assertEqual(
            news_context(FLOW, self.path, minutes=1)["status"],
            "empty",
        )
        self.assertEqual(
            news_context(FLOW, self.path, terms=("ETH",))["items"], []
        )

    def test_skip_without_opening_database(self):
        path = self.path.with_name("absent.db")
        for status in ("normal", "unavailable"):
            self.assertEqual(
                news_context({"status": status}, path),
                {"status": "skipped"},
            )
        self.assertFalse(path.exists())

    def test_invalid_options_and_future_market_time(self):
        for params in (
            {"minutes": 0},
            {"minutes": 1441},
            {"minutes": True},
            {"terms": (" ",)},
            {"terms": ("x",) * 11},
        ):
            with (
                self.subTest(params=params),
                self.assertRaises(ValueError),
            ):
                news_context(FLOW, self.path, **params)
        with self.assertRaises(ValueError):
            news_context(FLOW | {"as_of_ms": END_MS - 1}, self.path)

    def test_read_only_store_rejects_writes(self):
        with self.assertRaises(sqlite3.OperationalError):
            NewsStore(self.path, read_only=True).save(
                "fed", [], None, None
            )
