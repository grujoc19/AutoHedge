"""Paper shorts: contract choice, replay, funding, rules and account."""

import json
import tempfile
import unittest
from pathlib import Path

import httpx

from autohedge.forecast.cli import Settings, run_cycle
from autohedge.forecast.events import Outlook
from autohedge.forecast.journal import (
    Account,
    Journal,
    RiskLimits,
    gate,
)
from autohedge.forecast.market import MINUTE_MS, MarketError
from autohedge.forecast.model import Answer, Estimate, estimate
from autohedge.forecast.perps import (
    Contract,
    OkxPerps,
    ShortResult,
    UnknownContract,
)
from autohedge.forecast.report import render, summarize
from autohedge.web.state import collect

try:
    from tests.test_forecast import (
        HOUR,
        NOW,
        FakeMarket,
        FakeProvider,
        item,
        reply,
        verdict,
    )
except ImportError:
    from test_forecast import (
        HOUR,
        NOW,
        FakeMarket,
        FakeProvider,
        item,
        reply,
        verdict,
    )

FALL = item(p_up=0.02, p_down=0.9)
ENTRY = NOW // MINUTE_MS * MINUTE_MS
CONTRACT = "SOL-USD_UM_XPERP-310404"


class Exchange:
    """Answers like the public OKX API."""

    def __init__(self, prices=None, funding=(), **changes):
        self.prices = prices or {}
        self.funding = dict(funding)
        self.next_funding = ENTRY + 30 * HOUR
        self.instrument = {
            "instId": CONTRACT,
            "ruleType": "xperp",
            "state": "live",
            "instCategory": "1",
            "uly": "SOL-USD",
            "expTime": str(ENTRY + 1000 * 24 * HOUR),
        }
        self.ticker = {
            "bidPx": "99.99",
            "askPx": "100.01",
            "volCcy24h": "100000",
        }
        self.rate = "0.0001"
        self.missing = ()
        for key, value in changes.items():
            getattr(self, key).update(value) if isinstance(
                value, dict
            ) else setattr(self, key, value)
        self.perps = OkxPerps(
            httpx.Client(transport=httpx.MockTransport(self.answer))
        )

    def answer(self, request):
        query = request.url.params
        name = request.url.path.removeprefix("/api/v5/")
        if name == "public/instruments":
            data = [{"ruleType": "normal"}, self.instrument]
        elif name == "market/ticker":
            data = [self.ticker]
        elif name == "public/funding-rate":
            past = [t for t in self.funding if t < self.next_funding]
            data = [
                {
                    "fundingRate": self.rate,
                    "fundingTime": str(self.next_funding),
                    "nextFundingTime": str(
                        self.next_funding + 8 * HOUR
                    ),
                    "prevFundingTime": str(max(past, default="")),
                }
            ]
        elif name == "public/funding-rate-history":
            data = [
                {"fundingTime": str(t), "realizedRate": str(rate)}
                for t, rate in self.funding.items()
                if int(query["before"]) < t < int(query["after"])
                and t not in self.missing
            ]
        else:
            assert name == "market/history-mark-price-candles"
            after = int(query["after"])
            first = int(query["before"]) + 1
            assert (after - first) / MINUTE_MS <= 100
            data = []
            for t in range(first, after, MINUTE_MS):
                if t in self.missing:
                    continue
                price = self.prices.get(t, (100, 100, 100))
                opened, high, closed = map(str, price)
                data.append([str(t), opened, high, "1", closed, "1"])
        return httpx.Response(200, json={"code": "0", "data": data})

    def quote(self, **changes):
        return self.perps.quote(
            **{
                "symbol": "SOLUSDT",
                "spot_price": 100.0,
                "now_ms": NOW,
                "horizon_ms": 4 * HOUR,
                "max_spread_bps": 10,
            }
            | changes
        )

    def result(self, hours=4):
        return self.perps.result(
            CONTRACT, ENTRY, ENTRY + hours * HOUR, 5
        )


class ContractTests(unittest.TestCase):
    def test_liquid_contract_with_expected_funding(self):
        self.assertEqual(Exchange().quote(), Contract(CONTRACT, 0.0))
        # Two payments until the exit, both paid by the short.
        found = Exchange(
            rate="-0.0010", next_funding=ENTRY + HOUR
        ).quote(horizon_ms=10 * HOUR)
        self.assertAlmostEqual(found.funding_cost_bps, 20)
        # Income is no reason for a trade.
        found = Exchange(
            rate="0.0010", next_funding=ENTRY + HOUR
        ).quote()
        self.assertEqual(found.funding_cost_bps, 0)

    def test_unsuitable_contracts_are_refused(self):
        for changes in (
            {"instrument": {"uly": "SOLX-USD"}},
            {"instrument": {"instCategory": "3"}},
            {"instrument": {"state": "suspend"}},
            {"instrument": {"ruleType": "normal"}},
            {"instrument": {"expTime": str(ENTRY + 5 * HOUR)}},
            {"ticker": {"askPx": "100.2"}},
            {"ticker": {"volCcy24h": "100"}},
            # Another asset with the same ticker.
            {"ticker": {"bidPx": "90", "askPx": "90.01"}},
        ):
            with self.subTest(changes=changes):
                self.assertIsNone(Exchange(**changes).quote())

    def test_errors_are_named_without_bodies(self):
        for body, error in (
            ({"code": "51001", "data": []}, UnknownContract),
            ({"code": "1", "msg": "secret"}, MarketError),
            ([], MarketError),
            ({"code": "0", "data": [["x"]]}, MarketError),
        ):
            perps = OkxPerps(
                httpx.Client(
                    transport=httpx.MockTransport(
                        lambda _, body=body: httpx.Response(
                            200, json=body
                        )
                    )
                )
            )
            with self.assertRaises(error) as caught:
                perps.result(CONTRACT, ENTRY, ENTRY + HOUR, 5)
            self.assertNotIn("secret", str(caught.exception))


class ReplayTests(unittest.TestCase):
    def test_fall_earns_and_funding_counts_inside_the_period(self):
        end = ENTRY + 4 * HOUR
        result = Exchange(
            {end: (97, 97, 97)},
            {
                ENTRY: 0.5,
                ENTRY + HOUR: 0.0002,
                end: -0.0001,
                end + HOUR: 0.5,
            },
        ).result()
        self.assertEqual(
            (result.entry_price, result.exit_price, result.stopped),
            (100, 97, False),
        )
        self.assertAlmostEqual(result.funding_bps, 1)
        self.assertAlmostEqual(result.gross_bps, 301)

    def test_stop_limits_the_loss_at_the_worse_price(self):
        at = ENTRY + 130 * MINUTE_MS
        for candle, price in (
            ((104, 105, 104.5), 105),
            ((104, 109, 107), 107),
            ((108, 109, 106), 108),
        ):
            result = Exchange(
                {at: candle}, {at + HOUR: -0.5}
            ).result()
            self.assertTrue(result.stopped)
            self.assertEqual(result.exit_price, price)
            self.assertEqual(result.closed_ms, at + MINUTE_MS)
            # Payments after the stop no longer matter.
            self.assertEqual(result.funding_bps, 0)
        self.assertFalse(
            Exchange({at: (104, 104.9, 104)}).result().stopped
        )

    def test_incomplete_data_waits(self):
        due = ENTRY + HOUR
        self.assertIsNone(
            Exchange(missing=(ENTRY + 7 * MINUTE_MS,)).result()
        )
        self.assertIsNone(
            Exchange(funding={due: 0.1}, missing=(due,)).result()
        )
        self.assertIsNone(Exchange(next_funding=due).result())
        with self.assertRaises(UnknownContract):
            Exchange(next_funding=ENTRY + 2400 * HOUR).result()


class RuleTests(unittest.TestCase):
    base = Outlook(900, 0.25, 0.25, 200, -200, 0)

    def value(self, p_up, p_down, base=None, short=30):
        answer = Answer(**item(p_up=p_up, p_down=p_down))
        return estimate(answer, base or self.base, 1, 90, short)

    def test_better_side_is_chosen(self):
        up, down = self.value(0.8, 0.1), self.value(0.1, 0.8)
        self.assertEqual((up.side, down.side), ("long", "short"))
        self.assertAlmostEqual(up.net_bps, 50)
        self.assertAlmostEqual(down.net_bps, 110)
        off = self.value(0.1, 0.8, short=None)
        self.assertEqual(off.side, "long")
        self.assertLess(off.net_bps, 0)

    def test_recent_decline_alone_never_justifies_a_short(self):
        falling = Outlook(900, 0.1, 0.6, 200, -300, 0)
        same = self.value(0.1, 0.6, falling)
        self.assertAlmostEqual(same.net_bps, -30)

    def test_short_needs_a_contract(self):
        limits, account = RiskLimits(), Account(10_000, 0, 0)
        short = Estimate(0.1, 0.8, 100, "short")
        self.assertEqual(
            gate(short, account, limits, halted=False),
            (0.0, "no_contract"),
        )
        with self.assertRaises(ValueError):
            RiskLimits(stop_pct=0)


class FakePerps:
    def __init__(self, result=None, contract=True):
        self.played = result
        self.contract = contract
        self.asked = []

    def quote(self, symbol, spot_price, **_):
        if isinstance(self.contract, Exception):
            raise self.contract
        return Contract(CONTRACT, 2.0) if self.contract else None

    def result(self, *asked):
        self.asked.append(asked)
        if isinstance(self.played, Exception):
            raise self.played
        return self.played


class ShortCycleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.journal = Journal(Path(directory.name) / "f.sqlite3")

    def cycle(self, perps, now=NOW, review=None, shorts=True):
        times = iter((now, now + 20_000))
        self.provider = FakeProvider(reply(FALL), review)
        market = FakeMarket(
            ("SOLUSDT",) if now == NOW else (),
            lambda _, t: 100.0 if t < NOW + HOUR else 97.0,
        )
        return run_cycle(
            market,
            self.journal,
            None,
            self.provider,
            Settings(shorts=shorts),
            perps=perps,
            clock=lambda: next(times),
        )

    def played(self, price=96.0, stopped=False):
        return ShortResult(100.0, price, NOW, stopped, 1.0)

    def test_short_is_reviewed_opened_and_settled(self):
        perps = FakePerps(self.played())
        (made,) = self.cycle(perps)["forecasts"]
        self.assertEqual(
            (made["side"], made["decision"], made["paper_usd"]),
            ("short", "opened", 500),
        )
        data = json.loads(
            self.provider.reviewed[0].split("\nInput:\n")[1]
        )
        self.assertEqual(data["trades"][0]["side"], "short")

        (done,) = self.cycle(perps, NOW + 5 * HOUR)["settled"]
        # 400 from the price, 1 from funding, 30 in costs.
        self.assertAlmostEqual(done["net_usd"], 500 * 371 / 10_000)
        # The spot price still scores the forecast.
        self.assertAlmostEqual(done["move_bps"], -300)
        ((instrument, start, end, stop),) = perps.asked
        self.assertEqual((instrument, stop), (CONTRACT, 5))
        self.assertEqual(end - start, 4 * HOUR)

        report = summarize(self.journal.snapshot())
        self.assertAlmostEqual(
            report["paper"]["realized_equity"], 10_018.55
        )
        rows = report["models"][0]["same_events"]
        self.assertEqual(rows["model_shorts"]["mean_net_bps"], 371)
        self.assertEqual(rows["model_longs"]["trades"], 0)
        self.assertEqual(
            rows["short_every_event"]["mean_net_bps"], 270
        )
        self.assertIn("davon Shorts", render(report))
        state = collect(
            self.journal.path,
            self.journal.path.with_name("none"),
            NOW + 5 * HOUR,
        )["forecasts"]
        self.assertAlmostEqual(state["equity"][-1]["usd"], 10_018.55)
        self.assertEqual(state["items"][0]["side"], "short")
        self.assertEqual(state["items"][0]["short"]["exit_price"], 96)

    def test_loss_reaches_the_daily_limit(self):
        self.cycle(FakePerps())
        self.cycle(FakePerps(self.played(200.0)), NOW + 5 * HOUR)
        answer = Estimate(0.9, 0.0, 100)
        self.assertEqual(
            self.journal.preview(
                answer,
                now_ms=NOW + 5 * HOUR,
                limits=RiskLimits(),
                halted=False,
            ),
            "daily_loss_limit",
        )

    def test_vetoed_short_is_priced_to_judge_the_reviewer(self):
        veto = json.dumps({"items": [verdict(1, "veto", "other")]})
        perps = FakePerps(self.played())
        (made,) = self.cycle(perps, review=veto)["forecasts"]
        self.assertEqual(made["decision"], "review_veto")
        self.cycle(perps, NOW + 5 * HOUR)
        report = summarize(self.journal.snapshot())
        self.assertEqual(
            report["models"][0]["review"]["stopped"]["mean_net_bps"],
            371,
        )
        self.assertEqual(report["paper"]["realized_equity"], 10_000)

    def test_no_contract_or_exchange_means_no_short(self):
        for contract in (None, MarketError("HTTP 500")):
            self.setUp()
            result = self.cycle(FakePerps(contract=contract))
            (made,) = result["forecasts"]
            self.assertEqual(
                (made["decision"], made["paper_usd"]),
                ("no_contract", 0),
            )
            self.assertEqual(self.provider.reviewed, [])
            # The forecast itself is scored without a contract.
            (done,) = self.cycle(FakePerps(), NOW + 5 * HOUR)[
                "settled"
            ]
            self.assertEqual(done["state"], "settled")
            summarize(self.journal.snapshot())

    def test_off_by_default(self):
        self.assertFalse(Settings().shorts)
        (made,) = self.cycle(FakePerps(), shorts=False)["forecasts"]
        self.assertEqual(
            (made["side"], made["decision"]),
            ("long", "edge_below_minimum"),
        )

    def test_outage_waits_and_unknown_contract_closes_unpriced(self):
        self.cycle(FakePerps())
        late = NOW + 50 * HOUR
        outage = FakePerps(MarketError("HTTP 500"))
        self.assertEqual(self.cycle(outage, late)["settled"], [])
        gone = FakePerps(UnknownContract())
        (done,) = self.cycle(gone, late)["settled"]
        self.assertEqual(
            (done["state"], done["net_usd"]), ("unpriced", None)
        )
        paper = summarize(self.journal.snapshot())["paper"]
        self.assertEqual(paper["unpriced_positions"], 1)


if __name__ == "__main__":
    unittest.main()
