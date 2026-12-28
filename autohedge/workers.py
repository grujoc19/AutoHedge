"""Build an isolated Swarms research team for one request."""

import os
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from autohedge.config import ResearchConfig
from autohedge.prompts import (
    DIRECTOR_PROMPT,
    EXECUTION_PROMPT,
    QUANT_PROMPT,
    RISK_PROMPT,
    SENTIMENT_PROMPT,
)

if TYPE_CHECKING:
    from swarms import Agent


def build_director_agent(
    now: datetime | None = None,
    *,
    config: ResearchConfig | None = None,
) -> "Agent":
    """Never reuse an agent or its short-term memory across cycles."""
    # Swarms chooses its backend and logging policy at import time.
    os.environ.setdefault("SWARMS_LLM_BACKEND", "litellm")
    os.environ.setdefault("SWARMS_GLOBAL_LOGGER_ON", "False")
    os.environ.setdefault("SWARMS_TELEMETRY_OFF", "true")
    from swarms import Agent

    config = config or ResearchConfig.from_env()
    current_time = (
        now if now is not None else datetime.now(timezone.utc)
    )
    suffix = (
        "\n\nResearch only. Never place, sign or claim to execute orders. "
        "Flag missing evidence and uncertainty.\n"
        "Current date and time (use this as now): "
        + current_time.strftime("%A, %B %d, %Y at %H:%M %Z").strip()
    )

    def agent(name: str, prompt: str, model: str, **kwargs) -> Agent:
        return Agent(
            agent_name=name,
            system_prompt=prompt.strip() + suffix,
            model_name=model,
            max_loops=1,
            retry_attempts=0,
            tool_retry_attempts=1,
            llm_args={"timeout": 60},
            output_type="final",
            print_on=False,
            verbose=False,
            **kwargs,
        )

    tools = []
    if config.enable_exa:
        from autohedge.tools.exa_search_tool import exa_search

        tools.append(exa_search)

    sentiment = agent(
        "Sentiment-Agent",
        SENTIMENT_PROMPT,
        config.sentiment,
        tools=tools,
    )
    risk = agent(
        "Risk-Manager",
        RISK_PROMPT
        + "\nGiven a stock, thesis and quant analysis, assess position "
        "size, drawdown, market exposure and overall risk.",
        config.risk,
        context_length=16000,
    )
    execution = agent(
        "Execution-Agent",
        EXECUTION_PROMPT,
        config.execution,
        context_length=16000,
    )
    quant = agent(
        "Quant-Analyst",
        QUANT_PROMPT
        + "\nGiven a stock and thesis, report ticker, technical, volume "
        "and probability scores (0-1), trend strength, volatility and "
        "key levels (support, resistance, pivot).",
        config.quant,
        context_length=16000,
    )
    return agent(
        "Trading-Director",
        DIRECTOR_PROMPT,
        config.director,
        handoffs=[sentiment, risk, execution, quant],
    )
