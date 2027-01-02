"""Forecast cycle, paper risk rules, settlement and scoring. All offline."""

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

from autohedge.config import ResearchConfig
from autohedge.forecast import events, model
from autohedge.forecast.cli import (
    Settings,
    main,
    run_cycle,
    trend,
)
from autohedge.forecast.events import (
    measure,
    mentions,
    outlook,
    select,
)
from autohedge.forecast.journal import (
    Account,
    Journal,
    RiskLimits,
    gate,
)
from autohedge.forecast.market import (
    BAR_MS,
    DAY_MS,
    BinanceCandles,
    Candle,
    MarketError,
    parse_candles,
)
from autohedge.forecast.model import Answer, Estimate, estimate, trust
from autohedge.forecast.report import (
    _attitude,
    _review,
    brier,
    render,
    summarize,
)
from autohedge.forecast.research import Brief
from autohedge.news import NewsItem, NewsStore
from autohedge.providers import BudgetError, ResearchError

NOW = 1_800_000_000_000 // DAY_MS * DAY_MS + 12 * 3_600_000 + 5_000
HOUR = 3_600_000


def series(now=NOW, *, bars=600, spike=False, drift=0.0):
    """Alternating small bars, optionally ending in one unusual bar."""
    end = now // BAR_MS * BAR_MS
    price, rows = 100.0, []
    for n in range(bars):
        last = n == bars - 1
        move = (
            0.03 if spike and last else (0.001, -0.001)[n % 2] + drift
        )
        close = price * (1 + move)
        volume = 1000.0 if spike and last else 100.0
        rows.append(
            Candle(
                end - (bars - n) * BAR_MS,
                price,
                close,
                volume,
                volume / 2,
            )
        )
        price = close
    return rows


def article(
    title,
    *,
    minutes=5,
    summary="",
    now=NOW,
    key=None,
    feed="coindesk",
):
    at = datetime.fromtimestamp(now / 1000, timezone.utc) - timedelta(
        minutes=minutes
    )
    return NewsItem(
        key or title,
        feed,
        key or title,
        None,
        title,
        summary,
        at,
        at,
    )


def features(symbol="SOLUSDT", spike=True):
    return measure(
        symbol,
        series(spike=spike),
        now_ms=NOW,
        horizon_ms=4 * HOUR,
        threshold_bps=90,
    )


def item(index=1, p_up=0.9, p_down=0.02, **changes):
    return {
        "index": index,
        "event_type": "listing",
        "novelty": "new",
        "priced_in": "no",
        "p_up": p_up,
        "p_down": p_down,
        "thesis": "Specific event",
        "invalidation": "Denied by the team",
    } | changes


class FakeMarket:
    def __init__(self, spikes=("SOLUSDT",), price=lambda s, t: 100.0):
        self.spikes = spikes
        self.price = price
        self.asked = []

    def symbols(self, limit, min_volume=0):
        if limit is None:
            # The complete market, here with one extra pair.
            assert min_volume > 0
            return [*self.symbols(4), "ACEUSDT"]
        return ["BTCUSDT", "ETHUSDT", "SOLUSDT", "ADAUSDT"][:limit]

    def bars(self, symbol, interval, limit, now_ms):
        if interval == "1d":
            end = now_ms // DAY_MS * DAY_MS
            return [
                Candle(end - (limit - n) * DAY_MS, 1, 1 + n, 1, 1)
                for n in range(limit)
            ]
        return series(now_ms, spike=symbol in self.spikes)

    def price_at(self, symbol, at_ms):
        self.asked.append((symbol, at_ms))
        return self.price(symbol, at_ms)


class FakeProvider:
    config = ResearchConfig(forecast="ollama_chat/test")

    def __init__(self, reply, review=None, discovery=None):
        self.discovery = discovery
        self.discovered = []
        self.reply = reply
        self.review = review
        self.prompts = []
        self.reviewed = []

    def analyze(self, prompt, *, role):
        if role == "review":
            self.reviewed.append(prompt)
            data = json.loads(prompt.split("\nInput:\n")[1])
            if isinstance(self.review, Exception):
                raise self.review
            return self.review or json.dumps(
                {
                    "items": [
                        verdict(p["index"]) for p in data["trades"]
                    ]
                }
            )
        if role == "discovery":
            self.discovered.append(prompt)
            data = json.loads(prompt.split("\nInput:\n")[1])
            if isinstance(self.discovery, Exception):
                raise self.discovery
            return self.discovery or json.dumps(
                {
                    "items": [
                        {"index": a["index"], "affected": []}
                        for a in data["articles"]
                    ]
                }
            )
        assert role == "forecast"
        self.prompts.append(prompt)
        if isinstance(self.reply, list):
            return self.reply.pop(0)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def verdict(index=1, verdict="allow", reason="none"):
    return {
        "index": index,
        "verdict": verdict,
        "reason": reason,
        "explanation": "Checked",
    }


def reply(*items):
    return json.dumps({"items": list(items) or [item()]})


class MarketTests(unittest.TestCase):
    def client(self, handler):
        client = httpx.Client(transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        return BinanceCandles(client)

    def row(self, t):
        return [
            t,
            "1",
            "2",
            "1",
            "1.5",
            "9",
            t,
            "50",
            3,
            "4",
            "20",
            "0",
        ]

    def test_universe_ranks_usdt_pairs_without_stablecoins(self):
        rows = [
            {"symbol": s, "quoteVolume": v}
            for s, v in (
                ("USDCUSDT", "999"),
                ("ETHBTC", "500"),
                ("ETHUSDT", "20"),
                ("BTCUSDT", "30"),
                ("SOLUSDT", "10"),
            )
        ]
        market = self.client(lambda _: httpx.Response(200, json=rows))
        self.assertEqual(market.symbols(2), ["BTCUSDT", "ETHUSDT"])
        self.assertEqual(
            market.symbols(None, 20), ["BTCUSDT", "ETHUSDT"]
        )

    def test_running_candle_is_excluded(self):
        end = NOW // BAR_MS * BAR_MS
        seen = []

        def handler(request):
            seen.append(request.url.params)
            return httpx.Response(
                200, json=[self.row(end - BAR_MS), self.row(end)]
            )

        bars = self.client(handler).bars("BTCUSDT", "15m", 5, NOW)
        self.assertEqual([b.open_ms for b in bars], [end - BAR_MS])
        self.assertEqual(bars[0][1:], (1.0, 1.5, 50.0, 20.0))
        self.assertEqual(seen[0]["endTime"], str(end - 1))

    def test_price_waits_and_rejects_late_trades(self):
        for rows, expected in (
            ([], None),
            ([self.row(NOW)], 1.0),
            ([self.row(NOW + 300_000)], 1.0),
        ):
            market = self.client(
                lambda _, rows=rows: httpx.Response(200, json=rows)
            )
            self.assertEqual(
                market.price_at("BTCUSDT", NOW), expected
            )
        market = self.client(
            lambda _: httpx.Response(
                200, json=[self.row(NOW + 360_000)]
            )
        )
        with self.assertRaises(LookupError):
            market.price_at("BTCUSDT", NOW)

    def test_errors_hide_bodies(self):
        for response in (
            httpx.Response(429, text="secret"),
            httpx.Response(200, text="secret"),
            httpx.Response(200, json={"secret": 1}),
        ):
            market = self.client(lambda _, r=response: r)
            with self.assertRaises(MarketError) as caught:
                market.bars("BTCUSDT", "15m", 5, NOW)
            self.assertNotIn("secret", str(caught.exception))
        with self.assertRaises(MarketError):
            parse_candles([self.row(2), self.row(1)])


class EventTests(unittest.TestCase):
    def test_measurements_and_base_rates(self):
        found = features()
        self.assertAlmostEqual(found.return_15m_bps, 300)
        self.assertAlmostEqual(found.volume_ratio, 10)
        self.assertAlmostEqual(found.taker_buy_pct, 50)
        self.assertGreater(found.move_ratio, 25)
        base = outlook(
            [
                Candle(n, 1, p, 1, 1)
                for n, p in enumerate((100, 102, 100))
            ],
            1,
            90,
        )
        self.assertEqual((base.p_up, base.p_down), (2 / 5, 2 / 5))
        self.assertAlmostEqual(base.mean_up_bps, 200)

    def test_abstains_on_short_stale_or_gapped_history(self):
        rows = series()
        for bad in (
            rows[-400:],
            rows[:-1],
            rows[:300] + rows[301:],
            [],
        ):
            self.assertIsNone(
                measure(
                    "SOLUSDT",
                    bad,
                    now_ms=NOW,
                    horizon_ms=4 * HOUR,
                    threshold_bps=90,
                )
            )

    def test_news_matching(self):
        for symbol, title, expected in (
            ("SOLUSDT", "Solana outage resolved", True),
            ("SOLUSDT", "Traders buy $SOL", True),
            ("SOLUSDT", "Bridges carry WSOL", False),
            ("SOLUSDT", "Solar panels", False),
            ("BTCUSDT", "Bitcoin Cash forks", False),
            ("BCHUSDT", "Bitcoin Cash forks", True),
            ("NEARUSDT", "Bitcoin NEAR record", False),
            ("NEARUSDT", "NEAR Protocol upgrade", True),
            ("OPUSDT", "OP-ED: markets", False),
            ("BTCUSDT", "Mt. Gox moves $1.6B in bitcoin", True),
            ("BTCUSDT", "bitcoin cash forks", False),
            ("ETHUSDT", "Lido moves $400 million in ether", True),
            ("ETHUSDT", "ether.fi raises fees", False),
            ("OPUSDT", "Traders show optimism", False),
            ("XLMUSDT", "A stellar quarter", False),
        ):
            with self.subTest(title=title, symbol=symbol):
                self.assertEqual(
                    mentions(symbol, article(title)), expected
                )

    def test_announcement_titles_name_tickers_only(self):
        for symbol, title, expected in (
            ("ACEUSDT", "OKX to delist ACE spot trading pairs", True),
            ("SDUSDT", "OKX to delist NAVX, SD and RVN", True),
            ("REUSDT", "OKX to list RE (Re) for trading", True),
            ("ONEUSDT", "OKX to delist ONE and SC", True),
            ("AIUSDT", "OKX to list AI/USDT (Gensyn)", True),
            ("AIUSDT", "OKX launches AI trading tools", False),
            ("XRPUSDT", "OKX to list RLUSD (Ripple USD)", False),
            ("SOLUSDT", "OKX to list JTO/SOL", False),
            ("BTCUSDT", "OKX to delist WBTC", False),
        ):
            with self.subTest(title=title, symbol=symbol):
                self.assertEqual(
                    mentions(
                        symbol, article(title, feed="okx-listings")
                    ),
                    expected,
                )

    def test_ranking_and_cooldown(self):
        quiet = features("ADAUSDT", spike=False)
        loud = features("SOLUSDT")
        news = [article("Cardano hacked")]
        found = select(
            [loud, quiet, features("XRPUSDT", False)], news
        )
        self.assertEqual(
            [(c.features.symbol, c.trigger) for c in found],
            [("ADAUSDT", "news"), ("SOLUSDT", "market")],
        )
        self.assertEqual(
            select([loud], news, busy=frozenset({"SOLUSDT"})), []
        )
        weak = replace(loud, volume_ratio=events.VOLUME_RATIO - 0.1)
        self.assertEqual(select([weak], []), [])


class ModelTests(unittest.TestCase):
    def test_whole_batch_validated(self):
        valid = reply(item(2), item(1))
        provider = FakeProvider(valid)
        status, answers = model.request("p", 2, provider)
        self.assertEqual(status, "ok")
        self.assertEqual([a.index for a in answers], [1, 2])
        fenced = FakeProvider(f"```json\n{reply()}\n```")
        self.assertEqual(model.request("p", 1, fenced)[0], "ok")
        for raw in (
            reply(item(1)),
            reply(item(1), item(1)),
            reply(item(1), item(3)),
            reply(item(1), item(2, p_up=0.8, p_down=0.3)),
            reply(item(1), item(2, order="buy")),
            "null",
            None,
        ):
            with self.subTest(raw=raw):
                self.assertEqual(
                    model.request("p", 2, FakeProvider(raw)),
                    ("invalid_response", []),
                )

    def test_failures_are_statuses(self):
        for error, status in (
            (BudgetError("x"), "budget_blocked"),
            (ResearchError("x"), "provider_error"),
            (RuntimeError("key"), "provider_error"),
        ):
            self.assertEqual(
                model.request("p", 1, FakeProvider(error)),
                (status, []),
            )

    def test_trust_starts_full_and_follows_evidence(self):
        self.assertEqual(trust([]), 1)
        right = [(0.9, 0.0, 0.2, 0.2, 1)] * 20
        wrong = [(0.9, 0.0, 0.2, 0.2, -1)] * 20
        self.assertGreater(trust(right), 0.95)
        self.assertEqual(trust(wrong), 0)

    def test_estimate_values_corrected_probabilities(self):
        base = replace(
            features().outlook,
            p_up=0.2,
            p_down=0.2,
            mean_up_bps=200,
            mean_down_bps=-200,
            mean_flat_bps=0,
        )
        answer = Answer(**item(p_up=0.8, p_down=0.0))
        self.assertAlmostEqual(
            estimate(answer, base, 1, 90).net_bps, 70
        )
        self.assertAlmostEqual(
            estimate(answer, base, 0, 90).net_bps, -90
        )

    def test_recent_rally_alone_never_justifies_a_trade(self):
        base = replace(
            features().outlook,
            p_up=0.6,
            p_down=0.1,
            mean_up_bps=500,
            mean_down_bps=-100,
            mean_flat_bps=10,
        )
        repeated = Answer(**item(p_up=0.6, p_down=0.1))
        self.assertAlmostEqual(
            estimate(repeated, base, 1, 90).net_bps, -90
        )
        falling = replace(base, mean_up_bps=100, mean_down_bps=-900)
        self.assertLess(
            estimate(repeated, falling, 1, 90).net_bps, -90
        )


class RiskTests(unittest.TestCase):
    def test_each_rule_blocks(self):
        limits = RiskLimits()
        good = Estimate(0.9, 0, 50)
        fine = Account(10_000, 0, 0)
        self.assertEqual(
            gate(good, fine, limits, halted=False), (500, "opened")
        )
        for expected, account, value, halted in (
            ("kill_switch", fine, good, True),
            ("edge_below_minimum", fine, Estimate(0.5, 0, 19), False),
            (
                "max_open_positions",
                Account(10_000, 10, 0),
                good,
                False,
            ),
            (
                "daily_loss_limit",
                Account(9_700, 0, -300),
                good,
                False,
            ),
            ("no_equity", Account(0, 0, 0), good, False),
        ):
            self.assertEqual(
                gate(value, account, limits, halted=halted),
                (0, expected),
            )
        with self.assertRaises(ValueError):
            RiskLimits(position_pct=20, max_open=10)


class CycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name)
        self.journal = Journal(self.path / "forecast.sqlite3")

    def cycle(
        self,
        market,
        provider,
        now=NOW,
        news=None,
        settings=Settings(),
        **options,
    ):
        times = iter((now, now + 20_000))
        return run_cycle(
            market,
            self.journal,
            news,
            provider,
            settings,
            clock=lambda: next(times),
            **options,
        )

    def test_forecast_trade_and_settlement(self):
        entry = (NOW + 20_000) // 60_000 * 60_000 + 60_000
        exit_ = entry + 4 * HOUR
        market = FakeMarket(
            price=lambda _, t: {entry: 100.0, exit_: 103.0}[t]
        )
        provider = FakeProvider(reply())
        first = self.cycle(market, provider)
        self.assertEqual(first["status"], "ok")
        forecast = first["forecasts"][0]
        self.assertEqual(forecast["symbol"], "SOLUSDT")
        self.assertEqual(forecast["decision"], "opened")
        self.assertEqual(forecast["paper_usd"], 500)
        self.assertEqual(market.asked, [])

        # Pending pairs are not asked about again and not settled early.
        second = self.cycle(market, provider, now=NOW + BAR_MS)
        self.assertEqual(second["status"], "no_event")
        self.cycle(market, provider, now=exit_ + 59_000)
        self.assertEqual(market.asked, [])
        self.assertEqual(len(provider.prompts), 1)

        third = self.cycle(
            FakeMarket((), market.price), provider, now=exit_ + 60_000
        )
        self.assertAlmostEqual(third["settled"][0]["move_bps"], 300)
        self.assertAlmostEqual(third["settled"][0]["net_usd"], 10.5)
        report = summarize(self.journal.snapshot())
        self.assertEqual(report["paper"]["realized_equity"], 10_010.5)
        self.assertEqual(
            report["models"][0]["verdict"], "insufficient_sample"
        )
        self.assertIn("KI-Trades", render(report))

    def test_prompt_holds_only_known_data_and_settled_results(self):
        store = NewsStore(self.path / "news.sqlite3")
        future = article("Solana future", minutes=-1)
        store.save(
            "coindesk",
            [
                article("Solana listing"),
                article("Old macro news", minutes=120),
                article("Ancient", minutes=600),
                future,
            ],
            None,
            None,
        )
        provider = FakeProvider(reply())
        self.cycle(FakeMarket(), provider, news=store)
        data = json.loads(provider.prompts[0].split("\nInput:\n")[1])
        self.assertEqual(data["events"][0]["trigger"], "news+market")
        self.assertEqual(
            data["events"][0]["news"][0]["title"], "Solana listing"
        )
        self.assertEqual(
            [n["title"] for n in data["background_news"]],
            ["Old macro news"],
        )
        self.assertEqual(data["track_record"], {})
        self.assertNotIn("Solana future", provider.prompts[0])

        later = NOW + 5 * HOUR
        self.cycle(FakeMarket(), provider, now=later)
        data = json.loads(provider.prompts[1].split("\nInput:\n")[1])
        self.assertEqual(data["track_record"]["settled"], 1)
        self.assertEqual(
            data["track_record"]["latest"][0]["move_bps"], 0
        )

    def test_model_failure_stores_no_forecast(self):
        result = self.cycle(FakeMarket(), FakeProvider("not json"))
        self.assertEqual(result["status"], "invalid_response")
        report = summarize(self.journal.snapshot())
        self.assertEqual(report["models"], [])
        self.assertEqual(report["cycles"], {"invalid_response": 1})

    def test_research_is_compared_with_a_blind_control(self):
        brief = Brief(
            "1: Confirmed listing",
            ({"url": "https://example.org", "title": "x"},),
            2,
            "claude-test",
        )
        settings = Settings(
            research_model="claude-test", max_searches=5
        )
        provider = FakeProvider(
            [
                reply(item(p_up=0.9)),
                reply(item(p_up=0.4, thesis="blind")),
            ]
            * 2
        )
        # The price rises, so the researched forecast scores better.
        market = FakeMarket(
            price=lambda _, t: 100.0 if t < NOW + 2 * HOUR else 103.0
        )
        with patch(
            "autohedge.forecast.cli.investigate",
            return_value=("ok", brief, 2),
        ) as search:
            first = self.cycle(market, provider, settings=settings)
            self.cycle(
                market,
                provider,
                now=NOW + 5 * HOUR,
                settings=settings,
            )
        self.assertEqual(
            [c.kwargs["limit"] for c in search.call_args_list], [5, 3]
        )
        self.assertEqual(first["research"]["control"], "ok")
        self.assertEqual(
            first["forecasts"][0]["without_research"]["p_up"], 0.4
        )
        inputs = [
            json.loads(p.split("\nInput:\n")[1])
            for p in provider.prompts
        ]
        self.assertEqual(
            [i.get("web_research") for i in inputs],
            [brief.text, None] * 2,
        )
        # Each side learns from its own forecasts only.
        self.assertEqual(
            [
                i["track_record"]["latest"][0]["thesis"]
                for i in inputs[2:]
            ],
            ["Specific event", "blind"],
        )
        report = summarize(self.journal.snapshot())
        self.assertEqual(
            report["models"][0]["model"],
            "ollama_chat/test+web:claude-test",
        )
        web = report["models"][0]["web_research"]
        self.assertEqual(web["pairs"], 1)
        self.assertLess(web["brier_with"], web["brier_without"])
        self.assertIn("Internet-Recherche", render(report))

    def test_announced_small_coin_is_measured_and_forecast(self):
        store = NewsStore(self.journal.path.with_name("news.db"))
        title = "OKX to delist ACE spot trading pairs"
        # An ordinary headline does not extend the scan.
        store.save("coindesk", [article("ACE falls")], None, None)
        quiet = FakeMarket(spikes=())
        self.assertEqual(
            self.cycle(quiet, FakeProvider(reply()), news=store)[
                "measured"
            ],
            4,
        )
        store.save(
            "okx-delistings",
            [article(title, feed="okx-delistings")],
            None,
            None,
        )
        provider = FakeProvider(reply(item(p_up=0.05, p_down=0.8)))
        result = self.cycle(quiet, provider, news=store)
        self.assertEqual(result["measured"], 5)
        (row,) = result["forecasts"]
        self.assertEqual(
            (row["symbol"], row["trigger"]), ("ACEUSDT", "news")
        )
        # Bad news is scored, but there are no short positions.
        self.assertEqual(row["paper_usd"], 0)
        self.assertIn(title, provider.prompts[0])
        self.assertIn("okx-delistings", provider.prompts[0])

    def test_failed_research_falls_back_to_a_plain_forecast(self):
        provider = FakeProvider(reply())
        with patch(
            "autohedge.forecast.cli.investigate",
            return_value=("provider_error", None, 2),
        ):
            result = self.cycle(
                FakeMarket(),
                provider,
                settings=Settings(research_model="claude-test"),
            )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(
            result["research"]["status"], "provider_error"
        )
        self.assertEqual(len(provider.prompts), 1)
        self.assertEqual(self.journal.searches_today(NOW), 2)
        self.assertEqual(self.journal.searches_today(NOW + DAY_MS), 0)
        row = self.journal.snapshot()["forecasts"][0]
        self.assertEqual(row["model"], "ollama_chat/test")
        self.assertIsNone(row["control"])

    def test_older_journal_is_extended_and_stays_readable(self):
        self.cycle(FakeMarket(), FakeProvider(reply()))
        with self.journal._connect() as db:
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
        old = Journal(self.journal.path, read_only=True)
        self.assertEqual(
            summarize(old.snapshot())["models"][0]["forecasts"], 1
        )
        Journal(self.journal.path)
        self.assertIn(
            "control", self.journal.snapshot()["forecasts"][0].keys()
        )

    def test_veto_stops_the_purchase_and_is_scored(self):
        provider = FakeProvider(
            reply(),
            json.dumps({"items": [verdict(1, "veto", "old_news")]}),
        )
        market = FakeMarket(
            price=lambda _, t: 100.0 if t < NOW + 2 * HOUR else 90.0
        )
        first = self.cycle(market, provider)
        (made,) = first["forecasts"]
        self.assertEqual(
            (made["decision"], made["paper_usd"]), ("review_veto", 0)
        )
        self.assertEqual(made["review"]["reason"], "old_news")
        self.assertEqual(
            first["review"], {"status": "ok", "trades": 1}
        )
        data = json.loads(provider.reviewed[0].split("\nInput:\n")[1])
        (purchase,) = data["trades"]
        self.assertEqual(
            purchase["forecast"]["thesis"], "Specific event"
        )
        self.assertEqual(
            purchase["measurements"]["symbol"], "SOLUSDT"
        )

        self.cycle(
            FakeMarket((), market.price), provider, now=NOW + 5 * HOUR
        )
        report = summarize(self.journal.snapshot())
        self.assertEqual(report["paper"]["realized_equity"], 10_000)
        check = report["models"][0]["review"]
        self.assertEqual(check["allowed"]["trades"], 0)
        self.assertAlmostEqual(
            check["stopped"]["mean_net_bps"], -1090
        )
        self.assertEqual(check["verdict"], "insufficient_sample")
        self.assertIn("1 gestoppt (Netto -1090 bp)", render(report))

    def test_no_usable_review_means_no_purchase(self):
        for answer in (
            "not json",
            json.dumps({"items": [verdict(2)]}),
            json.dumps({"items": [verdict(1, "maybe")]}),
            ResearchError("x"),
            BudgetError("x"),
        ):
            with self.subTest(answer=answer):
                self.journal = Journal(
                    self.path / f"{len(list(self.path.iterdir()))}.db"
                )
                result = self.cycle(
                    FakeMarket(), FakeProvider(reply(), answer)
                )
                self.assertEqual(
                    result["forecasts"][0]["decision"],
                    "review_failed",
                )
                self.assertEqual(
                    result["forecasts"][0]["paper_usd"], 0
                )

    def test_only_purchases_are_reviewed_under_their_event_index(
        self,
    ):
        market = FakeMarket(("SOLUSDT", "ADAUSDT"))
        provider = FakeProvider(
            reply(item(1, p_up=0.0, p_down=0.5), item(2)),
            json.dumps({"items": [verdict(2)]}),
        )
        result = self.cycle(market, provider)
        self.assertEqual(
            [f["decision"] for f in result["forecasts"]],
            ["edge_below_minimum", "opened"],
        )
        self.assertEqual(len(provider.reviewed), 1)

        # An approval cannot create a purchase and nothing else is asked.
        self.journal = Journal(self.path / "other.sqlite3")
        weak = FakeProvider(reply(item(p_up=0.0, p_down=0.5)))
        self.cycle(FakeMarket(), weak)
        self.assertEqual(weak.reviewed, [])

    def test_late_change_of_rules_cannot_skip_the_review(self):
        # STOP is removed between the check of the rules and the decision.
        stops = iter((True, False))
        provider = FakeProvider(reply())
        result = self.cycle(
            FakeMarket(), provider, halted=lambda: next(stops)
        )
        self.assertEqual(provider.reviewed, [])
        self.assertEqual(
            result["forecasts"][0]["decision"], "review_failed"
        )

    def test_reviewer_follows_the_forecast_model(self):
        env = {
            "AUTOHEDGE_MODEL": "a",
            "AUTOHEDGE_MODEL_FORECAST": "b",
        }
        self.assertEqual(ResearchConfig.from_env(env).review, "b")
        env["AUTOHEDGE_MODEL_REVIEW"] = "c"
        self.assertEqual(ResearchConfig.from_env(env).review, "c")

    def test_review_can_be_switched_off(self):
        provider = FakeProvider(reply(), ResearchError("x"))
        result = self.cycle(
            FakeMarket(), provider, settings=Settings(review=False)
        )
        self.assertEqual(provider.reviewed, [])
        self.assertEqual(result["forecasts"][0]["decision"], "opened")

    def test_kill_switch_keeps_forecasting_without_positions(self):
        result = self.cycle(
            FakeMarket(), FakeProvider(reply()), halted=lambda: True
        )
        self.assertEqual(
            result["forecasts"][0]["decision"], "kill_switch"
        )
        self.assertEqual(result["forecasts"][0]["paper_usd"], 0)

    def test_batch_limit_reports_unasked_events(self):
        names = [f"C{n}USDT" for n in range(7)]
        market = FakeMarket(spikes=names)
        market.symbols = lambda _: [*names]
        provider = FakeProvider(
            reply(*(item(n) for n in range(1, 6)))
        )
        result = self.cycle(market, provider)
        self.assertEqual(len(result["forecasts"]), 5)
        self.assertEqual(len(result["not_asked"]), 2)

    def test_missing_prices_wait_then_close_as_unpriced(self):
        def halted(_, __):
            raise LookupError

        for price, hours, state in (
            (lambda *_: None, 5, None),
            (lambda *_: None, 29, "unpriced"),
            (halted, 5, "unpriced"),
        ):
            with self.subTest(hours=hours, state=state):
                self.journal = Journal(
                    self.path / f"{hours}{state}{price.__name__}.db"
                )
                self.cycle(FakeMarket(), FakeProvider(reply()))
                rows = self.journal.settle(price, NOW + hours * HOUR)
                self.assertEqual(
                    [r["state"] for r in rows],
                    [state] if state else [],
                )
        # Unpriced results never enter the history used for corrections.
        self.assertEqual(
            self.journal.history("ollama_chat/test", 4 * HOUR, 90), []
        )

    def test_daily_loss_counts_only_the_current_day(self):
        market = FakeMarket(
            price=lambda _, t: 100.0 if t < NOW + HOUR else 30.0
        )
        provider = FakeProvider(reply())
        self.cycle(market, provider)
        later = NOW + 5 * HOUR
        blocked = self.cycle(market, provider, now=later)
        self.assertEqual(
            blocked["forecasts"][0]["decision"], "daily_loss_limit"
        )

    def test_rate_limit_aborts_the_scan(self):
        market = FakeMarket()

        def limited(*_):
            raise MarketError("HTTP 429")

        market.bars = limited
        with self.assertRaises(MarketError):
            self.cycle(market, FakeProvider(reply()))


class ReportTests(unittest.TestCase):
    def test_brier_and_verdict(self):
        self.assertEqual(brier(1, 0, 1), 0)
        self.assertEqual(brier(1, 0, -1), 2)

        def row(n, p_up, move):
            return {
                "model": "m",
                "horizon_ms": HOUR,
                "trigger": "linked" if n % 2 else "news",
                "cost_bps": 90.0,
                "state": "settled",
                "move_bps": move,
                "p_up": p_up,
                "p_down": 0.0,
                "cal_up": p_up,
                "cal_down": 0.0,
                "base_up": 0.5,
                "base_down": 0.0,
                "notional": 100.0 if p_up > 0.5 else 0.0,
                "momentum_long": n % 2,
                "decision": "opened",
            }

        def verdict(rows):
            report = summarize(
                {
                    "start_equity": 1000.0,
                    "forecasts": rows,
                    "cycles": [],
                    "benchmark": [],
                }
            )
            return report["models"][0]

        paired = [
            row(n, 0.9, 200.0)
            | {"id": n, "control": item(p_up=0.4 + n % 2 / 10)}
            for n in range(200)
        ]
        for r in paired:
            r["control"] = json.dumps(r["control"])
        web = verdict(paired)["web_research"]
        self.assertEqual(
            (web["pairs"], web["verdict"]), (200, "helps")
        )
        self.assertEqual(
            verdict(paired[:199])["web_research"]["verdict"],
            "insufficient_sample",
        )

        skilled = [
            row(n, 0.9 if n % 3 else 0.1, 200.0 if n % 3 else 0.0)
            for n in range(210)
        ]
        result = verdict(skilled)
        self.assertEqual(result["verdict"], "better_than_base_rate")
        same = result["same_events"]
        self.assertEqual(same["model_trades"]["mean_net_bps"], 110)
        self.assertEqual(same["buy_every_event"]["trades"], 210)
        self.assertEqual(
            verdict(skilled[:50])["verdict"], "insufficient_sample"
        )
        reverse = [
            row(n, 0.1 if n % 3 else 0.9, 200.0 if n % 3 else 0.0)
            for n in range(210)
        ]
        self.assertEqual(
            verdict(reverse)["verdict"], "worse_than_base_rate"
        )

    def test_attitude_compares_expected_with_observed_moves(self):
        def rows(p_up, p_down, count=200):
            # Prices rise in half of all cases and fall in a quarter.
            return [
                {
                    "p_up": p_up,
                    "p_down": p_down,
                    "move_bps": (200, 200, -200, 0)[n % 4],
                    "cost_bps": 90.0,
                }
                for n in range(count)
            ]

        for data, expected in (
            (rows(0.2, 0.5), "too_pessimistic"),
            (rows(0.9, 0.0), "too_optimistic"),
            (rows(0.5, 0.25), "balanced"),
            (rows(0.2, 0.5, 196), "insufficient_sample"),
        ):
            self.assertEqual(_attitude(data)["verdict"], expected)
        view = _attitude(rows(0.2, 0.5))
        self.assertEqual(
            (view["expected_up"], view["observed_up"]), (0.2, 0.5)
        )
        self.assertEqual(
            (view["expected_down"], view["observed_down"]),
            (0.5, 0.25),
        )
        self.assertIsNone(_attitude([]))

    def test_review_verdict_compares_both_groups(self):
        def rows(allowed, stopped, count=30):
            return [
                {
                    "review": "{}",
                    "notional": 500.0 * (n % 2),
                    "decision": "opened" if n % 2 else "review_veto",
                    "move_bps": (allowed if n % 2 else stopped)
                    + n // 2 % 4,
                    "cost_bps": 90.0,
                }
                for n in range(2 * count)
            ]

        for data, expected in (
            (rows(200, -200), "helps"),
            (rows(-200, 200), "hurts"),
            (rows(50, 50), "no_measurable_difference"),
            (rows(200, -200, 29), "insufficient_sample"),
        ):
            self.assertEqual(_review(data)["verdict"], expected)
        self.assertIsNone(
            _review([{"notional": 1, "decision": "opened"}])
        )

    def test_trend_requires_a_complete_history(self):
        end = NOW // DAY_MS * DAY_MS
        rising = [
            Candle(end - (200 - n) * DAY_MS, 1, 1 + n, 1, 1)
            for n in range(200)
        ]
        self.assertEqual(trend(rising, NOW), 1)
        self.assertIsNone(trend(rising[1:], NOW))
        self.assertIsNone(trend(rising, NOW + DAY_MS))


class CliTests(unittest.TestCase):
    def test_explicit_model_required_and_report_is_offline(self):
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ),
            patch("autohedge.env_loader.load_env"),
            patch("autohedge.forecast.cli.httpx.Client") as client,
            redirect_stderr(io.StringIO()),
        ):
            os.environ.pop("AUTOHEDGE_MODEL", None)
            os.environ.pop("AUTOHEDGE_MODEL_FORECAST", None)
            db = ["--db", f"{directory}/f.sqlite3"]
            for extra in (
                [],
                ["--horizon-hours", "0"],
                ["--fee-bps", "nan"],
                ["--symbols", "1"],
                ["--format", "text"],
                ["--watch", "--report"],
                ["--research", "--report"],
                ["--exchange-news", "--report"],
                ["--exchange-news", "--no-news"],
                ["--research", "--max-searches", "0"],
            ):
                with (
                    self.subTest(extra=extra),
                    self.assertRaises(SystemExit),
                ):
                    main([*db, *extra])
            os.environ["AUTOHEDGE_MODEL"] = "ollama_chat/test"
            with (
                patch(
                    "autohedge.forecast.cli.supported",
                    return_value=False,
                ),
                self.assertRaises(SystemExit),
            ):
                main([*db, "--research"])
            self.assertEqual(main([*db, "--report"]), 1)
            Journal(Path(directory) / "f.sqlite3")
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main([*db, "--report"]), 0)
            self.assertEqual(json.loads(out.getvalue())["models"], [])
            client.assert_not_called()


if __name__ == "__main__":
    unittest.main()
