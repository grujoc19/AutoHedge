"""Non-secret, per-cycle settings for the research agents."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass


MODEL_ROLES = ("director", "sentiment", "quant", "risk", "execution")


@dataclass(frozen=True)
class ResearchConfig:
    director: str = "gpt-4.1"
    sentiment: str = "gpt-4o-mini"
    quant: str = "gpt-4.1"
    risk: str = "gpt-4.1"
    execution: str = "gpt-4.1"
    enable_exa: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.enable_exa, bool):
            raise ValueError("enable_exa must be a boolean")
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
            model = env.get(key, default)
            if model is not None:
                models[role] = model.strip()
        return cls(**models, enable_exa=exa == "true")
