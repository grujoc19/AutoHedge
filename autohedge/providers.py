"""One research request per call. Providers have no order interface."""

import os
from dataclasses import dataclass
from typing import Protocol

from autohedge.config import ResearchConfig


class ResearchProvider(Protocol):
    def analyze(self, task: str) -> str:
        """Return research text or raise on failure."""
        ...


class ResearchError(RuntimeError):
    """The cycle produced no usable research result."""


@dataclass(frozen=True)
class SwarmsProvider:
    """Use Swarms' built-in LiteLLM routing and a fresh team per call."""

    config: ResearchConfig

    def analyze(self, task: str) -> str:
        from autohedge.workers import build_director_agent

        if (
            self.config.enable_exa
            and not os.getenv("EXA_API_KEY", "").strip()
        ):
            raise ResearchError(
                "Exa is enabled but EXA_API_KEY is missing"
            )
        director = build_director_agent(config=self.config)
        return director.run(task=task)
