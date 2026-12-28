"""Research result contract with an injected provider and no API calls."""

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from pydantic import ValidationError

from autohedge import AutoHedge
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
