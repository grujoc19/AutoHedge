"""Append-only forecasts, paper positions and their settlement."""

import json
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from autohedge.forecast.events import Candidate
from autohedge.forecast.market import (
    DAY_MS,
    MINUTE_MS,
    MarketError,
)
from autohedge.forecast.model import Answer, Estimate
from autohedge.forecast.perps import ShortResult, UnknownContract
from autohedge.forecast.review import Review

UNPRICED_AFTER_MS = DAY_MS


@dataclass(frozen=True)
class RiskLimits:
    """Fixed paper trading rules. No model output can change them."""

    start_equity: float = 10_000
    position_pct: float = 5
    max_open: int = 10
    daily_loss_pct: float = 3
    min_net_bps: float = 20
    # Shorts only. Their loss would otherwise have no limit.
    stop_pct: float = 5

    def __post_init__(self):
        if not (
            0 < self.start_equity < 1e12
            and 0 < self.position_pct <= 100
            and type(self.max_open) is int
            and self.max_open > 0
            and self.position_pct * self.max_open <= 100
            and 0 < self.daily_loss_pct <= 100
            and 0 <= self.min_net_bps <= 10_000
            and 0 < self.stop_pct <= 50
        ):
            raise ValueError("Invalid risk limits")


@dataclass(frozen=True)
class Account:
    equity: float
    open_positions: int
    day_pnl: float


def gate(
    estimate: Estimate,
    account: Account,
    limits: RiskLimits,
    *,
    halted: bool,
) -> tuple[float, str]:
    """Return a notional and the deciding rule. Zero means NO TRADE."""
    if halted:
        return 0.0, "kill_switch"
    if account.equity <= 0:
        return 0.0, "no_equity"
    day_start = account.equity - account.day_pnl
    if account.day_pnl <= -day_start * limits.daily_loss_pct / 100:
        return 0.0, "daily_loss_limit"
    if estimate.net_bps < limits.min_net_bps:
        return 0.0, "edge_below_minimum"
    if estimate.side == "short" and estimate.contract is None:
        return 0.0, "no_contract"
    if account.open_positions >= limits.max_open:
        return 0.0, "max_open_positions"
    return account.equity * limits.position_pct / 100, "opened"


class Journal:
    def __init__(self, path: Path, *, read_only: bool = False):
        self.path = path
        self.read_only = read_only
        if read_only:
            return
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS forecasts (
                    id INTEGER PRIMARY KEY,
                    as_of_ms INTEGER NOT NULL, created_ms INTEGER NOT NULL,
                    symbol TEXT NOT NULL, trigger TEXT NOT NULL, model TEXT NOT NULL,
                    horizon_ms INTEGER NOT NULL, cost_bps REAL NOT NULL,
                    entry_ms INTEGER NOT NULL, exit_ms INTEGER NOT NULL,
                    p_up REAL NOT NULL, p_down REAL NOT NULL,
                    base_up REAL NOT NULL, base_down REAL NOT NULL,
                    trust REAL NOT NULL, cal_up REAL NOT NULL, cal_down REAL NOT NULL,
                    net_bps REAL NOT NULL, momentum_long INTEGER NOT NULL,
                    notional REAL NOT NULL, decision TEXT NOT NULL,
                    features TEXT NOT NULL, answer TEXT NOT NULL, news TEXT NOT NULL,
                    state TEXT NOT NULL DEFAULT 'pending',
                    entry_price REAL, exit_price REAL, move_bps REAL,
                    UNIQUE(symbol, entry_ms)
                );
                CREATE INDEX IF NOT EXISTS forecast_state ON forecasts(state, exit_ms);
                CREATE TABLE IF NOT EXISTS cycles (
                    id INTEGER PRIMARY KEY, as_of_ms INTEGER NOT NULL,
                    status TEXT NOT NULL, detail TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS benchmark (
                    day INTEGER PRIMARY KEY, as_of_ms INTEGER NOT NULL,
                    btc REAL NOT NULL, eth REAL NOT NULL,
                    btc_trend REAL NOT NULL, eth_trend REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS screened (
                    source_id TEXT PRIMARY KEY, as_of_ms INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS account (
                    id INTEGER PRIMARY KEY CHECK (id = 1), start_equity REAL NOT NULL
                );
            """)
            # Added after the first release. Older rows keep NULL.
            present = {
                row["name"]
                for row in db.execute("PRAGMA table_info(forecasts)")
            }
            for column, kind in (
                ("control", "TEXT"),
                ("research", "TEXT"),
                ("review", "TEXT"),
                ("relation", "TEXT"),
                # NULL means long. Only shorts use the other two.
                ("side", "TEXT"),
                ("short", "TEXT"),
                ("result_bps", "REAL"),
            ):
                if column not in present:
                    db.execute(
                        f"ALTER TABLE forecasts ADD COLUMN {column} {kind}"
                    )

    @contextmanager
    def _connect(self):
        target = (
            self.path.resolve().as_uri() + "?mode=ro"
            if self.read_only
            else self.path
        )
        with (
            closing(
                sqlite3.connect(
                    target, uri=self.read_only, timeout=10
                )
            ) as db,
            db,
        ):
            db.row_factory = sqlite3.Row
            yield db

    def busy(self) -> frozenset[str]:
        """Pairs with an unsettled forecast. They are not forecast again."""
        with self._connect() as db:
            return frozenset(
                row[0]
                for row in db.execute(
                    "SELECT symbol FROM forecasts WHERE state='pending'"
                )
            )

    def history(
        self, model: str, horizon_ms: int, cost_bps: float
    ) -> list[sqlite3.Row]:
        """Settled forecasts of the same model and question, oldest first."""
        with self._connect() as db:
            return db.execute(
                """
                SELECT * FROM forecasts WHERE state='settled'
                  AND model=? AND horizon_ms=? AND cost_bps=?
                ORDER BY exit_ms, id
                """,
                (model, horizon_ms, cost_bps),
            ).fetchall()

    @staticmethod
    def _account(db, now_ms: int, start: float) -> Account:
        """Realized paper results only. Open positions carry no mark."""
        day = now_ms // DAY_MS * DAY_MS
        row = db.execute(
            """
            SELECT COALESCE(SUM(usd), 0),
                   COALESCE(SUM(CASE WHEN exit_ms >= ? THEN usd END), 0),
                   COALESCE(SUM(state='pending'), 0)
            FROM (
                SELECT state, exit_ms, CASE WHEN state='settled' THEN
                    notional * CASE WHEN side='short' THEN result_bps
                        ELSE move_bps - cost_bps END / 10000 END AS usd
                FROM forecasts WHERE notional > 0
            )
            """,
            (day,),
        ).fetchone()
        return Account(start + row[0], row[2], row[1])

    def preview(
        self,
        estimate: Estimate,
        *,
        now_ms: int,
        limits: RiskLimits,
        halted: bool,
    ) -> str:
        """What the fixed rules would decide now. Nothing is stored."""
        with self._connect() as db:
            start = db.execute(
                "SELECT start_equity FROM account"
            ).fetchone()
            account = self._account(
                db, now_ms, start[0] if start else limits.start_equity
            )
        return gate(estimate, account, limits, halted=halted)[1]

    def record(
        self,
        candidate: Candidate,
        answer: Answer,
        estimate: Estimate,
        *,
        as_of_ms: int,
        created_ms: int,
        model: str,
        horizon_ms: int,
        cost_bps: float,
        short_cost_bps: float = 0,
        trust: float,
        limits: RiskLimits,
        halted: bool,
        control: Answer | None = None,
        research: dict | None = None,
        review: Review | None = None,
        review_required: bool = False,
    ) -> dict | None:
        """Store one forecast and its paper decision in a single transaction.

        `control` is the same model's answer without web research. It is only
        scored and never influences the decision. A required review can only
        turn a trade into no trade. So does a missing one.
        Return None if the pair already has an unsettled forecast.
        """
        # The first full minute after the answer. Earlier prices are unusable.
        entry_ms = (created_ms // MINUTE_MS + 1) * MINUTE_MS
        base = candidate.features.outlook
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute(
                "SELECT 1 FROM forecasts WHERE symbol=? AND state='pending'",
                (candidate.features.symbol,),
            ).fetchone():
                return None
            db.execute(
                "INSERT INTO account VALUES(1,?) ON CONFLICT DO NOTHING",
                (limits.start_equity,),
            )
            start = db.execute(
                "SELECT start_equity FROM account"
            ).fetchone()[0]
            notional, decision = gate(
                estimate,
                self._account(db, created_ms, start),
                limits,
                halted=halted,
            )
            if review_required and decision == "opened":
                if review is None:
                    notional, decision = 0.0, "review_failed"
                elif review.verdict != "allow":
                    notional, decision = 0.0, "review_veto"
            values = {
                "as_of_ms": as_of_ms,
                "created_ms": created_ms,
                "symbol": candidate.features.symbol,
                "trigger": candidate.trigger,
                "relation": candidate.relation,
                "model": model,
                "horizon_ms": horizon_ms,
                "cost_bps": cost_bps,
                "entry_ms": entry_ms,
                "exit_ms": entry_ms + horizon_ms,
                "p_up": answer.p_up,
                "p_down": answer.p_down,
                "base_up": base.p_up,
                "base_down": base.p_down,
                "trust": trust,
                "cal_up": estimate.p_up,
                "cal_down": estimate.p_down,
                "net_bps": estimate.net_bps,
                "momentum_long": int(
                    candidate.features.return_1h_bps > 0
                ),
                "notional": notional,
                "decision": decision,
                "side": estimate.side,
                # Stopped shorts are priced too, to judge the reviewer.
                "short": json.dumps(
                    {
                        "instrument": estimate.contract.instrument,
                        "cost_bps": short_cost_bps,
                        "stop_pct": limits.stop_pct,
                    }
                )
                if estimate.contract
                and decision in ("opened", "review_veto")
                else None,
                "features": json.dumps(asdict(candidate.features)),
                "answer": answer.model_dump_json(),
                "control": control.model_dump_json()
                if control
                else None,
                "research": json.dumps(research)
                if research
                else None,
                "review": review.model_dump_json()
                if review
                else None,
                "news": json.dumps(
                    [
                        {
                            "source_id": item.source_id,
                            "title": item.title,
                            "published_at": item.published_at.isoformat(),
                            "received_at": item.received_at.isoformat(),
                        }
                        for item in candidate.news
                    ]
                ),
            }
            db.execute(
                f"INSERT INTO forecasts({','.join(values)}) "
                f"VALUES({','.join(':' + key for key in values)})",
                values,
            )
        return values

    def settle(
        self,
        price_at: Callable[[str, int], float | None],
        now_ms: int,
        replay: Callable[[str, int, int, float], ShortResult | None]
        | None = None,
    ) -> list[dict]:
        """Price due forecasts. Entry and exit both come from later candles.

        The spot price scores every forecast. `replay` prices shorts on their
        own contract. Without it or during an outage they stay open.
        """
        with self._connect() as db:
            due = db.execute(
                "SELECT * FROM forecasts WHERE state='pending' AND exit_ms<=? "
                "ORDER BY exit_ms, id",
                (now_ms - MINUTE_MS,),
            ).fetchall()
        results = []
        for row in due:
            # No transaction spans the network requests.
            try:
                entry = price_at(row["symbol"], row["entry_ms"])
                exit_ = price_at(row["symbol"], row["exit_ms"])
            except LookupError:
                entry = exit_ = None
                missing = True
            else:
                missing = now_ms - row["exit_ms"] >= UNPRICED_AFTER_MS
            short = json.loads(row["short"] or "null")
            result = None
            if short and entry is not None and exit_ is not None:
                if replay is None:
                    continue
                try:
                    played = replay(
                        short["instrument"],
                        row["entry_ms"],
                        row["exit_ms"],
                        short["stop_pct"],
                    )
                except MarketError:
                    continue
                except UnknownContract:
                    played, missing = None, True
                if played is None:
                    entry = exit_ = None
                else:
                    short |= asdict(played)
                    result = played.gross_bps - short["cost_bps"]
            if entry is None or exit_ is None:
                if not missing:
                    continue
                state, move = "unpriced", None
            else:
                state = "settled"
                move = (exit_ / entry - 1) * 10_000
                if not short:
                    result = move - row["cost_bps"]
            with self._connect() as db:
                changed = db.execute(
                    "UPDATE forecasts SET state=?,entry_price=?,exit_price=?,"
                    "move_bps=?,short=?,result_bps=? "
                    "WHERE id=? AND state='pending'",
                    (
                        state,
                        entry,
                        exit_,
                        move,
                        json.dumps(short) if short else None,
                        result if short else None,
                        row["id"],
                    ),
                ).rowcount
            if changed:
                results.append(
                    {
                        "symbol": row["symbol"],
                        "state": state,
                        "move_bps": move,
                        "net_usd": row["notional"] * result / 10_000
                        if result is not None
                        else None,
                    }
                )
        return results

    def unscreened(self, source_ids: Sequence[str]) -> set[str]:
        """Articles that the discovery step has not read yet."""
        with self._connect() as db:
            return {
                source_id
                for source_id in source_ids
                if db.execute(
                    "SELECT 1 FROM screened WHERE source_id=?",
                    (source_id,),
                ).fetchone()
                is None
            }

    def mark_screened(self, source_ids: Sequence[str], now_ms: int):
        with self._connect() as db:
            db.executemany(
                "INSERT INTO screened VALUES(?,?) ON CONFLICT DO NOTHING",
                [(source_id, now_ms) for source_id in source_ids],
            )

    def log_cycle(self, as_of_ms: int, status: str, detail: dict):
        with self._connect() as db:
            db.execute(
                "INSERT INTO cycles(as_of_ms,status,detail) VALUES(?,?,?)",
                (as_of_ms, status, json.dumps(detail)),
            )

    def searches_today(self, now_ms: int) -> int:
        """Web searches logged since midnight UTC."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT detail FROM cycles WHERE as_of_ms>=?",
                (now_ms // DAY_MS * DAY_MS,),
            ).fetchall()
        return sum(
            (json.loads(row[0]).get("research") or {}).get(
                "searches", 0
            )
            for row in rows
        )

    def has_benchmark(self, now_ms: int) -> bool:
        with self._connect() as db:
            return (
                db.execute(
                    "SELECT 1 FROM benchmark WHERE day=?",
                    (now_ms // DAY_MS,),
                ).fetchone()
                is not None
            )

    def save_benchmark(
        self,
        now_ms: int,
        btc: float,
        eth: float,
        btc_trend: float,
        eth_trend: float,
    ):
        with self._connect() as db:
            db.execute(
                "INSERT INTO benchmark VALUES(?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                (
                    now_ms // DAY_MS,
                    now_ms,
                    btc,
                    eth,
                    btc_trend,
                    eth_trend,
                ),
            )

    def snapshot(self) -> dict:
        """Everything the report needs, from one consistent read."""
        with self._connect() as db:
            db.execute("BEGIN")
            start = db.execute(
                "SELECT start_equity FROM account"
            ).fetchone()
            return {
                "start_equity": start[0] if start else None,
                "forecasts": db.execute(
                    "SELECT * FROM forecasts ORDER BY exit_ms, id"
                ).fetchall(),
                "cycles": db.execute(
                    "SELECT status, COUNT(*) FROM cycles GROUP BY status ORDER BY status"
                ).fetchall(),
                "benchmark": db.execute(
                    "SELECT * FROM benchmark ORDER BY day"
                ).fetchall(),
            }
