"""The research boundary is testable without importing a model SDK."""

import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from autohedge import (
    AutoHedge,
    ResearchConfig,
    ResearchError,
    SwarmsProvider,
)


class ConfigTests(unittest.TestCase):
    def test_defaults_and_override_precedence(self):
        self.assertEqual(
            ResearchConfig.from_env({}), ResearchConfig()
        )
        config = ResearchConfig.from_env(
            {
                "AUTOHEDGE_MODEL": "ollama_chat/qwen3:8b",
                "AUTOHEDGE_MODEL_QUANT": " deepseek/deepseek-chat ",
                "EXA_API_KEY": "unused",
            }
        )
        self.assertEqual(config.director, "ollama_chat/qwen3:8b")
        self.assertEqual(config.sentiment, config.director)
        self.assertEqual(config.quant, "deepseek/deepseek-chat")
        self.assertFalse(config.enable_exa)

    def test_bad_values_do_not_fall_back_to_cloud_defaults(self):
        for env in (
            {"AUTOHEDGE_MODEL": " "},
            {"AUTOHEDGE_MODEL_RISK": "ollama_chat/"},
            {"AUTOHEDGE_MODEL_DIRECTOR": "https://example.org"},
            {"AUTOHEDGE_ENABLE_EXA": "maybe"},
            {"AUTOHEDGE_CACHE_TTL_SECONDS": "-1"},
        ):
            with self.subTest(env=env), self.assertRaises(ValueError):
                ResearchConfig.from_env(env)

    def test_explicit_exa_requires_a_key_before_model_calls(self):
        config = ResearchConfig.from_env(
            {"AUTOHEDGE_ENABLE_EXA": "true"}
        )
        with (
            patch.dict(os.environ, {}, clear=True),
            patch("autohedge.workers.build_director_agent") as build,
        ):
            with self.assertRaisesRegex(ResearchError, "EXA_API_KEY"):
                SwarmsProvider(config).analyze("research")
            build.assert_not_called()


class FailureTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.provider = Mock()
        self.system = AutoHedge(
            output_dir=directory.name, provider=self.provider
        )

    def test_invalid_task_never_calls_provider(self):
        with self.assertRaises(ValueError):
            self.system.run(" ")
        self.provider.analyze.assert_not_called()

    def test_no_retry_or_error_body_disclosure(self):
        self.provider.analyze.side_effect = TimeoutError(
            "sensitive body"
        )
        with (
            self.assertLogs("autohedge.main", level="ERROR") as logs,
            self.assertRaises(ResearchError) as error,
        ):
            self.system.run("test")
        self.provider.analyze.assert_called_once_with("test")
        self.assertNotIn("sensitive body", str(error.exception))
        self.assertNotIn("sensitive body", str(logs.output))
        self.assertIsNone(self.system.conversation)

    def test_invalid_response_aborts(self):
        for response in (None, " ", {"action": "BUY"}):
            self.provider.analyze.return_value = response
            with (
                self.subTest(response=response),
                self.assertRaises(ResearchError),
            ):
                self.system.run("test")
            self.assertIsNone(self.system.conversation)
