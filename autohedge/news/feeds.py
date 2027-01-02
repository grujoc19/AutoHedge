"""Parse RSS 2.0, Atom, OKX and Bluesky snapshots without following links or loading entities."""

import json
import re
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
    "okx-listings": "https://www.okx.com/api/v5/support/announcements?annType=announcements-new-listings",
    "okx-delistings": "https://www.okx.com/api/v5/support/announcements?annType=announcements-delistings",
}
# Official exchange announcements. Their titles name assets by ticker.
ANNOUNCEMENTS = {
    "okx-listings": "Official OKX announcement, category new listings.",
    "okx-delistings": "Official OKX announcement, category delistings.",
}


@dataclass(frozen=True)
class Account:
    """A Bluesky account pinned to its permanent ID and its own domain.

    A project account may only be evidence for its own asset. A reporter has
    no asset.
    """

    did: str
    domain: str
    ticker: str | None


# Accounts that prove control of the project's domain and still post.
# Checked on 2027-01-01. Most projects have no such account.
SOCIAL = {
    f"bluesky:{account.domain}": account
    for account in (
        Account(
            "did:plc:ykq3ambyotj7zesa7wfe6kcu", "filecoin.io", "FIL"
        ),
        Account("did:plc:2wqb5jjkxli4rcswpyb624xj", "fil.org", "FIL"),
        Account(
            "did:plc:z7q7hx2lk3s2hpzjcpxfkre4", "zfnd.org", "ZEC"
        ),
        Account(
            "did:plc:bfcrw3qxmwh2bmsu4n42ukdv", "tezos.com", "XTZ"
        ),
        # Independent reports about hacks and fraud.
        Account(
            "did:plc:ugyl6syayvsrvu5w4uxtlkz4",
            "web3isgoinggreat.com",
            None,
        ),
    )
}
FEEDS |= {
    feed: "https://public.api.bsky.app/xrpc/app.bsky.feed.getAuthorFeed"
    f"?actor={account.did}&filter=posts_no_replies&limit=30"
    for feed, account in SOCIAL.items()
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


def _source_id(
    feed: str,
    link: str | None,
    guid: str | None,
    title: str,
    published: datetime,
) -> str:
    # The same canonical URL can appear in more than one feed.
    fallback = guid or f"{published.isoformat()}:{title}"
    identity = link or f"{feed}:{fallback}"
    return "news:" + sha256(identity.encode()).hexdigest()


def _parse_okx(
    feed: str, data: bytes, received_at: datetime
) -> tuple[list[NewsItem], int]:
    try:
        body = json.loads(data)
        if body["code"] != "0":
            raise ValueError("Unsuccessful response")
        entries = [
            x for page in body["data"] for x in page["details"]
        ]
    except (
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
    ) as exc:
        raise ValueError("Invalid announcements") from exc
    items = []
    skipped = 0
    for entry in entries:
        try:
            title = _plain(entry["title"])
            # The actual first publication, not the displayed time.
            published = datetime.fromtimestamp(
                int(entry["pTime"]) / 1000, timezone.utc
            )
            if not title or published > received_at:
                raise ValueError(
                    "Missing title or future publication"
                )
            url = urlsplit(entry["url"])
            link = (
                f"https://www.okx.com{url.path}"
                if url.scheme == "https"
                and url.netloc == "www.okx.com"
                else None
            )
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OverflowError,
            OSError,
        ):
            skipped += 1
            continue
        items.append(
            NewsItem(
                _source_id(feed, link, None, title, published),
                feed,
                None,
                link,
                title,
                ANNOUNCEMENTS[feed],
                published,
                received_at,
            )
        )
    return items, skipped


def _parse_bluesky(
    feed: str, data: bytes, received_at: datetime
) -> tuple[list[NewsItem], int]:
    """The account's own words only, without reposts, replies or quotes."""
    account = SOCIAL[feed]
    try:
        entries = json.loads(data)["feed"]
        if not isinstance(entries, list):
            raise TypeError("Expected a list")
    except (
        ValueError,
        KeyError,
        TypeError,
        RecursionError,
    ) as exc:
        raise ValueError("Invalid posts") from exc
    items = []
    skipped = 0
    for entry in entries:
        try:
            if "reason" in entry or "reply" in entry:
                continue
            post, author = entry["post"], entry["post"]["author"]
            # Bluesky reports another handle once the domain no longer
            # confirms the account.
            if (
                author["did"] != account.did
                or author["handle"] != account.domain
            ):
                raise ValueError("Unexpected author")
            if post.get("labels") or author.get("labels"):
                raise ValueError("Moderated")
            key = re.fullmatch(
                rf"at://{re.escape(account.did)}/app\.bsky\.feed\.post/"
                r"([A-Za-z0-9._~-]{1,64})",
                post["uri"],
            )
            title = " ".join(post["record"]["text"].split())
            # The author chooses the first time. It can only make a post older.
            published = min(
                _publication(post["record"]["createdAt"]),
                _publication(post["indexedAt"]),
            )
            if not key or not title or published > received_at:
                raise ValueError("Unusable post")
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OverflowError,
        ):
            skipped += 1
            continue
        link = f"https://bsky.app/profile/{account.did}/post/{key[1]}"
        items.append(
            NewsItem(
                _source_id(feed, link, None, title, published),
                feed,
                post["uri"],
                link,
                title,
                f"Bluesky post by the verified owner of {account.domain}.",
                published,
                received_at,
            )
        )
    return items, skipped


def parse_feed(
    feed: str, data: bytes, received_at: datetime
) -> tuple[list[NewsItem], int]:
    """Return usable entries and the number rejected in this snapshot."""
    if received_at.tzinfo is None:
        raise ValueError("Missing receipt timezone")
    received_at = received_at.astimezone(timezone.utc)
    if feed in ANNOUNCEMENTS:
        return _parse_okx(feed, data, received_at)
    if feed in SOCIAL:
        return _parse_bluesky(feed, data, received_at)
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
        items.append(
            NewsItem(
                _source_id(feed, link, guid, title, published),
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
