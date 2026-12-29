"""Offline collection with real XML parsing, HTTPX transport and SQLite."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

from autohedge.news import NewsStore
from autohedge.news.collector import main, poll
from autohedge.news.feeds import FEEDS, parse_feed

NOW = datetime(2025, 1, 2, 12, tzinfo=timezone.utc)
RSS = b"""<rss version="2.0"><channel>
<item><title>Asset A &amp; B</title><guid>article-1</guid>
<link>https://EXAMPLE.org/post?utm_source=a&amp;id=4#top</link>
<pubDate>Wed, 01 Jan 2025 13:15:00 +0100</pubDate>
<description><![CDATA[<p>New &amp; updated</p>]]></description></item>
</channel></rss>"""
ATOM = b"""<feed xmlns="http://www.w3.org/2005/Atom"><entry>
<title>Atom story</title><id>article-1</id>
<link rel="self" href="https://example.org/feed"/>
<link rel="alternate" href="/post"/>
<published>2025-01-01T10:00:00Z</published>
<updated>2025-01-02T11:00:00Z</updated>
<summary>Details</summary></entry></feed>"""


class ParserTests(unittest.TestCase):
    def test_rss_normalization_and_research_source(self):
        items, skipped = parse_feed("fed", RSS, NOW)
        self.assertEqual(skipped, 0)
        (item,) = items
        self.assertEqual(item.link, "https://example.org/post?id=4")
        self.assertEqual(item.summary, "New & updated")
        source = item.as_source()
        self.assertIn("Asset A & B", source.text)
        self.assertEqual(
            source.observed_at,
            datetime(2025, 1, 1, 12, 15, tzinfo=timezone.utc),
        )
        self.assertEqual(source.received_at, NOW)
        self.assertEqual(source.source_id, item.source_id)

    def test_atom_namespace_and_publication_not_update(self):
        items, skipped = parse_feed("ethereum", ATOM, NOW)
        self.assertEqual(skipped, 0)
        self.assertEqual(
            items[0].link, "https://blog.ethereum.org/post"
        )
        self.assertEqual(
            items[0].published_at,
            datetime(2025, 1, 1, 10, tzinfo=timezone.utc),
        )

    def test_okx_announcements(self):
        def snapshot(*details, code="0"):
            data = [{"details": list(details), "totalPage": "1"}]
            return json.dumps({"code": code, "data": data}).encode()

        # Shape taken from a live response.
        entry = {
            "annType": "announcements-delistings",
            "title": "OKX to delist ACE spot trading pairs ",
            "url": "https://www.okx.com/en-us/help/okx-to-delist-ace",
            "pTime": "1735732800000",
            "businessPTime": "1735818400000",
        }
        feed = "okx-delistings"
        future = entry | {"pTime": "1935732800000"}
        foreign = entry | {"url": "https://example.org/x"}
        broken = [
            entry | {"pTime": "x"},
            entry | {"title": None},
            entry | {"url": 5},
            {},
            "text",
        ]
        items, skipped = parse_feed(
            feed, snapshot(entry, foreign, future, *broken), NOW
        )
        self.assertEqual((len(items), skipped), (2, 6))
        self.assertEqual(
            items[0].title, "OKX to delist ACE spot trading pairs"
        )
        self.assertEqual(items[0].link, entry["url"])
        self.assertIsNone(items[1].link)
        self.assertEqual(
            items[0].published_at,
            datetime(2025, 1, 1, 12, tzinfo=timezone.utc),
        )
        self.assertIn("delistings", items[0].summary)
        for body in (
            snapshot(entry, code="50011"),
            b"<html>",
            b"[]",
            b'{"code":"0","data":[{}]}',
            b"[" * 100_000,
        ):
            with (
                self.subTest(body=body[:40]),
                self.assertRaises(ValueError),
            ):
                parse_feed(feed, body, NOW)

    def test_unsafe_or_malformed_xml_rejected(self):
        for xml in (
            b'<!DOCTYPE rss [<!ENTITY x "x">]><rss><channel>&x;</channel></rss>',
            b"<html>not a feed</html>",
            b"<rss>",
        ):
            with self.subTest(xml=xml), self.assertRaises(ValueError):
                parse_feed("coindesk", xml, NOW)

    def test_skip_future_naive_and_missing_publications(self):
        invalid = b"""
        <item><title>A</title><pubDate>2025-01-03T00:00:00Z</pubDate></item>
        <item><title>B</title><pubDate>2025-01-01T00:00:00</pubDate></item>
        <item><title>C</title></item>"""
        items, skipped = parse_feed(
            "fed",
            RSS.replace(b"<channel>", b"<channel>" + invalid),
            NOW,
        )
        self.assertEqual((len(items), skipped), (1, 3))


class CollectorTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "news.sqlite3"
        self.store = NewsStore(self.db)

    def test_repeated_fetch_restart_and_replay_cutoff(self):
        items, _ = parse_feed("fed", RSS, NOW)
        self.assertEqual(self.store.save("fed", items, None, None), 1)
        later = NOW + timedelta(hours=1)
        corrected = RSS.replace(
            b"New &amp; updated", b"Revised"
        ).replace(b"/post?", b"/new?")
        duplicates, _ = parse_feed("fed", corrected, later)
        reopened = NewsStore(self.db)
        self.assertEqual(
            reopened.save("fed", duplicates, None, None), 0
        )
        self.assertEqual(reopened.recent(as_of=NOW), items)
        self.assertEqual(
            reopened.recent(as_of=NOW - timedelta(seconds=1)), []
        )
        self.assertEqual(reopened.recent(as_of=later), items)
        with self.assertRaises(ValueError):
            reopened.recent(as_of=datetime(2025, 1, 1))

    def test_duplicate_links_across_feeds_and_guid_scope(self):
        same = RSS.replace(b"utm_source=a", b"fbclid=b")
        responses = [RSS, same, ATOM]

        def respond(request):
            return httpx.Response(200, content=responses.pop(0))

        with httpx.Client(
            transport=httpx.MockTransport(respond)
        ) as client:
            reports = poll(
                ["fed", "blockbeats", "ethereum"], self.store, client
            )
        self.assertEqual([r["inserted"] for r in reports], [1, 0, 1])
        self.assertEqual(reports[1]["duplicates"], 1)
        self.assertEqual(len(self.store.recent()), 2)

    def test_conditional_fetch_and_recovery(self):
        seen = []

        def respond(request):
            seen.append(request)
            if len(seen) == 1:
                return httpx.Response(
                    200,
                    content=RSS,
                    headers={
                        "etag": '"v1"',
                        "last-modified": "Wed, 01 Jan 2025 12:15:00 GMT",
                    },
                )
            if len(seen) == 2:
                return httpx.Response(
                    200, content=b"broken", headers={"etag": '"v2"'}
                )
            return httpx.Response(304)

        with httpx.Client(
            transport=httpx.MockTransport(respond)
        ) as client:
            statuses = [
                poll(["fed"], NewsStore(self.db), client)[0]["status"]
                for _ in range(3)
            ]
        self.assertEqual(statuses, ["ok", "error", "unchanged"])
        self.assertEqual(seen[-1].headers["if-none-match"], '"v1"')
        self.assertIn("if-modified-since", seen[-1].headers)
        self.assertEqual(len(self.store.recent()), 1)

    def test_failed_or_oversized_source_does_not_block_others(self):
        def respond(request):
            if request.url.host == "www.coindesk.com":
                raise httpx.ReadTimeout("private message")
            if request.url.host == "www.federalreserve.gov":
                return httpx.Response(429)
            if request.url.host == "api.theblockbeats.news":
                return httpx.Response(200, content=b"x" * 1025)
            return httpx.Response(200, content=ATOM)

        with (
            patch("autohedge.news.collector.MAX_BYTES", 1024),
            httpx.Client(
                transport=httpx.MockTransport(respond)
            ) as client,
        ):
            result = poll(
                ["coindesk", "fed", "blockbeats", "ethereum"],
                self.store,
                client,
            )
        self.assertEqual(
            [r["status"] for r in result], ["error"] * 3 + ["ok"]
        )
        self.assertNotIn("private message", str(result))
        self.assertEqual(self.store.recent()[0].feed, "ethereum")

    def test_sec_contact_is_scoped_to_sec(self):
        seen = {}

        def respond(request):
            seen[str(request.url)] = request.headers["user-agent"]
            return httpx.Response(200, content=RSS)

        with (
            patch.dict(os.environ, {"AUTOHEDGE_SEC_USER_AGENT": ""}),
            httpx.Client(
                transport=httpx.MockTransport(respond)
            ) as client,
        ):
            self.assertEqual(
                poll(["sec"], self.store, client)[0]["status"],
                "error",
            )
            self.assertFalse(seen)
            contact = "AutoHedge contact@example.org"
            os.environ["AUTOHEDGE_SEC_USER_AGENT"] = contact
            poll(["sec", "fed"], self.store, client)
        self.assertEqual(seen[FEEDS["sec"]], contact)
        self.assertNotIn("contact@", seen[FEEDS["fed"]])

    def test_okx_is_asked_for_english_titles(self):
        seen = {}

        def respond(request):
            seen[request.url.host] = request.headers.get(
                "accept-language"
            )
            return httpx.Response(200, content=RSS)

        with httpx.Client(
            transport=httpx.MockTransport(respond)
        ) as client:
            result = poll(["okx-listings", "fed"], self.store, client)
        self.assertEqual(
            [r["status"] for r in result], ["error", "ok"]
        )
        self.assertEqual(seen["www.okx.com"], "en-US")
        self.assertIsNone(seen["www.federalreserve.gov"])

    def test_default_feeds_and_blockbeats_opt_in(self):
        for args, feeds in (
            ([], ["coindesk", "fed", "ethereum"]),
            (["--feed", "blockbeats"], ["blockbeats"]),
        ):
            with (
                self.subTest(args=args),
                patch(
                    "autohedge.news.collector.poll", return_value=[]
                ) as poll_once,
            ):
                self.assertEqual(
                    main(["--db", str(self.db), *args]), 0
                )
                self.assertEqual(poll_once.call_args.args[0], feeds)

    def test_watch_defers_rate_limited_feed_only(self):
        requests = []

        def respond(request):
            requests.append(str(request.url))
            if str(request.url) == FEEDS["fed"]:
                return httpx.Response(
                    429, headers={"Retry-After": "120"}
                )
            return httpx.Response(200, content=RSS)

        client = httpx.Client(transport=httpx.MockTransport(respond))
        with (
            patch(
                "autohedge.news.collector.httpx.Client",
                return_value=client,
            ),
            patch(
                "time.sleep", side_effect=[None, KeyboardInterrupt]
            ),
            redirect_stdout(io.StringIO()),
        ):
            status = main(
                [
                    "--db",
                    str(self.db),
                    "--feed",
                    "fed",
                    "--feed",
                    "coindesk",
                    "--watch",
                    "60",
                ]
            )
        self.assertEqual(status, 130)
        self.assertEqual(
            requests,
            [FEEDS["fed"], FEEDS["coindesk"], FEEDS["coindesk"]],
        )

    def test_store_to_cited_assessment_without_model_service(self):
        from autohedge import AutoHedge

        items, _ = parse_feed("fed", RSS, NOW)
        self.store.save("fed", items, None, None)
        item = self.store.recent(as_of=NOW)[0]

        class LocalProvider:
            def analyze(self, task):
                return json.dumps(
                    {
                        "assessment": "Test only",
                        "uncertainty": 0.8,
                        "source_ids": [item.source_id],
                    }
                )

        app = AutoHedge(
            provider=LocalProvider(), output_dir=str(self.db.parent)
        )
        report = app.run_structured(
            "Assess", [item.as_source()], specialists=("sentiment",)
        )
        self.assertEqual(
            report.sources, report.specialists[0].sources
        )
        self.assertEqual(report.sources[0].received_at, NOW)
        self.assertEqual(
            report.sources[0].observed_at, item.published_at
        )

    def test_watch_and_offline_read(self):
        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda req: httpx.Response(200, content=RSS)
            )
        )
        args = ["--db", str(self.db)]
        output = io.StringIO()
        with (
            patch(
                "autohedge.news.collector.httpx.Client",
                return_value=client,
            ) as factory,
            patch(
                "time.sleep", side_effect=[None, KeyboardInterrupt]
            ) as sleep,
            redirect_stdout(output),
        ):
            self.assertEqual(
                main([*args, "--feed", "fed", "--watch", "60"]), 130
            )
            self.assertEqual(main([*args, "--latest", "1"]), 0)
        factory.assert_called_once()
        sleep.assert_called_with(60)
        first, second, latest = map(
            json.loads, output.getvalue().splitlines()
        )
        self.assertEqual(
            (first["inserted"], second["inserted"]), (1, 0)
        )
        self.assertEqual(latest["title"], "Asset A & B")
