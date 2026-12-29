"""One independent, bounded HTTP request per selected feed and polling cycle."""

import argparse
import json
import math
import os
import sqlite3
import time
from dataclasses import asdict
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

from autohedge.news.feeds import ANNOUNCEMENTS, FEEDS, parse_feed
from autohedge.news.store import NewsStore

MAX_BYTES = 2 * 1024 * 1024
DEFAULT_FEEDS = ("coindesk", "fed", "ethereum")
USER_AGENT = (
    "AutoHedge/0.1.5 (+https://github.com/grujoc19/AutoHedge)"
)


def _retry_delay(value: str) -> int:
    if value.isdecimal() and len(value) <= 9:
        return int(value)
    try:
        until = parsedate_to_datetime(value)
        if until.tzinfo is not None:
            return max(
                0,
                math.ceil(
                    (
                        until - datetime.now(timezone.utc)
                    ).total_seconds()
                ),
            )
    except (ValueError, OverflowError):
        return 300
    return 300


def collect(
    feed: str, store: NewsStore, client: httpx.Client
) -> dict:
    headers = store.headers(feed)
    headers["User-Agent"] = USER_AGENT
    headers["Accept-Encoding"] = "identity"
    if feed in ANNOUNCEMENTS:
        headers["Accept-Language"] = "en-US"
    if feed == "sec":
        contact = os.getenv("AUTOHEDGE_SEC_USER_AGENT", "").strip()
        if "@" not in contact:
            return {
                "status": "error",
                "reason": "Set AUTOHEDGE_SEC_USER_AGENT with contact email",
            }
        headers["User-Agent"] = contact

    with client.stream(
        "GET", FEEDS[feed], headers=headers, follow_redirects=False
    ) as response:
        if response.status_code == 304:
            return {"status": "unchanged", "inserted": 0}
        if response.status_code in (429, 503):
            return {
                "status": "error",
                "reason": f"HTTP {response.status_code}",
                "retry_after": _retry_delay(
                    response.headers.get("retry-after", "")
                ),
            }
        if response.status_code != 200:
            return {
                "status": "error",
                "reason": f"HTTP {response.status_code}",
            }
        if (
            response.headers.get(
                "content-encoding", "identity"
            ).lower()
            != "identity"
        ):
            return {
                "status": "error",
                "reason": "Unexpected content encoding",
            }
        body = bytearray()
        for chunk in response.iter_bytes(chunk_size=65536):
            if len(body) + len(chunk) > MAX_BYTES:
                return {
                    "status": "error",
                    "reason": "Feed exceeds size limit",
                }
            body.extend(chunk)
        received = datetime.now(timezone.utc)

    items, skipped = parse_feed(feed, bytes(body), received)
    if not items:
        return {
            "status": "error",
            "reason": "No usable entries",
            "skipped": skipped,
        }
    # Revisit partially usable snapshots in case of future-dated entries.
    inserted = store.save(
        feed,
        items,
        None if skipped else response.headers.get("etag"),
        None if skipped else response.headers.get("last-modified"),
    )
    return {
        "status": "ok",
        "inserted": inserted,
        "duplicates": len(items) - inserted,
        "skipped": skipped,
        "latest_publication": max(
            i.published_at for i in items
        ).isoformat(),
    }


def poll(
    feeds: list[str], store: NewsStore, client: httpx.Client
) -> list[dict]:
    reports = []
    for feed in feeds:
        try:
            report = collect(feed, store, client)
        except (httpx.HTTPError, ValueError, sqlite3.Error) as exc:
            # URLs, response bodies and request headers may contain sensitive data.
            report = {"status": "error", "reason": type(exc).__name__}
        reports.append(
            {
                "feed": feed,
                "checked_at": datetime.now(timezone.utc).isoformat(),
                **report,
            }
        )
    return reports


def main(args: list[str]) -> int:
    from autohedge.env_loader import load_env

    load_env()
    parser = argparse.ArgumentParser(
        prog="autohedge news",
        description="Collect public news into SQLite once, or poll continuously.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=os.getenv(
            "AUTOHEDGE_NEWS_DB", ".autohedge/news.sqlite3"
        ),
    )
    parser.add_argument(
        "--feed",
        action="append",
        choices=FEEDS,
        help="Repeat to select feeds. Defaults to CoinDesk, Fed and Ethereum.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--watch",
        type=int,
        metavar="SECONDS",
        help="Wait at least 60 seconds between cycles.",
    )
    mode.add_argument(
        "--latest",
        type=int,
        metavar="N",
        help="Print stored entries without network access.",
    )
    options = parser.parse_args(args)
    if options.watch is not None and options.watch < 60:
        parser.error("--watch must be at least 60 seconds")
    if options.latest is not None and (
        options.latest < 1 or options.feed
    ):
        parser.error(
            "--latest requires a positive count and cannot be combined with --feed"
        )
    feeds = list(dict.fromkeys(options.feed or DEFAULT_FEEDS))
    try:
        store = NewsStore(options.db.expanduser())
        if options.latest:
            for item in store.recent(options.latest):
                print(
                    json.dumps(
                        asdict(item), default=datetime.isoformat
                    )
                )
            return 0
        with httpx.Client(timeout=15) as client:
            resume = {}
            while True:
                ready = [
                    f
                    for f in feeds
                    if time.monotonic() >= resume.get(f, 0)
                ]
                reports = poll(ready, store, client)
                for report in reports:
                    if "retry_after" in report:
                        resume[report["feed"]] = (
                            time.monotonic() + report["retry_after"]
                        )
                    print(json.dumps(report), flush=True)
                if options.watch is None:
                    return int(
                        any(r["status"] == "error" for r in reports)
                    )
                time.sleep(options.watch)
    except KeyboardInterrupt:
        return 130
    except (OSError, sqlite3.Error) as exc:
        parser.error(
            f"Cannot access news database ({type(exc).__name__})"
        )
