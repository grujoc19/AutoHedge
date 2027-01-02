"""Deterministic selection of events that deserve a model's attention."""

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from statistics import fmean, median

from autohedge.forecast.market import BAR_MS, Candle
from autohedge.news.feeds import ANNOUNCEMENTS, SOCIAL, NewsItem

MIN_BARS = 500
BASELINE_BARS = 96
VOLUME_RATIO = 5
MOVE_RATIO = 8
MAX_NEWS = 3
MAX_POSTS = 2

NAMES = {
    "AAVE": "Aave",
    "ADA": "Cardano",
    "APT": "Aptos",
    "ARB": "Arbitrum",
    "ATOM": "Cosmos",
    "AVAX": "Avalanche",
    "BCH": "Bitcoin Cash",
    "BNB": "BNB Chain",
    "BTC": "Bitcoin",
    "DOGE": "Dogecoin",
    "DOT": "Polkadot",
    "ENA": "Ethena",
    "ETH": "Ethereum",
    "FIL": "Filecoin",
    "HBAR": "Hedera",
    "ICP": "Internet Computer",
    "INJ": "Injective",
    "LINK": "Chainlink",
    "LTC": "Litecoin",
    "NEAR": "NEAR Protocol",
    "ONDO": "Ondo Finance",
    "OP": "Optimism",
    "PEPE": "Pepe",
    "POL": "Polygon",
    "SHIB": "Shiba Inu",
    "SOL": "Solana",
    "SUI": "Sui",
    "TON": "Toncoin",
    "TRX": "Tron",
    "UNI": "Uniswap",
    "XLM": "Stellar",
    "XRP": "Ripple",
    "ZEC": "Zcash",
}
# Tickers that headlines also use as ordinary capitalized words.
AMBIGUOUS = frozenset(
    "ACT AI ALL AND ANY ARE AT BIG CEO DEFI ETF EU FOR FUN GAS HIGH HOME ID "
    "IN IO IT ME MOVE NEAR NEW NFT NOT OM ONE OP OPEN PEOPLE PUMP RED SEC "
    "SIGN SUN THE TRUMP UK US USD WIN".split()
)
# Tickers that announcements also use as ordinary abbreviations.
ABBREVIATIONS = frozenset("AI API EU NFT US USD VIP".split())
# Project names that are ordinary words when written in lower case.
COMMON_WORDS = frozenset(
    {
        "Avalanche",
        "Cosmos",
        "NEAR Protocol",
        "Optimism",
        "Pepe",
        "Polygon",
        "Ripple",
        "Stellar",
        "Sui",
    }
)


@dataclass(frozen=True)
class Outlook:
    """Unconditional results of holding for one horizon in recent history.

    Outcomes are up or down when the move exceeds the round-trip cost.
    """

    windows: int
    p_up: float
    p_down: float
    mean_up_bps: float
    mean_down_bps: float
    mean_flat_bps: float


@dataclass(frozen=True)
class Features:
    symbol: str
    bar_end_ms: int
    price: float
    return_15m_bps: float
    return_1h_bps: float
    return_4h_bps: float
    return_24h_bps: float
    move_ratio: float
    volume_ratio: float
    taker_buy_pct: float
    outlook: Outlook


@dataclass(frozen=True)
class Link:
    """An article that affects an asset without naming it."""

    article: NewsItem
    relation: str


@dataclass(frozen=True)
class Candidate:
    trigger: str
    features: Features
    news: tuple[NewsItem, ...] = ()
    relation: str | None = None


def _bps(new: float, old: float) -> float:
    return (new / old - 1) * 10_000


def outlook(
    candles: Sequence[Candle], horizon_bars: int, threshold_bps: float
) -> Outlook:
    moves = [
        _bps(later.close, earlier.close)
        for earlier, later in zip(
            candles, candles[horizon_bars:], strict=False
        )
    ]
    up = [m for m in moves if m > threshold_bps]
    down = [m for m in moves if m < -threshold_bps]
    flat = [m for m in moves if abs(m) <= threshold_bps]
    # One pseudo-observation per class avoids claims of impossibility.
    total = len(moves) + 3
    return Outlook(
        windows=len(moves),
        p_up=(len(up) + 1) / total,
        p_down=(len(down) + 1) / total,
        mean_up_bps=fmean(up) if up else threshold_bps,
        mean_down_bps=fmean(down) if down else -threshold_bps,
        mean_flat_bps=fmean(flat) if flat else 0.0,
    )


def measure(
    symbol: str,
    candles: Sequence[Candle],
    *,
    now_ms: int,
    horizon_ms: int,
    threshold_bps: float,
) -> Features | None:
    """Measure one pair, or abstain on short, stale or incomplete history."""
    horizon_bars = horizon_ms // BAR_MS
    end = now_ms // BAR_MS * BAR_MS
    if (
        len(candles) < MIN_BARS
        or candles[-1].open_ms != end - BAR_MS
        or candles[-1].open_ms - candles[0].open_ms
        != (len(candles) - 1) * BAR_MS
    ):
        return None
    last = candles[-1]
    recent = candles[-BASELINE_BARS - 1 : -1]
    usual_volume = median(c.volume for c in recent)
    usual_move = median(abs(_bps(c.close, c.open)) for c in recent)
    if not usual_volume or not usual_move or not last.volume:
        return None
    move = _bps(last.close, last.open)
    return Features(
        symbol=symbol,
        bar_end_ms=end,
        price=last.close,
        return_15m_bps=move,
        return_1h_bps=_bps(last.close, candles[-5].close),
        return_4h_bps=_bps(last.close, candles[-17].close),
        return_24h_bps=_bps(last.close, candles[-97].close),
        move_ratio=abs(move) / usual_move,
        volume_ratio=last.volume / usual_volume,
        taker_buy_pct=last.taker_buy / last.volume * 100,
        outlook=outlook(candles, horizon_bars, threshold_bps),
    )


def mentions(symbol: str, item: NewsItem) -> bool:
    """Match a full project name, a cashtag or an unambiguous ticker."""
    base = symbol.removesuffix("USDT")
    if item.feed in SOCIAL and SOCIAL[item.feed].ticker:
        # A project speaks about its own asset, whatever else it names.
        return SOCIAL[item.feed].ticker == base
    text = f"{item.title}\n{item.summary}"
    ticker = re.escape(base)
    if item.feed in ANNOUNCEMENTS:
        # Project names would confuse RLUSD (Ripple USD) with XRP.
        after = r"(?=[/)])" if base in ABBREVIATIONS else r"(?!\w)"
        return bool(
            re.search(rf"(?<![\w$/]){ticker}{after}", item.title)
        )
    if re.search(rf"\${ticker}(?!\w)", text):
        return True
    if (
        len(base) >= 3
        and base not in AMBIGUOUS
        and re.search(rf"(?<![\w$]){ticker}(?!\w)", text)
    ):
        return True
    name = NAMES.get(base)
    if name is None:
        return False
    pattern = rf"\b{re.escape(name)}\b"
    if base == "BTC":
        # Bitcoin Cash is a different asset.
        pattern += "(?! Cash)"
    elif base == "ETH":
        # The coin, but not the project ether.fi.
        pattern += r"|\bether\b(?!\.fi)"
    flags = 0 if name in COMMON_WORDS else re.IGNORECASE
    return bool(re.search(pattern, text, flags))


def announced(
    symbols: Sequence[str], news: Sequence[NewsItem]
) -> list[str]:
    """Pairs named in official exchange announcements."""
    official = [i for i in news if i.feed in ANNOUNCEMENTS]
    return [
        s for s in symbols if any(mentions(s, i) for i in official)
    ]


def select(
    features: Sequence[Features],
    news: Sequence[NewsItem],
    *,
    busy: frozenset[str] = frozenset(),
    links: Mapping[str, Link] | None = None,
    posts: Sequence[NewsItem] = (),
) -> list[Candidate]:
    """Rank news events first, then unusual bars. Skip pairs still being scored.

    Social media posts never select an asset. They are only added to one that
    independent news or the market already selected.
    """
    found = []
    for item in features:
        if item.symbol in busy:
            continue
        related = tuple(
            entry for entry in news if mentions(item.symbol, entry)
        )[:MAX_NEWS]
        unusual = (
            item.volume_ratio >= VOLUME_RATIO
            and item.move_ratio >= MOVE_RATIO
        )
        link = None if related else (links or {}).get(item.symbol)
        if related or link or unusual:
            said = tuple(
                post for post in posts if mentions(item.symbol, post)
            )[:MAX_POSTS]
            trigger = "+".join(
                name
                for name, active in (
                    ("news", related),
                    ("linked", link),
                    ("social", said),
                    ("market", unusual),
                )
                if active
            )
            found.append(
                Candidate(
                    trigger,
                    item,
                    ((link.article,) if link else related) + said,
                    link.relation if link else None,
                )
            )
    found.sort(
        key=lambda c: (
            # Posts must not help an asset to a better place.
            c.trigger.replace("social+", "")
            not in ("news+market", "linked+market"),
            not {"news", "linked"} & set(c.trigger.split("+")),
            c.relation is not None,
            -c.features.move_ratio,
            c.features.symbol,
        )
    )
    return found
