"""Append-only first sightings for time-correct research and replay."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path

from autohedge.news.feeds import NewsItem


def _utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        raise ValueError("A timezone is required")
    return dt.astimezone(timezone.utc).isoformat(
        timespec="microseconds"
    )


def _item(row: sqlite3.Row) -> NewsItem:
    values = dict(row)
    for key in ("published_at", "received_at"):
        values[key] = datetime.fromisoformat(values[key])
    return NewsItem(**values)


class NewsStore:
    def __init__(self, path: Path, *, read_only: bool = False):
        self.path = path
        self.read_only = read_only
        if read_only:
            return
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS news (
                    source_id TEXT PRIMARY KEY, feed TEXT NOT NULL, guid TEXT,
                    link TEXT, title TEXT NOT NULL, summary TEXT NOT NULL,
                    published_at TEXT NOT NULL, received_at TEXT NOT NULL,
                    UNIQUE(feed, guid)
                );
                CREATE INDEX IF NOT EXISTS news_receipt
                    ON news(received_at, published_at, source_id);
                CREATE TABLE IF NOT EXISTS validators (
                    feed TEXT PRIMARY KEY, etag TEXT, modified TEXT
                );
            """)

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

    def headers(self, feed: str) -> dict[str, str]:
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM validators WHERE feed=?", (feed,)
            ).fetchone()
        if row is None:
            return {}
        return {
            key: value
            for key, value in (
                ("If-None-Match", row["etag"]),
                ("If-Modified-Since", row["modified"]),
            )
            if value
        }

    def save(
        self,
        feed: str,
        items: list[NewsItem],
        etag: str | None,
        modified: str | None,
    ) -> int:
        """Commit validators only in the same transaction as their items."""
        with self._connect() as db:
            cursor = db.executemany(
                "INSERT INTO news VALUES(?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING",
                [
                    (
                        item.source_id,
                        item.feed,
                        item.guid,
                        item.link,
                        item.title,
                        item.summary,
                        _utc(item.published_at),
                        _utc(item.received_at),
                    )
                    for item in items
                ],
            )
            db.execute(
                "INSERT OR REPLACE INTO validators VALUES(?,?,?)",
                (feed, etag, modified),
            )
            return cursor.rowcount

    def recent(
        self, limit: int = 20, *, as_of: datetime | None = None
    ) -> list[NewsItem]:
        if limit < 1:
            raise ValueError("Expected a positive limit")
        cutoff = _utc(as_of or datetime.now(timezone.utc))
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT * FROM news WHERE received_at <= ? AND published_at <= ?
                ORDER BY received_at DESC, published_at DESC, source_id DESC LIMIT ?
            """,
                (cutoff, cutoff, limit),
            )
            return [_item(row) for row in rows]

    def between(
        self, start: datetime, end: datetime
    ) -> Iterator[NewsItem]:
        """Yield items published and first received in an inclusive UTC interval."""
        lower, upper = _utc(start), _utc(end)
        if lower > upper:
            raise ValueError("Invalid news interval")
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT * FROM news
                WHERE received_at BETWEEN ? AND ?
                  AND published_at BETWEEN ? AND received_at
                ORDER BY published_at DESC, received_at DESC, source_id DESC
                """,
                (lower, upper, lower),
            )
            for row in rows:
                yield _item(row)
