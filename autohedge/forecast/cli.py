"""One forecast cycle: settle, scan, ask the model, record paper decisions."""

import argparse
import json
import math
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from autohedge.config import ResearchConfig
from autohedge.forecast.discover import MAX_ARTICLES, discover
from autohedge.forecast.events import (
    Features,
    announced,
    measure,
    select,
)
from autohedge.forecast.guard import clean, suspicious
from autohedge.forecast.journal import Journal, RiskLimits
from autohedge.forecast.market import (
    DAY_MS,
    BinanceCandles,
    Candle,
    MarketError,
)
from autohedge.forecast.model import (
    MAX_CANDIDATES,
    Answer,
    Estimate,
    build_prompt,
    estimate,
    request,
    trust,
)
from autohedge.forecast.perps import OkxPerps
from autohedge.forecast.report import (
    control_view,
    outcome,
    render,
    summarize,
)
from autohedge.forecast.research import (
    Brief,
    investigate,
    supported,
)
from autohedge.forecast.review import (
    Review,
    build_review_prompt,
    review,
)
from autohedge.news.feeds import ANNOUNCEMENTS, SOCIAL, NewsItem
from autohedge.news.store import NewsStore
from autohedge.providers import SwarmsProvider

HOUR_MS = 3_600_000
HISTORY_BARS = 1000
NEWS_MINUTES = 60
BACKGROUND_HOURS = 6
BACKGROUND_ITEMS = 5
TREND_DAYS = (20, 50, 100, 200)
LEADERS = ("BTCUSDT", "ETHUSDT")
# Announcements often concern small coins. Below this 24-hour volume in USDT
# the assumed slippage would be too optimistic.
MIN_ANNOUNCED_VOLUME = 250_000
MAX_ANNOUNCED = 10


@dataclass(frozen=True)
class Settings:
    symbols: int = 60
    horizon_hours: int = 4
    fee_bps: float = 40
    slippage_bps: float = 5
    research_model: str | None = None
    max_searches: int = 25
    review: bool = True
    discovery: bool = True
    shorts: bool = False
    # OKX Europe's fee depends on the account. This is the highest one found.
    short_fee_bps: float = 10
    limits: RiskLimits = field(default_factory=RiskLimits)

    def __post_init__(self):
        if (
            type(self.symbols) is not int
            or not 2 <= self.symbols <= 200
        ):
            raise ValueError("Expected 2 to 200 symbols")
        if (
            type(self.horizon_hours) is not int
            or not 1 <= self.horizon_hours <= 24
        ):
            raise ValueError("Expected a horizon of 1 to 24 hours")
        if (
            not all(
                math.isfinite(x) and 0 <= x <= 1000
                for x in (
                    self.fee_bps,
                    self.slippage_bps,
                    self.short_fee_bps,
                )
            )
            or self.cost_bps <= 0
        ):
            raise ValueError(
                "Expected positive costs up to 1000 bps per side"
            )

        if (
            type(self.max_searches) is not int
            or not 1 <= self.max_searches <= 500
        ):
            raise ValueError("Expected 1 to 500 searches per day")

    @property
    def cost_bps(self) -> float:
        return 2 * (self.fee_bps + self.slippage_bps)

    @property
    def short_cost_bps(self) -> float:
        return 2 * (self.short_fee_bps + self.slippage_bps)

    @property
    def horizon_ms(self) -> int:
        return self.horizon_hours * HOUR_MS


def clock_ms() -> int:
    return time.time_ns() // 1_000_000


def scan(
    market: BinanceCandles,
    settings: Settings,
    now_ms: int,
    fresh: Sequence[NewsItem] = (),
) -> tuple[list[Features], list[str]]:
    """Measure the most traded pairs and those just named by an exchange.

    Skipped pairs are reported by name.
    """
    symbols = market.symbols(settings.symbols)
    symbols += [s for s in LEADERS if s not in symbols]
    if any(item.feed in ANNOUNCEMENTS for item in fresh):
        liquid = market.symbols(None, MIN_ANNOUNCED_VOLUME)
        symbols += [
            s for s in announced(liquid, fresh) if s not in symbols
        ][:MAX_ANNOUNCED]
    measured, skipped = [], []
    for symbol in symbols:
        try:
            candles = market.bars(symbol, "15m", HISTORY_BARS, now_ms)
        except MarketError as exc:
            if str(exc) in ("HTTP 418", "HTTP 429"):
                # Continuing after a rate limit risks an IP ban.
                raise
            candles = []
        features = measure(
            symbol,
            candles,
            now_ms=now_ms,
            horizon_ms=settings.horizon_ms,
            threshold_bps=settings.cost_bps,
        )
        if features:
            measured.append(features)
        else:
            skipped.append(symbol)
    return measured, skipped


def recent_news(
    store: NewsStore | None, now_ms: int
) -> tuple[list[NewsItem], list[NewsItem]]:
    """Fresh items can trigger events. Older ones only add background."""
    if store is None:
        return [], []
    now = datetime.fromtimestamp(now_ms / 1000, timezone.utc)
    items = list(
        store.between(now - timedelta(hours=BACKGROUND_HOURS), now)
    )
    fresh = now - timedelta(minutes=NEWS_MINUTES)
    return [i for i in items if i.published_at >= fresh], items


def withhold(
    *groups: Sequence[NewsItem],
) -> tuple[list[list[NewsItem]], list[str]]:
    """Drop articles that address a model. Return the rest and their titles."""
    flagged = {
        item.source_id: clean(item.title, 200)
        for group in groups
        for item in group
        if suspicious(f"{item.title}\n{item.summary[:1200]}")
    }
    return [
        [i for i in group if i.source_id not in flagged]
        for group in groups
    ], list(flagged.values())


def trend(candles: Sequence[Candle], now_ms: int) -> float | None:
    """Share of moving averages below the last daily close."""
    longest = max(TREND_DAYS)
    if (
        len(candles) < longest
        or candles[-1].open_ms != now_ms // DAY_MS * DAY_MS - DAY_MS
    ):
        return None
    closes = [c.close for c in candles]
    return sum(
        closes[-1] > sum(closes[-n:]) / n for n in TREND_DAYS
    ) / len(TREND_DAYS)


def update_benchmark(
    journal: Journal,
    market: BinanceCandles,
    measured: Sequence[Features],
    now_ms: int,
):
    prices = {f.symbol: f.price for f in measured}
    if journal.has_benchmark(now_ms) or not all(
        s in prices for s in LEADERS
    ):
        return
    weights = [
        trend(market.bars(s, "1d", max(TREND_DAYS), now_ms), now_ms)
        for s in LEADERS
    ]
    if None not in weights:
        journal.save_benchmark(
            now_ms, *(prices[s] for s in LEADERS), *weights
        )


def _own_words(thesis: str) -> str:
    """Earlier answers return to the model and must not carry instructions."""
    return "" if suspicious(thesis, own=True) else clean(thesis, 200)


def track_record(history: Sequence[Mapping]) -> dict:
    """Condensed results the model may learn from. All of them are settled."""
    if not history:
        return {}
    results = [outcome(r["move_bps"], r["cost_bps"]) for r in history]
    count = len(history)
    return {
        "settled": count,
        "mean_p_up": round(
            sum(r["p_up"] for r in history) / count, 3
        ),
        "observed_up": round(results.count(1) / count, 3),
        "mean_p_down": round(
            sum(r["p_down"] for r in history) / count, 3
        ),
        "observed_down": round(results.count(-1) / count, 3),
        "latest": [
            {
                "symbol": r["symbol"],
                "trigger": r["trigger"],
                "event_type": json.loads(r["answer"])["event_type"],
                "thesis": _own_words(
                    json.loads(r["answer"])["thesis"]
                ),
                "p_up": r["p_up"],
                "p_down": r["p_down"],
                "move_bps": round(r["move_bps"]),
            }
            for r in history[-6:]
        ],
    }


def consider(
    answer: Answer,
    features: Features,
    weight: float,
    settings: Settings,
    perps: OkxPerps | None,
    now_ms: int,
) -> Estimate:
    """Value the better side. A promising short needs a real contract."""
    expected = estimate(
        answer,
        features.outlook,
        weight,
        settings.cost_bps,
        settings.short_cost_bps if settings.shorts else None,
    )
    if (
        perps is None
        or expected.side != "short"
        or expected.net_bps < settings.limits.min_net_bps
    ):
        return expected
    try:
        contract = perps.quote(
            features.symbol,
            features.price,
            now_ms=now_ms,
            horizon_ms=settings.horizon_ms,
            # Half the spread is the slippage of each side.
            max_spread_bps=2 * settings.slippage_bps,
        )
    except MarketError:
        contract = None
    if contract is None:
        return expected
    return replace(
        expected,
        contract=contract,
        net_bps=expected.net_bps - contract.funding_cost_bps,
    )


def run_cycle(
    market: BinanceCandles,
    journal: Journal,
    news: NewsStore | None,
    provider: SwarmsProvider,
    settings: Settings,
    *,
    perps: OkxPerps | None = None,
    halted: Callable[[], bool] = lambda: False,
    clock: Callable[[], int] = clock_ms,
) -> dict:
    """Run once. A failed step never turns into a trade."""
    now_ms = clock()
    settled = journal.settle(
        market.price_at, now_ms, perps.result if perps else None
    )
    (fresh, background), withheld = withhold(
        *recent_news(news, now_ms)
    )
    posts = [i for i in background if i.feed in SOCIAL]
    fresh, background = (
        [i for i in group if i.feed not in SOCIAL]
        for group in (fresh, background)
    )
    measured, skipped = scan(market, settings, now_ms, fresh)
    update_benchmark(journal, market, measured, now_ms)
    busy = journal.busy()
    links, discovery = {}, None
    if settings.discovery:
        # Announcements name their assets. Each article is read once.
        readable = [i for i in fresh if i.feed not in ANNOUNCEMENTS]
        unread = journal.unscreened([i.source_id for i in readable])
        articles = [i for i in readable if i.source_id in unread][
            :MAX_ARTICLES
        ]
        idle = [f.symbol for f in measured if f.symbol not in busy]
        if articles and idle:
            found, links = discover(articles, idle, provider)
            if found == "ok":
                journal.mark_screened(
                    [i.source_id for i in articles], now_ms
                )
            discovery = {
                "status": found,
                "articles": len(articles),
                "links": {
                    symbol: link.relation
                    for symbol, link in links.items()
                },
            }
    candidates = select(
        measured, fresh, busy=busy, links=links, posts=posts
    )
    chosen = candidates[:MAX_CANDIDATES]
    detail = {
        "measured": len(measured),
        "skipped": skipped,
        "candidates": len(candidates),
        "not_asked": [
            c.features.symbol for c in candidates[MAX_CANDIDATES:]
        ],
        "settled": settled,
        "forecasts": [],
        **({"withheld_news": withheld} if withheld else {}),
        **({"discovery": discovery} if discovery else {}),
    }
    status = "no_event"
    brief: Brief | None = None
    if chosen and settings.research_model:
        found, brief, searches = investigate(
            chosen,
            model=settings.research_model,
            as_of_ms=now_ms,
            limit=settings.max_searches
            - journal.searches_today(now_ms),
        )
        detail["research"] = {
            "status": found,
            "searches": searches,
            "brief": brief.text if brief else None,
            "sources": list(brief.sources) if brief else [],
        }
    if chosen:
        model = provider.config.forecast
        if brief:
            # A separate record. Trust earned without research does not carry over.
            model += "+web"
            if brief.model != provider.config.forecast:
                model += f":{brief.model}"
        history = journal.history(
            model, settings.horizon_ms, settings.cost_bps
        )
        weight = trust(
            [
                (
                    r["p_up"],
                    r["p_down"],
                    r["base_up"],
                    r["base_down"],
                    outcome(r["move_bps"], r["cost_bps"]),
                )
                for r in history
            ]
        )
        attached = {item.source_id for c in chosen for item in c.news}
        context = {
            "as_of_ms": now_ms,
            "horizon_ms": settings.horizon_ms,
            "threshold_bps": settings.cost_bps,
            "market": [f for f in measured if f.symbol in LEADERS],
            "background": [
                item
                for item in background
                if item.source_id not in attached
            ][:BACKGROUND_ITEMS],
        }

        def ask(
            record: Sequence[Mapping], research: str | None
        ) -> tuple[str, list[Answer]]:
            prompt = build_prompt(
                chosen,
                **context,
                track_record=track_record(record),
                research=research,
            )
            return request(prompt, len(chosen), provider)

        status, answers = ask(history, brief.text if brief else None)
        controls: list[Answer] = []
        if brief and answers:
            # Same events and time, own results, no web research.
            detail["research"]["control"], controls = ask(
                control_view(history), None
            )
        planned = {
            answer.index: (
                candidate,
                answer,
                consider(
                    answer,
                    candidate.features,
                    weight,
                    settings,
                    perps,
                    now_ms,
                ),
            )
            for candidate, answer in zip(
                chosen[: len(answers)], answers, strict=True
            )
        }
        reviews: dict[int, Review] = {}
        trades = {
            index: (candidate, answer, expected.side)
            for index, (
                candidate,
                answer,
                expected,
            ) in planned.items()
            if settings.review
            # The reviewer would read these words. Unread means no trade.
            and not suspicious(
                f"{answer.thesis}\n{answer.invalidation}", own=True
            )
            and journal.preview(
                expected,
                now_ms=now_ms,
                limits=settings.limits,
                halted=halted(),
            )
            == "opened"
        }
        if trades:
            found, reviews = review(
                build_review_prompt(
                    trades,
                    **context,
                    research=brief.text if brief else None,
                ),
                sorted(trades),
                provider,
            )
            detail["review"] = {
                "status": found,
                "trades": len(trades),
            }
        by_index = {control.index: control for control in controls}
        # Entry prices must be later than every model answer.
        created_ms = clock()
        for index, (candidate, answer, expected) in planned.items():
            control = by_index.get(index)
            checked = reviews.get(index)
            row = journal.record(
                candidate,
                answer,
                expected,
                as_of_ms=now_ms,
                created_ms=created_ms,
                model=model,
                horizon_ms=settings.horizon_ms,
                cost_bps=settings.cost_bps,
                short_cost_bps=settings.short_cost_bps,
                trust=weight,
                limits=settings.limits,
                halted=halted(),
                control=control,
                research=brief.as_dict() if brief else None,
                review=checked,
                review_required=settings.review,
            )
            if row is None:
                continue
            detail["forecasts"].append(
                {
                    "symbol": row["symbol"],
                    "trigger": row["trigger"],
                    "event_type": answer.event_type,
                    "p_up": answer.p_up,
                    "p_down": answer.p_down,
                    "trust": round(weight, 3),
                    "expected_net_bps": round(expected.net_bps, 1),
                    "side": row["side"],
                    "decision": row["decision"],
                    "paper_usd": round(row["notional"], 2),
                    "thesis": answer.thesis,
                    "invalidation": answer.invalidation,
                    **(
                        {
                            "without_research": {
                                "p_up": control.p_up,
                                "p_down": control.p_down,
                            }
                        }
                        if control
                        else {}
                    ),
                    **(
                        {
                            "review": checked.model_dump(
                                exclude={"index"}
                            )
                        }
                        if checked
                        else {}
                    ),
                }
            )
    journal.log_cycle(now_ms, status, detail)
    return {
        "as_of": datetime.fromtimestamp(
            now_ms / 1000, timezone.utc
        ).isoformat(),
        "status": status,
        **detail,
    }


def _stopped(reason: str) -> int:
    print(
        json.dumps({"event": "stopped", "reason": reason}),
        file=sys.stderr,
        flush=True,
    )
    return 1


def _poll_news(
    store: NewsStore,
    client: httpx.Client,
    exchanges: bool = False,
    social: bool = False,
):
    """Refresh the selected feeds. Failures reduce coverage, never stop a cycle."""
    from autohedge.news.collector import DEFAULT_FEEDS, poll

    feeds = list(DEFAULT_FEEDS)
    if "@" in os.getenv("AUTOHEDGE_SEC_USER_AGENT", ""):
        feeds.append("sec")
    if exchanges:
        feeds += ANNOUNCEMENTS
    if social:
        feeds += SOCIAL
    for item in poll(feeds, store, client):
        if item["status"] == "error":
            print(
                json.dumps(
                    {
                        "event": "news_error",
                        "feed": item["feed"],
                        "reason": item["reason"],
                    }
                ),
                file=sys.stderr,
                flush=True,
            )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autohedge forecast",
        description="Turn crypto events into scored model forecasts and paper trades. Never places real orders.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--watch",
        action="store_true",
        help="Run at every quarter hour until interrupted.",
    )
    mode.add_argument(
        "--scan-only",
        action="store_true",
        help="Print current events without a model request or stored forecast.",
    )
    mode.add_argument(
        "--report",
        action="store_true",
        help="Print results from the local journal without network access.",
    )
    parser.add_argument(
        "--db", type=Path, default=Path(".autohedge/forecast.sqlite3")
    )
    parser.add_argument("--news-db", type=Path)
    parser.add_argument(
        "--no-news",
        action="store_true",
        help="Use market events only.",
    )
    parser.add_argument(
        "--exchange-news",
        action="store_true",
        help="Also read official OKX listing and delisting announcements. For personal use under the OKX API Agreement.",
    )
    parser.add_argument(
        "--social",
        action="store_true",
        help="Also read a fixed list of domain-verified Bluesky accounts. Posts add evidence but never select an asset.",
    )
    parser.add_argument(
        "--research",
        action="store_true",
        help="Let a Claude, GPT or Gemini model search the web for the cause of each event. Searches cost extra.",
    )
    parser.add_argument(
        "--max-searches",
        type=int,
        default=25,
        help="Web searches per UTC day (1-500, default 25). Forecasts continue without research afterwards.",
    )
    parser.add_argument(
        "--no-discovery",
        action="store_true",
        help="Do not ask the model which other assets a new article affects.",
    )
    parser.add_argument(
        "--no-review",
        action="store_true",
        help="Trade on paper without the second model request that can stop a trade.",
    )
    parser.add_argument(
        "--shorts",
        action="store_true",
        help="Also open paper shorts on OKX X-Perps, without leverage and with a stop-loss. Market data is for personal use under the OKX API Agreement.",
    )
    parser.add_argument(
        "--short-fee-bps",
        type=float,
        default=10,
        help="Fee per side of a short in basis points (default 10).",
    )
    parser.add_argument(
        "--symbols",
        type=int,
        default=60,
        help="Number of most traded pairs to watch (2-200, default 60).",
    )
    parser.add_argument(
        "--horizon-hours",
        type=int,
        default=4,
        help="Forecast and holding period (1-24, default 4).",
    )
    parser.add_argument(
        "--fee-bps",
        type=float,
        default=40,
        help="Fee per side in basis points (default 40).",
    )
    parser.add_argument(
        "--slippage-bps",
        type=float,
        default=5,
        help="Slippage per side in basis points (default 5).",
    )
    parser.add_argument(
        "--format", choices=("json", "text"), default="json"
    )
    return parser


def main(args: list[str]) -> int:
    from autohedge.env_loader import load_env

    parser = _parser()
    options = parser.parse_args(args)
    if options.format == "text" and not options.report:
        parser.error("--format text requires --report")
    if options.research and (options.report or options.scan_only):
        parser.error("--research requires a forecast run")
    if options.exchange_news and (options.report or options.no_news):
        parser.error("--exchange-news requires a run with news")
    if options.social and (options.report or options.no_news):
        parser.error("--social requires a run with news")
    path = options.db.expanduser()
    if options.report:
        try:
            report = summarize(
                Journal(path, read_only=True).snapshot()
            )
        except (OSError, sqlite3.Error) as exc:
            return _stopped(type(exc).__name__)
        print(
            render(report)
            if options.format == "text"
            else json.dumps(report)
        )
        return 0

    load_env()
    try:
        config = ResearchConfig.from_env()
        settings = Settings(
            symbols=options.symbols,
            horizon_hours=options.horizon_hours,
            fee_bps=options.fee_bps,
            slippage_bps=options.slippage_bps,
            research_model=os.getenv(
                "AUTOHEDGE_MODEL_RESEARCH", config.forecast
            ).strip()
            if options.research
            else None,
            max_searches=options.max_searches,
            review=not options.no_review,
            discovery=not options.no_discovery,
            shorts=options.shorts,
            short_fee_bps=options.short_fee_bps,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if (
        not options.scan_only
        and "AUTOHEDGE_MODEL_FORECAST" not in os.environ
        and "AUTOHEDGE_MODEL" not in os.environ
    ):
        parser.error(
            "Set AUTOHEDGE_MODEL_FORECAST to an explicit model, or use --scan-only"
        )
    if settings.research_model and not supported(
        settings.research_model
    ):
        parser.error(
            "--research needs a Claude, GPT or Gemini model. Set AUTOHEDGE_MODEL_RESEARCH"
        )
    stop_file = path.with_name("STOP")
    news_path = options.news_db or Path(
        os.getenv("AUTOHEDGE_NEWS_DB", ".autohedge/news.sqlite3")
    )
    try:
        news = (
            None
            if options.no_news
            else NewsStore(news_path.expanduser())
        )
        with httpx.Client(timeout=15) as client:
            market = BinanceCandles(client)
            # Open shorts are also settled after --shorts was dropped.
            perps = OkxPerps(client)
            if news is not None:
                _poll_news(
                    news,
                    client,
                    options.exchange_news,
                    options.social,
                )
            if options.scan_only:
                now_ms = clock_ms()
                (fresh, background), _ = withhold(
                    *recent_news(news, now_ms)
                )
                posts = [i for i in background if i.feed in SOCIAL]
                fresh = [i for i in fresh if i.feed not in SOCIAL]
                measured, skipped = scan(
                    market, settings, now_ms, fresh
                )
                for c in select(measured, fresh, posts=posts):
                    print(
                        json.dumps(
                            {
                                "trigger": c.trigger,
                                **asdict(c.features),
                                "news": [i.title for i in c.news],
                            }
                        )
                    )
                print(
                    json.dumps(
                        {
                            "event": "scanned",
                            "measured": len(measured),
                            "skipped": skipped,
                        }
                    ),
                    file=sys.stderr,
                )
                return 0
            journal = Journal(path)
            provider = SwarmsProvider(config)
            while True:
                failure = None
                try:
                    result = run_cycle(
                        market,
                        journal,
                        news,
                        provider,
                        settings,
                        perps=perps,
                        halted=stop_file.exists,
                    )
                    print(json.dumps(result), flush=True)
                    if result["status"] not in ("ok", "no_event"):
                        failure = result["status"]
                except MarketError as exc:
                    failure = str(exc)
                    journal.log_cycle(
                        clock_ms(),
                        "market_error",
                        {"reason": failure},
                    )
                    print(
                        json.dumps(
                            {
                                "event": "market_error",
                                "reason": failure,
                            }
                        ),
                        file=sys.stderr,
                        flush=True,
                    )
                if not options.watch:
                    return int(failure is not None)
                # Shortly after the next quarter hour, when its bar is closed.
                time.sleep(900 - time.time() % 900 + 5)
                if news is not None:
                    _poll_news(
                        news,
                        client,
                        options.exchange_news,
                        options.social,
                    )
    except KeyboardInterrupt:
        return 130
    except (MarketError, OSError, sqlite3.Error) as exc:
        return _stopped(
            str(exc)
            if isinstance(exc, MarketError)
            else type(exc).__name__
        )
