"""Score the model against base rates and rules on the same events."""

import json
import math
from collections.abc import Callable, Mapping, Sequence
from statistics import fmean, stdev

from autohedge.forecast.model import trust

# Below this many settled forecasts the report withholds a verdict.
MIN_SAMPLE = 200
# Reviews only happen before trades, which are rare.
MIN_REVIEWED = 30
BINS = (0, 0.2, 0.4, 0.6, 0.8, 1.0001)


def outcome(move_bps: float, cost_bps: float) -> int:
    return (move_bps > cost_bps) - (move_bps < -cost_bps)


def brier(p_up: float, p_down: float, result: int) -> float:
    """Squared error over the three outcomes. Zero is perfect, two is worst."""
    return (
        (p_up - (result == 1)) ** 2
        + (p_down - (result == -1)) ** 2
        + (1 - p_up - p_down - (result == 0)) ** 2
    )


def _side(row: Mapping) -> str:
    # Journals from before shorts lack the column or keep it empty.
    return (
        row["side"] if "side" in row.keys() else None  # noqa: SIM118
    ) or "long"


def _hold(row: Mapping) -> float:
    """Net result of buying the asset, whatever was decided."""
    return row["move_bps"] - row["cost_bps"]


def trade_result(row: Mapping) -> float | None:
    """Net result of the chosen side. None for a short without a contract."""
    return row["result_bps"] if _side(row) == "short" else _hold(row)


def control_view(rows: Sequence[Mapping]) -> list[dict]:
    """The same forecasts as answered without web research."""
    view = []
    for r in rows:
        row = dict(r)
        if row.get("control"):
            answer = json.loads(row["control"])
            view.append(
                row
                | {
                    "p_up": answer["p_up"],
                    "p_down": answer["p_down"],
                    "answer": row["control"],
                }
            )
    return view


def _research(done: Sequence[Mapping]) -> dict | None:
    """Paired scores on identical events, with and without web research."""
    rows = control_view(done)
    if not rows:
        return None
    by_id = {r["id"]: r for r in done}
    without, gains = [], []
    for control in rows:
        r = by_id[control["id"]]
        result = outcome(r["move_bps"], r["cost_bps"])
        without.append(
            brier(control["p_up"], control["p_down"], result)
        )
        gains.append(
            without[-1] - brier(r["p_up"], r["p_down"], result)
        )
    interval = (
        1.96 * stdev(gains) / math.sqrt(len(gains))
        if len(gains) > 1
        else math.inf
    )
    gain = fmean(gains)
    verdict = "insufficient_sample"
    if len(gains) >= MIN_SAMPLE:
        verdict = (
            "helps"
            if gain > interval
            else "hurts"
            if gain < -interval
            else "no_measurable_difference"
        )
    return {
        "pairs": len(gains),
        "brier_with": _round(fmean(without) - gain),
        "brier_without": _round(fmean(without)),
        "verdict": verdict,
    }


def _round(value: float | None, digits: int = 4) -> float | None:
    return None if value is None else round(value, digits)


def _interval(values: Sequence[float]) -> list[float] | None:
    if len(values) < 2:
        return None
    margin = 1.96 * stdev(values) / math.sqrt(len(values))
    mean = fmean(values)
    return [round(mean - margin, 2), round(mean + margin, 2)]


def _strategy(
    rows, choose: Callable, value: Callable = _hold
) -> dict:
    net = [value(r) for r in rows if choose(r)]
    return {
        "trades": len(net),
        "mean_net_bps": _round(fmean(net), 2) if net else None,
        "ci95_bps": _interval(net),
        "win_rate": _round(fmean(x > 0 for x in net))
        if net
        else None,
    }


def _attitude(done: Sequence[Mapping]) -> dict | None:
    """Does the model lean towards rises or falls compared with reality?"""
    if not done:
        return None
    results = [outcome(r["move_bps"], r["cost_bps"]) for r in done]
    # Positive: prices did better than the model expected.
    gaps = [
        result - (r["p_up"] - r["p_down"])
        for r, result in zip(done, results, strict=True)
    ]
    verdict = "insufficient_sample"
    if len(gaps) >= MIN_SAMPLE:
        margin = 1.96 * stdev(gaps) / math.sqrt(len(gaps))
        verdict = (
            "too_pessimistic"
            if fmean(gaps) > margin
            else "too_optimistic"
            if fmean(gaps) < -margin
            else "balanced"
        )
    return {
        "expected_up": _round(fmean(r["p_up"] for r in done)),
        "observed_up": _round(results.count(1) / len(done)),
        "expected_down": _round(fmean(r["p_down"] for r in done)),
        "observed_down": _round(results.count(-1) / len(done)),
        "verdict": verdict,
    }


def _discovered(done: Sequence[Mapping]) -> dict | None:
    """Scores for assets that the model found in news not naming them."""
    rows = [
        (r, outcome(r["move_bps"], r["cost_bps"]))
        for r in done
        if r["trigger"].startswith("linked")
    ]
    if not rows:
        return None
    return {
        "settled": len(rows),
        "brier_model": _round(
            fmean(brier(r["p_up"], r["p_down"], x) for r, x in rows)
        ),
        "brier_base_rate": _round(
            fmean(
                brier(r["base_up"], r["base_down"], x)
                for r, x in rows
            )
        ),
    }


def _review(done: Sequence[Mapping]) -> dict | None:
    """Did the trades that the reviewer stopped really do worse?"""
    groups = {"allowed": [], "stopped": []}
    for r in done:
        # Journals from before the reviewer lack the column.
        if "review" in r.keys() and r["review"]:  # noqa: SIM118
            if r["notional"] > 0:
                groups["allowed"].append(r)
            elif r["decision"] == "review_veto":
                groups["stopped"].append(r)
    if not any(groups.values()):
        return None
    verdict = "insufficient_sample"
    if min(map(len, groups.values())) >= MIN_REVIEWED:
        allowed, stopped = (
            [trade_result(r) for r in rows]
            for rows in groups.values()
        )
        gain = fmean(allowed) - fmean(stopped)
        margin = 1.96 * math.sqrt(
            stdev(allowed) ** 2 / len(allowed)
            + stdev(stopped) ** 2 / len(stopped)
        )
        verdict = (
            "helps"
            if gain > margin
            else "hurts"
            if gain < -margin
            else "no_measurable_difference"
        )
    return {
        name: _strategy(rows, lambda r: True, trade_result)
        for name, rows in groups.items()
    } | {"min_sample": MIN_REVIEWED, "verdict": verdict}


def _sides(done: Sequence[Mapping]) -> dict:
    """Longs and shorts apart, once there are shorts."""
    shorts = [
        r for r in done if r["notional"] > 0 and _side(r) == "short"
    ]
    if not shorts:
        return {}
    cost = json.loads(shorts[-1]["short"])["cost_bps"]
    return {
        "model_longs": _strategy(
            done, lambda r: r["notional"] > 0 and _side(r) == "long"
        ),
        "model_shorts": _strategy(
            shorts, lambda r: True, trade_result
        ),
        # Approximate: spot moves without funding and stop-loss. In a falling
        # market this shows how much of the result needed no model.
        "short_every_event": _strategy(
            done, lambda r: True, lambda r: -r["move_bps"] - cost
        ),
    }


def _benchmark(rows, side_cost_bps: float) -> dict | None:
    """BTC and ETH at equal weight, held or filtered by moving averages."""
    if len(rows) < 2:
        return None
    first, last = rows[0], rows[-1]
    trend, weights = 1.0, (0.0, 0.0)
    for now, later in zip(rows, rows[1:], strict=False):
        target = (now["btc_trend"] / 2, now["eth_trend"] / 2)
        turnover = sum(
            abs(a - b) for a, b in zip(target, weights, strict=True)
        )
        moves = (
            later["btc"] / now["btc"],
            later["eth"] / now["eth"],
        )
        growth = 1 + sum(
            w * (m - 1) for w, m in zip(target, moves, strict=True)
        )
        trend *= (1 - turnover * side_cost_bps / 10_000) * growth
        weights = tuple(
            w * m / growth for w, m in zip(target, moves, strict=True)
        )
    hold = (
        last["btc"] / first["btc"] + last["eth"] / first["eth"]
    ) / 2
    return {
        "days": last["day"] - first["day"],
        "trend_filter_pct": round((trend - 1) * 100, 2),
        "hold_pct": round((hold - 1) * 100, 2),
    }


def summarize(snapshot: dict) -> dict:
    """Group by model, horizon and cost. Different questions never mix."""
    rows = snapshot["forecasts"]
    start = snapshot["start_equity"]
    settled = [r for r in rows if r["state"] == "settled"]
    equity = peak = start or 0.0
    drawdown = 0.0
    for r in settled:
        if r["notional"] > 0:
            equity += r["notional"] * trade_result(r) / 10_000
        peak = max(peak, equity)
        drawdown = max(drawdown, 1 - equity / peak if peak else 0)
    groups = {}
    for r in rows:
        key = (r["model"], r["horizon_ms"], r["cost_bps"])
        groups.setdefault(key, []).append(r)
    models = []
    for (model, horizon_ms, cost), members in sorted(groups.items()):
        done = [r for r in members if r["state"] == "settled"]
        results = [outcome(r["move_bps"], cost) for r in done]
        scores = {
            name: fmean(
                brier(r[up], r[down], result)
                for r, result in zip(done, results, strict=True)
            )
            if done
            else None
            for name, up, down in (
                ("model", "p_up", "p_down"),
                ("corrected", "cal_up", "cal_down"),
                ("base_rate", "base_up", "base_down"),
            )
        }
        gains = [
            brier(r["base_up"], r["base_down"], result)
            - brier(r["p_up"], r["p_down"], result)
            for r, result in zip(done, results, strict=True)
        ]
        spread = (
            1.96 * stdev(gains) / math.sqrt(len(gains))
            if len(gains) > 1
            else None
        )
        calibration = []
        for low, high in zip(BINS, BINS[1:], strict=False):
            hits = [
                (r["p_up"], result == 1)
                for r, result in zip(done, results, strict=True)
                if low <= r["p_up"] < high
            ]
            if hits:
                calibration.append(
                    {
                        "forecasts": len(hits),
                        "mean_p_up": _round(
                            fmean(p for p, _ in hits)
                        ),
                        "observed_up": _round(
                            fmean(h for _, h in hits)
                        ),
                    }
                )
        verdict = "insufficient_sample"
        if len(done) >= MIN_SAMPLE:
            edge = fmean(gains)
            if edge - spread > 0:
                verdict = "better_than_base_rate"
            elif edge + spread < 0:
                verdict = "worse_than_base_rate"
            else:
                verdict = "no_measurable_difference"
        models.append(
            {
                "model": model,
                "horizon_hours": horizon_ms / 3_600_000,
                "round_trip_cost_bps": cost,
                "forecasts": len(members),
                "settled": len(done),
                "unpriced": sum(
                    r["state"] == "unpriced" for r in members
                ),
                "verdict": verdict,
                "brier": {k: _round(v) for k, v in scores.items()},
                "current_trust": _round(
                    trust(
                        [
                            (
                                r["p_up"],
                                r["p_down"],
                                r["base_up"],
                                r["base_down"],
                                result,
                            )
                            for r, result in zip(
                                done, results, strict=True
                            )
                        ]
                    )
                ),
                "calibration_up": calibration,
                "attitude": _attitude(done),
                "web_research": _research(done),
                "review": _review(done),
                "discovered": _discovered(done),
                "same_events": {
                    "model_trades": _strategy(
                        done,
                        lambda r: r["notional"] > 0,
                        trade_result,
                    ),
                    **_sides(done),
                    "momentum_rule": _strategy(
                        done, lambda r: r["momentum_long"]
                    ),
                    "buy_every_event": _strategy(
                        done, lambda r: True
                    ),
                },
            }
        )
    decisions = {}
    for r in rows:
        decisions[r["decision"]] = decisions.get(r["decision"], 0) + 1
    side_cost = rows[-1]["cost_bps"] / 2 if rows else 0
    return {
        "schema_version": 1,
        "paper": {
            "start_equity": start,
            "realized_equity": _round(equity, 2) if start else None,
            "return_pct": _round((equity / start - 1) * 100, 2)
            if start
            else None,
            "max_drawdown_pct": _round(drawdown * 100, 2),
            "open_positions": sum(
                r["state"] == "pending" and r["notional"] > 0
                for r in rows
            ),
            "unpriced_positions": sum(
                r["state"] == "unpriced" and r["notional"] > 0
                for r in rows
            ),
        },
        "decisions": decisions,
        "cycles": {row[0]: row[1] for row in snapshot["cycles"]},
        "benchmark": _benchmark(snapshot["benchmark"], side_cost),
        "min_sample": MIN_SAMPLE,
        "models": models,
    }


def render(report: dict) -> str:
    """A German text summary for the terminal."""

    def show(value, suffix="") -> str:
        return "-" if value is None else f"{value:g}{suffix}"

    paper = report["paper"]
    lines = [
        "Paper-Konto (nur abgeschlossene Trades, Spielgeld)",
        f"  Start {show(paper['start_equity'])} USD, "
        f"jetzt {show(paper['realized_equity'])} USD "
        f"({show(paper['return_pct'], ' %')}), "
        f"größter Rückgang {show(paper['max_drawdown_pct'], ' %')}, "
        f"offen {paper['open_positions']}, "
        f"ohne Schlusskurs {paper['unpriced_positions']}",
    ]
    if benchmark := report["benchmark"]:
        lines.append(
            f"  Messlatte über {benchmark['days']} Tage (BTC+ETH): "
            f"Trendfilter {show(benchmark['trend_filter_pct'], ' %')}, "
            f"Halten {show(benchmark['hold_pct'], ' %')}"
        )
    verdicts = {
        "insufficient_sample": f"noch keine Aussage möglich (mindestens {report['min_sample']} abgerechnete Prognosen)",
        "better_than_base_rate": "besser als die historischen Häufigkeiten",
        "worse_than_base_rate": "schlechter als die historischen Häufigkeiten",
        "no_measurable_difference": "kein messbarer Unterschied zu historischen Häufigkeiten",
    }
    effects = {
        "insufficient_sample": "noch keine Aussage möglich",
        "helps": "verbessert die Prognosen",
        "hurts": "verschlechtert die Prognosen",
        "no_measurable_difference": "kein messbarer Unterschied",
    }
    names = {
        "model_trades": "KI-Trades",
        "model_longs": "  davon Käufe",
        "model_shorts": "  davon Shorts",
        "short_every_event": "Jedes Ereignis shorten (ca.)",
        "momentum_rule": "Regel: Kurs steigt seit 1 h",
        "buy_every_event": "Jedes Ereignis kaufen",
    }
    for m in report["models"]:
        scores = m["brier"]
        lines += [
            "",
            f"{m['model']}, {m['horizon_hours']:g} h, "
            f"Kosten {m['round_trip_cost_bps']:g} bp",
            f"  Prognosen {m['forecasts']}, abgerechnet {m['settled']}, "
            f"ohne Kurs {m['unpriced']}",
            f"  Urteil: {verdicts[m['verdict']]}",
            f"  Prognosefehler (kleiner ist besser): KI {show(scores['model'])}, "
            f"KI korrigiert {show(scores['corrected'])}, "
            f"Häufigkeiten {show(scores['base_rate'])}",
            f"  Vertrauen in die KI: {show(m['current_trust'])} (0 bis 1)",
            f"  {'Dieselben Ereignisse':<30}{'Trades':>7}{'Netto bp':>10}{'Gewinner':>10}",
        ]
        if view := m["attitude"]:
            stance = {
                "too_pessimistic": "zu pessimistisch",
                "too_optimistic": "zu optimistisch",
                "balanced": "ausgewogen",
            }.get(view["verdict"], effects["insufficient_sample"])
            lines.insert(
                -1,
                f"  Anstieg erwartet {view['expected_up']:.0%}, "
                f"eingetreten {view['observed_up']:.0%}. "
                f"Rückgang erwartet {view['expected_down']:.0%}, "
                f"eingetreten {view['observed_down']:.0%}. "
                f"Haltung der KI: {stance}",
            )
        if web := m["web_research"]:
            lines.insert(
                -1,
                f"  Internet-Recherche: Fehler mit {show(web['brier_with'])}, "
                f"ohne {show(web['brier_without'])} "
                f"({web['pairs']} Ereignisse), {effects[web['verdict']]}",
            )
        if found := m["discovered"]:
            lines.insert(
                -1,
                f"  Entdeckte Coins: {found['settled']} abgerechnet, "
                f"Fehler KI {show(found['brier_model'])}, "
                f"Häufigkeiten {show(found['brier_base_rate'])}",
            )
        if check := m["review"]:
            effect = {
                "helps": "erkennt schlechte Trades",
                "hurts": "stoppt die besseren Trades",
            }.get(check["verdict"], effects[check["verdict"]])
            lines.insert(
                -1,
                "  KI-Prüfer: "
                + ", ".join(
                    f"{check[key]['trades']} {name} "
                    f"(Netto {show(check[key]['mean_net_bps'])} bp)"
                    for key, name in (
                        ("allowed", "durchgelassen"),
                        ("stopped", "gestoppt"),
                    )
                )
                + f", {effect}",
            )
        for key, row in m["same_events"].items():
            rate = row["win_rate"]
            lines.append(
                f"  {names[key]:<30}{row['trades']:>7}"
                f"{show(row['mean_net_bps']):>10}"
                f"{'-' if rate is None else f'{rate:.0%}':>10}"
            )
    if not report["models"]:
        lines.append("Noch keine Prognosen gespeichert.")
    return "\n".join(lines)
