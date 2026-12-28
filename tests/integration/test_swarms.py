"""Real Swarms and LiteLLM with simulated provider responses."""

import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from autohedge import (
    AutoHedge,
    ResearchConfig,
    ResearchError,
    SwarmsProvider,
)


class SwarmsIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        settings = patch.dict(
            os.environ,
            {
                "SWARMS_TELEMETRY_OFF": "true",
                "SWARMS_GLOBAL_LOGGER_ON": "False",
                "SWARMS_LLM_BACKEND": "litellm",
                "LITELLM_LOCAL_MODEL_COST_MAP": "True",
                "OLLAMA_API_BASE": "http://localhost:11434",
            },
        )
        settings.start()
        cls.addClassCleanup(settings.stop)
        network = patch(
            "socket.socket.connect",
            side_effect=AssertionError("network"),
        )
        network.start()
        cls.addClassCleanup(network.stop)

        import litellm

        cls.litellm = litellm

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = directory.name

    def test_cloud_routing_and_isolation(self):
        for model, provider in (
            ("gpt-4.1", "openai"),
            ("anthropic/claude-sonnet-4-20250514", "anthropic"),
            ("gemini/gemini-2.5-flash", "gemini"),
            ("deepseek/deepseek-chat", "deepseek"),
        ):
            with self.subTest(model=model):
                config = ResearchConfig.from_env(
                    {"AUTOHEDGE_MODEL": model}
                )
                app = AutoHedge(
                    provider=SwarmsProvider(config),
                    output_dir=self.directory,
                )
                with patch.object(
                    self.litellm, "completion"
                ) as complete:
                    for task in ("first cycle", "next cycle"):
                        complete.return_value = (
                            self.litellm.ModelResponse(
                                model=model,
                                choices=[
                                    {
                                        "message": {
                                            "role": "assistant",
                                            "content": "result",
                                        },
                                        "finish_reason": "stop",
                                    }
                                ],
                            )
                        )
                        messages = app.run(task)
                        self.assertEqual(
                            messages,
                            [
                                {
                                    "role": "user",
                                    "content": f"Task: {task}",
                                },
                                {
                                    "role": "director",
                                    "content": "result",
                                },
                            ],
                        )
                    self.assertEqual(complete.call_count, 2)
                    params = complete.call_args.kwargs
                    self.assertNotIn(
                        "first cycle", str(params["messages"])
                    )
                    self.assertEqual(params["model"], model)
                    self.assertEqual(
                        self.litellm.get_llm_provider(model=model)[1],
                        provider,
                    )
                    self.assertEqual(params["timeout"], 60)
                    self.assertEqual(params["num_retries"], 0)
                    self.assertEqual(
                        [
                            t["function"]["name"]
                            for t in params["tools"]
                        ],
                        ["handoff_task"],
                    )

                    complete.side_effect = TimeoutError("unavailable")
                    with (
                        self.assertLogs("autohedge.main"),
                        self.assertRaises(ResearchError),
                    ):
                        app.run("failed cycle")
                    self.assertIsNone(app.conversation)
                    self.assertEqual(complete.call_count, 3)

    def test_structured_director_output(self):
        from autohedge.analysis import Source

        instant = datetime(2025, 1, 1, tzinfo=timezone.utc)
        source = Source(
            source_id="feed:42",
            text="Volume unchanged",
            observed_at=instant,
            received_at=instant,
        )
        app = AutoHedge(
            output_dir=self.directory,
            provider=SwarmsProvider(ResearchConfig()),
        )
        answer = json.dumps(
            {
                "assessment": "No volume jump",
                "source_ids": ["feed:42"],
                "uncertainty": 0.3,
            }
        )
        response = self.litellm.ModelResponse(
            model="gpt-4.1",
            choices=[
                {
                    "message": {
                        "role": "assistant",
                        "content": answer,
                    },
                    "finish_reason": "stop",
                }
            ],
        )
        with patch.object(
            self.litellm, "completion", return_value=response
        ) as complete:
            result = app.run_structured("Assess volume", [source])
        complete.assert_called_once()
        self.assertIn(
            "Volume unchanged",
            str(complete.call_args.kwargs["messages"]),
        )
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.sources[0].source_id, "feed:42")
        self.assertIsNone(app.conversation)

    def test_ollama_http_contract(self):
        import httpx

        requests = []

        def send(client, request, **kwargs):
            requests.append(request)
            if request.url.path == "/api/show":
                data = {
                    "template": "{{ .Tools }}",
                    "model_info": {"context_length": 32768},
                }
            else:
                data = {
                    "model": "llama3.1",
                    "message": {
                        "role": "assistant",
                        "content": "local response",
                    },
                    "done": True,
                    "done_reason": "stop",
                }
            return httpx.Response(200, request=request, json=data)

        with (
            patch.object(httpx.Client, "send", send),
            patch.dict(
                os.environ,
                {
                    "AUTOHEDGE_MODEL": "ollama_chat/llama3.1",
                    "AUTOHEDGE_ENABLE_EXA": "false",
                },
            ),
        ):
            app = AutoHedge(
                output_dir=self.directory, output_type="str"
            )
            self.assertIn("local response", app.run("local research"))

        self.assertTrue(
            all(r.url.host == "localhost" for r in requests)
        )
        chats = [r for r in requests if r.url.path == "/api/chat"]
        self.assertEqual(len(chats), 1)
        body = json.loads(chats[0].content)
        self.assertEqual(body["model"], "llama3.1")
        self.assertEqual(
            body["tools"][0]["function"]["name"], "handoff_task"
        )

    def test_research_tool_imports_exclude_wallet_code(self):
        from autohedge.tools.tools_registry import get_tools
        from autohedge.workers import build_director_agent

        director = build_director_agent(
            config=ResearchConfig(enable_exa=True)
        )
        self.assertEqual(
            [tool.__name__ for tool in get_tools()],
            ["search_tokens", "get_token_price"],
        )
        self.assertEqual(
            [tool.__name__ for tool in director.handoffs[0].tools],
            ["exa_search"],
        )
        self.assertNotIn("autohedge.tools.ultra_tools", sys.modules)
