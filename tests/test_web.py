import http.client
import json
import os
import tempfile
import threading
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from autohedge.costs import Ledger
from autohedge.forecast.events import Candidate
from autohedge.forecast.journal import Journal, RiskLimits
from autohedge.forecast.model import Answer, Estimate
from autohedge.forecast.review import Review
from autohedge.news import NewsStore
from autohedge.web.server import Server
from autohedge.web.state import collect

try:
    from tests.test_forecast import HOUR, NOW, article, features, item
except ImportError:
    from test_forecast import HOUR, NOW, article, features, item


class WebTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name)
        self.db = self.folder / "forecast.sqlite3"
        self.news = self.folder / "news.sqlite3"
        settings = patch.dict(
            os.environ,
            {"AUTOHEDGE_USAGE_DB": str(self.folder / "usage.db")},
        )
        settings.start()
        self.addCleanup(settings.stop)
        os.environ.pop("AUTOHEDGE_DAILY_USD", None)
        os.environ.pop("AUTOHEDGE_MONTHLY_USD", None)

    def record(self, symbol="SOLUSDT", net_bps=100, **options):
        journal = Journal(self.db)
        journal.record(
            Candidate("news", features(symbol), (article("Title"),)),
            Answer(**item()),
            Estimate(0.6, 0.2, net_bps),
            as_of_ms=NOW,
            created_ms=NOW,
            model="test",
            horizon_ms=4 * HOUR,
            cost_bps=90,
            trust=1,
            limits=RiskLimits(),
            halted=False,
            **options,
        )
        return journal

    def state(self, now=NOW):
        return collect(self.db, self.news, now)

    def test_missing_files_are_not_created(self):
        state = self.state()
        self.assertEqual(state["errors"], [])
        for part in ("forecasts", "costs", "news"):
            self.assertIsNone(state[part])
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_trade_result_matches_the_report(self):
        journal = self.record()
        self.record("ADAUSDT", net_bps=0)
        journal.log_cycle(NOW, "ok", {"measured": 2})
        pending = self.state()["forecasts"]
        self.assertEqual(len(pending["equity"]), 1)
        self.assertIsNone(pending["items"][0]["net_usd"])

        def price(_, at):
            return 100.0 if at < NOW + HOUR else 103.0

        later = NOW + 5 * HOUR
        journal.settle(price, later)
        data = self.state(later)["forecasts"]
        declined, bought = data["items"]
        self.assertEqual(declined["net_usd"], 0)
        # 500 USD gained 3 percent and paid 0.9 percent.
        self.assertAlmostEqual(bought["net_usd"], 10.5)
        self.assertEqual(len(data["equity"]), 2)
        self.assertAlmostEqual(
            data["equity"][-1]["usd"],
            data["report"]["paper"]["realized_equity"],
        )
        self.assertFalse(data["cycle"]["active"])

    def test_review_is_shown(self):
        self.record(
            review_required=True,
            review=Review(
                index=1,
                verdict="veto",
                reason="priced_in",
                explanation="Up 30% already",
            ),
        )
        (row,) = self.state()["forecasts"]["items"]
        self.assertEqual(row["decision"], "review_veto")
        self.assertEqual(
            row["review"],
            {
                "verdict": "veto",
                "reason": "priced_in",
                "explanation": "Up 30% already",
            },
        )

    def test_activity_failures_and_stop_file(self):
        journal = self.record()
        journal.log_cycle(NOW, "ok", {})
        journal.log_cycle(
            NOW + 1, "market_error", {"reason": "HTTP 429"}
        )
        self.db.with_name("STOP").touch()
        state = self.state(NOW + 60_000)
        cycle = state["forecasts"]["cycle"]
        self.assertTrue(state["halted"])
        self.assertTrue(cycle["active"])
        self.assertEqual(cycle["failed_24h"], 1)
        self.assertEqual(cycle["last"]["reason"], "HTTP 429")

    def test_only_web_addresses_become_links(self):
        self.record(
            research={
                "text": "Brief",
                "sources": [
                    {"url": "javascript:alert(1)", "title": "bad"},
                    {"url": "https://example.org/a", "title": ""},
                ],
                "searches": 1,
                "model": "test",
            }
        )
        NewsStore(self.news).save(
            "coindesk",
            [replace(article("A"), link="javascript:alert(1)")],
            None,
            None,
        )
        state = self.state()
        (row,) = state["forecasts"]["items"]
        self.assertEqual(
            row["research"]["sources"],
            [
                {
                    "url": "https://example.org/a",
                    "title": "https://example.org/a",
                }
            ],
        )
        self.assertIsNone(state["news"][0]["link"])

    def test_large_feed_archive_does_not_hide_fresh_news(self):
        store = NewsStore(self.news)
        store.save("coindesk", [article("Fresh")], None, None)
        # The Ethereum feed delivers years of posts, received afterwards.
        archive = [
            replace(
                article(f"Post {n}", minutes=600 + n),
                feed="ethereum",
                received_at=article("x", minutes=1).received_at,
            )
            for n in range(700)
        ]
        store.save("ethereum", archive, None, None)
        news = self.state()["news"]
        self.assertEqual(
            [n["title"] for n in news[:2]], ["Fresh", "Post 0"]
        )
        self.assertEqual(len(news), 30)

    def test_journal_from_before_web_research(self):
        journal = self.record()
        with journal._connect() as db:
            for column in (
                "control",
                "research",
                "review",
                "relation",
                "side",
                "short",
                "result_bps",
            ):
                db.execute(
                    f"ALTER TABLE forecasts DROP COLUMN {column}"
                )
        state = self.state()
        self.assertEqual(state["errors"], [])
        self.assertIsNone(state["forecasts"]["items"][0]["research"])

    def test_damaged_file_does_not_hide_the_rest(self):
        self.record()
        self.news.write_text("not a database" * 100)
        state = self.state()
        self.assertEqual(
            state["errors"],
            [{"part": "news", "reason": "DatabaseError"}],
        )
        self.assertEqual(state["forecasts"]["total"], 1)

    def test_unknown_costs_are_not_shown_as_free(self):
        today = datetime.fromtimestamp(NOW / 1000, timezone.utc)
        with patch(
            "autohedge.costs.utc_day",
            return_value=today.date().isoformat(),
        ):
            ledger = Ledger()
            ledger.reserve("Forecaster", "test", 250_000_000)
            ledger.reserve("Forecaster", "unknown", None)
        costs = self.state()["costs"]
        self.assertEqual(costs["unknown"], 1)
        self.assertGreater(costs["today"], 0)
        self.assertEqual(costs["today"], costs["month"])

    def test_server_is_local_and_read_only(self):
        server = Server(0, self.db, self.news)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        port = server.server_port
        self.assertEqual(server.server_address[0], "127.0.0.1")

        def ask(path, method="GET", host=f"127.0.0.1:{port}"):
            client = http.client.HTTPConnection(
                "127.0.0.1", port, timeout=5
            )
            try:
                client.request(method, path, headers={"Host": host})
                response = client.getresponse()
                return response, response.read()
            finally:
                client.close()

        for path in ("/", "/style.css", "/app.js"):
            response, body = ask(path)
            self.assertEqual(response.status, 200)
            self.assertTrue(body)
            self.assertIn(
                "script-src 'self'",
                response.getheader("Content-Security-Policy"),
            )
        response, body = ask("/api/state", host=f"localhost:{port}")
        self.assertIsNone(json.loads(body)["forecasts"])
        self.assertIsNone(
            response.getheader("Access-Control-Allow-Origin")
        )
        for host in ("evil.example", f"evil.example:{port}"):
            self.assertEqual(
                ask("/api/state", host=host)[0].status, 403
            )
        for path in ("/../.env", "/static/app.js", "/.env"):
            self.assertEqual(ask(path)[0].status, 404)
        for method in ("POST", "PUT", "DELETE"):
            self.assertEqual(ask("/api/state", method)[0].status, 501)


if __name__ == "__main__":
    unittest.main()
