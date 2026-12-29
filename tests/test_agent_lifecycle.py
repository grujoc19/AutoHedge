"""Offline regression tests: no API keys, networking, or real trades needed."""

import importlib
import sys
import types
import unittest
from datetime import datetime, timezone
from typing import ClassVar
from unittest.mock import patch

from autohedge import ResearchConfig, workers


class FakeAgent:
    instances: ClassVar[list] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.memory = []
        self.instances.append(self)

    def run(self, task=None):
        self.memory.append(task)
        return "mock response"


class AgentLifecycleTests(unittest.TestCase):
    def setUp(self):
        FakeAgent.instances.clear()
        fake_swarms = types.ModuleType("swarms")
        fake_swarms.Agent = FakeAgent
        self.modules = patch.dict(
            sys.modules, {"swarms": fake_swarms}
        )
        self.modules.start()
        self.addCleanup(self.modules.stop)
        self.env = patch.dict("os.environ", {}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_fresh_agents_on_every_cycle(self):
        first = workers.build_director_agent()
        first.run("previous research")
        second = workers.build_director_agent()
        self.assertIsNot(first, second)
        self.assertEqual(second.memory, [])
        self.assertEqual(len(first.kwargs["handoffs"]), 4)
        self.assertFalse(
            set(map(id, first.kwargs["handoffs"]))
            & set(map(id, second.kwargs["handoffs"]))
        )

    def test_time_is_passed_to_all_agents(self):
        now = datetime(2026, 10, 20, 8, 45, tzinfo=timezone.utc)
        director = workers.build_director_agent(now=now)
        for agent in [director, *director.kwargs["handoffs"]]:
            self.assertIn(
                "October 20, 2026 at 08:45 UTC",
                agent.kwargs["system_prompt"],
            )

    def test_import_does_not_initialize_agents(self):
        importlib.reload(workers)
        self.assertEqual(FakeAgent.instances, [])

    def test_role_routing_and_bounded_calls(self):
        config = ResearchConfig(
            director="openai/gpt-4.1",
            sentiment="ollama_chat/qwen3:8b",
            risk="anthropic/claude-sonnet-4-20250514",
            execution="gemini/gemini-2.5-flash",
            quant="deepseek/deepseek-chat",
        )
        director = workers.build_director_agent(config=config)
        agents = [director, *director.kwargs["handoffs"]]
        self.assertEqual(
            [agent.kwargs["model_name"] for agent in agents],
            [
                config.director,
                config.sentiment,
                config.risk,
                config.execution,
                config.quant,
            ],
        )
        for agent in agents:
            args = agent.kwargs
            self.assertFalse(args.get("tools"))
            self.assertEqual(args["retry_attempts"], 0)
            self.assertEqual(args["max_loops"], 1)
            self.assertEqual(args["llm_args"]["timeout"], 60)
            self.assertIn("Research only", args["system_prompt"])

    def test_exa_opt_in_is_limited_to_sentiment(self):
        exa = types.ModuleType("autohedge.tools.exa_search_tool")
        exa.exa_search = lambda query: query
        with patch.dict(sys.modules, {exa.__name__: exa}):
            workers.build_director_agent(
                config=ResearchConfig(enable_exa=True)
            )
        self.assertEqual(
            {
                a.kwargs["agent_name"]: a.kwargs["tools"]
                for a in FakeAgent.instances
                if a.kwargs.get("tools")
            },
            {"Sentiment-Agent": [exa.exa_search]},
        )


if __name__ == "__main__":
    unittest.main()
