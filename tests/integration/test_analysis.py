"""Research result contract with an injected provider and no API calls."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from pydantic import ValidationError

from autohedge import (
    AutoHedge,
    BudgetError,
    ResearchConfig,
    ResearchError,
    SwarmsProvider,
)
from autohedge.analysis import Analysis, Source


class AnalysisTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.provider = Mock()
        self.system = AutoHedge(
            output_dir=directory.name, provider=self.provider
        )
        self.instant = datetime(
            2025, 1, 1, 12, tzinfo=timezone(timedelta(hours=2))
        )
        self.source = Source(
            source_id="feed:123",
            observed_at=self.instant,
            received_at=self.instant + timedelta(seconds=2),
            text="Example only. Volume rose.",
        )
        self.answer = {
            "assessment": "Elevated volume",
            "uncertainty": 0.4,
            "source_ids": ["feed:123"],
        }

    def test_independent_assessments_reach_director_with_provenance(
        self,
    ):
        roles = ("sentiment", "quant", "risk", "execution")
        self.provider.analyze.side_effect = [
            json.dumps(
                self.answer | {"assessment": f"Finding from {role}"}
            )
            for role in (*roles, "director")
        ]
        result = self.system.run_structured(
            "Assess", [self.source], specialists=roles
        )
        self.assertIsInstance(result, Analysis)
        self.assertEqual(result.assessment, "Finding from director")
        self.assertEqual(
            tuple(f.role for f in result.specialists), roles
        )
        self.assertEqual(self.provider.analyze.call_count, 5)
        calls = self.provider.analyze.call_args_list
        for role, call, finding in zip(
            roles, calls, result.specialists
        ):
            self.assertIn(f"Your role is {role}.", call.args[0])
            self.assertIn(self.source.text, call.args[0])
            self.assertNotIn("Finding from", call.args[0])
            self.assertEqual(finding.sources, result.sources)
            self.assertEqual(
                finding.generated_at.tzinfo, timezone.utc
            )
            self.assertLessEqual(
                finding.generated_at, result.generated_at
            )
        director_input = json.loads(
            calls[-1].args[0].split("\nInput:\n")[1]
        )
        self.assertEqual(
            director_input["specialists"],
            [f.model_dump(mode="json") for f in result.specialists],
        )
        self.assertEqual(
            Analysis.model_validate_json(result.model_dump_json()),
            result,
        )

    def test_invalid_selection_never_calls_a_model(self):
        for roles in (
            "risk",
            ("unknown",),
            ("director",),
            ("quant", "quant"),
        ):
            with (
                self.subTest(roles=roles),
                self.assertRaises(ValueError),
            ):
                self.system.run_structured(
                    "Assess", [self.source], specialists=roles
                )
        self.provider.analyze.assert_not_called()

    def test_specialist_failure_stops_remaining_calls(self):
        for bad, status in (
            ("null", "insufficient_evidence"),
            ("not JSON", "invalid_response"),
            (
                json.dumps(self.answer | {"source_ids": ["made-up"]}),
                "invalid_response",
            ),
            (
                json.dumps(self.answer | {"role": "director"}),
                "invalid_response",
            ),
            (
                json.dumps(self.answer | {"order": "BUY"}),
                "invalid_response",
            ),
            (BudgetError(), "budget_blocked"),
            (ResearchError("sensitive"), "provider_error"),
        ):
            with self.subTest(status=status):
                self.provider.analyze.reset_mock()
                self.provider.analyze.side_effect = [
                    json.dumps(self.answer),
                    bad,
                ]
                result = self.system.run_structured(
                    "Assess",
                    [self.source],
                    specialists=("quant", "risk", "execution"),
                )
                self.assertEqual(result.status, status)
                self.assertEqual(result.failed_role, "risk")
                self.assertEqual(self.provider.analyze.call_count, 2)
                self.assertNotIn("assessment", result.model_dump())
                self.assertNotIn(
                    "sensitive", result.model_dump_json()
                )

    def test_only_complete_results_cached_per_selection(self):
        config = ResearchConfig(cache_ttl_seconds=60)
        self.system.provider = SwarmsProvider(config)
        valid = json.dumps(self.answer)
        with patch.object(
            SwarmsProvider,
            "analyze",
            side_effect=[
                valid,
                "null",
                valid,
                valid,
                valid,
                valid,
                valid,
            ],
        ) as analyze:

            def research(*roles):
                return self.system.run_structured(
                    "Assess", [self.source], specialists=roles
                )

            self.assertEqual(research("risk").failed_role, "director")
            self.assertFalse(research("risk").cached)
            self.assertTrue(research("risk").cached)
            self.assertFalse(research().cached)
            self.assertFalse(research("quant").cached)
            self.assertEqual(analyze.call_count, 7)

    def test_cache_key_and_expiry(self):
        config = ResearchConfig.from_env(
            {"AUTOHEDGE_CACHE_TTL_SECONDS": "30"}
        )
        self.system.provider = SwarmsProvider(config)
        with (
            patch.object(
                SwarmsProvider,
                "analyze",
                return_value=json.dumps(self.answer),
            ) as analyze,
            patch(
                "autohedge.main.monotonic", return_value=100
            ) as clock,
        ):
            first = self.system.run_structured(
                "Assess", [self.source]
            )
            second = self.system.run_structured(
                "Assess", [self.source]
            )
            self.assertFalse(first.cached)
            self.assertTrue(second.cached)
            self.assertEqual(second.generated_at, first.generated_at)
            analyze.assert_called_once()
            clock.return_value = 130
            self.assertFalse(
                self.system.run_structured(
                    "Assess", [self.source]
                ).cached
            )
            self.system.run_structured("New question", [self.source])
            edited = self.source.model_copy(
                update={"text": "Updated"}
            )
            self.system.run_structured("Assess", [edited])
            self.system.provider = SwarmsProvider(
                ResearchConfig(
                    director="gpt-4o-mini", cache_ttl_seconds=30
                )
            )
            self.system.run_structured("Assess", [self.source])
            self.assertEqual(analyze.call_count, 5)

    def test_budget_failures_and_search_results_are_never_cached(
        self,
    ):
        config = ResearchConfig(cache_ttl_seconds=60)
        self.system.provider = SwarmsProvider(config)
        response = json.dumps(self.answer)
        with patch.object(
            SwarmsProvider,
            "analyze",
            side_effect=[
                BudgetError(),
                "invalid",
                "null",
                response,
                response,
                response,
            ],
        ) as analyze:
            for status in (
                "budget_blocked",
                "invalid_response",
                "insufficient_evidence",
                "ok",
            ):
                self.assertEqual(
                    self.system.run_structured(
                        "Assess", [self.source]
                    ).status,
                    status,
                )
            self.system.provider = SwarmsProvider(
                ResearchConfig(enable_exa=True, cache_ttl_seconds=60)
            )
            for _ in range(2):
                self.assertFalse(
                    self.system.run_structured(
                        "Assess", [self.source]
                    ).cached
                )
            self.assertEqual(analyze.call_count, 6)

    def test_only_cited_sources_with_original_utc_timestamps(self):
        other = self.source.model_copy(update={"source_id": "other"})
        self.provider.analyze.return_value = json.dumps(self.answer)
        result = self.system.run_structured(
            "Assess", [other, self.source]
        )
        self.assertIsInstance(result, Analysis)
        data = json.loads(result.model_dump_json())
        self.assertEqual(data["schema_version"], 1)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["uncertainty"], 0.4)
        self.assertEqual(data["assessment"], "Elevated volume")
        self.assertEqual(
            data["sources"],
            [
                {
                    "source_id": "feed:123",
                    "observed_at": "2025-01-01T10:00:00Z",
                    "received_at": "2025-01-01T10:00:02Z",
                }
            ],
        )
        self.assertEqual(result.generated_at.tzinfo, timezone.utc)
        self.assertEqual(
            Analysis.model_validate_json(result.model_dump_json()),
            result,
        )
        self.assertIn(
            self.source.text, self.provider.analyze.call_args.args[0]
        )
        self.assertIsNone(self.system.conversation)

    def test_missing_evidence_and_abstention(self):
        result = self.system.run_structured("Assess", [])
        self.assertEqual(result.status, "insufficient_evidence")
        self.provider.analyze.assert_not_called()
        self.provider.analyze.return_value = "null"
        self.assertEqual(
            self.system.run_structured(
                "Assess", [self.source]
            ).status,
            "insufficient_evidence",
        )

    def test_bad_evidence_is_rejected_before_provider_request(self):
        for observed, received in (
            (datetime(2025, 1, 1), self.instant),
            (self.instant, self.instant - timedelta(seconds=1)),
        ):
            with self.assertRaises(ValidationError):
                Source(
                    source_id="x",
                    text="sample",
                    observed_at=observed,
                    received_at=received,
                )
        future = self.source.model_copy(
            update={
                "received_at": datetime.now(timezone.utc)
                + timedelta(days=1)
            }
        )
        for sources in ([self.source, self.source], [future]):
            with self.assertRaises(ValueError):
                self.system.run_structured("Assess", sources)
        self.provider.analyze.assert_not_called()

    def test_invalid_model_output_never_yields_an_assessment(self):
        for value in [
            "plain text",
            None,
            {},
            [],
            " ",
            *[
                json.dumps(self.answer | change)
                for change in (
                    {"uncertainty": "0.5"},
                    {"uncertainty": True},
                    {"uncertainty": 1.1},
                    {"uncertainty": -1},
                    {"uncertainty": float("nan")},
                    {"assessment": " "},
                    {"source_ids": ["unknown"]},
                    {"source_ids": []},
                    {"source_ids": ["feed:123"] * 2},
                    {"order": "BUY"},
                    {"generated_at": "fake"},
                )
            ],
        ]:
            with self.subTest(value=value):
                self.provider.analyze.return_value = value
                result = self.system.run_structured(
                    "Assess", [self.source]
                )
                self.assertEqual(result.status, "invalid_response")
                self.assertNotIn("assessment", result.model_dump())

    def test_failure_is_sanitized_and_never_retried(self):
        self.provider.analyze.side_effect = TimeoutError("private")
        with self.assertLogs("autohedge.main", level="ERROR"):
            result = self.system.run_structured(
                "Assess", [self.source]
            )
        self.assertEqual(result.status, "provider_error")
        self.assertNotIn("private", result.model_dump_json())
        self.provider.analyze.assert_called_once()
