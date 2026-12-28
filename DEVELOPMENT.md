# Fork development guide

This fork is **research-only by default**. The main `AutoHedge.run()` path returns
AI-generated analysis, not executed brokerage/chain transactions. Although
Solana signing helpers exist in `autohedge/tools/ultra_tools.py`, they are NOT
attached to the main agents. Do not put real wallet credentials into the repo.

## Phase 1 foundation

PR #1 (merged as `9027880`) moved agent construction and timestamps into
each analysis cycle. The previous `AutoHedge` object still returned a
cumulative conversation. Each call now returns only its own messages.
`conversation` holds the most recent successful result and is cleared
when another call starts. Use one instance per concurrent caller.

`AutoHedge.run(task)` calls a `ResearchProvider.analyze(task)` once. The
default `SwarmsProvider` builds fresh agents, delegates model routing to
Swarms' LiteLLM backend and requests final text. This preserves the
existing prompts and handoffs without a second completions client.
The legacy list, dict and string output paths still use Swarms Conversation.
Only the research interface is replaceable today.

```python
from autohedge import AutoHedge, ResearchConfig, SwarmsProvider

config = ResearchConfig(sentiment="ollama_chat/llama3.1")
system = AutoHedge(provider=SwarmsProvider(config))
```

### Configuration

Install this checkout with `python -m pip install -e .`. The default
constructor loads `.env` without replacing exported values, then reads
settings once. An injected provider owns its configuration. Set credentials
in the process when injecting one. Keep secrets out of Git and prompts.

| Provider | Example LiteLLM ID | Configuration |
| --- | --- | --- |
| OpenAI | `gpt-4.1` | `OPENAI_API_KEY` |
| Anthropic | `anthropic/claude-sonnet-4-20250514` | `ANTHROPIC_API_KEY` |
| Gemini | `gemini/gemini-2.5-flash` | `GEMINI_API_KEY` |
| DeepSeek | `deepseek/deepseek-chat` | `DEEPSEEK_API_KEY` |
| Ollama | `ollama_chat/llama3.1` | Running server, optional `OLLAMA_API_BASE` |

`AUTOHEDGE_MODEL_<ROLE>` overrides `AUTOHEDGE_MODEL`, which overrides
built-in defaults. Roles are DIRECTOR, SENTIMENT, QUANT, RISK and
EXECUTION. Defaults are `gpt-4.1` except SENTIMENT (`gpt-4o-mini`).
Set the global model for an all-local team and remove cloud overrides.
Empty IDs are errors. IDs are syntax checked. Availability, credentials
and tool support depend on the provider. Use a tool-capable director for
handoffs. Other LiteLLM provider/model identifiers follow the same route.
Set `AUTOHEDGE_ENABLE_EXA=true` and `EXA_API_KEY` to allow paid web
search for sentiment only. Exa sends search queries externally.

Swarms chooses process-wide settings on first import. The factory defaults
to LiteLLM, telemetry off and Swarms logging off to avoid verbose provider
tracebacks. Pre-existing settings and imports take precedence.
Each agent uses one loop, a 60-second model request timeout, zero configured
model retries and one tool attempt. A cycle can involve multiple agents.
These settings are neither a wall-clock deadline nor a spending limit.
Provider exceptions and empty results fail the cycle with `ResearchError`.
Text, including tool errors, remains unverified. No output is a trade signal.
The default tool registry exposes only token search and price lookup.
Legacy signing helpers remain callable directly outside this workflow.

### Structured director research

Call `run_structured` to validate the final director response against
evidence you supply. The existing `run` and CLI retain their text behavior.
The example uses a synthetic observation. Running it sends the task and
source text to the configured provider, which may charge for the request.
Keep private data out of the sources.

```python
from datetime import datetime, timezone
from autohedge import AutoHedge
from autohedge.analysis import Source

now = datetime.now(timezone.utc)
sample = Source(
    source_id="demo:1",
    observed_at=now,
    received_at=now,
    text="Synthetic example. Volume is unchanged over five minutes.",
)
report = AutoHedge().run_structured("Assess volume", [sample])
print(report.model_dump_json())
```

Version 1 uses application-generated UTC timestamps. A successful result
has status `ok`, an assessment, model-reported uncertainty in [0, 1] and
citations identified by unique input IDs. Observation and receipt times
come from the input. IDs must match the supplied set. This validates the
references, but cannot verify that the assessment is factually correct.
Duplicate input IDs, reversed times, naive timestamps and future data
are rejected before a model request. The caller must enforce data freshness.

An empty source list skips the model. Both empty evidence and a model
abstention (JSON null) give `insufficient_evidence`. Malformed output and
unrecognized citations give `invalid_response`. Provider failures give
`provider_error`. All three states omit the assessment. Structured results
stay separate from conversation history and never enter an execution path.

### Offline verification

Run the checks in the activated project environment before pushing or
merging. This fork runs tests locally or in the development container.
It ships no GitHub Actions workflows, including scheduled jobs, automatic
release publishing and PR automation. Keep Python dependency updates
enabled through Dependabot. Adding new workflows can start hosted runners
again if Actions is enabled in the repository settings.

```bash
./scripts/check.sh
```

Unit tests run with the standard library. Integration tests require the
installed project. They block socket connections, exercise real Swarms
and LiteLLM routing with simulated completions and intercept Ollama HTTP.
They verify message isolation, timeouts, failures and tool boundaries.
They do not demonstrate provider availability, strategy returns or fills.

### Prioritized work

1. **Phase 1 next** — extend the director contract to individual agents.
   Count usage per agent including handoffs, enforce daily/monthly
   ceilings before requests and cache by model, prompt and input versions.
2. **Phase 2** — normalize RSS, Binance and DEX Screener events into durable
   storage. Deduplicate, detect stale feeds and replay only data available
   at the decision timestamp.
3. **Phases 3–4** — run local anomaly detection before optional interpretation.
   Keep transfers, swaps and pool liquidity events distinct.
4. **Phase 5** — aggregate evidence into expiring signals with invalidation
   conditions. Default to NO TRADE on missing or conflicting evidence.
5. **Phase 6** — gate every simulated order with independent deterministic
   limits, freshness and token checks, idempotency and a kill switch.
   Model fees, slippage and latency. Compare walk-forward out-of-sample
   results with simple rules and buy-and-hold.
6. **Phase 7** — add operational monitoring, alerts and deployment.
   Live execution requires a separate security review and explicit activation.

## Development safety requirements

- Paper-trade before integrating any live execution.
- Introduce a separate deterministic risk gate before any wallet API call.
- Do not expose wallet signing tools to language-model agents.
- Keep a mandatory explicit live-trading enable switch disabled by default.
- Evaluate historical fill realism, transaction costs and slippage.
- Never commit `.env`, private keys or wallet secrets.
