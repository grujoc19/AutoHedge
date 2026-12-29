"""Model comparison must isolate references, errors, timing and costs."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from autohedge.news.compare import Case, compare, main
from autohedge.news.report import render_html
from autohedge.providers import BudgetError, SwarmsProvider

LABEL = {
    "relevance": "medium",
    "sentiment": "mixed",
    "assets": ["ETH", "BTC"],
}
ANSWER = {
    **LABEL,
    "index": 1,
    "assets": ["BTC", "ETH"],
    "potential_impact": "<script>unsafe()</script>",
    "uncertainty": 0.4,
}


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)
        env = patch.dict(
            os.environ,
            {
                "AUTOHEDGE_USAGE_DB": str(self.path / "calls.db"),
                "AUTOHEDGE_MODEL_SENTIMENT": "other",
            },
            clear=True,
        )
        env.start()
        self.addCleanup(env.stop)
        load = patch("autohedge.news.compare.load_env")
        load.start()
        self.addCleanup(load.stop)

    def cli(self, args, expected=0):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            self.assertEqual(
                main(args + ["--format", "json"]), expected
            )
        return json.loads(out.getvalue())

    def test_demo_requires_no_services_or_ledger(self):
        with (
            patch.object(SwarmsProvider, "analyze") as provider,
            patch(
                "socket.socket.connect", side_effect=AssertionError
            ),
        ):
            data = self.cli(["--demo"])
            provider.assert_not_called()
        self.assertTrue(data["demo"])
        self.assertFalse((self.path / "calls.db").exists())
        self.assertEqual(
            [
                m["summary"]["correct"]["exact"]
                for m in data["models"]
            ],
            [5, 4],
        )
        self.assertIsNone(
            data["models"][0]["summary"]["estimated_usd"]
        )
        self.assertIn("simulierten", render_html(data))

    def test_same_prompt_repeated_independent_of_reference_and_env(
        self,
    ):
        cases = self.path / "cases.json"
        cases.write_text(
            json.dumps(
                [
                    {
                        "title": "Test",
                        "summary": "Exchange incident",
                        "expected": LABEL,
                    }
                ]
            )
        )
        with patch.object(
            SwarmsProvider,
            "analyze",
            autospec=True,
            return_value=json.dumps({"items": [ANSWER]}),
        ) as analyze:
            data = self.cli(
                [
                    "--model",
                    "first",
                    "--model",
                    "second",
                    "--repeat",
                    "2",
                    "--cases",
                    str(cases),
                ]
            )
        calls = analyze.call_args_list
        self.assertEqual(len(calls), 4)
        self.assertEqual(
            [c.args[0].config.sentiment for c in calls],
            ["first", "first", "second", "second"],
        )
        self.assertEqual(len({c.args[1] for c in calls}), 1)
        self.assertTrue(
            all(c.kwargs == {"role": "sentiment"} for c in calls)
        )
        payload = json.loads(calls[0].args[1].split("\nInput:\n")[1])
        self.assertNotIn("expected", str(payload))
        self.assertNotIn("ETH", str(payload))
        for model in data["models"]:
            self.assertEqual(model["summary"]["correct"]["exact"], 2)
            self.assertEqual(model["summary"]["planned"], 2)
            self.assertIsNone(model["summary"]["estimated_usd"])

    def test_unlabeled_headline_and_html_escape(self):
        with patch.object(
            SwarmsProvider,
            "analyze",
            return_value=json.dumps({"items": [ANSWER]}),
        ):
            data = self.cli(
                [
                    "-m",
                    "local",
                    "--headline",
                    "<img src=x>",
                    "--symbol",
                    "ethusdt",
                ]
            )
        self.assertEqual(data["symbol"], "ETHUSDT")
        self.assertIsNone(data["models"][0]["summary"]["correct"])
        html = render_html(data)
        self.assertNotIn("<script>", html)
        self.assertNotIn("<img", html)
        self.assertIn("&lt;script&gt;", html)

    def test_invalid_batch_keeps_denominator_and_later_ids(self):
        cases = [Case(title=str(i), expected=LABEL) for i in range(6)]
        with (
            patch.object(
                SwarmsProvider,
                "analyze",
                side_effect=["bad", json.dumps({"items": [ANSWER]})],
            ),
            redirect_stderr(io.StringIO()),
        ):
            model = compare(cases, ["first"], "BTCUSDT", 1)["models"][
                0
            ]
        self.assertEqual(
            model["runs"][0]["status"], "invalid_response"
        )
        self.assertEqual(
            model["runs"][1]["items"][0]["source_id"], "6"
        )
        self.assertEqual(model["summary"]["valid"], 1)
        self.assertEqual(model["summary"]["labeled"], 6)
        self.assertEqual(model["summary"]["correct"]["exact"], 1)

    def test_provider_and_budget_errors_stop_that_model_only(self):
        errors = [
            TimeoutError("secret"),
            BudgetError("private"),
            json.dumps({"items": [ANSWER]}),
        ]
        with patch.object(
            SwarmsProvider,
            "analyze",
            side_effect=errors + [errors[2]],
        ) as analyze:
            data = self.cli(
                [
                    "-m",
                    "down",
                    "-m",
                    "blocked",
                    "-m",
                    "ok",
                    "--headline",
                    "x",
                    "--repeat",
                    "2",
                ],
                1,
            )
        self.assertEqual(analyze.call_count, 4)
        self.assertNotIn("secret", json.dumps(data))
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(
            [m["runs"][0]["status"] for m in data["models"]],
            ["provider_error", "budget_blocked", "ok"],
        )
        self.assertIn("budget_blocked", render_html(data))

    def test_only_this_runs_charges_and_model_times_are_used(self):
        def answer(provider, task, *, role):
            provider.meter.charges.append((10, 20, 1200))
            provider.meter.model_seconds = 0.25
            return json.dumps({"items": [ANSWER]})

        with patch.object(SwarmsProvider, "analyze", answer):
            data = self.cli(
                ["-m", "first", "--headline", "x", "--repeat", "2"]
            )
        model = data["models"][0]
        self.assertEqual(model["summary"]["median_ms"], 250)
        self.assertEqual(
            model["summary"]["estimated_usd"], "0.000002400"
        )
        self.assertEqual(model["runs"][0]["input_tokens"], 10)
        self.assertEqual(model["runs"][0]["output_tokens"], 20)

    def test_no_model_calls_before_all_inputs_validate(self):
        cases = self.path / "invalid.json"
        cases.write_text('[{"title":"secret", "unknown": true}]')
        with (
            patch.object(SwarmsProvider, "analyze") as analyze,
            redirect_stderr(io.StringIO()) as errors,
        ):
            for args in (
                [],
                ["--demo", "-m", "model"],
                ["-m", "ok", "-m", "https://bad"],
                ["-m", "a", "-m", "a"],
                ["-m", "a", "--repeat", "0"],
                ["-m", "a", "--cases", str(cases)],
                ["-m", "a", "--headline", " "],
                ["--demo", "--symbol", "ETHUSDT"],
            ):
                with (
                    self.subTest(args=args),
                    self.assertRaises(SystemExit),
                ):
                    main(args)
            analyze.assert_not_called()
            self.assertNotIn("secret", errors.getvalue())
