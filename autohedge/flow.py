"""Offline screening of Binance Spot volume and aggressive taker flow."""

from collections.abc import Sequence
from decimal import Decimal, localcontext
from statistics import median

from autohedge.market import (
    IDLE_SECONDS,
    TradeStore,
    _amount,
    _integer,
    _symbol,
)

WINDOW_MS = 30_000
BASELINE_SIZE = 5
MIN_TAKER_TRADES = 5


def check_thresholds(volume_multiple: int, taker_pct: int):
    if (
        type(volume_multiple) is not int
        or not 2 <= volume_multiple <= 1000
    ):
        raise ValueError(
            "Expected an integer volume multiple from 2 to 1000"
        )
    if type(taker_pct) is not int or not 51 <= taker_pct <= 100:
        raise ValueError(
            "Expected an integer taker percentage from 51 to 100"
        )


def flow_alerts(
    volumes: Sequence[Decimal],
    buys: Decimal,
    trades: int,
    *,
    volume_multiple: int,
    taker_pct: int,
) -> list[str]:
    """Apply the rule to complete windows, oldest first. Shared with replay.

    Buys and trades describe the last window. The caller sets a decimal
    precision that keeps these products exact.
    """
    baseline = median(volumes[:-1])
    current = volumes[-1]
    alerts = []
    if current >= volume_multiple * baseline:
        alerts.append("volume_spike")
    if trades >= MIN_TAKER_TRADES and current >= baseline:
        if buys * 100 >= current * taker_pct:
            alerts.append("buy_pressure")
        elif (current - buys) * 100 >= current * taker_pct:
            alerts.append("sell_pressure")
    return alerts


def assess_flow(
    store: TradeStore,
    symbol: str,
    *,
    as_of_ms: int,
    volume_multiple: int = 3,
    taker_pct: int = 80,
) -> dict:
    """Compare the last closed UTC window to five non-overlapping predecessors."""
    check_thresholds(volume_multiple, taker_pct)
    symbol = _symbol(symbol)
    end = _integer(as_of_ms) // WINDOW_MS * WINDOW_MS
    start = end - (BASELINE_SIZE + 1) * WINDOW_MS
    report = {
        "rule": "binance_spot_flow_v1",
        "symbol": symbol,
        "as_of_ms": as_of_ms,
        "window_ms": WINDOW_MS,
        "end_exclusive_ms": end,
        "volume_multiple": volume_multiple,
        "taker_pct": taker_pct,
        "min_taker_trades": MIN_TAKER_TRADES,
    }

    def unavailable(reason: str) -> dict:
        return {**report, "status": "unavailable", "reason": reason}

    if start <= 0:
        return unavailable("insufficient_history")

    volumes = [Decimal(0)] * (BASELINE_SIZE + 1)
    counts = [0] * len(volumes)
    buys = Decimal(0)
    previous = None
    idle_ms = IDLE_SECONDS * 1000
    trades = store.interval(
        symbol, start_ms=max(0, start - idle_ms), as_of_ms=as_of_ms
    )
    # The adjacent trades bracket the measured range. Neither contributes volume.
    with localcontext() as ctx:
        ctx.prec = 96
        for trade in trades:
            if trade.trade_ms < start:
                previous = trade
                continue
            if previous is None:
                return unavailable("insufficient_history")
            if trade.aggregate_id != previous.aggregate_id + 1:
                return unavailable("aggregate_id_gap")
            if trade.trade_ms - previous.trade_ms > idle_ms:
                return unavailable("trade_time_gap")
            if trade.trade_ms >= end:
                report["right_anchor_id"] = trade.aggregate_id
                break
            if trade.taker_side not in ("buy", "sell"):
                return unavailable("invalid_trade")
            try:
                quantity = Decimal(_amount(trade.quantity))
            except ValueError:
                return unavailable("invalid_trade")
            if "left_anchor_id" not in report:
                report["left_anchor_id"] = previous.aggregate_id
            index = (trade.trade_ms - start) // WINDOW_MS
            volumes[index] += quantity
            counts[index] += 1
            if index == BASELINE_SIZE and trade.taker_side == "buy":
                buys += quantity
            previous = trade
        else:
            return unavailable("missing_end_coverage")

        if not all(counts):
            return unavailable("empty_window")
        baseline = median(volumes[:-1])
        current = volumes[-1]
        sells = current - buys
        alerts = flow_alerts(
            volumes,
            buys,
            counts[-1],
            volume_multiple=volume_multiple,
            taker_pct=taker_pct,
        )

        return {
            **report,
            "status": "alert" if alerts else "normal",
            "alerts": alerts,
            "aggregate_counts": counts,
            "base_volumes": [format(v, "f") for v in volumes],
            "median_base_volume": format(baseline, "f"),
            "volume_ratio": format(current / baseline, ".6f"),
            "taker_buy_base": format(buys, "f"),
            "taker_sell_base": format(sells, "f"),
            "taker_buy_pct": format(buys * 100 / current, ".6f"),
            "taker_sell_pct": format(sells * 100 / current, ".6f"),
        }
