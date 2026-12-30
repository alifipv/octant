<div align="center">

# Octant

### Eight specialist agents. Three markets. One auditable paper account.

Octant turns live public market data into a transparent stream of trading decisions — then simulates a small portfolio from a **virtual $85.00 balance**.

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![Zero dependencies](https://img.shields.io/badge/dependencies-none-2ea44f?style=flat-square)](#quick-start)
[![Paper trading only](https://img.shields.io/badge/mode-paper%20only-8bc53f?style=flat-square)](#paper-only-by-design)
[![Tests](https://img.shields.io/badge/tests-121%20passing-2ea44f?style=flat-square)](#testing)

[Quick start](#quick-start) · [Usage](#usage) · [How it works](#how-it-works) · [Risk rules](#risk-rules) · [API](#api) · [Full reference](docs/REFERENCE.md)

</div>

![Octant dashboard showing the paper account, equity curve, an open position, risk envelope, market radar and decision ledger](docs/dashboard.png)

## Why Octant

Most trading bots give you a buy/sell signal and a black box. Octant shows you the argument.

- **Three markets, one risk book.** DEX memecoins on Solana and BSC, major cryptocurrencies and FX majors compete for the same three position slots.
- **An explainable council.** Eight specialist agents publish a score, stance, rationale and evidence for every instrument. When a setup fails, the desk records which gate stopped it and why.
- **Rules that do not bend.** Position caps, half-cash sizing, per-session stop-losses, fees and cooldowns are enforced in code and mirrored in the dashboard.
- **An audit trail, not a screenshot.** Every decision, rejection, entry, exit and fee is appended to a local JSONL ledger, tagged by session and exportable as CSV.
- **Live by default, local by design.** Snapshots stream over Server-Sent Events. There is no database, no build step, no API key and no cloud account.

> **Paper only.** Octant never creates or reads a wallet, never handles a private key or seed phrase, never signs a transaction and never calls an order endpoint. “Fills” are accounting entries at observed market marks. Nothing here is financial advice.

## Quick start

**Requirements:** Python 3.10 or newer, a modern browser, and outbound HTTPS access to the public market-data feeds. No `pip install` or Node.js required.

```bash
git clone https://github.com/v4uxx/octant.git
cd octant
python -m octant.server
```

The desk prints its URL, starts scanning and opens **http://127.0.0.1:8765/** automatically. Press `Ctrl+C` in the terminal to stop it; the ledger and checkpoint are already saved.

On Windows you can also double-click `run.bat` or run:

```powershell
.\run.ps1
```

| Goal | Command |
| --- | --- |
| Run directly | `python -m octant.server` |
| Use another port | `python -m octant.server --port 9000` |
| Do not open a browser | `python -m octant.server --no-browser` |
| Keep runtime data elsewhere | `python -m octant.server --data-dir ./octant-data` |
| Check the version | `python -m octant.server --version` |

Runtime files live in `data/` by default (`state.json`, `ledger.jsonl` and `archive/`). That folder is git-ignored. The first scan can take a few seconds; if one market-data provider is unreachable, only its asset class is affected.

## Usage

Open the dashboard and watch the desk work. Scans run about every 10 seconds, with watchlist discovery every 4 minutes.

1. **Read the account.** The hero shows equity, cash, marked value, unrealized and realized P&L, fees paid and an equity chart. Switch the chart between **Line** and **Candles**.
2. **Inspect the positions.** Three slots show each open paper position, its mark, distance to the hard stop and unrealized P&L. **Close** exits at the latest observed mark.
3. **Follow the markets.** The radar lists every qualifying instrument. Filter by **Solana / BSC / Crypto / Forex**, then click a row to pin it in the inspector.
4. **Question the council.** The inspector shows price action, venue data and all eight agent cards for the selected market — scores, stances, rationales and evidence.
5. **Audit the decisions.** The decision ledger streams every event newest-first. Open **Full ledger** to filter by event type or session, search loaded events and export CSV or JSONL.
6. **Control the desk.** Use **Pause / Resume**, **Run cycle**, **Stop session** and **New session**. Stopping settles open positions at their last observed marks and records the session; starting a new one keeps the history and begins again at $85.00 with a stop-loss you choose (1%–50%, default 25%).

### Talk to the API

The same data is available over JSON and SSE:

```bash
# Liveness, session and cycle summary
curl -s http://127.0.0.1:8765/api/health

# Pause scheduled cycles
curl -s -X POST http://127.0.0.1:8765/api/control \
  -H "Content-Type: application/json" \
  -d '{"action":"pause"}'

# Resume, or force one cycle even while paused
curl -s -X POST http://127.0.0.1:8765/api/control \
  -H "Content-Type: application/json" \
  -d '{"action":"resume"}'
curl -s -X POST http://127.0.0.1:8765/api/control \
  -H "Content-Type: application/json" \
  -d '{"action":"run"}'

# Export every entry and fee as an auditable CSV
curl -s "http://127.0.0.1:8765/api/ledger/export?format=csv&type=entry,fee" \
  -o octant-fees.csv
```

On Windows PowerShell, use `curl.exe` instead of `curl` to call the real curl binary.

### Start a session with your own stop-loss

```bash
curl -s -X POST http://127.0.0.1:8765/api/control \
  -H "Content-Type: application/json" \
  -d '{"action":"start_session","stop_loss_pct":12}'
```

`start_session` only succeeds while the desk is stopped. The chosen stop-loss is stored on the session and on every position opened during it, so later sessions never move existing stops.

## How it works

```mermaid
flowchart LR
    M[Public market feeds] --> S[Scout]
    S --> R[Chartist · Flow · Sentinel]
    R --> D[Advocate · Skeptic]
    D --> A[Allocator]
    A -->|conviction ≥ +30| G[Guardian]
    G -->|approved| F[Paper fill + entry fee]
    G -->|blocked| L[(Decision ledger)]
    A -->|below the bar| L
    F --> L
```

### The eight agents

| Agent | Role | What it contributes |
| --- | --- | --- |
| **Scout** | Market scanner | Discovers and screens pools, crypto majors and FX pairs; rejects thin, illiquid or inactive candidates; timestamps every quote. |
| **Chartist** | Technical momentum | Blends 5m, 1h, 6h and 24h moves on asset-class-specific scales into a −100…+100 score. |
| **Flow** | Order-flow detective | Reads buyer/seller transaction pressure on DEX pools, taker-buy/sell quote volume on Binance, and up/down bar breadth for FX. |
| **Sentinel** | Liquidity and market-structure risk | Issues `clear`, `caution` or `veto` from depth, turnover, venue, session state and data quality. A veto blocks new capital. |
| **Advocate** | Bull researcher | Makes the strongest honest long case from momentum, flow and market quality. |
| **Skeptic** | Bear researcher | Scores bear risk from overextension, fading flow, thin liquidity, poor data or reversal patterns. 58+ blocks entries. |
| **Allocator** | Portfolio manager | Weighs the research into a conviction score, proposes entries at +30 or higher, and recommends hold, watch or exit. |
| **Guardian** | Risk officer and auditor | Approves or blocks every fill against the position cap, cash limit, cooldown, stop-loss, quote freshness, FX calendar and paper-only mode. |

### From opinion to paper fill

For each fresh instrument, the council re-evaluates every cycle:

1. **Research** — Chartist, Flow, Sentinel, Advocate and Skeptic publish their opinions.
2. **Allocation** — The Allocator converts them into conviction. A new entry needs **conviction ≥ +30**, **Chartist ≥ +12**, **Flow ≥ 0**, **Skeptic risk ≤ 58** and a **Sentinel `clear`** stance.
3. **Guardian gate** — The risk officer checks for a free slot, no duplicate position, no active cooldown, at least $2.00 of debit, a fresh quote and paper-only mode.
4. **Execution** — An approved entry fills at the observed mark. `entry` and `fee` are written as separate ledger events; the position and eventual trade carry the asset class and venue.
5. **Management** — Every cycle re-checks open positions against the hard stop and thesis-exit rules while their market is open.

When a setup fails, the reason is recorded: **rejected** when a strong candidate is blocked by a gate, **watched** when it never cleared the bar, or **blocked** when the Guardian refuses the fill.

## Risk rules

All limits live in [`octant/config.py`](octant/config.py); the dashboard’s **Rules** dialog is generated from the same values.

| Rule | Value |
| --- | --- |
| Mode | **Paper only** — no wallets, keys, signatures or real orders |
| Starting balance | **$85.00 virtual** per session |
| Open positions | **Maximum 3** across all asset classes |
| Position sizing | Debit **≤ 50% of cash available immediately before entry**; the desk uses the full allowed debit |
| Entry fee | **0.25% per side**, carved out of the debit; a separate `fee` event is logged |
| Stop-loss | Chosen per session from **1%–50%** (default **25%**); the hard stop is `entry × (1 − stop)` |
| Stop execution | If a fresh mark is at or below the stop, the whole position exits at the **observed mark**, not the stop price |
| Thesis exits | Conviction ≤ −18, or bear risk ≥ 62 with Chartist ≤ +5 and Flow ≤ 0 |
| Re-entry cooldown | **90 seconds** after any exit on that instrument |
| Minimum debit | **$2.00** |
| Quote freshness | Quotes older than **45 seconds** are stale and never traded; a dead feed degrades the desk instead of inventing prices |
| FX session | Sunday 21:00 → Friday 22:00 UTC; closed pairs are not traded, marked `CLOSED` and cannot be closed manually |

With $85.00 cash, the first entry can debit at most $42.50, the next $21.25, then $10.625. Fees are built into that debit:

```text
debit    = 50% × cash available before entry
fee      = debit × 0.0025 / (1 + 0.0025)
notional = debit − fee
quantity = notional / observed entry mark
```

On exit, the 0.25% fee is charged on gross proceeds. Realized P&L is net proceeds minus the original debit, so both fees are included. Sessions, stop-losses, stops on existing positions, reset archives and full ledger behavior are documented in the [reference](docs/REFERENCE.md#the-mandate).

## Markets and data

Each public instrument is normalized into one quote shape so the council, ledger and dashboard treat all three asset classes uniformly.

| Class | Watchlist | Source | Hours |
| --- | --- | --- | --- |
| **DEX memecoins** | Top 8 Solana pools + top 8 BSC pools by 24h volume that pass liquidity and volume floors | GeckoTerminal for discovery, DexScreener for marks | 24/7 |
| **Crypto majors** | Up to 8 from BTC, ETH, SOL, BNB, XRP, DOGE, ADA and AVAX by 24h spot volume (≥ $25M) | Binance public 5m spot klines | 24/7 |
| **FX majors** | Up to 8 from EURUSD, GBPUSD, USDJPY, USDCHF, USDCAD, AUDUSD, NZDUSD and EURGBP by 24h range | Yahoo Finance 5m intraday charts (interbank reference) | Sun 21:00 → Fri 22:00 UTC |

Crypto and FX use real five-minute OHLC bars for the inspector’s candlestick chart. DEX pools have no OHLC feed, so Octant buckets its own cycle-sampled marks into candles. One provider failing does not block the other classes.

## API

All responses are JSON unless noted. The server binds to loopback by default and sends `no-store` and security headers.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/health` | Liveness, session, cycle and per-class summary |
| `GET` | `/api/state` | Full dashboard snapshot |
| `GET` | `/api/sessions` | Session history with closed trades |
| `GET` | `/api/stream` | Server-Sent Events; emits `snapshot` on every change |
| `GET` | `/api/rules` | Rule summaries and the eight agent definitions |
| `GET` | `/api/config` | Public numeric configuration |
| `GET` | `/api/ledger` | Newest-first ledger page, filterable by type and session |
| `GET` | `/api/ledger/export` | Chronological CSV, JSONL or JSON audit export |
| `POST` | `/api/control` | `pause`, `resume`, `run`, `stop_session`, `start_session`, `reset` |
| `POST` | `/api/positions/close` | Close one paper position at the latest observed mark |

`stop_session` and `reset` require `{"confirm": true}`. Full request and response details are in the [API reference](docs/REFERENCE.md#api).

## Project layout

```text
octant/
├─ octant/                  Python package — standard library only
│  ├─ config.py             Mandate, thresholds, universes and cadences
│  ├─ agents.py             The eight class-aware agent scorers
│  ├─ provider.py           GeckoTerminal, DexScreener, Binance and Yahoo adapters
│  ├─ desk.py               Cycles, council gates, fills, stops and sessions
│  ├─ store.py              Checkpoint, append-only ledger and archive/reset
│  ├─ web.py                HTTP server, SSE hub, API and static assets
│  └─ server.py             CLI entry point
├─ static/                  Dependency-free dashboard (HTML, CSS, JS, fonts)
├─ tests/                   121 unittest cases with deterministic fake providers
├─ docs/
│  ├─ dashboard.png         Screenshot used above
│  └─ REFERENCE.md          Exhaustive rules, agent, market and API reference
├─ run.bat / run.ps1        Windows launchers
└─ README.md
```

There is no trading SDK, wallet library or order endpoint anywhere in the dependency tree.

## Testing

```bash
python -m unittest discover -s tests -t .
```

The suite runs in a few seconds with no network access. It covers sizing and fees, stops and thesis exits, council gates, stale quotes, provider parsing and failover, closed-FX behavior, session lifecycle, ledger and export filtering, SSE, security headers and checkpoint upgrades.

> On PowerShell, `unittest` writes progress to stderr, which the shell may style as an error. Trust the final `Ran 121 tests ... OK`.

## Configuration

Thresholds, fees, cadence, stop-loss bounds and universe filters are constants in [`octant/config.py`](octant/config.py). Changing them updates the engine and the Rules dialog together; existing tests encode the current numbers, so run the suite after editing.

## Paper only, by design

- **Optimistic fills.** Simulated fills assume the full size trades at the observed mark. They do not model slippage, spread, MEV, priority fees, failed transactions, transfer taxes, financing or pool-specific fee tiers. This is especially optimistic for FX, where a Yahoo reference bar is not a tradable quote.
- **Public data can be late or incomplete.** GeckoTerminal, DexScreener, Binance and Yahoo Finance can lag, rate-limit, gap or change shape. Trending lists are not a complete universe, and FX uses a simplified weekly calendar with no holiday schedule.
- **Heuristics, not predictions.** Agent scores are transparent rules, not forecasts. A fast move can gap well past a stop before the next cycle observes it — including across the FX weekend.
- **Local trust boundary.** The ledger is plain JSONL on your machine. Anyone with access to the folder can read or edit it, so do not expose the server to untrusted networks.

**Nothing in Octant is financial advice. It is a research and simulation tool.**

---

<div align="center">
<sub>Built with Python’s standard library, a strict CSP and a healthy skepticism of black boxes.</sub>
</div>
