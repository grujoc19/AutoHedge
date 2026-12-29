"""One research request per call. Providers have no order interface."""

import os
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

from autohedge.config import ResearchConfig, Role

if TYPE_CHECKING:
    from autohedge.costs import CycleMeter


class ResearchProvider(Protocol):
    def analyze(self, task: str) -> str:
        """Return research text or raise on failure."""
        ...


class ResearchError(RuntimeError):
    """The cycle produced no usable research result."""


class BudgetError(ResearchError):
    """The model call could not be funded safely."""


@dataclass(frozen=True)
class SwarmsProvider:
    """Use Swarms' built-in LiteLLM routing and a fresh team per call."""

    config: ResearchConfig
    meter: "CycleMeter | None" = None
    now: datetime | None = None

    def analyze(self, task: str, *, role: Role | None = None) -> str:
        from autohedge.workers import build_research_agent

        if (
            role is None
            and self.config.enable_exa
            and not os.getenv("EXA_API_KEY", "").strip()
        ):
            raise ResearchError(
                "Exa is enabled but EXA_API_KEY is missing"
            )
        from autohedge.costs import CycleMeter

        meter = self.meter or CycleMeter()
        agent = build_research_agent(
            now=self.now, config=self.config, meter=meter, role=role
        )
        result = agent.run(task=task)
        if meter.failure:
            raise meter.failure
        return result
