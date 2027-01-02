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
built-in defaults. Roles are DIRECTOR, SENTIMENT, QUANT, RISK,
EXECUTION, FORECAST, REVIEW and DISCOVERY. Defaults are `gpt-4.1` except
SENTIMENT (`gpt-4o-mini`). REVIEW and DISCOVERY always follow FORECAST.
Set the global model for an all-local team and remove cloud overrides.
Empty IDs are errors. IDs are syntax checked. Availability, credentials
and tool support depend on the provider. Use a tool-capable director for
handoffs. Other LiteLLM provider/model identifiers follow the same route.
In text mode, set `AUTOHEDGE_ENABLE_EXA=true` and `EXA_API_KEY` to allow
paid web search for sentiment only. Exa sends search queries externally.

Swarms chooses process-wide settings on first import. The factory defaults
to LiteLLM, telemetry off and Swarms logging off to avoid verbose provider
tracebacks. Pre-existing settings and imports take precedence.
Each agent uses one loop, a 60-second model request timeout, zero configured
model retries and one tool attempt. A cycle can involve multiple agents.
The timeout applies to individual requests. See model budgets below.
Provider exceptions and empty results fail the cycle with `ResearchError`.
Text, including tool errors, remains unverified. No output is a trade signal.
The default tool registry exposes only token search and price lookup.
Legacy signing helpers remain callable directly outside this workflow.

### Structured research with selected specialists

By default `run_structured` asks the director once. Choose a subset of
specialists per question using the optional `specialists` argument. Each
selected role makes one independent assessment before the director
synthesizes the validated findings. The example uses synthetic data
and can make three paid model requests. Each selected provider receives
the question and source text. Keep private data out of the sources.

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
report = AutoHedge().run_structured(
    "Assess the volume change and its limitations",
    [sample],
    specialists=("quant", "risk"),
)
print(report.model_dump_json())
```

| Role | Focus |
| --- | --- |
| `sentiment` | News relevance, affected assets and sentiment |
| `quant` | Numerical trends and unusual measurements |
| `risk` | Downside, liquidity and data quality |
| `execution` | Hypothetical fill feasibility, slippage and costs |

The caller controls the order. Repeated or unknown roles are rejected
before any model request. The built-in Swarms agents have no tools in
structured mode, even when Exa is configured. The text API and CLI keep
their existing Swarms delegation behavior. Custom providers receive the
role and output contract in each prompt through `analyze(task)`.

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
`provider_error`. A spending restriction gives `budget_blocked`. Failure
states identify the failing role in `failed_role` when available and
omit all assessments. The first failure stops the remaining requests.
Already completed calls still count toward the budget.

Successful reports contain the director assessment and a `specialists`
array with each requested role's own assessment, uncertainty, citations
and timestamp. The application assigns the role and attaches these
records. Only the director receives other agents' findings. They remain
interpretations and cannot be cited as sources. Structured results stay
separate from conversation history and never enter an execution path.

### Model usage and budgets

The built-in Swarms provider accounts for director and specialist calls,
including parallel handoffs. Run `autohedge --usage` for JSON totals by
UTC day, agent, model and status. This command makes no model requests.
The ledger stores token counts and USD estimates without prompts,
responses or keys. Custom providers must implement their own controls.

- Set `AUTOHEDGE_DAILY_USD` and/or `AUTOHEDGE_MONTHLY_USD` to nonnegative
  decimal USD values with up to nine fractional digits. Both are unset
  by default. Zero blocks priced models. Local Ollama is assumed to cost
  zero on loopback. Remote Ollama endpoints and explicit cloud tags are
  unpriced. Exa is disabled under any limit because search has separate fees.
- The default SQLite file is `.autohedge/usage.sqlite3` relative to the
  working directory. Use the same absolute `AUTOHEDGE_USAGE_DB` path and
  limits for all processes sharing a budget. Keep it on persistent local
  storage. Changing or deleting the file starts a separate budget. An
  unavailable ledger aborts the request.
- Before a model call, one SQLite transaction checks both caps and reserves
  the full advertised input window plus the agent output limit at the
  highest listed LiteLLM text rates. This can block a short request to a
  large-context model. On success, reported token counts replace this hold
  with an `estimated` charge. The UTC date at reservation determines the
  accounting period. Crashes (`reserved`) and incomplete counts
  (`unconfirmed`) retain the hold. Unknown prices (`unpriced`) show null
  USD and block further paid calls under an applicable limit.
- Rates, context limits and token usage depend on provider metadata.
  Estimates exclude provider-specific charges, hardware and taxes. Set
  hard financial caps with the provider. A budget denial raises
  `BudgetError` on the text path, even if a delegated agent was blocked.

### Local analysis cache

`AUTOHEDGE_CACHE_TTL_SECONDS` defaults to 0 (off). A positive value enables
up to 64 successful structured responses per AutoHedge instance in memory.
The key includes the research configuration, ordered roles, question, schema,
source IDs, times and text. A hit returns `cached=true` with the original
generation time and no additional model charge. Use a short TTL appropriate
for the data. A fresh instance starts empty. Text requests, Exa-enabled
research, errors and abstentions are never cached.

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

## Phase 2 news collection

Install the checkout again after updating to pick up `defusedxml`. Run
`autohedge news` for one pass, or `autohedge news --watch 300` for a foreground
process with a five-minute pause between passes. Stop with Ctrl+C. Repeat
`--feed NAME` to choose a subset. Collection and local inspection use no
model keys. Respect each publisher's terms and request limits.

| Name | HTTPS destination | Selection |
| --- | --- | --- |
| `coindesk` | `www.coindesk.com` | Default |
| `blockbeats` | `api.theblockbeats.news` | Explicit opt-in |
| `fed` | `www.federalreserve.gov` | Default |
| `ethereum` | `blog.ethereum.org` | Default |
| `sec` | `www.sec.gov` | Explicit opt-in |
| `okx-listings` | `www.okx.com` | Explicit opt-in |
| `okx-delistings` | `www.okx.com` | Explicit opt-in |

For the SEC provide an identifying `AUTOHEDGE_SEC_USER_AGENT` with a
contact email in the environment, then use `autohedge news --feed sec`.
Only the SEC request receives this value. `autohedge forecast` adds the SEC
feed whenever the contact is set.

The feeds of The Block, Cointelegraph and Decrypt work technically but are
excluded. Checked on 29 December 2026, the terms of the first two prohibit
processing their content with AI, and Decrypt allows only noncommercial use
without automated collection. Check CoinDesk's current terms before any
commercial use. The Ethereum feed uses the English path
`/en/feed.xml` directly. CoinDesk, the Fed and Ethereum were verified
with live data and form the default selection. Use `--feed blockbeats`
to try the original feed explicitly. The development proxy rejected that host.
The alternative host `api.blockbeats.cn` returned "Invalid App Key" for the
same path, so the collector does not send requests to it.
SEC still needs an identifying contact to test.

### Exchange announcements

`autohedge forecast --exchange-news` adds both OKX feeds. They use the
documented public endpoint without an account or key.

- **Terms:** the [OKX API Agreement](https://www.okx.com/en-eu/help/okx-api-agreement)
  (read on 29 December 2026) allows connecting your own language model. It
  limits use to personal, non-commercial purposes and prohibits passing the
  data on. Section 9.2 ties the license to an own OKX account, while 9.4
  also covers public access without one. Decide whether this fits your use
  before enabling it.
- **Region:** OKX filters public responses by IP address. Tests ran from
  the United States. Results in the EU can differ. OKX names
  `eea.okx.com` as the API domain for EU accounts, which is not used here.
- **Small coins:** announcements rarely concern the most traded pairs. The
  scan therefore adds up to ten Binance pairs named in announcements of the
  last hour if they traded at least 250,000 USDT in 24 hours. Real slippage
  on such pairs can exceed the assumed 5 bps.
- **Matching:** only tickers in the title count. OKX publishes no text
  beyond the title. `--research` can look up the details.

Other exchanges were checked and left out. KuCoin's terms prohibit
systematic collection. Bybit's terms could not be retrieved. Binance offers
announcements only with a personal API key. For Coinbase and Kraken no
official announcement API was found.

A look at 51 past announcements (June 2025 to December 2026) for coins that
still trade on Binance, measured from ten minutes after publication over
four hours and relative to BTC, before costs:

| Category | Events | Median | Mean |
| --- | --- | --- | --- |
| Listings | 35 | +9 bps | +20 bps |
| Delistings | 16 | -82 bps | -107 bps |

Buying every listing would not cover 90 bps of costs. Delistings fell, but
[shorts](#shorts) need a listed contract, which such coins often lack. The
sample is small and omits coins
that Binance has removed.

### Collection behavior

- Each pass makes at most one GET per selected feed with a 15-second
  network inactivity timeout. Requests use identity encoding, no redirects
  and a 2 MiB response limit. The collector does not visit article URLs.
  It rejects DTDs and parses inline markup as text.
- Each checked feed emits one JSON line with the check time and result.
  Successful snapshots report new rows, duplicates, skipped entries and
  the newest usable publication time. A one-shot pass exits 1 if any feed
  failed. Other feeds still run. Watch mode requires a pause of at least
  60 seconds and honors Retry-After for HTTP 429 and 503 in the current
  process. The fallback delay for these statuses is five minutes.
- The collector supports RSS 2.0 and Atom. Items require a title and an
  explicit, timezone-aware publication timestamp no later than receipt.
  An Atom update time alone cannot establish publication. A feed with no
  usable items reports an error. Complete snapshots save ETag and
  Last-Modified with the rows for conditional requests after restarts.
- Deduplication uses the article URL across feeds, stripping fragments,
  UTM, gclid and fbclid. GUIDs are scoped to a feed. Without either field
  the key derives from feed, publication time and title. The first stored
  copy wins. Revisions and syndicated copies with unrelated URLs and IDs
  require separate handling.

### Local inspection and research

The default path is `.autohedge/news.sqlite3` relative to the working
directory. Set `AUTOHEDGE_NEWS_DB` or pass `--db PATH` for a persistent
location. Run `autohedge news --latest 10` to print the most recent rows
without making network requests. Choose one database path for the
collector and readers. There is no automatic expiration.

```python
from datetime import datetime, timezone
from pathlib import Path
from autohedge.news import NewsStore

store = NewsStore(Path(".autohedge/news.sqlite3"))
cutoff = datetime.now(timezone.utc)
items = store.recent(limit=10, as_of=cutoff)
sources = [item.as_source() for item in items]
```

A replay sees only rows both published and received at or before the
cutoff. First-run backfills are unavailable before their local receipt.
`as_source()` carries the stable ID, feed name, title, summary and UTC
times into the structured research API. A separate call to
`run_structured` sends this evidence to the selected models and may incur
charges. Selection, freshness and the correctness of news claims remain
the caller's responsibility.

## Phase 2 market data

Install the checkout again to pick up `websockets`. The collector uses the
[public Binance Spot stream](https://github.com/binance/binance-spot-api-docs/blob/master/web-socket-streams.md)
at `wss://data-stream.binance.vision/ws/<lowercase-symbol>@aggTrade`.
The network must allow WebSocket upgrades over TLS on port 443. Local tests
cover WebSocket delivery and recovery. A live BTCUSDT check received three
consecutive aggregate IDs and replayed all three from SQLite.

- `autohedge market` waits for one new BTCUSDT aggregate trade. Use
  `--symbol ETHUSDT` to change the pair and `--limit 10` to stop after ten
  new rows. Duplicates do not count toward the limit.
- `autohedge market --symbol ETHUSDT --watch` runs in the foreground until
  interrupted or a terminal failure. Monitor disk usage during long runs.
  The database grows without automatic retention.
- `autohedge market --symbol ETHUSDT --latest 10` reads local rows newest
  first without a connection. Pass `--db PATH` to override the default
  `.autohedge/market.sqlite3` for collection or inspection.

Each JSON line on stdout represents an aggregate trade for one taker order.
Price (quote per base unit) and quantity (base units) retain the original
decimal strings. When the buyer is the maker, the taker side is `sell`.
The key is the symbol and aggregate ID. Repeated IDs preserve the first
receipt. Trade, exchange event and local receipt times are Unix milliseconds
in UTC. For historical analysis, `TradeStore.recent(symbol, limit, as_of_ms=t)`
requires both the exchange event and the local receipt to be at or before
`t`. Keep the machine clock synchronized.

The collector writes gap and reconnect notices to stderr. Forward jumps in
aggregate IDs trigger a warning, including across restarts. There is no
automatic backfill. Treat intervals with gaps as incomplete. A trade more
than 30 seconds old, an event over five seconds ahead, malformed data or
30 seconds without a frame causes a reconnect. Quiet pairs can reach the
same timeout. Retry delays are 1, 2, 4, 8 and 16 seconds. A new trade after
60 seconds on a connection resets the retry counter. HTTP 4xx responses
stop collection immediately. The collector uses no models, account endpoints
or order APIs.

### DEX Screener snapshots

`autohedge dex --chain CHAIN --pair POOL` makes one public HTTPS GET to
[`api.dexscreener.com/latest/dex/pairs/{chainId}/{pairId}`](https://docs.dexscreener.com/api/reference).
Use a lowercase chain ID and the address of a specific liquidity pool.
The collector normalizes 20-byte EVM addresses to lowercase and preserves
case for Base58 addresses of 32–44 characters. These checks cover format
only. Verify pool and token identities independently. The collector has no
wallet access and needs no API key or model service.

- A successful request must yield one matching pool with a positive native
  price. Each JSON line records chain, DEX, pool, base and quote addresses,
  native and USD prices, USD liquidity, five-minute and 24-hour volume,
  five-minute price change in percent and five-minute buy and sell counts.
  Decimal metrics are strings. Unavailable optional metrics are JSON
  `null`. Rolling windows overlap, so adding them double-counts activity.
- `received_ms` is the local UTC Unix time in milliseconds after reading
  the response. The upstream data may have been cached. Pool creation time
  cannot establish the age of a quote. Each poll records a separate
  observation, even when values repeat.
- Use `--latest N` to read the newest 1–10000 local observations offline.
  For point-in-time queries, `SnapshotStore.recent(chain, pair, limit,
  as_of_ms=t)` includes only rows received by `t`. SQLite defaults to
  `.autohedge/dex.sqlite3`. Use `--db PATH` for another location and plan
  for disk growth during continuous collection.
- `--watch SECONDS` waits 30–86400 seconds between successful requests.
  Each request has a 15-second network inactivity timeout, a 512 KiB body
  limit and no redirects. A failed request, including HTTP 429, stops the
  run with a diagnostic on stderr and exit code 1. Respect provider limits
  before restarting. No stale row is emitted as a fresh observation.

The README's Ethereum example returned a live Uniswap WETH/USDC snapshot.
Its addresses, metrics and receipt time matched the offline SQLite replay.

## Phase 3 liquidity screen

Run `autohedge dex --chain CHAIN --pair POOL --check-liquidity` against
the collector's existing SQLite file. Use `--db PATH` if needed. This is
a one-shot, read-only check. It requires no network, LLM or API key. It
writes a JSON report to stdout and leaves the observations unchanged.

The `dex_liquidity_drop_v1` rule uses the six most recent receipts at or
before the evaluation time. The default cutoff is the local clock. For
reproducible replay, pass `--as-of-ms T` with a UTC Unix timestamp in
milliseconds, for example a prior report's `as_of_ms`. The chain, pool
and list of receipt times (newest first) identify the source rows.

1. Require one DEX and consistent base and quote addresses throughout.
   Each interval must be 30–120 seconds inclusive. The newest receipt
   must be at most 120 seconds old at the cutoff. Missing or invalid
   liquidity, an incomplete window or a zero median prevents evaluation.
2. Take the median of the **five earlier** USD liquidity readings. The
   median reduces the influence of a single outlier. Compare the latest
   value to that reference with decimal arithmetic before rounding.
3. Return `alert` when the decline reaches `--drop-pct` (an integer from
   1 through 100, default 20), otherwise return `normal`. The signed
   `change_pct` is rounded to six decimal places for display. A reported
   zero against a positive reference is a 100% drop. Both successful
   outcomes exit 0. Check the JSON status to tell them apart.
4. An unusable window returns `unavailable` with a reason and exits 1.
   A missing database or SQLite failure emits a diagnostic on stderr and
   exits 1. The check never creates a missing database.

The 20% threshold and five-observation baseline are initial research
settings. They have no measured false-positive rate yet. Several polls
may reflect one cached quote. Asset repricing can lower USD liquidity
without a withdrawal, and a sustained change can enter the rolling
baseline. An alert alone cannot establish an on-chain event or authorize
a trade. Repeating the check can return the same alert.

## Phase 3 Binance flow screen

`autohedge market --symbol BTCUSDT --check-flow` runs once against the
existing SQLite file in read-only mode. Pass `--db PATH` for a custom
location. No network request, model call or order is involved. The JSON
report uses rule `binance_spot_flow_v1`. Reproduce a report by passing
its `as_of_ms` to `--as-of-ms` and using the same symbol, data and thresholds.

### Windows and evidence

The cutoff defaults to the current UTC Unix time in milliseconds. Both
exchange event time and local receipt must be at or before that cutoff.
The screen floors the cutoff to a UTC 30-second boundary. It groups by
exchange trade time into six consecutive half-open intervals ending at
that boundary. A trade exactly on a boundary belongs to the next window.

For coverage, require a trade before the first window and another at or
after the last window's end. These two trades contribute no volume. Their
aggregate IDs bracket the evidence for the selected symbol. IDs must be
consecutive in trade-time order and adjacent trades at most 30 seconds
apart. Missing coverage, an empty window, invalid quantities or unknown
taker sides yield `unavailable` with a reason and exit code 1. Just after a
boundary the next trade may still be in transit. Quiet pairs may never
satisfy coverage. A missing database produces a diagnostic on stderr.

### Research alerts

The arrays `aggregate_counts` and `base_volumes` run from oldest to newest.
Each aggregate contributes its base quantity once. For BTCUSDT this is BTC.
A buyer taking liquidity counts toward buys and a seller taking liquidity
toward sells. These are executed trades, independent of resting book depth.

- `volume_spike` requires the final window to reach at least three times
  the median volume of the five preceding windows. Change the multiple
  with `--volume-multiple N` (integer, 2–1000).
- `buy_pressure` or `sell_pressure` requires a single taker side to account
  for at least 80% of the final window's volume. Set `--taker-pct PCT`
  (integer, 51–100) to change that threshold. Require at least five
  aggregate trades and volume at least equal to the prior median to
  limit alerts on small samples.

The screen compares decimal amounts before rounding shares and ratios for
display. A successful evaluation exits 0. Inspect `status` for `normal` or
`alert` and `alerts` for every triggered rule. These thresholds are initial
research settings. Short windows can be noisy and a few large orders can
dominate the result. Predictive value and false-positive rates remain
unmeasured. Repeating the check can return the same alert.

## Phase 3 flow evaluation

`autohedge evaluate` replays Binance's official daily aggregate trade
archives through the flow rule and measures the price moves that follow.
The live check and the replay share `flow_alerts`. A test compares both at
every window boundary, including gaps and missing IDs. No model is used and
no order is placed.

### Data

`--start` and `--end` select an inclusive range of UTC days. `--download`
fetches missing files from the public bucket behind `data.binance.vision`
into `.autohedge/binance` (change it with `--data DIR`). Without it the
command stays offline. Every run checks each archive against Binance's
SHA-256 file. A missing, damaged or malformed day stops the run with exit
code 1 instead of shortening the sample. The archives contain exchange
times but no local receipt times, so they are never written to the live
trade database.

### Method

1. A window becomes known with the first trade after its end, the same
   evidence the live check needs. Windows with gaps are not evaluated.
2. The simulated entry is the first trade at least `--latency-ms` (default
   1000) after that. Exits follow 60, 300, 900 and 3600 seconds after the
   entry target. A price arriving over 30 seconds late counts as unknown.
3. `buy_pressure` counts as long and `sell_pressure` as short. Spot
   accounts cannot open shorts, so the latter measures information only.
   `volume_spike` has no direction. It is judged by the size of the move.
4. While a simulated position is open, further alerts of that type are
   skipped. Each rule and horizon is measured separately.

| Field | Meaning |
| --- | --- |
| `mean_bps`, `ci95_bps` | Mean move in the alert's direction before costs and its approximate 95% interval |
| `excess_bps` | The same mean minus the market's average drift in all windows |
| `net_bps` | Mean after `--fee-bps` (default 10) and `--slippage-bps` (default 1), charged on entry and exit |
| `hit_rate`, `net_hit_rate` | Share of moves above zero and above costs |
| `ratio_to_baseline` | Average absolute move after a volume spike relative to all windows |

Fills use the last traded price plus the assumed slippage, not order book
quotes. The interval treats events as independent and is too narrow when
moves cluster. Eight combinations of direction and horizon are tested per
run, so an occasional interval excluding zero is expected by chance. Keep
separate periods for choosing thresholds and for confirming them.

### First results

Default thresholds on BTCUSDT and ETHUSDT for 2026-10-01 to 2026-11-30,
one run per calendar month. The table shows the mean move in basis points
in the alert's direction before costs, with its 95% interval.

| Sample | Alert | 60 s | 300 s | 3600 s |
| --- | --- | --- | --- | --- |
| BTCUSDT October | `buy_pressure` | 0.18 [0.10, 0.27] | 0.27 [0.01, 0.53] | -0.61 [-3.00, 1.79] |
| BTCUSDT October | `sell_pressure` | 0.23 [0.14, 0.31] | 0.23 [-0.06, 0.51] | 1.09 [-1.45, 3.63] |
| BTCUSDT November | `buy_pressure` | -0.01 [-0.15, 0.14] | -0.43 [-0.89, 0.03] | -5.16 [-9.51, -0.81] |
| BTCUSDT November | `sell_pressure` | 0.20 [0.04, 0.37] | 0.07 [-0.44, 0.57] | 4.52 [0.18, 8.85] |
| ETHUSDT October | `buy_pressure` | -0.03 [-0.15, 0.10] | 0.14 [-0.21, 0.50] | -3.01 [-6.59, 0.56] |
| ETHUSDT October | `sell_pressure` | 0.06 [-0.06, 0.17] | 0.06 [-0.32, 0.44] | 2.26 [-1.50, 6.02] |
| ETHUSDT November | `buy_pressure` | -0.12 [-0.31, 0.08] | -0.24 [-0.90, 0.43] | -6.28 [-11.70, -0.86] |
| ETHUSDT November | `sell_pressure` | 0.12 [-0.06, 0.30] | 0.34 [-0.26, 0.93] | 0.86 [-4.79, 6.52] |

- **No usable edge.** Across all horizons including 900 seconds, no
  interval reaches beyond 12 bps in either direction. The assumed round
  trip costs 22 bps, so trading with or against the alerts loses money.
- The clearest effect, about 0.2 bps after 60 seconds on BTCUSDT, is far
  below any realistic cost. The larger one-hour means mostly reflect the
  market's drift in that month (`excess_bps`).
- `volume_spike` fires in 10–12% of all windows and pressure alerts in
  15–23%. These are not rare events. Average moves after a spike were no
  larger than after an ordinary window (ratios 0.92 to 1.02).
- Stricter thresholds (multiple 10, taker share 95%) on October data did
  not change the conclusion.

These two months do not rule out an effect in other markets, in rarer
events or in combination with news. The alerts alone must not feed the
signal engine as directional evidence.

## Phase 5 forecast core

`autohedge forecast` tests one question: does a language model understand
crypto events well enough to beat trading costs? The model only supplies
probabilities. Selection, valuation, position size and settlement are code.

### One cycle

1. **Settle** due forecasts. Entry is the open of the first full minute
   after the model answered, exit is the open one horizon later. A price
   more than five minutes late, or missing for a day, closes the forecast
   as `unpriced`. The report counts these separately.
2. **Scan** the most traded USDT pairs on public Binance market data (no
   account). An event is a fresh news item naming the asset, or a closed
   15-minute bar with at least 5 times the median volume and 8 times the
   median move of the previous 24 hours. Pairs with an unsettled forecast
   are skipped. Incomplete histories are skipped and named.
3. **Ask** one model about up to five events in one request. It sees the
   measurements, matching news, BTC and ETH, background headlines of the
   last six hours and its own settled results. For each event it returns
   `p_up` and `p_down`, the event type, novelty, whether the move is priced
   in, a thesis and what would disprove it. Up and down mean a move larger
   than the round-trip cost. One invalid item rejects the whole answer.
4. **Correct** the probabilities. `trust` runs from 0 to 1 and scales the
   model's deviation from the asset's base rate. It starts at 1 and is
   refitted from all settled forecasts of the same model, horizon and cost.
5. **Value** them with the asset's own historical move sizes, minus costs
   and minus any recent upward drift. A model that repeats base rates
   therefore never trades.
6. **Gate** the paper position. Long only unless `--shorts` is set, 5% of realized equity, at most
   ten open positions, at least 20 bps expected net gain, no new positions
   after losing 3% in a UTC day or while a `STOP` file exists next to the
   journal. Forecasts continue and are scored in every case.
7. **Review** each trade the gate would allow, in one further request.
   See [below](#trade-review).

Defaults are a 4-hour horizon, 40 bps fee and 5 bps slippage per side.
Change them with `--horizon-hours`, `--fee-bps` and `--slippage-bps`.
Results with different settings or models are never mixed. The starting
equity of 10,000 USD is fixed in the journal, `.autohedge/forecast.sqlite3`.

A failed or blocked model call stores its status and no forecast. The next
cycle continues in `--watch` mode. A rate limit ends the current scan.

### Discovery

Code only recognizes assets that an article names. Before the selection, one
request per cycle therefore reads up to 15 new articles and returns assets
they affect indirectly, such as partners or tokens of the same ecosystem.

- **Output:** article numbers, tickers of watched pairs and one of six fixed
  categories. Unknown tickers are dropped. At most three assets per cycle
  become events with the trigger `linked`.
- **Effect:** a link only starts a normal forecast. The same rules and the
  review decide about a purchase.
- **Once per article:** a failed request is repeated while the article is
  less than an hour old. No request is made without new articles.
- **Control:** the report scores `linked` forecasts separately.

`--no-discovery` switches it off. `AUTOHEDGE_MODEL_DISCOVERY` selects another
model.

### Social media

`--social` reads the public Bluesky API without an account. Bluesky's
`robots.txt` allows this. Most platforms were ruled out: X charges 0.005 USD
per post read and Reddit requires an approved application.

- **Fixed accounts:** `SOCIAL` in `autohedge/news/feeds.py` pins each account
  to its permanent ID and its own web domain. Posts are rejected once the
  domain no longer confirms the account. There is no search or hashtag.
- **Own words only:** reposts, replies, quoted texts and posts with
  moderation labels are ignored, including the author's request not to show
  them without a login.
- **Evidence only:** a post never selects an asset and is not read by the
  discovery step. It is added when independent news or the market already
  selected the asset. A project can only speak about its own asset.
- **Low coverage:** on 2027-01-01 only 18 of 83 checked project domains had
  an account and few of them still posted. Expect little effect.

A verified account can still be taken over or advertise. That is why posts
need independent confirmation. Before adding an account, check the domain on
the project's website and take the ID from `app.bsky.actor.getProfile`.

### Foreign texts

Headlines, posts and web pages can contain instructions for a model. No
filter detects every attack, so prompt injection cannot be ruled out. The
design limits what a successful attack can achieve.

1. **No powers:** models have no tools for orders, wallets, files or
   settings. Only the web research can search. Answers must match a fixed
   format and invalid ones are discarded.
2. **Fixed limits:** a deceived model can at most cause a paper trade of 5%
   that passes the gate and the review. Position count and daily loss are
   limited by code.
3. **Withholding:** `autohedge/forecast/guard.py` drops articles that address
   a model, use names from the answer formats, hide text in invisible
   characters or mix alphabets within a word. They are listed in the cycle
   and on the web page. Web research with such text is discarded.
4. **Cleaning:** remaining texts lose invisible and direction-changing
   characters and are shortened.
5. **No chain:** discovery passes on no free text. If a forecast repeats
   instructions, it is neither reviewed nor bought and its text does not
   return in later prompts.

None of 822 stored articles and posts was withheld by mistake.

### Shorts

`--shorts` lets the paper account profit from falling prices. The forecast
already contains `p_down`, so no further model request is needed.

- **Contract:** OKX X-Perps, cash-settled futures with funding and a
  five-year expiry. Code reads only public OKX data. A contract needs
  250,000 USD daily volume, a spread of at most 10 bps (twice the assumed
  slippage) and a price within 3% of Binance Spot. Otherwise the decision
  is `no_contract`. On 2027-01-02 this left 24 of the 40 most traded pairs.
- **Choice:** both sides are valued with the same probabilities and the
  better one goes to the gate. Recent downward drift is deducted from a
  short, just as upward drift is from a purchase.
- **Costs:** 10 bps fee (`--short-fee-bps`) and 5 bps slippage per side.
  Funding the short is expected to pay is deducted before the decision,
  expected income is ignored. Settlement uses the actual payments.
- **No leverage:** the margin equals the position. Size, position count,
  daily loss limit, `STOP` file and review apply as for purchases.
- **Stop-loss:** 5% above the entry, checked against every minute of the
  contract's mark price. The exit is the worst of stop, open and close of
  that minute, because a stop guarantees no price. The result is booked at
  the end of the horizon, so the daily loss limit reacts only then.
- **Scoring:** the Binance price still scores every forecast. The report
  lists purchases and shorts separately, next to shorting every event. That
  figure ignores funding and stops. It shows how much a falling market
  alone would have earned.
- **Outage:** a short stays open until OKX data is available again. It
  becomes `unpriced` if the contract is gone or data is missing for a day.

In a check over 24 hours the contracts for BTC and ENA moved within 0.03
percentage points of Binance Spot.

#### Perpetual futures in Austria

Checked on 2027-01-02, neither legal nor tax advice. Only relevant for live
trading, which does not exist here.

- **Access:** Austrian retail clients need a provider licensed under MiFID
  II. OKX Europe (Malta) offers [X-Perps][x-perps] to retail clients in the
  EEA. Kraken offers [perpetual futures][kraken] through its Cypriot
  company. Both require an appropriateness test. Neither page names Austria
  separately.
- **Leverage:** the Austrian regulator requires [50% margin][fma] for
  contracts for difference on virtual currencies, a leverage of 2:1. ESMA
  considers perpetual futures [likely to be in scope][esma]. Providers
  still advertise 10:1. Without leverage the question does not arise.
- **Tax:** the special rate of 27.5% does [not apply][estg27a] to
  unsecuritized derivatives unless an Austrian institution voluntarily
  withholds the tax. Foreign providers' profits therefore fall under the
  progressive income tax. Losses cannot be [offset][estg27] against income
  taxed at the special rate, such as spot crypto gains.
- **Automation:** OKX documents a separate [API address][okx-api] for the
  EEA with a demo mode. Nothing here uses it.

[x-perps]: https://www.okx.com/en-eu/learn/okx-x-perps-mifid-regulated-crypto-futures-derivatives-europe
[kraken]: https://support.kraken.com/articles/perpetual-contract-specifications-for-clients-in-the-eea
[fma]: https://www.ris.bka.gv.at/GeltendeFassung.wxe?Abfrage=Bundesnormen&Gesetzesnummer=20010637
[esma]: https://www.esma.europa.eu/sites/default/files/2026-02/ESMA35-243228190-8024_-_Public_statement_on_derivatives_in_scope_of_the_CFD_product_intervention_measures.pdf
[estg27a]: https://www.ris.bka.gv.at/NormDokument.wxe?Abfrage=Bundesnormen&Gesetzesnummer=10004570&Paragraf=27a
[estg27]: https://www.ris.bka.gv.at/NormDokument.wxe?Abfrage=Bundesnormen&Gesetzesnummer=10004570&Paragraf=27
[okx-api]: https://my.okx.com/docs-v5/en/

### Trade review

A second request receives the same evidence and the forecaster's thesis. It
looks for a concrete flaw: old news, a different asset, a move that already
happened, a weak source, contradictions or unsupported claims.

- **Only a brake:** the reviewer can stop a paper trade. It cannot start
  one or change probabilities, sizes or rules.
- **No review, no trade:** a failed, unfunded or invalid review is stored
  as `review_failed`. The forecast itself is kept and scored.
- **Model:** the forecast model unless `AUTOHEDGE_MODEL_REVIEW` names
  another. A different model is more likely to notice different mistakes.
- **Cost:** no request without a trade. The ledger lists it as `Reviewer`.
- **Control:** stopped trades (`review_veto`) are priced like all others.
  The report compares their net result with the allowed ones and withholds
  a verdict below 30 settled trades in each group.

`--no-review` switches it off.

### Web research

`--research` adds one request before the forecast. The model searches the
web for the cause of each event and writes a short brief. The next request
sees the brief as untrusted data. Neither request can reach orders, wallets
or risk rules. A brief with suspicious instructions is discarded.

- **Models:** Claude, GPT and Gemini through the provider's own search. The
  forecast model is used unless `AUTOHEDGE_MODEL_RESEARCH` names another,
  so a local forecast model can use hosted research.
- **Evidence:** links and search counts come from the provider's metadata.
  A brief written without any search is discarded. Briefs and links are
  stored with each forecast.
- **Control:** the model also answers the same events without the brief.
  This answer is scored but never traded. The report compares both on
  identical events and withholds a verdict below 200 pairs. Researched
  forecasts have their own track record and trust (`MODEL+web`).
- **Limits:** at most one search more than there are events, five per
  request and `--max-searches` per UTC day (default 25). Gemini offers no
  limit per request, so one request can exceed the daily limit.
- **Costs:** the ledger lists the agent `Researcher` with tokens and search
  fees. A failed request keeps its full reservation and counts its full
  search allowance.
- **Failure:** without usable research the cycle makes a normal forecast.

Manipulated pages can still mislead the model. The fixed paper rules bound
the damage and the control reveals whether research helps.

### Reading the report

`--report` works offline. The Brier score measures squared forecast error,
lower is better. The comparison with `base_rate` shows whether the model
knows anything beyond past frequencies. `attitude` compares the expected
with the observed share of rises and falls. It shows whether the model is
too pessimistic or too optimistic. `same_events` compares its trades
with buying every event and with a momentum rule. The benchmark follows
BTC and ETH, held or filtered by four moving averages, from the first day.
No verdict is given below 200 settled forecasts. Events cluster in time, so
the intervals are optimistic even then.

Do not backtest a language model on past events. It may remember them from
training. Only forecasts recorded before the outcome count.

### Web interface

`autohedge web` serves one page from Python's standard library. The browser
code has no dependencies or external requests.

- **Read-only:** it opens the forecast and news databases read-only and
  sums up the usage ledger. No route writes, starts a model, trades or
  returns credentials. The bot runs separately.
- **Local only:** the server always listens on `127.0.0.1` and rejects
  other host names, so websites cannot read it through DNS rebinding. There
  is no login. Do not forward the port to a network.
- **Untrusted text:** headlines, model answers and research appear as plain
  text. Only `http` and `https` addresses become links. A content security
  policy blocks foreign and inline scripts.
- **Same numbers:** the account and verdicts come from the function behind
  `--report`. The page lists the latest 200 forecasts and names the total.
- **Status:** the bot counts as active for 25 minutes after its last
  recorded cycle.

Use `--port`, `--db` and `--news-db` to change the defaults.

### Checks on real market data

September to November 2026, 60 pairs, official Binance archives. Exit
prices were interpolated within 15-minute bars.

- The event rule finds about 24 events per day. The average 4-hour move
  afterwards is 2.2%, compared with 1.4% normally. Thresholds were chosen
  by event frequency, not by profit.
- Simple rules do not profit from these events. Buying each of 2,156
  events gained 6 bps on average before costs (interval -13 to +24) and
  lost 84 bps after 90 bps of costs. Any edge must come from the model.
- A simulated model giving confident random answers lost its trust (from 1
  to about 0.2) within six days, after three to seven paper trades. A model
  repeating base rates opened none.

These runs test the mechanism. They say nothing about a real model.

## Phase 3 news context

Use `--with-news` on `market --check-flow` or `dex --check-liquidity`.
The original market report remains intact. A new `news_context` object
reports the outcome. The lookup opens the news database read-only and
never visits article links or calls a model. Choose a file with
`--news-db PATH`, then `AUTOHEDGE_NEWS_DB` or the default
`.autohedge/news.sqlite3`. The separate `--db` option still selects
the market database.

The time window starts `--news-minutes` before the market cutoff
(default 60, range 1–1440). AutoHedge requires both publication and
first local receipt within the window, with publication no later than
receipt. It excludes articles first fetched after the cutoff even when
their original publication was earlier.

- For Binance the cutoff is the exclusive end of the completed trade
  window. The last eligible instant is one microsecond before it.
- For DEX Screener the cutoff is the inclusive receipt time of the
  newest snapshot in the comparison. The actual change may have occurred
  earlier. The local receipt cannot establish when it happened on-chain.

For replay, reuse the market report's `as_of_ms`, thresholds, news
settings and original local data. The context includes the exact inclusive
UTC boundaries. The time of a later replay never extends the lookup.
The Python helper `autohedge.news.context.news_context(report, path,
minutes=60, terms=("BTC", "Bitcoin"))` accepts either original report.

Without a term filter the only matching criterion is time. Repeat
`--news-term` for alternative literal words or phrases (at most ten,
each up to 80 characters). Matching ignores case, checks word boundaries
in titles and summaries and runs before the five-item limit. A search
for BTC therefore excludes WBTC. No automatic mapping from pool addresses
to project names is assumed.

| Context status | Meaning |
| --- | --- |
| `matched` | Up to five items, newest publication first. Each includes its source ID, feed, title, link, both timestamps and matched terms. `truncated` indicates additional matches. |
| `empty` | No eligible items in the local store. Feed coverage may be incomplete or stale. |
| `skipped` | No market alert. The news database was never opened. |
| `unavailable` | The CLI could not read the requested context. It preserves the alert and exits 1. |

When publication times tie, later receipts come first, then descending
source IDs. Headlines are untrusted publisher text. A match does not
establish relevance, sentiment, causation or a trading opportunity.

## Phase 3 news classification

`--classify-news` includes the local news lookup on `market --check-flow`
and `dex --check-liquidity`. It accepts the same news options and
historical cutoffs. The Python equivalent is `news_context(report, path,
classify=True)`. Plain `--with-news` remains offline. An alert with at
least one match is required before requesting a model.

Set `AUTOHEDGE_MODEL_SENTIMENT` or the global `AUTOHEDGE_MODEL` in the
process or private `.env`. The sentiment override takes precedence.
This feature requires explicit model selection to avoid silently using a
paid default. For local inference, start Ollama with the selected model
installed and set the sentiment ID to `ollama_chat/llama3.1` or another
installed chat model. Check that `OLLAMA_API_BASE` targets the intended
server. A model running on a personal computer is only accessible from
processes that can reach that computer.

The tool-free Swarms sentiment role receives one batch of up to five
articles, even if Exa is enabled for interactive research. The prompt
includes the market identifiers, rule, alert labels where available,
news cutoff, feed names, timestamps, up to 300 title characters and up
to 1,200 summary characters per article. The lookup never follows article
links. Only use a provider authorized to receive this data. The existing
model ledger and daily and monthly budgets apply. Repeating the command
can trigger another billable request. No classification cache is used.

### Reading the report

Look for `news_context.classification` on a completed lookup. A successful
batch has `status=ok`, schema version 1, the selected model, UTC generation
time and one item per article. Join each item to the local news context by
`source_id`. The application assigns the source ID after checking that all
article indexes appear exactly once. A missing, repeated or invented index
invalidates the entire batch.

| Field | Interpretation |
| --- | --- |
| `relevance` | High, medium, low, unrelated or unknown for the monitored market |
| `sentiment` | Positive, negative, neutral, mixed or unknown |
| `assets` | Up to ten distinct uppercase ticker candidates, possibly empty |
| `potential_impact` | Short hypothesis about market effects |
| `uncertainty` | Model estimate from 0 (certain) to 1 (unknown) |
| `text_truncated` | Whether the input title or summary was shortened |

No alert skips the lookup. An empty lookup skips inference. A failed
classification keeps the original alert and matches, emits a status and
exits 1. Possible statuses are `not_configured`, `configuration_error`,
`budget_blocked`, `provider_error`, `invalid_response` and
`insufficient_evidence` (the model returned JSON null). The classifier
makes no automatic repair request.

The cutoff limits which articles enter the prompt. Models can have
knowledge acquired later, and a fresh classification can differ on replay.
For historical evaluation preserve the original output and respect its
`generated_at`. Schema validation cannot establish factual accuracy,
asset identity, causation or confidence calibration. No classification
changes the original alert or authorizes an order.

## Model comparison

`autohedge compare` takes one or more explicit `--model` IDs or the
offline `--demo`. It never changes the configured production model.
Use `--format text`, `--format json` or `--format html`. Each real run
invokes the existing classifier with a fixed UTC time, volume spike and
market symbol. Keep the case order and batch size consistent. The default
BTCUSDT cases are synthetic examples with illustrative reference labels.
For another market specify `--symbol` plus `--headline` or `--cases`.

The comparator sends only the article fields to the classifier alongside
the common market scenario. Reference labels stay with the scorer.
Each model processes the same ordered batches of up to five articles for
1–10 trials. The valid count covers all planned items. Each accuracy
denominator counts all planned labeled items across trials, including
failed and skipped predictions. Exact matches require equal sentiment,
relevance and asset sets. Review the impact text and uncertainty manually.
Use independent human labels before drawing conclusions.

The JSON report retains per-batch timing, usage, validated answers and
failures. `model_ms` measures time inside the metered agent call, including
provider latency. `elapsed_ms` includes local orchestration and accounting.
The median uses successful model requests only. Different batch lengths,
cold starts and provider caching can affect comparisons. Cost totals use
only this run's settled estimates. Missing pricing or missing token
counts leave the estimate unknown. Standard ledger budgets apply.
A provider or budget failure stops the affected candidate. Partial runs
exit 1 and retain the other results. Invalid arguments exit 2.
See [MODELLVERGLEICH.md](MODELLVERGLEICH.md) for examples in German.

## Prioritized work

1. **Phase 1 verification** — compare estimates with actual provider
   invoices before relying on budgets in continuous operation.
2. **Phase 2 follow-up** — revisit BlockBeats access and supply an SEC
   contact before testing the optional news feeds. Check the coverage of
   the OKX announcements from the EU.
3. **Phase 3 completion** — feed DEX pool alerts into the forecast core,
   which already stores events once and links them to news. The flow screen has been
   [evaluated](#phase-3-flow-evaluation) and shows no usable edge on its
   own. Treat it as context and test every new detector the same way.
   The liquidity screen still needs a longer collected history, since DEX
   Screener offers no archive. Compare local classifications with
   human-reviewed news and check uncertainty calibration before using
   scores for escalation.
   **Phase 4** — keep transfers, swaps and pool liquidity events distinct.
4. **Phase 5** — run the [forecast core](#phase-5-forecast-core) with a real
   model and `--research` until at least 200 forecasts settle. Then add wallet and pool
   events as further evidence and check whether each improves the score.
5. **Phase 6** — extend paper trading with volatility-based sizing,
   liquidity and token safety checks. Add a portfolio backtest for the
   rule-based trend benchmark.
6. **Phase 7** — add operational monitoring, alerts and deployment.
   Live execution requires a separate security review and explicit activation.

## Development safety requirements

- Paper-trade before integrating any live execution.
- Introduce a separate deterministic risk gate before any wallet API call.
- Do not expose wallet signing tools to language-model agents.
- Keep a mandatory explicit live-trading enable switch disabled by default.
- Evaluate historical fill realism, transaction costs and slippage.
- Never commit `.env`, private keys or wallet secrets.
