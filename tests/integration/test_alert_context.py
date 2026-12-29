"""Both offline screens preserve their alerts and attach point-in-time news."""

import io
import json
import os
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from autohedge import dex, market
from autohedge.news import NewsItem, NewsStore

END = 1_800_000_000_000
PAIR = "0x" + "ab" * 20


class AlertContextTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.news = root / "items.sqlite3"
        self.path = root / "observations.sqlite3"
        self.common = [
            "--as-of-ms",
            str(END + 10000),
            "--db",
            str(self.path),
        ]
        self.flow = [*self.common, "--check-flow"]
        self.dex = [
            *self.common,
            "--chain",
            "ethereum",
            "--pair",
            PAIR,
            "--check-liquidity",
        ]
        with closing(market.TradeStore(self.path)) as store:
            times = [END - 180001] + list(
                range(END - 180000, END + 1, 30000)
            )
            for i, t in enumerate(times):
                store.save(
                    market.Trade(
                        "BTCUSDT",
                        i,
                        i,
                        i,
                        "1",
                        "3" if i == 6 else "1",
                        "buy",
                        t,
                        t,
                        t,
                    )
                )
        with closing(dex.SnapshotStore(self.path)) as store:
            for i in range(6):
                store.save(
                    dex.Snapshot(
                        "ethereum",
                        PAIR,
                        END - i * 60000,
                        "uniswap",
                        "0x" + "01" * 20,
                        "0x" + "02" * 20,
                        "1",
                        "1",
                        "75" if i == 0 else "100",
                        None,
                        None,
                        None,
                        None,
                        None,
                    )
                )

    def news_items(self):
        items = []
        for i in (-1, 0, 1):
            t = datetime.fromtimestamp(END // 1000 + i, timezone.utc)
            items.append(
                NewsItem(
                    str(i),
                    "coindesk",
                    str(i),
                    None,
                    "BTC update",
                    "",
                    t,
                    t,
                )
            )
        NewsStore(self.news).save("coindesk", items, None, None)

    def invoke(self, main, args, expected=0):
        output = io.StringIO()
        with (
            patch("autohedge.market.connect") as socket,
            patch("autohedge.dex.httpx.Client") as http,
            redirect_stdout(output),
        ):
            self.assertEqual(main(args), expected)
            socket.assert_not_called()
            http.assert_not_called()
        return json.loads(output.getvalue())

    def test_explicit_and_environment_paths_with_both_screens(self):
        self.news_items()
        bare = self.invoke(market.main, self.flow)
        self.assertNotIn("news_context", bare)
        flags = [
            "--with-news",
            "--news-minutes",
            "2",
            "--news-term",
            "ETH",
            "--news-term",
            "btc",
        ]
        with patch.dict(
            os.environ, {"AUTOHEDGE_NEWS_DB": str(self.news)}
        ):
            flow = self.invoke(market.main, [*self.flow, *flags])
        context = flow.pop("news_context")
        self.assertEqual(flow, bare)
        self.assertEqual(flow["status"], "alert")
        self.assertEqual(
            [x["source_id"] for x in context["items"]], ["-1"]
        )
        result = self.invoke(
            dex.main, [*self.dex, *flags, "--news-db", str(self.news)]
        )
        self.assertEqual(result["status"], "alert")
        self.assertEqual(
            [x["source_id"] for x in result["news_context"]["items"]],
            ["0", "-1"],
        )

    def test_missing_database_preserves_alert_and_skips_normal(self):
        args = [*self.dex, "--with-news", "--news-db", str(self.news)]
        result = self.invoke(dex.main, args, 1)
        self.assertEqual(result["status"], "alert")
        self.assertEqual(
            result["news_context"]["status"], "unavailable"
        )
        self.assertNotIn(str(self.news), json.dumps(result))
        normal = self.invoke(dex.main, [*args, "--drop-pct", "26"])
        self.assertEqual(
            normal["news_context"], {"status": "skipped"}
        )
        self.assertFalse(self.news.exists())

    def test_dex_classification_keeps_evidence_and_routes_only_on_alert(
        self,
    ):
        self.news_items()
        args = [
            *self.dex,
            "--news-db",
            str(self.news),
            "--classify-news",
        ]
        label = {
            "sentiment": "neutral",
            "relevance": "unknown",
            "assets": ["BTC"],
            "uncertainty": 1.0,
            "potential_impact": "Unknown",
        }
        with (
            patch.dict(
                os.environ,
                {"AUTOHEDGE_MODEL_SENTIMENT": "ollama_chat/llama3.1"},
            ),
            patch("autohedge.news.classification.load_env"),
            patch(
                "autohedge.providers.SwarmsProvider.analyze",
                return_value=json.dumps(
                    {
                        "items": [
                            label | {"index": 2},
                            label | {"index": 1},
                        ]
                    }
                ),
            ) as analyze,
        ):
            result = self.invoke(dex.main, args)
            self.invoke(dex.main, [*args, "--drop-pct", "26"])
            self.invoke(dex.main, [*args, "--news-term", "ETH"])
            analyze.assert_called_once()
            self.assertEqual(
                analyze.call_args.kwargs, {"role": "sentiment"}
            )
            self.assertIn(PAIR, analyze.call_args.args[0])
        context = result["news_context"]
        self.assertEqual(result["status"], "alert")
        self.assertEqual(context["classification"]["status"], "ok")
        self.assertEqual(
            [
                x["source_id"]
                for x in context["classification"]["items"]
            ],
            ["0", "-1"],
        )

    def test_model_failure_preserves_alert_and_single_json_output(
        self,
    ):
        self.news_items()

        def fail(*args, **kwargs):
            print("SDK diagnostic")
            raise TimeoutError("sensitive provider message")

        with (
            patch.dict(
                os.environ,
                {"AUTOHEDGE_MODEL_SENTIMENT": "ollama_chat/llama3.1"},
            ),
            patch("autohedge.news.classification.load_env"),
            patch(
                "autohedge.providers.SwarmsProvider.analyze",
                side_effect=fail,
            ) as analyze,
        ):
            args = [*self.flow, "--news-db", str(self.news)]
            original = self.invoke(
                market.main, [*args, "--with-news"]
            )
            analyze.assert_not_called()
            result = self.invoke(
                market.main, [*args, "--classify-news"], 1
            )
            analyze.assert_called_once()
        classification = result["news_context"].pop("classification")
        self.assertEqual(classification["status"], "provider_error")
        self.assertNotIn("sensitive", json.dumps(classification))
        self.assertEqual(original, result)

    def test_invalid_cli_combinations_do_not_start_collectors(self):
        with (
            patch("autohedge.market.connect") as socket,
            patch("autohedge.dex.httpx.Client") as http,
            redirect_stderr(io.StringIO()),
        ):
            for main, args in (
                (market.main, ["--with-news"]),
                (market.main, ["--classify-news"]),
                (
                    dex.main,
                    [
                        "--chain",
                        "ethereum",
                        "--pair",
                        PAIR,
                        "--with-news",
                    ],
                ),
                (market.main, [*self.flow, "--news-term", "btc"]),
                (
                    dex.main,
                    [*self.dex, "--with-news", "--news-minutes", "0"],
                ),
                (
                    market.main,
                    [*self.flow, "--with-news", "--news-term", " "],
                ),
            ):
                with (
                    self.subTest(args=args),
                    self.assertRaises(SystemExit),
                ):
                    main(args)
            socket.assert_not_called()
            http.assert_not_called()
