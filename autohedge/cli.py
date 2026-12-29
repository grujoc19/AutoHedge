"""
AutoHedge CLI — welcome screen and interactive REPL.
"""

import argparse
import json
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from rich import box
from rich.columns import Columns
from rich.console import Console
from rich.panel import Panel
from rich.text import Text

from autohedge import AutoHedge, ResearchError

try:
    VERSION = version("autohedge")
except PackageNotFoundError:
    VERSION = "development"

console = Console()

# ASCII art: minimal "hedge" / chart vibe
BANNER_ART = r"""
    ▄▄▄▄▄▄▄
   █████████
  ▐▀▄▄▄▄▄▀▌
     ▀ ▀
  ▄▄ ▀▄▀ ▄▄
"""

TIPS = [
    "Enter a task prompt to run (e.g. 'Analyze NVDA for 50k allocation')",
    "Type 'quit' or 'exit' to leave",
    "Type 'help' or '?' for commands",
]

RECENT_FILE = Path.home() / ".autohedge" / "recent_tasks.txt"
MAX_RECENT = 5


def _get_recent_tasks() -> list[str]:
    if not RECENT_FILE.exists():
        return []
    try:
        lines = RECENT_FILE.read_text().strip().splitlines()
        return [
            ln.strip() for ln in lines[-MAX_RECENT:] if ln.strip()
        ]
    except (OSError, UnicodeError):
        return []


def _append_recent(task: str) -> None:
    try:
        RECENT_FILE.parent.mkdir(parents=True, exist_ok=True)
        recent = _get_recent_tasks()
        if task in recent:
            recent.remove(task)
        recent.append(task)
        RECENT_FILE.write_text("\n".join(recent[-MAX_RECENT:]))
    except (OSError, UnicodeError):
        return


def _welcome() -> None:
    cwd = Path.cwd()
    try:
        cwd_str = cwd.relative_to(Path.home())
        cwd_display = f"~/{cwd_str}"
    except ValueError:
        cwd_display = str(cwd)

    welcome = Text("Welcome to AutoHedge", style="bold orange1")
    subtitle = Text(
        f"v{VERSION} · {cwd_display}",
        style="dim",
    )

    tips_text = Text(
        "Tips for getting started\n", style="bold orange1"
    )
    tips_text.append(" — ".join(TIPS), style="dim")

    recent = _get_recent_tasks()
    recent_heading = Text("Recent activity\n", style="bold orange1")
    if recent:
        recent_body = Text("\n".join(recent[-3:]), style="dim")
    else:
        recent_body = Text("No recent activity", style="dim")

    left = Text()
    left.append(welcome)
    left.append("\n\n")
    left.append(BANNER_ART, style="cyan")
    left.append("\n")
    left.append(subtitle)

    right = Text()
    right.append(tips_text)
    right.append("\n")
    right.append("─" * 50 + "\n", style="dim")
    right.append(recent_heading)
    right.append(recent_body)

    # Two-column layout inside one panel (Claude Code style)
    left_panel = Panel(
        left,
        box=box.MINIMAL,
        padding=(0, 1),
        border_style="dim",
        expand=False,
    )
    right_panel = Panel(
        right,
        box=box.MINIMAL,
        padding=(0, 1),
        border_style="dim",
        expand=True,
    )
    cols = Columns(
        [left_panel, right_panel], expand=True, equal=False
    )
    console.print(
        Panel(
            cols,
            title=f"[bold]AutoHedge v{VERSION}[/]",
            title_align="left",
            border_style="cyan",
            padding=(0, 1),
        )
    )


def run_repl() -> None:
    _welcome()

    while True:
        try:
            prompt = Text("> ", style="bold cyan")
            console.print(prompt, end="")
            line = input().strip()
        except (EOFError, KeyboardInterrupt):
            console.print("\n[dim]Goodbye.[/]")
            break

        if not line:
            continue

        lower = line.lower()
        if lower in ("quit", "exit", "q"):
            console.print("[dim]Goodbye.[/]")
            break

        if lower in ("help", "?", "h"):
            for t in TIPS:
                console.print(f"  [dim]·[/] {t}")
            continue

        # Treat as task prompt
        task = line
        _append_recent(task)
        try:
            system = AutoHedge()
            console.print("[dim]Running...[/]")
            result = system.run(task=task)
            console.print(
                Panel(
                    Text(str(result)[:2000]),
                    title="Result",
                    border_style="green",
                )
            )
        except (ValueError, ResearchError) as exc:
            console.print(Text(f"Error: {exc}", style="red"))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="autohedge",
        description="AutoHedge — interactive REPL for running research and hedging tasks.",
        epilog="""
Commands (when running the REPL):
  <task>     Run a task (e.g. 'Analyze NVDA for 50k allocation')
  help, ?, h Show in-REPL tips
  quit, exit, q  Exit the REPL

Examples:
  autohedge              Start the interactive REPL
  autohedge help         Show this help
  autohedge --help       Show this help
  autohedge --version    Show version
  autohedge compare --help  Compare news classifiers on fixed examples
  autohedge evaluate --help  Measure Binance flow alerts on historical trades
  autohedge forecast --help  Score model forecasts of crypto events with paper trades
  autohedge news --help  Collect or inspect RSS and Atom news
  autohedge dex --help     Collect or inspect DEX Screener pools
  autohedge market --help  Collect or inspect Binance Spot trades
  autohedge web --help     Show forecasts and paper trades in the browser
""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--version",
        "-v",
        action="version",
        version=f"%(prog)s {VERSION}",
        help="Show program version and exit.",
    )
    parser.add_argument(
        "--usage",
        action="store_true",
        help="Print daily model usage and USD estimates as JSON.",
    )
    return parser


def main() -> None:
    """Entry point for the AutoHedge CLI."""
    if sys.argv[1:2] == ["compare"]:
        from autohedge.news.compare import main as compare_main

        sys.exit(compare_main(sys.argv[2:]))
    if sys.argv[1:2] == ["dex"]:
        from autohedge.dex import main as dex_main

        sys.exit(dex_main(sys.argv[2:]))
    if sys.argv[1:2] == ["evaluate"]:
        from autohedge.evaluate import main as evaluate_main

        sys.exit(evaluate_main(sys.argv[2:]))
    if sys.argv[1:2] == ["forecast"]:
        from autohedge.forecast.cli import main as forecast_main

        sys.exit(forecast_main(sys.argv[2:]))
    if sys.argv[1:2] == ["market"]:
        from autohedge.market import main as market_main

        sys.exit(market_main(sys.argv[2:]))
    if sys.argv[1:2] == ["news"]:
        from autohedge.news.collector import main as news_main

        sys.exit(news_main(sys.argv[2:]))
    if sys.argv[1:2] == ["web"]:
        from autohedge.web import main as web_main

        sys.exit(web_main(sys.argv[2:]))
    parser = _build_parser()
    # Treat bare "help" as --help (e.g. "autohedge help")
    if len(sys.argv) == 2 and sys.argv[1].lower() == "help":
        parser.print_help()
        sys.exit(0)
    if parser.parse_args().usage:
        from autohedge.costs import Ledger
        from autohedge.env_loader import load_env

        load_env()
        print(json.dumps(Ledger().summary(), indent=2))
        return
    run_repl()
    sys.exit(0)


if __name__ == "__main__":
    main()
