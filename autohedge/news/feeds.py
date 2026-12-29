"""Parse RSS 2.0 and Atom snapshots without following links or loading entities."""

from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from html.parser import HTMLParser
from urllib.parse import (
    parse_qsl,
    urlencode,
    urljoin,
    urlsplit,
    urlunsplit,
)
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from autohedge.analysis import Source

FEEDS = {
    "coindesk": "https://www.coindesk.com/arc/outboundfeeds/rss/",
    "blockbeats": "https://api.theblockbeats.news/v1/open-api/home-xml?lang=en",
    "fed": "https://www.federalreserve.gov/feeds/press_all.xml",
    "ethereum": "https://blog.ethereum.org/en/feed.xml",
    "sec": "https://www.sec.gov/newsroom/press-releases.rss",
}


@dataclass(frozen=True)
class NewsItem:
    source_id: str
    feed: str
    guid: str | None
    link: str | None
    title: str
    summary: str
    published_at: datetime
    received_at: datetime

    def as_source(self) -> Source:
        return Source(
            source_id=self.source_id,
            text=f"{self.feed}: {self.title}\n{self.summary}".strip(),
            observed_at=self.published_at,
            received_at=self.received_at,
        )


class _PlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []

    def handle_data(self, data):
        self.parts.append(data)


def _plain(raw: str) -> str:
    parser = _PlainText()
    parser.feed(raw)
    parser.close()
    return " ".join(" ".join(parser.parts).split())


def _text(entry: Element, *tags: str) -> str:
    for tag in tags:
        child = entry.find("{*}" + tag)
        if child is not None:
            value = " ".join(child.itertext()).strip()
            if value:
                return value
    return ""


def _publication(value: str) -> datetime:
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        dt = parsedate_to_datetime(value)
    if dt.tzinfo is None:
        raise ValueError("Missing publication timezone")
    return dt.astimezone(timezone.utc)


def _link(entry: Element, base: str) -> str | None:
    for node in entry.findall("{*}link"):
        if node.get("rel", "alternate") != "alternate":
            continue
        raw = (node.get("href") or node.text or "").strip()
        if not raw:
            continue
        url = urlsplit(urljoin(base, raw))
        if (
            url.scheme not in ("http", "https")
            or not url.hostname
            or url.username is not None
        ):
            continue
        query = urlencode(
            [
                (k, v)
                for k, v in parse_qsl(
                    url.query,
                    keep_blank_values=True,
                    max_num_fields=100,
                )
                if not k.lower().startswith("utm_")
                and k.lower() not in ("fbclid", "gclid")
            ]
        )
        return urlunsplit(
            (
                url.scheme,
                url.netloc.lower(),
                url.path or "/",
                query,
                "",
            )
        )
    return None


def parse_feed(
    feed: str, data: bytes, received_at: datetime
) -> tuple[list[NewsItem], int]:
    """Return usable entries and the number rejected in this snapshot."""
    if received_at.tzinfo is None:
        raise ValueError("Missing receipt timezone")
    received_at = received_at.astimezone(timezone.utc)
    try:
        root = ElementTree.fromstring(data, forbid_dtd=True)
    except (DefusedXmlException, ParseError, LookupError) as exc:
        raise ValueError("Invalid feed XML") from exc
    kind = root.tag.split("}")[-1]
    if kind == "rss" and root.find("{*}channel") is not None:
        entries = root.findall("{*}channel/{*}item")
    elif kind == "feed":
        entries = root.findall("{*}entry")
    else:
        raise ValueError("Unsupported feed format")

    items = []
    skipped = 0
    for entry in entries:
        try:
            title = _plain(_text(entry, "title"))
            published = _publication(
                _text(entry, "pubDate", "published", "date")
            )
            if not title or published > received_at:
                raise ValueError(
                    "Missing title or future publication"
                )
            link = _link(entry, FEEDS[feed])
            guid = _text(entry, "guid", "id") or None
            summary = _plain(
                _text(
                    entry,
                    "description",
                    "summary",
                    "content",
                    "encoded",
                )
            )
        except (ValueError, OverflowError, AssertionError):
            skipped += 1
            continue
        # The same canonical URL can appear in more than one feed.
        fallback = guid or f"{published.isoformat()}:{title}"
        identity = link or f"{feed}:{fallback}"
        source_id = "news:" + sha256(identity.encode()).hexdigest()
        items.append(
            NewsItem(
                source_id,
                feed,
                guid,
                link,
                title,
                summary,
                published,
                received_at,
            )
        )
    return items, skipped
