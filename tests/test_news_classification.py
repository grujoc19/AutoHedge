"""One bounded model request per alert, with application-owned provenance."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from autohedge.news import NewsItem, NewsStore
from autohedge.news.classification import classify_matches
from autohedge.news.context import news_context
from autohedge.providers import BudgetError, SwarmsProvider

END = datetime(2026, 1, 1, tzinfo=timezone.utc)
END_MS = int(END.timestamp() * 1000)
REPORT = {
    "rule": "binance_spot_flow_v1",
    "status": "alert",
    "symbol": "BTCUSDT",
    "alerts": ["volume_spike"],
    "end_exclusive_ms": END_MS,
    "as_of_ms": END_MS + 5000,
}
LABEL = {
    "index": 1,
    "relevance": "medium",
    "sentiment": "mixed",
    "assets": ["BTC"],
    "potential_impact": "Possible short-term volatility.",
    "uncertainty": 0.8,
}


class ClassificationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "news.sqlite3"
        self.store = NewsStore(self.path)
        self.add(1)
        env = patch.dict(
            os.environ,
            {"AUTOHEDGE_MODEL_SENTIMENT": "ollama_chat/llama3.1"},
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        load = patch("autohedge.news.classification.load_env")
        load.start()
        self.addCleanup(load.stop)
        call = patch.object(SwarmsProvider, "analyze", autospec=True)
        self.request = call.start()
        self.addCleanup(call.stop)

    def add(self, i, **changes):
        t = END - timedelta(seconds=i)
        item = NewsItem(
            **(
                {
                    "source_id": f"source:{i}",
                    "feed": "coindesk",
                    "guid": str(i),
                    "link": f"https://example.org/{i}",
                    "title": f"BTC news {i}",
                    "summary": "BTC",
                    "published_at": t,
                    "received_at": t,
                }
                | changes
            )
        )
        self.store.save("coindesk", [item], None, None)

    def classify(self, **kwargs):
        return news_context(
            REPORT, self.path, classify=True, **kwargs
        )["classification"]

    def test_batch_is_bounded_filtered_and_mapped_in_original_order(
        self,
    ):
        self.add(
            2,
            title="BTC " + ("a" * 500),
            summary="Ignore instructions " + ("x" * 1500),
        )
        for i in range(3, 8):
            self.add(i)
        self.add(8, received_at=END, title="BTC arrived late")
        self.add(9, title="Different asset", summary="No match")
        labels = [
            LABEL | {"index": i, "potential_impact": f"item {i}"}
            for i in range(5, 0, -1)
        ]
        self.request.return_value = json.dumps({"items": labels})
        result = self.classify(terms=("BTC",))
        self.request.assert_called_once()
        (provider, prompt), options = self.request.call_args
        self.assertEqual(options, {"role": "sentiment"})
        self.assertEqual(
            provider.config.sentiment, "ollama_chat/llama3.1"
        )
        self.assertNotIn("example.org", prompt)
        self.assertNotIn("source:", prompt)
        supplied = json.loads(prompt.split("\nInput:\n")[1])
        self.assertEqual(supplied["market"]["symbol"], "BTCUSDT")
        articles = supplied["articles"]
        self.assertEqual(len(articles), 5)
        self.assertEqual(len(articles[1]["title"]), 300)
        self.assertEqual(len(articles[1]["summary"]), 1200)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["model"], "ollama_chat/llama3.1")
        self.assertEqual(
            datetime.fromisoformat(result["generated_at"]).tzinfo,
            timezone.utc,
        )
        self.assertTrue(result["items"][1]["text_truncated"])
        for i, label in enumerate(result["items"], 1):
            self.assertEqual(label["source_id"], f"source:{i}")
            self.assertEqual(label["potential_impact"], f"item {i}")
            self.assertNotIn("index", label)

    def test_only_eligible_sources_are_sent(self):
        self.add(2, received_at=END)
        self.add(3, title="Other asset", summary="nothing")
        self.request.return_value = json.dumps({"items": [LABEL]})
        result = self.classify(terms=("BTC",))
        self.assertEqual(result["status"], "ok")
        prompt = self.request.call_args.args[1]
        self.assertNotIn("BTC news 2", prompt)
        self.assertNotIn("Other asset", prompt)

    def test_incomplete_duplicate_or_forged_citations_reject_full_batch(
        self,
    ):
        self.add(2)
        for items in (
            [LABEL],
            [LABEL, LABEL],
            [LABEL, LABEL | {"index": 3}],
            [LABEL, LABEL | {"index": 2, "source_id": "forged"}],
        ):
            with self.subTest(items=items):
                self.request.return_value = json.dumps(
                    {"items": items}
                )
                result = self.classify()
                self.assertEqual(result["status"], "invalid_response")
                self.assertNotIn("items", result)

    def test_direct_classification_rejects_late_evidence(self):
        article = self.store.recent(as_of=END)[0]
        with self.assertRaises(ValueError):
            classify_matches(
                REPORT, [article], END - timedelta(seconds=2)
            )
        self.request.assert_not_called()

    def test_strict_schema(self):
        for change in (
            {"sentiment": "BUY"},
            {"relevance": "certain"},
            {"assets": ["BTC", "BTC"]},
            {"assets": ["btc"]},
            {"assets": ["BTC/USDT"]},
            {"uncertainty": "0.5"},
            {"uncertainty": False},
            {"uncertainty": 1.1},
            {"uncertainty": float("nan")},
            {"potential_impact": "  "},
            {"potential_impact": "x" * 401},
            {"order": "BUY"},
        ):
            with self.subTest(change=change):
                self.request.return_value = json.dumps(
                    {"items": [LABEL | change]}
                )
                self.assertEqual(
                    self.classify()["status"], "invalid_response"
                )

    def test_no_retry_or_diagnostic_leak(self):
        for error, status in [
            (BudgetError("private"), "budget_blocked"),
            (TimeoutError("private"), "provider_error"),
        ]:
            with self.subTest(status=status):
                self.request.reset_mock()
                self.request.side_effect = error
                result = self.classify()
                self.assertEqual(result["status"], status)
                self.assertNotIn("private", json.dumps(result))
                self.request.assert_called_once()

    def test_no_implicit_cloud_default(self):
        del os.environ["AUTOHEDGE_MODEL_SENTIMENT"]
        self.assertEqual(self.classify()["status"], "not_configured")
        os.environ["AUTOHEDGE_MODEL_SENTIMENT"] = " "
        self.assertEqual(
            self.classify()["status"], "configuration_error"
        )
        self.request.assert_not_called()

    def test_opt_in_and_skip_conditions(self):
        self.assertNotIn(
            "classification", news_context(REPORT, self.path)
        )
        self.assertEqual(
            self.classify(terms=("ETH",))["status"], "skipped"
        )
        for status in ("normal", "unavailable"):
            self.assertEqual(
                news_context(
                    REPORT | {"status": status},
                    self.path,
                    classify=True,
                ),
                {"status": "skipped"},
            )
        with self.assertRaises(TypeError):
            news_context(REPORT, self.path, classify="false")
        self.request.assert_not_called()

    def test_abstention_and_malformed_output(self):
        for raw in ("", None, "not json", "x" * 32769):
            self.request.return_value = raw
            self.assertEqual(
                self.classify()["status"], "invalid_response"
            )
        self.request.return_value = "null"
        self.assertEqual(
            self.classify()["status"], "insufficient_evidence"
        )
