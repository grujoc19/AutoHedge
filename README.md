# AutoHedge

[![Join our Discord](https://img.shields.io/badge/Discord-Join%20our%20server-5865F2?style=for-the-badge&logo=discord&logoColor=white)](https://discord.gg/VapjxpSyHC3) [![Subscribe on YouTube](https://img.shields.io/badge/YouTube-Subscribe-red?style=for-the-badge&logo=youtube&logoColor=white)](https://www.youtube.com/@kyegomez3242) [![Connect on LinkedIn](https://img.shields.io/badge/LinkedIn-Connect-blue?style=for-the-badge&logo=linkedin&logoColor=white)](https://www.linkedin.com/in/kye-g-38759a207/) [![Follow on X.com](https://img.shields.io/badge/X.com-Follow-1DA1F2?style=for-the-badge&logo=x&logoColor=white)](https://x.com/swarms_corp)


This fork provides **research-only market analysis**. The director can delegate
to sentiment, quantitative, risk and hypothetical order analysts. Their text
does not authorize trades. The research pipeline has no wallet, broker or
paper execution connection. Never supply wallet credentials.

## Quick start

Use Python 3.10+ from the root of this checkout. Install this fork locally.

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -e .
./scripts/check.sh
```

For interactive research, configure a provider in your environment or a
private `.env` using [.env.example](.env.example). The default models use
OpenAI. To use a running Ollama server with a tool-capable model already
installed, run the following in a shell without per-agent overrides.

```bash
AUTOHEDGE_MODEL=ollama_chat/llama3.1 autohedge
```

For structured results, call `run_structured(task, sources)`. Add
`specialists=("quant", "risk")` to request two independently cited
assessments before the director's synthesis. See the
[Python example](DEVELOPMENT.md#structured-research-with-selected-specialists).

Run `autohedge --usage` to see per-agent token totals and estimated USD
charges. Optional daily and monthly model budgets and the in-memory
structured analysis cache are described in [DEVELOPMENT.md](DEVELOPMENT.md).

Web search is opt-in. Without external inputs the model has no reliable
current market data. See [DEVELOPMENT.md](DEVELOPMENT.md) for provider
settings, offline checks, limitations and the phased architecture.

---

## Collect public news

The collector reads RSS and Atom feeds into a local SQLite database. It
runs independently of models, research prompts and wallet tools.

```bash
autohedge news --feed fed --feed coindesk
autohedge news --latest 5
autohedge news --watch 300
```

The last command polls until interrupted. See [news collection](DEVELOPMENT.md#phase-2-news-collection)
for feed selection, network requirements, replay and limitations.

## Collect public Binance Spot trades

Collect five new aggregate trades for one symbol, then inspect them offline.

```bash
autohedge market --symbol BTCUSDT --limit 5
autohedge market --symbol BTCUSDT --latest 5
```

The public market data stream requires no API key. The collector writes
JSON lines and saves trades locally. See [market data](DEVELOPMENT.md#phase-2-market-data)
for continuous collection, connection limits and gaps.

## Screen Binance volume and buying or selling pressure

Run `autohedge market --symbol BTCUSDT --watch` for about four minutes on
an active pair. Keep collecting and run this check in a second terminal
from the same directory.

```bash
autohedge market --symbol BTCUSDT --check-flow
```

This offline check compares the latest completed 30-second window with
five earlier windows. A volume spike and one-sided taker activity can
trigger separate alerts. A partial history or missing trades can produce
`unavailable`. See [Binance flow screening](DEVELOPMENT.md#phase-3-binance-flow-screen)
for thresholds, data quality checks and historical replay.

## Measure flow alerts on historical trades

Test whether the flow alerts preceded price moves using Binance's public
daily trade archives. No account or API key is needed.

```bash
autohedge evaluate --symbol BTCUSDT --start 2026-11-01 --end 2026-11-07 --download --format text
```

A BTCUSDT day averages about 14 MB to download and takes a few seconds to
replay. Later runs work offline without `--download`. See the
[method and first results](DEVELOPMENT.md#phase-3-flow-evaluation).
The default alerts have shown no usable edge so far.

## Forecast events and paper trade

`autohedge forecast` watches the 60 most traded pairs for news and unusual
price moves, asks your model for probabilities and tests them with play
money. Before each paper trade a second model request looks for reasons
against it and can stop it. It never places real orders.

```bash
autohedge forecast --scan-only
export AUTOHEDGE_MODEL_FORECAST=ollama_chat/llama3.1
autohedge forecast --watch
autohedge forecast --report --format text
```

Add `--research` to `--watch` to let a Claude, GPT or Gemini model search
the web for the cause of each event. The report then shows whether the
research improved the forecasts. Searches cost about one US cent each and
stop at 25 per day by default.

The model also reads each new article once to find coins it affects without
naming them. Add `--social` to use posts from a short list of verified
project accounts on Bluesky as extra evidence. Posts alone never lead to a
forecast. Texts with hidden or suspicious instructions are withheld from
every model, see [foreign texts](DEVELOPMENT.md#foreign-texts).

Add `--shorts` to also trade falling prices with play money. Shorts use the
real prices and funding of OKX X-Perps, without leverage and with a 5%
stop-loss. See [shorts](DEVELOPMENT.md#shorts), including what was checked
about Austria.

Add `--exchange-news` to read official OKX listing and delisting
announcements as well. Read the
[conditions](DEVELOPMENT.md#exchange-announcements) first.

The first command shows current events without a model. `--watch` runs every
quarter hour until you press Ctrl+C. Hosted models can incur charges, so set
[model budgets](DEVELOPMENT.md#model-usage-and-budgets) first. Create the
file `.autohedge/STOP` to block new paper positions. See the
[forecast design](DEVELOPMENT.md#phase-5-forecast-core) for the rules.
Whether any model has an edge is unknown until about 200 forecasts settle.

## Watch the results in the browser

```bash
autohedge web
```

This opens a page at `http://127.0.0.1:8321` with the paper account, all
forecasts with reasons and sources, model costs and news. Run it in a
second terminal next to `autohedge forecast --watch`, from the same
directory. The page is in German and refreshes itself every 30 seconds. It
only displays data and is reachable only from this computer. See the
[design](DEVELOPMENT.md#web-interface) for details.

## Collect DEX Screener pool snapshots

For a single pool, specify its chain and pool address. This example collects
one Uniswap USDC/WETH observation on Ethereum and reads it back offline.

```bash
pair=0xB4e16d0168e52d35CaCD2c6185b44281Ec28C9Dc
autohedge dex --chain ethereum --pair "$pair"
autohedge dex --chain ethereum --pair "$pair" --latest 1
```

Add `--watch 60` to the collection command to poll once a minute.
See [DEX Screener snapshots](DEVELOPMENT.md#dex-screener-snapshots) for
supported address formats, timing and data quality limits.

## Screen for sudden liquidity drops

After collecting at least six observations of the same pool at 30–120
second intervals, run this local check while the latest reading is fresh.
For example, collect with `--watch 60` in one terminal and check in another.

```bash
autohedge dex --chain ethereum --pair 0xB4e16d0168e52d35CaCD2c6185b44281Ec28C9Dc --check-liquidity
```

The check compares reported USD liquidity with the median of the previous
five samples. A drop of at least 20% triggers a research alert by default.
Use `--drop-pct 30` to change the threshold. The check runs once, reads
SQLite offline and places no orders. See the [liquidity screen](DEVELOPMENT.md#phase-3-liquidity-screen)
for historical replay and limitations.

## Attach local news to alerts

After collecting news and market data, add `--with-news` to either
screen. Use the same working directory as the collectors.

```bash
autohedge market --symbol BTCUSDT --check-flow --with-news --news-term BTC --news-term Bitcoin
autohedge dex --chain ethereum --pair 0xB4e16d0168e52d35CaCD2c6185b44281Ec28C9Dc --check-liquidity --with-news --news-minutes 120
```

Only alerts trigger a local news lookup. The default lookback is 60 minutes.
The report includes up to five headlines already received by the market
cutoff. Timing and shared words alone cannot establish cause. See
[news context](DEVELOPMENT.md#phase-3-news-context) for replay and filtering.

## Classify matched news

Use `--classify-news` with either anomaly check to request one batch
from an explicitly configured sentiment model. For example, with a
running local Ollama server and an installed `llama3.1` model, run

```bash
AUTOHEDGE_MODEL_SENTIMENT=ollama_chat/llama3.1 autohedge market --symbol BTCUSDT --check-flow --classify-news --news-term BTC --news-term Bitcoin
```

Only alerts with matching news trigger inference. Each classification
links to the original source and includes relevance, sentiment, asset
tickers, possible impact and uncertainty. A hosted model receives the
matched article excerpts and market identifiers and may incur charges.
Keep `--with-news` alone for offline use. See [classification settings](DEVELOPMENT.md#phase-3-news-classification)
for model selection, budget checks and error handling.

## Compare news classifiers

[Deutsche Schritt-für-Schritt-Anleitung mit Ollama und Cloud-Modellen](MODELLVERGLEICH.md)

Run the offline demo, then compare installed Ollama models against the
same five synthetic news examples. Open the saved HTML in a browser.

```bash
autohedge compare --demo
autohedge compare -m ollama_chat/qwen2.5:3b -m ollama_chat/llama3.2:3b --repeat 3 --format html > comparison.html
```

Choose models explicitly. Hosted models receive the excerpts and can
incur charges. Use `--headline "…"` for one custom headline or `--cases`
with a file like [examples.json](autohedge/news/examples.json). The
[comparison protocol](DEVELOPMENT.md#model-comparison) explains scoring.

## Contributing

Run checks locally before pushing. This fork has no automated GitHub Actions checks.

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/AmazingFeature`)
3. Run `./scripts/check.sh` and commit changes (`git commit -m 'Add some AmazingFeature'`)
4. Push to the branch (`git push origin feature/AmazingFeature`)
5. Open a Pull Request

---

## License

MIT License. See [LICENSE](LICENSE) for details.

---

## Acknowledgments

- [Swarms](https://swarms.ai) for the AI agent framework

---

## Support

- Issue Tracker: [GitHub Issues](https://github.com/The-Swarm-Corporation/AutoHedge/issues)
- Community: [Discord](https://swarms.ai)

---

AutoHedge by [The Swarm Corporation](https://github.com/The-Swarm-Corporation)
