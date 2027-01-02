"""Collect what the page shows. Reads local files, never changes them."""

import json
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from itertools import islice
from pathlib import Path
from urllib.parse import urlsplit

from autohedge.costs import Ledger
from autohedge.forecast.journal import Journal, RiskLimits
from autohedge.forecast.market import DAY_MS, MINUTE_MS
from autohedge.forecast.report import summarize, trade_result
from autohedge.news.store import NewsStore

# The bot works every quarter hour. Allow one slow cycle.
ACTIVE_MS = 25 * MINUTE_MS
MAX_FORECASTS = 200
MAX_NEWS = 30
NEWS_DAYS = 30
MAX_POINTS = 1000


def _web_link(url: object) -> str | None:
    """Only plain web addresses may become links on the page."""
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    return (
        url
        if parts.scheme in ("http", "https") and parts.hostname
        else None
    )


def _net_usd(row: Mapping) -> float | None:
    if row["state"] != "settled":
        return None
    if not row["notional"]:
        return 0.0
    return row["notional"] * trade_result(row) / 1e4


def _forecast(row: Mapping) -> dict:
    answer = json.loads(row["answer"])
    # Older journals lack these columns.
    research = json.loads(row.get("research") or "null")
    control = json.loads(row.get("control") or "null")
    review = json.loads(row.get("review") or "null")
    return {
        key: row[key]
        for key in (
            "id",
            "as_of_ms",
            "exit_ms",
            "symbol",
            "trigger",
            "model",
            "p_up",
            "p_down",
            "base_up",
            "base_down",
            "trust",
            "net_bps",
            "cost_bps",
            "notional",
            "decision",
            "state",
            "entry_price",
            "exit_price",
            "move_bps",
        )
    } | {
        "net_usd": _net_usd(row),
        "event_type": answer["event_type"],
        "novelty": answer["novelty"],
        "priced_in": answer["priced_in"],
        "thesis": answer["thesis"],
        "invalidation": answer["invalidation"],
        "relation": row.get("relation"),
        "side": row.get("side") or "long",
        "short": json.loads(row.get("short") or "null"),
        "news": [item["title"] for item in json.loads(row["news"])],
        "research": {
            "text": research["text"],
            "sources": [
                {"url": link, "title": source.get("title") or link}
                for source in research["sources"]
                if (link := _web_link(source.get("url")))
            ],
        }
        if research
        else None,
        "without_research": {
            "p_up": control["p_up"],
            "p_down": control["p_down"],
        }
        if control
        else None,
        "review": {
            key: review[key]
            for key in ("verdict", "reason", "explanation")
        }
        if review
        else None,
    }


def _equity(rows: list[dict], start: float | None) -> list[dict]:
    """Account value after every closed paper trade."""
    if start is None or not rows:
        return []
    value = start
    points = [
        {"at_ms": min(r["as_of_ms"] for r in rows), "usd": start}
    ]
    for row in rows:
        if row["state"] == "settled" and row["notional"] > 0:
            value += _net_usd(row)
            points.append(
                {
                    "at_ms": row["exit_ms"],
                    "usd": value,
                    "symbol": row["symbol"],
                    "net_usd": _net_usd(row),
                }
            )
    return points[-MAX_POINTS:]


def _last_cycle(journal: Journal, now_ms: int) -> dict:
    with journal._connect() as db:
        row = db.execute(
            "SELECT as_of_ms, status, detail FROM cycles "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        failed = db.execute(
            "SELECT COUNT(*) FROM cycles WHERE as_of_ms>=? "
            "AND status NOT IN ('ok','no_event')",
            (now_ms - DAY_MS,),
        ).fetchone()[0]
    if row is None:
        return {"last": None, "active": False, "failed_24h": 0}
    detail = json.loads(row["detail"])
    return {
        "last": {
            "at_ms": row["as_of_ms"],
            "status": row["status"],
            "reason": detail.get("reason"),
            "measured": detail.get("measured"),
            "candidates": detail.get("candidates"),
            "research": (detail.get("research") or {}).get("status"),
        },
        "active": now_ms - row["as_of_ms"] < ACTIVE_MS,
        "failed_24h": failed,
    }


def _withheld(journal: Journal, now_ms: int) -> list[str]:
    """Titles of news that no model got to read, without repetition."""
    with journal._connect() as db:
        rows = db.execute(
            "SELECT detail FROM cycles WHERE as_of_ms>=? ORDER BY id",
            (now_ms - DAY_MS,),
        ).fetchall()
    titles = {
        title: None
        for row in rows
        for title in json.loads(row[0]).get("withheld_news", ())
    }
    return list(titles)


def _forecasts(path: Path, now_ms: int) -> dict | None:
    if not path.is_file():
        return None
    journal = Journal(path, read_only=True)
    snapshot = journal.snapshot()
    rows = [dict(row) for row in snapshot["forecasts"]]
    newest = sorted(rows, key=lambda r: r["id"], reverse=True)
    return {
        "report": summarize(snapshot),
        "cycle": _last_cycle(journal, now_ms),
        "equity": _equity(rows, snapshot["start_equity"]),
        "total": len(rows),
        "max_open": RiskLimits().max_open,
        "min_net_bps": RiskLimits().min_net_bps,
        "items": [_forecast(r) for r in newest[:MAX_FORECASTS]],
        "withheld_news": _withheld(journal, now_ms),
        "searches_today": journal.searches_today(now_ms),
    }


def _costs(now_ms: int) -> dict | None:
    ledger = Ledger()
    if not ledger.path.is_file():
        return None
    today = (
        datetime.fromtimestamp(now_ms / 1000, timezone.utc)
        .date()
        .isoformat()
    )
    result = {"unknown": 0}
    rows = [r for r in ledger.summary() if r["day"][:7] == today[:7]]
    for name, members in (
        ("today", [r for r in rows if r["day"] == today]),
        ("month", rows),
    ):
        result[name] = float(
            sum(Decimal(r["usd"]) for r in members if r["usd"])
        )
    # Calls without a known price must not look free.
    result["unknown"] = sum(
        r["calls"] for r in rows if r["usd"] is None
    )
    return result


def _news(path: Path, now_ms: int) -> list[dict] | None:
    if not path.is_file():
        return None
    now = datetime.fromtimestamp(now_ms / 1000, timezone.utc)
    # Newest publications first. A feed that delivers its whole archive at
    # once would otherwise crowd out the others.
    items = NewsStore(path, read_only=True).between(
        now - timedelta(days=NEWS_DAYS), now
    )
    return [
        {
            "feed": item.feed,
            "title": item.title,
            "link": _web_link(item.link),
            "at_ms": int(item.published_at.timestamp() * 1000),
        }
        for item in islice(items, MAX_NEWS)
    ]


def collect(journal: Path, news: Path, now_ms: int) -> dict:
    """One damaged or busy file never hides the others."""
    state = {
        "now_ms": now_ms,
        "halted": journal.with_name("STOP").exists(),
        "errors": [],
    }
    for name, read in (
        ("forecasts", lambda: _forecasts(journal, now_ms)),
        ("costs", lambda: _costs(now_ms)),
        ("news", lambda: _news(news, now_ms)),
    ):
        try:
            state[name] = read()
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            state[name] = None
            state["errors"].append(
                {"part": name, "reason": type(exc).__name__}
            )
    return state
