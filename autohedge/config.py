"""Non-secret, per-cycle settings for the research agents."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, get_args

Specialist = Literal["sentiment", "quant", "risk", "execution"]
Role = Literal[
    "director", "forecast", "review", "discovery", Specialist
]
SPECIALISTS = get_args(Specialist)
MODEL_ROLES = (
    "director",
    "forecast",
    "review",
    "discovery",
    *SPECIALISTS,
)
# These use the forecast model unless they have their own.
FORECAST_ROLES = ("review", "discovery")


@dataclass(frozen=True)
class ResearchConfig:
    director: str = "gpt-4.1"
    sentiment: str = "gpt-4o-mini"
    quant: str = "gpt-4.1"
    risk: str = "gpt-4.1"
    execution: str = "gpt-4.1"
    forecast: str = "gpt-4.1"
    # None means the forecast model.
    review: str | None = None
    discovery: str | None = None
    enable_exa: bool = False
    cache_ttl_seconds: int = 0

    def __post_init__(self) -> None:
        if (
            type(self.cache_ttl_seconds) is not int
            or self.cache_ttl_seconds < 0
        ):
            raise ValueError(
                "Cache TTL must be a nonnegative integer"
            )
        if not isinstance(self.enable_exa, bool):
            raise TypeError("enable_exa must be a boolean")
        for role in FORECAST_ROLES:
            if getattr(self, role) is None:
                object.__setattr__(self, role, self.forecast)
        for role in MODEL_ROLES:
            model = getattr(self, role)
            # LiteLLM model IDs, including provider/model and Ollama tags.
            if not isinstance(model, str) or not re.fullmatch(
                r"[\w.-]+(?:/[\w.:-]+)*", model
            ):
                raise ValueError(f"Invalid model ID for {role}")

    @classmethod
    def from_env(
        cls, env: Mapping[str, str] | None = None
    ) -> "ResearchConfig":
        env = os.environ if env is None else env
        exa = env.get("AUTOHEDGE_ENABLE_EXA", "false").strip().lower()
        if exa not in {"true", "false"}:
            raise ValueError(
                "AUTOHEDGE_ENABLE_EXA must be true or false"
            )

        models = {}
        default = env.get("AUTOHEDGE_MODEL")
        for role in MODEL_ROLES:
            key = f"AUTOHEDGE_MODEL_{role.upper()}"
            model = env.get(
                key, None if role in FORECAST_ROLES else default
            )
            if model is not None:
                models[role] = model.strip()
        ttl = env.get("AUTOHEDGE_CACHE_TTL_SECONDS", "0").strip()
        if not ttl.isdecimal():
            raise ValueError(
                "AUTOHEDGE_CACHE_TTL_SECONDS must be an integer"
            )
        return cls(
            **models,
            enable_exa=exa == "true",
            cache_ttl_seconds=int(ttl),
        )
