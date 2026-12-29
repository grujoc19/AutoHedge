"""Per-call reservations and text token cost estimates, in billionths of USD."""

import os
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from pathlib import Path
from time import perf_counter
from urllib.parse import urlsplit

from autohedge.providers import BudgetError, ResearchError

SCALE = 1_000_000_000


def _limit(name: str) -> int | None:
    raw = os.getenv(name)
    if raw is None:
        return None
    if not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,9})?", raw):
        raise ValueError(f"{name} must be a nonnegative USD amount")
    return int(Decimal(raw) * SCALE)


@dataclass(frozen=True)
class Pricing:
    input_rate: Decimal
    output_rate: Decimal
    max_input: int

    def cost(self, inputs: int, outputs: int) -> int:
        usd = self.input_rate * inputs + self.output_rate * outputs
        return int(
            (usd * SCALE).to_integral_value(rounding=ROUND_CEILING)
        )


def pricing(model: str) -> Pricing | None:
    """Reserve at the highest listed text rate, ignoring cache discounts."""
    if model.startswith(("ollama/", "ollama_chat/")):
        host = urlsplit(
            os.getenv("OLLAMA_API_BASE", "http://localhost:11434")
        ).hostname
        if host not in (
            "localhost",
            "127.0.0.1",
            "::1",
        ) or model.endswith((":cloud", "-cloud")):
            return None
        return Pricing(Decimal(0), Decimal(0), 0)

    import litellm

    try:
        info = litellm.get_model_info(model)
    except Exception:  # noqa: BLE001 - registry errors mean unknown pricing
        return None
    if not all(
        info.get(key)
        for key in (
            "input_cost_per_token",
            "output_cost_per_token",
            "max_input_tokens",
        )
    ):
        return None

    def highest(prefix: str, extra: str) -> Decimal:
        return max(
            Decimal(str(value))
            for key, value in info.items()
            if value is not None
            and (key.startswith(prefix) or key == extra)
        )

    rates = Pricing(
        highest(
            "input_cost_per_token", "cache_creation_input_token_cost"
        ),
        highest(
            "output_cost_per_token", "output_cost_per_reasoning_token"
        ),
        int(info["max_input_tokens"]),
    )
    if (
        rates.input_rate <= 0
        or rates.output_rate <= 0
        or rates.max_input <= 0
    ):
        return None
    return rates


def utc_day() -> str:
    return datetime.now(timezone.utc).date().isoformat()


class Ledger:
    """One file per budget scope. Connections never span network calls."""

    def __init__(self):
        self.path = (
            Path(
                os.getenv(
                    "AUTOHEDGE_USAGE_DB", ".autohedge/usage.sqlite3"
                )
            )
            .expanduser()
            .absolute()
        )
        self.daily = _limit("AUTOHEDGE_DAILY_USD")
        self.monthly = _limit("AUTOHEDGE_MONTHLY_USD")

    @property
    def limited(self) -> bool:
        return self.daily is not None or self.monthly is not None

    @contextmanager
    def _transaction(self):
        self.path.parent.mkdir(
            mode=0o700, parents=True, exist_ok=True
        )
        with (
            closing(sqlite3.connect(self.path, timeout=10)) as db,
            db,
        ):
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS calls (
                    id INTEGER PRIMARY KEY,
                    day TEXT NOT NULL, agent TEXT NOT NULL, model TEXT NOT NULL,
                    state TEXT NOT NULL, cost INTEGER,
                    inputs INTEGER, outputs INTEGER
                )
            """)
            db.execute(
                "CREATE INDEX IF NOT EXISTS by_day ON calls(day)"
            )
            yield db

    def reserve(
        self, agent: str, model: str, maximum: int | None
    ) -> int:
        if maximum is None and self.limited:
            raise BudgetError(
                "Missing pricing or context limit under active budget"
            )
        with self._transaction() as db:
            day = utc_day()
            for label, start, cap in (
                ("daily", day, self.daily),
                ("monthly", day[:7] + "-01", self.monthly),
            ):
                if cap is None or maximum == 0:
                    continue
                total, unknown = db.execute(
                    "SELECT COALESCE(SUM(cost),0), COUNT(*) - COUNT(cost) "
                    "FROM calls WHERE day BETWEEN ? AND ?",
                    (start, day),
                ).fetchone()
                if unknown:
                    raise BudgetError(
                        f"Unpriced usage in {label} model budget"
                    )
                if total + maximum > cap:
                    raise BudgetError(
                        f"Insufficient {label} model budget. "
                        f"Required reservation USD {Decimal(maximum) / SCALE}, "
                        f"available USD {Decimal(max(0, cap - total)) / SCALE}"
                    )
            return db.execute(
                "INSERT INTO calls(day,agent,model,state,cost) VALUES(?,?,?,'reserved',?)",
                (day, agent, model, maximum),
            ).lastrowid

    def finish(
        self,
        row: int,
        inputs: int,
        outputs: int,
        rates: Pricing | None,
        *,
        extra: int = 0,
    ):
        """Settle one hold. `extra` adds known fees such as web searches."""
        # A timeout, crash or incomplete usage report must not release funds.
        if rates is None:
            state, cost = "unpriced", None
        elif inputs > 0 and outputs > 0:
            state, cost = (
                "estimated",
                rates.cost(inputs, outputs) + extra,
            )
        else:
            state, cost = "unconfirmed", None
        with self._transaction() as db:
            db.execute(
                "UPDATE calls SET inputs=?,outputs=?,state=?,cost=COALESCE(?,cost) WHERE id=?",
                (inputs, outputs, state, cost, row),
            )
        # A retained reservation is not an estimate of actual spend.
        return cost

    def summary(self) -> list[dict]:
        """Daily totals including outstanding holds. Never count unknowns as free."""
        with self._transaction() as db:
            db.row_factory = sqlite3.Row
            rows = db.execute("""
                SELECT day, agent, model, state, COUNT(*) AS calls,
                       SUM(inputs) AS input_tokens, SUM(outputs) AS output_tokens,
                       SUM(cost) AS amount
                FROM calls GROUP BY day, agent, model, state
                ORDER BY day DESC, agent, model, state
            """)
            result = []
            for row in rows:
                item = dict(row)
                amount = item.pop("amount")
                item["usd"] = (
                    None
                    if amount is None
                    else f"{Decimal(amount) / SCALE:.9f}"
                )
                result.append(item)
            return result


class CycleMeter:
    """Share failures across Swarms handoffs, which can swallow exceptions."""

    def __init__(self):
        self.ledger = Ledger()
        self.failure = None
        self.charges: list[tuple[int, int, int | None]] = []
        self.model_seconds = 0.0

    @contextmanager
    def charge(self, agent):
        if self.failure:
            raise self.failure
        try:
            rates = pricing(agent.model_name)
            maximum = (
                rates.cost(rates.max_input, agent.max_tokens)
                if rates
                else None
            )
            before = agent.usage
            row = self.ledger.reserve(
                agent.agent_name, agent.model_name, maximum
            )
            started = perf_counter()
            try:
                yield
            finally:
                self.model_seconds += perf_counter() - started
                after = agent.usage
                inputs = (
                    after["input_tokens"] - before["input_tokens"]
                )
                outputs = (
                    after["output_tokens"] - before["output_tokens"]
                )
                cost = self.ledger.finish(row, inputs, outputs, rates)
                self.charges.append((inputs, outputs, cost))
        except BudgetError as exc:
            self.failure = exc
            raise
        except Exception:
            self.failure = ResearchError(
                "Model call or cost accounting failed"
            )
            raise
