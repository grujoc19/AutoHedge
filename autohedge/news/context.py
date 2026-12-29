"""Read-only, point-in-time news context for local anomaly reports."""

import argparse
import io
import json
import os
import re
import sqlite3
from contextlib import closing, nullcontext, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

from autohedge.news.classification import MAX_ITEMS, classify_matches
from autohedge.news.store import NewsStore

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _bounds(report: dict, minutes: int) -> tuple[datetime, datetime]:
    if report["rule"] == "binance_spot_flow_v1":
        end_ms = report["end_exclusive_ms"]
        exclusive = True
    elif report["rule"] == "dex_liquidity_drop_v1":
        end_ms = report["received_ms"][0]
        exclusive = False
    else:
        raise ValueError("Unsupported alert rule")
    if not 0 <= end_ms <= report["as_of_ms"]:
        raise ValueError("Invalid alert time")
    end = EPOCH + timedelta(milliseconds=end_ms)
    start = end - timedelta(minutes=minutes)
    if exclusive:
        end -= timedelta(microseconds=1)
    return start, end


def _validate(minutes: int, terms: tuple[str, ...]):
    if type(minutes) is not int or not 1 <= minutes <= 1440:
        raise ValueError("Expected 1 to 1440 minutes")
    if (
        isinstance(terms, str)
        or len(terms) > 10
        or any(
            not isinstance(t, str) or not t.strip() or len(t) > 80
            for t in terms
        )
    ):
        raise ValueError(
            "Expected up to 10 nonblank terms of at most 80 characters"
        )


def news_context(
    report: dict,
    path: Path | None = None,
    *,
    minutes: int = 60,
    terms: tuple[str, ...] = (),
    classify: bool = False,
) -> dict:
    """Find local matches. Only explicit opt-in permits a model request."""
    if type(classify) is not bool:
        raise TypeError("Expected boolean classification opt-in")
    if report["status"] != "alert":
        return {"status": "skipped"}
    _validate(minutes, terms)
    if path is None:
        from autohedge.env_loader import load_env

        load_env()
        path = Path(
            os.getenv("AUTOHEDGE_NEWS_DB", ".autohedge/news.sqlite3")
        )
    start, end = _bounds(report, minutes)
    patterns = {
        term.strip(): re.compile(
            r"(?<!\w)" + re.escape(term.strip()) + r"(?!\w)",
            re.IGNORECASE,
        )
        for term in terms
    }
    context = {
        "start_inclusive": start.isoformat(),
        "cutoff_inclusive": end.isoformat(),
        "terms": list(patterns),
    }
    items = []
    articles = []
    truncated = False
    store = NewsStore(path.expanduser(), read_only=True)
    with closing(store.between(start, end)) as rows:
        for item in rows:
            matches = [
                term
                for term, pattern in patterns.items()
                if pattern.search(item.title)
                or pattern.search(item.summary)
            ]
            if patterns and not matches:
                continue
            if len(items) == MAX_ITEMS:
                truncated = True
                break
            articles.append(item)
            items.append(
                {
                    "source_id": item.source_id,
                    "feed": item.feed,
                    "title": item.title,
                    "link": item.link,
                    "published_at": item.published_at.isoformat(),
                    "received_at": item.received_at.isoformat(),
                    "matched_terms": matches,
                }
            )
    if classify:
        context["classification"] = classify_matches(
            report, articles, end
        )
    return {
        **context,
        "status": "matched" if items else "empty",
        "items": items,
        "truncated": truncated,
    }


def add_news_options(parser: argparse.ArgumentParser):
    group = parser.add_argument_group("Local alert context")
    group.add_argument(
        "--with-news",
        action="store_true",
        help="Attach up to five local news items to alerts.",
    )
    group.add_argument(
        "--classify-news",
        action="store_true",
        help="Include local news and send matches to the configured sentiment model. May incur charges.",
    )
    group.add_argument(
        "--news-db",
        type=Path,
        help="Override the local news database.",
    )
    group.add_argument(
        "--news-minutes",
        type=int,
        help="Look back 1–1440 minutes (default 60).",
    )
    group.add_argument(
        "--news-term",
        action="append",
        help="Match a literal word or phrase in title or summary. Repeat for alternatives.",
    )


def validate_news_options(
    parser: argparse.ArgumentParser,
    options: argparse.Namespace,
    *,
    checking: bool,
):
    if options.classify_news:
        options.with_news = True
    if options.with_news and not checking:
        parser.error("News context requires an anomaly check")
    if not options.with_news and (
        options.news_db
        or options.news_minutes is not None
        or options.news_term
    ):
        parser.error("News options require --with-news")
    if options.news_minutes is None:
        options.news_minutes = 60
    options.news_term = tuple(options.news_term or ())
    try:
        _validate(options.news_minutes, options.news_term)
    except ValueError as exc:
        parser.error(str(exc))


def emit_report(report: dict, options: argparse.Namespace) -> int:
    """Preserve the market report even if the optional news database fails."""
    failed = report["status"] == "unavailable"
    if options.with_news:
        try:
            # Some SDK errors print diagnostics to stdout. Keep the CLI
            # machine-readable without redirecting library callers' output.
            with (
                redirect_stdout(io.StringIO())
                if options.classify_news
                else nullcontext()
            ):
                context = news_context(
                    report,
                    options.news_db,
                    minutes=options.news_minutes,
                    terms=options.news_term,
                    classify=options.classify_news,
                )
            if "classification" in context:
                failed = context["classification"]["status"] not in (
                    "ok",
                    "skipped",
                )
        except (
            OSError,
            sqlite3.Error,
            ValueError,
            OverflowError,
            RuntimeError,
        ) as exc:
            context = {
                "status": "unavailable",
                "reason": type(exc).__name__,
            }
            failed = True
        report = {**report, "news_context": context}
    print(json.dumps(report))
    return int(failed)
