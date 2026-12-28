from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from autohedge.config import ResearchConfig
from autohedge.providers import (
    ResearchError,
    ResearchProvider,
    SwarmsProvider,
)

if TYPE_CHECKING:
    from autohedge.analysis import Analysis, AnalysisFailure, Source

logger = logging.getLogger(__name__)


class AutoHedge:
    """Coordinate independent research requests. No order execution."""

    def __init__(
        self,
        name: str = "autohedge",
        description: str = "Market research",
        output_dir: str = "outputs",
        output_file_path: str | None = None,
        output_type: str = "list",
        *,
        provider: ResearchProvider | None = None,
    ):
        self.name = name
        self.description = description
        self.output_type = output_type
        self.output_file_path = output_file_path
        self.output_dir = Path(output_dir)
        self.output_dir.mkdir(parents=True, exist_ok=True)

        if provider is None:
            from autohedge.env_loader import load_env

            load_env()
            provider = SwarmsProvider(ResearchConfig.from_env())
        self.provider = provider
        self.conversation = None

    def _begin_cycle(self, task: str) -> None:
        self.conversation = None
        if not isinstance(task, str) or not task.strip():
            raise ValueError("A non-empty research task is required")

        logger.info("Starting research cycle")

    def _request(self, task: str) -> str:
        try:
            return self.provider.analyze(task)
        except ResearchError:
            raise
        except Exception as exc:  # noqa: BLE001 - shield SDK error bodies
            # Provider errors can contain credentials or request bodies.
            logger.error("Research failed (%s)", type(exc).__name__)
            raise ResearchError("Research provider failed") from None

    def run_structured(
        self, task: str, sources: Sequence[Source]
    ) -> Analysis | AnalysisFailure:
        """Analyze supplied evidence, excluding the raw prompt from history."""
        from autohedge.analysis import (
            AnalysisFailure,
            build_prompt,
            parse_answer,
        )

        self._begin_cycle(task)
        evidence = tuple(sources)
        if not evidence:
            return AnalysisFailure(status="insufficient_evidence")
        prompt = build_prompt(task, evidence)
        try:
            raw = self._request(prompt)
        except ResearchError:
            return AnalysisFailure(status="provider_error")
        return parse_answer(raw, evidence)

    def run(self, task: str, *args, **kwargs):
        """Return only this cycle's user and director messages."""
        self._begin_cycle(task)
        output = self._request(task)
        if not isinstance(output, str) or not output.strip():
            raise ResearchError("Empty or invalid research response")

        from swarms import Conversation

        conversation = Conversation(time_enabled=True)
        conversation.add(role="user", content=f"Task: {task}")
        conversation.add(role="director", content=output)
        self.conversation = conversation
        if self.output_type == "dict":
            return conversation.return_messages_as_dictionary()
        if self.output_type == "str":
            return conversation.return_history_as_string()
        return conversation.return_messages_as_list()
