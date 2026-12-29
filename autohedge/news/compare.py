"""Reproducible, opt-in comparisons using the production news classifier."""

import argparse
import io
import json
import sys
from contextlib import redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from statistics import median
from time import perf_counter

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
)

from autohedge.config import ResearchConfig
from autohedge.costs import SCALE, CycleMeter
from autohedge.env_loader import load_env
from autohedge.market import _symbol
from autohedge.news.classification import (
    MAX_ITEMS,
    SUMMARY_LIMIT,
    TITLE_LIMIT,
    Reference,
    classify_matches,
)
from autohedge.news.feeds import NewsItem
from autohedge.providers import SwarmsProvider

EXAMPLES = Path(__file__).with_name("examples.json")
FIELDS = ("relevance", "sentiment", "assets")
CUTOFF = datetime(2025, 1, 1, tzinfo=timezone.utc)


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    title: str = Field(max_length=TITLE_LIMIT, pattern=r"\S")
    summary: str = Field(default="", max_length=SUMMARY_LIMIT)
    expected: Reference | None = None


def load_cases(path: Path) -> list[Case]:
    with path.open("rb") as stream:
        raw = stream.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError("Case file exceeds 1 MB")
    cases = TypeAdapter(list[Case]).validate_json(raw)
    if not 1 <= len(cases) <= 100:
        raise ValueError("Expected 1–100 test cases")
    return cases


class _DemoProvider(SwarmsProvider):
    """Fixed illustrative responses. No service access or ground truth input."""

    def analyze(self, task: str, *, role=None) -> str:
        second = self.config.sentiment == "demo-b"
        sentiments = [
            "positive",
            "negative",
            "neutral",
            "mixed",
            "unknown",
        ]
        if second:
            sentiments[3] = "negative"
        impacts = [
            "Inflows may increase demand.",
            "Restricted withdrawals could reduce confidence.",
            "No clear directional change.",
            "Selling may add pressure."
            if second
            else "Adoption and selling pressure may offset each other.",
            "No identifiable effect on BTC.",
        ]
        return json.dumps(
            {
                "items": [
                    {
                        "index": i + 1,
                        "relevance": "high" if i < 4 else "unrelated",
                        "sentiment": sentiments[i],
                        "assets": ["BTC"] if i < 4 else [],
                        "potential_impact": impacts[i],
                        "uncertainty": 0.6 if i == 3 else 0.2,
                    }
                    for i in range(5)
                ]
            }
        )


def _summary(
    runs: list[dict], cases: list[Case], repeat: int
) -> dict:
    expected = {
        str(i): case.expected
        for i, case in enumerate(cases, 1)
        if case.expected
    }
    total = len(expected) * repeat
    correct = dict.fromkeys((*FIELDS, "exact"), 0)
    valid = 0
    durations = []
    for run in runs:
        if run["status"] != "ok":
            continue
        if run["model_ms"] is not None:
            durations.append(run["model_ms"])
        for item in run["items"]:
            valid += 1
            label = expected.get(item["source_id"])
            if label is None:
                continue
            hits = {
                "relevance": label.relevance == item["relevance"],
                "sentiment": label.sentiment == item["sentiment"],
                "assets": set(label.assets) == set(item["assets"]),
            }
            for key, hit in hits.items():
                correct[key] += hit
            correct["exact"] += all(hits.values())
    costs = [r["estimated_usd"] for r in runs]
    return {
        "valid": valid,
        "planned": len(cases) * repeat,
        "labeled": total,
        "correct": correct if total else None,
        "median_ms": round(median(durations), 2)
        if durations
        else None,
        "estimated_usd": format(sum(Decimal(c) for c in costs), "f")
        if costs and None not in costs
        else None,
    }


def _run(
    provider: SwarmsProvider, report: dict, articles: list[NewsItem]
) -> dict:
    started = perf_counter()
    result = classify_matches(
        report, articles, CUTOFF, provider=provider
    )
    elapsed = round((perf_counter() - started) * 1000, 2)
    meter = provider.meter
    result.update(
        elapsed_ms=None if meter is None else elapsed,
        model_ms=None,
        estimated_usd=None,
    )
    if meter and meter.charges:
        charges = meter.charges
        result["model_ms"] = round(meter.model_seconds * 1000, 2)
        result["input_tokens"] = sum(i for i, _, _ in charges)
        result["output_tokens"] = sum(o for _, o, _ in charges)
        if all(c is not None for _, _, c in charges):
            result["estimated_usd"] = (
                f"{Decimal(sum(c for _, _, c in charges)) / SCALE:.9f}"
            )
    return result


def compare(
    cases: list[Case],
    models: list[str],
    symbol: str,
    repeat: int,
    *,
    demo: bool = False,
) -> dict:
    # Freeze input order, timestamps and market scenario across every model.
    articles = [
        NewsItem(
            str(i),
            "benchmark",
            None,
            None,
            case.title,
            case.summary,
            CUTOFF,
            CUTOFF,
        )
        for i, case in enumerate(cases, 1)
    ]
    report = {
        "rule": "binance_spot_flow_v1",
        "status": "alert",
        "symbol": symbol,
        "alerts": ["volume_spike"],
    }
    configs = [ResearchConfig(sentiment=name) for name in models]
    outputs = []
    for config in configs:
        runs = []
        for trial in range(1, repeat + 1):
            for start in range(0, len(articles), MAX_ITEMS):
                if demo:
                    provider = _DemoProvider(config)
                else:
                    provider = SwarmsProvider(
                        config, meter=CycleMeter(), now=CUTOFF
                    )
                    print(
                        f"{config.sentiment} • {trial}/{repeat} • {start + 1}–{min(start + MAX_ITEMS, len(cases))}",
                        file=sys.stderr,
                        flush=True,
                    )
                result = _run(
                    provider,
                    report,
                    articles[start : start + MAX_ITEMS],
                )
                runs.append(
                    {**result, "trial": trial, "start": start + 1}
                )
                if result["status"] in {
                    "budget_blocked",
                    "provider_error",
                }:
                    break
            if runs[-1]["status"] in {
                "budget_blocked",
                "provider_error",
            }:
                break
        outputs.append(
            {
                "model": config.sentiment,
                "summary": _summary(runs, cases, repeat),
                "runs": runs,
            }
        )
    return {
        "schema_version": 1,
        "demo": demo,
        "symbol": symbol,
        "repeat": repeat,
        "scenario": "volume_spike",
        "cutoff": CUTOFF.isoformat(),
        "cases": [case.model_dump() for case in cases],
        "models": outputs,
    }


def _text(data: dict) -> str:
    lines = [
        "DEMO • simulated responses"
        if data["demo"]
        else f"{data['symbol']} • volume spike"
    ]
    for i, case in enumerate(data["cases"], 1):
        lines.append(f"#{i} {case['title']}")
    for model in data["models"]:
        s = model["summary"]
        lines.append(
            f"\n{model['model']}   valid {s['valid']}/{s['planned']}   median ms {s['median_ms'] or '—'}   USD {s['estimated_usd'] or '—'}"
        )
        if s["labeled"]:
            lines.append(
                "   ".join(
                    f"{key} {count}/{s['labeled']}"
                    for key, count in s["correct"].items()
                )
            )
        for run in model["runs"]:
            if run["status"] != "ok":
                lines.append(
                    f"  run {run['trial']} from #{run['start']}: {run['status']}"
                )
            for item in run.get("items", []):
                lines.append(
                    f"  {run['trial']} / #{item['source_id']}   {item['relevance']} • {item['sentiment']} • {', '.join(item['assets']) or '—'} • uncertainty {item['uncertainty']}"
                )
                lines.append("    " + item["potential_impact"])
    return "\n".join(
        "".join(c if c.isprintable() else " " for c in line)
        for line in lines
    )


def main(args: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="autohedge compare",
        description="Compare news classifications against one fixed BTCUSDT scenario. Real requests may incur charges.",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--demo",
        action="store_true",
        help="Show two simulated answers offline.",
    )
    mode.add_argument(
        "--model",
        "-m",
        action="append",
        help="Explicit LiteLLM model ID. Repeat to compare models.",
    )
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument(
        "--cases",
        type=Path,
        help="Custom JSON file of 1–100 examples.",
    )
    inputs.add_argument(
        "--headline",
        help="Try one headline without reference labels.",
    )
    parser.add_argument(
        "--symbol",
        type=_symbol,
        default="BTCUSDT",
        help="Use with custom cases or a headline.",
    )
    parser.add_argument(
        "--repeat", type=int, default=1, choices=range(1, 11)
    )
    parser.add_argument(
        "--format", choices=("text", "json", "html"), default="text"
    )
    options = parser.parse_args(args)
    if options.demo and (
        options.cases
        or options.headline is not None
        or options.repeat != 1
    ):
        parser.error("--demo uses the built-in cases once")
    if (
        options.symbol != "BTCUSDT"
        and not options.cases
        and options.headline is None
    ):
        parser.error("Use --cases or --headline for another symbol")
    models = ["demo-a", "demo-b"] if options.demo else options.model
    if len(models) != len(set(models)):
        parser.error("Use distinct model names or --repeat")
    try:
        cases = (
            [Case(title=options.headline)]
            if options.headline is not None
            else load_cases(options.cases or EXAMPLES)
        )
        if not options.demo:
            load_env()
        # SDK diagnostics must not corrupt JSON or HTML output.
        with redirect_stdout(io.StringIO()):
            data = compare(
                cases,
                models,
                options.symbol,
                options.repeat,
                demo=options.demo,
            )
    except ValidationError as exc:
        parser.error(
            f"Invalid case at {exc.errors(include_input=False)[0]['loc']}"
        )
    except OSError as exc:
        parser.error(
            f"Cannot read cases or configuration ({type(exc).__name__})"
        )
    except ValueError as exc:
        parser.error(str(exc))
    if options.format == "json":
        print(json.dumps(data, ensure_ascii=False, indent=2))
    elif options.format == "html":
        from autohedge.news.report import render_html

        print(render_html(data))
    else:
        print(_text(data))
    return int(
        any(
            m["summary"]["valid"] != m["summary"]["planned"]
            for m in data["models"]
        )
    )
