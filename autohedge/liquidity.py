"""Offline screening of reported DEX pool liquidity. No execution logic."""

from decimal import Decimal, InvalidOperation, localcontext
from itertools import pairwise
from statistics import median

from autohedge.dex import SnapshotStore, _address, _chain, _timestamp

BASELINE_SIZE = 5
MIN_INTERVAL_MS = 30_000
MAX_INTERVAL_MS = 120_000
DEFAULT_DROP_PCT = 20


def assess_liquidity(
    store: SnapshotStore,
    chain: str,
    pair: str,
    *,
    as_of_ms: int,
    drop_pct: int = DEFAULT_DROP_PCT,
) -> dict:
    """Compare one recent receipt to five earlier receipts for this pool."""
    if type(drop_pct) is not int or not 1 <= drop_pct <= 100:
        raise ValueError(
            "Expected an integer drop percentage from 1 to 100"
        )
    chain, pair = _chain(chain), _address(pair)
    rows = store.recent(
        chain, pair, BASELINE_SIZE + 1, as_of_ms=_timestamp(as_of_ms)
    )
    times = [row.received_ms for row in rows]
    report = {
        "rule": "dex_liquidity_drop_v1",
        "chain": chain,
        "pair": pair,
        "as_of_ms": as_of_ms,
        "threshold_pct": drop_pct,
        "received_ms": times,
    }

    def unavailable(reason: str) -> dict:
        return {**report, "status": "unavailable", "reason": reason}

    if len(rows) < BASELINE_SIZE + 1:
        return unavailable("insufficient_history")
    if as_of_ms - times[0] > MAX_INTERVAL_MS:
        return unavailable("stale_snapshot")
    for newer, older in pairwise(times):
        if not MIN_INTERVAL_MS <= newer - older <= MAX_INTERVAL_MS:
            return unavailable("irregular_sampling")
    if (
        len({(r.dex, r.base_address, r.quote_address) for r in rows})
        != 1
    ):
        return unavailable("pool_identity_changed")

    amounts = []
    for row in rows:
        if row.liquidity_usd is None:
            return unavailable("missing_liquidity")
        try:
            value = Decimal(row.liquidity_usd)
        except (InvalidOperation, TypeError):
            return unavailable("invalid_liquidity")
        if (
            not value.is_finite()
            or value < 0
            or abs(value.adjusted()) > 60
        ):
            return unavailable("invalid_liquidity")
        amounts.append(value)

    current = amounts[0]
    baseline = median(amounts[1:])
    if baseline == 0:
        return unavailable("zero_baseline")

    # Compare before rounding. DEX values may exceed the default 28 digits.
    with localcontext() as ctx:
        ctx.prec = 256
        alert = current * 100 <= baseline * (100 - drop_pct)
        change = (current - baseline) * 100 / baseline
    return {
        **report,
        "status": "alert" if alert else "normal",
        "dex": rows[0].dex,
        "base_address": rows[0].base_address,
        "quote_address": rows[0].quote_address,
        "liquidity_usd": str(current),
        "median_usd": str(baseline),
        "change_pct": format(change, ".6f"),
    }
