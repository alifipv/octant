# OCTANT — Eight-agent paper trading desk

Octant is a local, paper-only trading desk for **DEX memecoins, crypto majors
and FX majors**. An eight-agent council screens a live multi-asset radar,
debates each candidate, and simulates a small portfolio from a **virtual $85.00
balance**. Every decision, rejection, entry, exit and fee is written to an
append-only ledger and streamed to a real-time browser dashboard.

Three asset classes share one watchlist, one council and one risk book:

| Class | Watchlist | Data source | Traded |
| --- | --- | --- | --- |
| **DEX memecoins** | Top 8 Solana pools + top 8 BSC pools by 24h volume that pass depth/volume floors | GeckoTerminal (discovery) + DexScreener (marks) | 24/7 |
| **Crypto majors** | Top 8 by 24h spot volume from BTC, ETH, SOL, BNB, XRP, DOGE, ADA, AVAX | Binance public 5m spot klines | 24/7 |
| **FX majors** | Top 8 by 24h range from EURUSD, GBPUSD, USDJPY, USDCHF, USDCAD, AUDUSD, NZDUSD, EURGBP | Yahoo Finance 5m intraday charts (interbank reference) | Weekly session: Sun 21:00 → Fri 22:00 UTC |

> **Paper only.** Octant never creates or reads a wallet, never handles a private
> key or seed phrase, never signs a transaction, and never calls an order
> endpoint. "Fills" are accounting entries at observed market marks. Nothing here
> is financial advice.

---

## Quick start

Requirements:

- Python **3.10+** (built and tested on Python 3.15). Standard library only —
  there is nothing to `pip install`, and no Node.js build step.
- A modern browser.
- Outbound HTTPS access to GeckoTerminal and DexScreener (DEX), Binance
  (crypto majors) and Yahoo Finance (FX majors) for live market data. On
  Windows, `curl.exe` is used first for speed, with Python's `urllib` as fallback.
  One unreachable provider only affects its own asset class.

From this folder, any one of:

| Action | Command |
| --- | --- |
| Windows launcher | double-click `run.bat`, or run `.\run.ps1` |
| Run directly | `python -m octant.server` |
| Choose a port / host | `python -m octant.server --port 9000 --host 127.0.0.1` |
| Do not open a browser | `python -m octant.server --no-browser` |
| Use a separate ledger directory | `python -m octant.server --data-dir D:\octant-data` |
| Show version | `python -m octant.server --version` |

The desk prints its dashboard URL (default **http://127.0.0.1:8765/**), starts
the market loop after the listener is bound, and opens the browser unless
`--no-browser` is passed. Press `Ctrl+C` in the console to stop it; the ledger
and checkpoint are already on disk.

If port 8765 is busy, pick another with `--port`. The default data folder is
`data/` next to this README.

---

## The mandate

All limits live in `octant/config.py`, and the dashboard's **Rules** dialog is
generated from the same values.

| Rule | Value |
| --- | --- |
| Execution mode | **Paper only** — no wallets, keys or real orders |
| Starting balance | **$85.00 virtual**; every new session and a reset restore $85.00 |
| Asset classes | DEX memecoins, crypto majors and FX majors share one book |
| Open positions | **Maximum 3** simultaneous positions across all asset classes |
| Position sizing | Debit **≤ 50% of cash available immediately before entry** |
| Stop-loss | **Hard stop at entry × (1 − stop)**, chosen per session from **1%–50%** (default **25%**) and checked every cycle while the market is open |
| Trading fee | **0.25% per side** — charged again on exit, logged as its own event |
| Re-entry cooldown | **90 seconds** after any exit |
| Add-ons | None — one position per instrument, no pyramiding, no leverage |
| Minimum debit | $2.00, so dust positions are not opened |

**How sizing works.** The desk uses the full allowed debit for a qualifying
entry. With $85 cash the first debit is at most $42.50; after that, 50% of the
remaining $42.50 gives $21.25, then $10.625. The entry fee is carved out of the
debit, not added on top:

```
debit    = 50% × cash available before entry
fee      = debit × 0.0025 / (1 + 0.0025)
notional = debit − fee
quantity = notional / observed entry mark
```

On a $42.50 debit that is about $42.39 of notional and $0.11 of fee. On exit,
the 0.25% fee is charged on gross proceeds (`gross × 0.0025`). Realised P&L is
net proceeds minus the original debit, so both fees are included.

**Stops and exits.** Each session starts by asking for a stop-loss percentage
between 1% and 50% below entry (default 25%). Every entry in that session
registers its hard stop at `entry × (1 − stop)` — the 25% default is
`entry × 0.75`. The stop-loss is stored on the session and on each position, so
changing it in a later session never moves stops on existing positions. If a
fresh mark is at or below the stop, the whole position exits at the **observed
mark**, not at the stop price — gaps are reflected honestly. Separately, a
position can
leave on a thesis exit when the Allocator's conviction falls to −18 or lower,
or when bear risk reaches 62+ while momentum has faded (Chartist ≤ +5) and Flow
is no longer positive (Flow ≤ 0). Any open position can also be closed by hand
from the dashboard at the latest observed mark — except a closed FX pair, which
can only be exited once the weekly session reopens. Every exit starts a
90-second cooldown on that instrument.

**Sessions.** Trading runs in numbered sessions (Session #1, #2, …), each a
fresh $85.00 paper account with its own positions, trades, equity curve and
cooldowns. **Stop session** ends the current session: any open positions are
settled immediately at their last observed marks through the normal exit path
(standard 0.25% exit fee, decision, exit and fee events), cooldowns are cleared
and the desk goes quiet until a new session is started. The closed session's
summary and trades are kept in session history, and every ledger event is
tagged with `session_id` and `session_index`. **Start new session** (available
only while stopped) asks for that session's stop-loss (prefilled with the
previous session's value, 1%–50% allowed) and opens the next numbered session
at $85.00 without erasing past ledger lines, trades or session records; the
chosen stop-loss is shown in session history. **Reset** is the only action that
clears the visible desk and session history: it archives `state.json` and
`ledger.jsonl` into `data/archive/`, restarts at Session #1 and restores the
25% default stop-loss. Pausing stays a separate control that freezes cycles
while keeping the session active.

**Stale data is never traded.** Each cycle refreshes live marks for the
watchlist (DexScreener, Binance, Yahoo Finance). A quote older than 45 seconds
is treated as stale: the token is skipped, no entry or exit is simulated from
it, and the dashboard says so. If the whole feed fails, the desk goes
`degraded` instead of inventing prices.

**Closed FX is not stale — it is closed.** Spot FX trades from Sunday 21:00 UTC
to Friday 22:00 UTC. While the session is shut, a pair keeps its last close as
its mark, is **not** evaluated by the council, and cannot be entered, exited,
stopped out or closed by hand. Closed pairs show a `Market closed` decision and
a `CLOSED` tag in the dashboard, held FX positions show no pending stop, and a
single ledger line (`Market closed · EUR/USD`) is written when the session
closes. The quote feed itself is still refreshed, so a dead feed during the
weekend is detected and marked stale like any other. When the session reopens
the council resumes and stops fill at the first observed open mark — including
any weekend gap. Crypto majors trade 24/7 and are never closed.

---

## The eight agents

Because the original brief referred to "the roles described above" without an
existing roster, these eight roles are the desk's definition. Each agent
publishes a score, a stance, a readable rationale and supporting evidence for
every token it reviews; the dashboard shows all eight cards for the selected
token.

| # | Agent | Role | Score | What it does |
| --- | --- | --- | --- | --- |
| 1 | **Scout** | Market scanner | Feed quality | Scans three feeds: GeckoTerminal trending pools on Solana and BSC, Binance crypto majors and Yahoo Finance FX majors. Screens out thin, illiquid or inactive candidates, admits the top eight per group, and timestamps every quote. |
| 2 | **Chartist** | Technical momentum | −100 … +100 | Blends 5m, 1h, 6h and 24h price changes into a momentum score on asset-class scales (memecoins 15/30/60%, crypto 1/3/7%, FX 0.22/0.60/1.30%); a positive tape is required before capital can be proposed. |
| 3 | **Flow** | Order-flow detective | −100 … +100 | DEX: buyer versus seller transaction pressure and volume pace. Crypto: Binance taker-buy versus taker-sell quote volume. FX: up-bar versus down-bar breadth (spot FX has no volume feed). |
| 4 | **Sentinel** | Liquidity & market-structure risk | Quality; `clear` / `caution` / `veto` | DEX: pool depth, liquidity-to-FDV, turnover, pool age, quote asset. Crypto: venue, quote asset, 24h spot volume, range regime, kline completeness. FX: venue, USD leg, session status, 24h range, bar coverage. A veto blocks new capital regardless of momentum. |
| 5 | **Advocate** | Bull researcher | Long thesis | Builds the strongest honest bull case from momentum, order flow and market quality, using the asset class's own move thresholds. A negative score means there is no case worth making. |
| 6 | **Skeptic** | Bear researcher | Bear risk 0 … 100 | Hunts for overextension, fading flow, thin depth or volume, poor bar coverage, closed-session or cross-pair risk, and reversal patterns. 58+ blocks new entries. |
| 7 | **Allocator** | Portfolio manager | Conviction | Weighs the research inputs into a conviction score, proposes entries above the +30 bar and recommends holding, watching or exiting — using wording fit for a pool, a crypto market or an FX pair. |
| 8 | **Guardian** | Risk officer & auditor | Gate: approve / block | Enforces the position cap, the 50%-of-cash sizing rule, the stop-loss chosen for the current session, cooldowns, fee accounting, the FX session calendar and paper-only mode. Every approval and block is logged. |

### From opinions to an order

For each fresh token, every cycle:

1. **Research** — Scout, Chartist, Flow, Sentinel, Advocate and Skeptic publish
   their opinions.
2. **Allocation proposal** — the Allocator turns them into a conviction score.
   Entries need **conviction ≥ +30**.
3. **Entry gates** — an entry also needs **Chartist ≥ +12**, **Flow ≥ 0**,
   **Skeptic risk ≤ 58**, and a **Sentinel `clear`** stance (score ≥ 58).
4. **Guardian approval** — before any fill, Guardian confirms a free slot, no
   existing position in that token, no active cooldown, enough cash for a
   ≥ $2.00 debit, a fresh quote and paper-only mode.
5. **Execution** — a qualifying entry is filled at the instrument's observed
   mark and two ledger events are written: `entry` and a separate `fee`. Both
   events, the position and the eventual trade record carry the asset class and
   venue (`Solana`/`BSC` pool, `Binance Spot`, `Interbank FX`).
6. **Management** — every cycle re-checks open positions against the hard stop
   and the thesis-exit conditions while their market is open. Closed FX pairs are
   skipped entirely and carry a `Market closed` decision instead.

When a setup fails, the council says why. A strong candidate blocked by a gate
is **rejected** ("Declined" or "Risk blocked"); a Sentinel veto produces a
`Reject` from the Allocator and a Guardian `blocked` entry; a token that never
cleared the bar is simply **watched**. Every rejection and watch is recorded
with the agent and reason, not only the trades that happened.

---

## The dashboard

Open **http://127.0.0.1:8765/** after starting the desk.

- **Masthead** — Live / Paused / Stopped / Degraded status, feed age, cycle
  count, stream indicator, and controls: **Pause / Resume**, **Run cycle**,
  **Stop session** (the three trading controls hide once stopped), **New
  session** (shown once stopped, the only filled button on the screen) and
  **Reset**. Stopping asks for confirmation and explains that open paper
  positions will be settled at their last observed marks. Starting a new
  session opens a dialog that asks for the new session's hard stop-loss
  percentage (1%–50%, prefilled from the previous session, with a live stop-price
  example) and sends it with the `start_session` request.
- **Hero and equity chart** — equity, total return, cash, realised P&L, fees
  paid and a baseline-$85 equity chart. Switch between **Line** and **Candles**;
  candles bucket the session's equity marks into adaptive intervals (up to 44
  bars). Hover or focus the chart for a point or OHLC readout, including change
  versus the $85 start. The chosen view is remembered in the browser.
- **Position slots** — three slots showing open paper positions, mark, stop
  distance, unrealised P&L and a **Close** button; the next allowed debit is
  shown on the book. A held FX pair whose weekly session is closed is tagged
  **Market closed**, shows its stop as pending until the reopen, and its
  **Close** button is disabled with an explanation.
- **Risk envelope** — how much of the position, stop and cash limits is used.
- **Buy & sell history** — summary of closed round-trips (count, win rate and
  win/loss/scratch split, realised P&L after both fees, fees paid) and a
  newest-first list of every closed paper trade. Each card shows the buy and
  sell price, timestamps, quantity, notional, entry and exit fees, gross and net
  proceeds, net P&L and price return, plus the exit reason (hard stop-loss,
  thesis exit or manual close), who triggered it, how long the trade was held
  and the full exit note. **Inspect** jumps to the instrument in the inspector
  when it is still on the radar; **Pool / Market / Chart** opens the venue page.
  The history is the newest 50 closed trades kept in the snapshot; the summary
  always reflects every closed trade since the last reset.
- **Market radar** — Solana, BSC, Crypto and Forex instruments with filter
  chips (**All / Solana / BSC / Crypto / Forex**), price changes, flow, risk,
  conviction and the council's current call. The depth column adapts to the
  class: pool liquidity/FDV for DEX, 24h spot volume and range for crypto, 24h
  range and bar coverage for FX. Closed FX pairs are dimmed with a `CLOSED`
  decision. Click a row to pin that instrument in the inspector; use the
  **Pinned · resume auto-follow** control in the inspector header to return to
  automatic following of the top-ranked token.
- **Token inspector** — class-aware stats (DEX: liquidity, FDV, 24h volume,
  transactions, pool age; crypto: 24h volume, range, venue, kline count; FX: 24h
  range, session state, next reopen in UTC, bar coverage, venue and a note that
  spot FX has no volume feed), venue chip, market-closed tag, a **Price action**
  chart and the flow of arguments on the instrument. The chart switches between
  **Line** and **Candles** (preference remembered): crypto and FX use real
  five-minute Binance/Yahoo OHLC bars (last 48), while DEX pools have no OHLC
  feed so their cycle-sampled marks are bucketed into candles (line view plots
  the raw marks). Hover or focus for a readout; a closed FX pair shows its last
  session's bars.
- **Session history** — a card for the current session and a newest-first list
  of every recorded session, each showing its stop-loss, final equity, total
  P&L and return, closed trades, open positions at stop, cycles, events and
  fees. **Show trades**
  expands the session's full closed-trade cards on demand (loaded from
  `/api/sessions`), and **View ledger** opens the full ledger filtered to that
  session. Session history survives stop / new session and server restarts; only
  **Reset** clears it (after archiving the files).
- **Banners** — a warning when open-market marks go stale or the feed degrades,
  an info banner while the FX weekly session is closed listing how many pairs
  are closed and when they reopen (UTC), and a banner while the session is
  stopped summarising final equity, return and settlement. Starting the next
  session stays in the masthead's **New session** button so the action appears
  once.
- **Agent council** — all eight agent cards for the selected token, with score,
  stance, rationale and evidence.
- **Decision ledger** — newest-first feed with filters by event type. The
  **Full ledger** dialog can filter by event type and by session (All sessions
  or one specific session), search loaded events, and warn when a search or
  limit means exports do not match what is on screen. Exports carry the selected
  session filter.
- **Rules** — summarises the mandate and all eight roles.

The page receives every desk snapshot over Server-Sent Events. If the stream
drops it falls back to polling `/api/state` every 3 seconds and reconnects
automatically, with banners explaining what is happening. The UI is plain
HTML/CSS/JS with no inline scripts and a strict Content-Security-Policy; DOM
content is built with programmatic nodes and `textContent`.

---

## Market data and cadence

Every instrument is normalised into the same quote shape (price, 5m/1h/6h/24h
changes and volume, buy/sell `txns`, `updated_at`, venue, asset class) so the
council, ledger and dashboard treat all three classes uniformly. The composite
provider `OctantMarketProvider` partitions tokens by asset class and calls only
the adapter that owns each bucket; a failing part is reported under its own
group and never blocks the other classes.

For the dashboard's charts each public token also carries `marks` (the last 180
timestamped price samples, one per refresh/discovery, about 30 minutes at the
10-second cadence) and `bars` (the last 48 five-minute OHLC rows as
`[t, open, high, low, close]` for crypto majors and FX pairs; empty for DEX
pools, which have no OHLC feed). The legacy `tape` list of the last 36 prices is
unchanged.

### DEX memecoins (Solana, BSC) — 24/7

- **Discovery — GeckoTerminal** (`/api/v2/networks/{solana|bsc}/trending_pools`,
  top 8 qualifying pools per chain). Stablecoins, wrapped majors and a small set
  of base/quote tokens are excluded, and pools below the liquidity and 24h-volume
  floors are dropped.
- **Marks — DexScreener** (`/tokens/v1/{chain}/{addresses}`) every ~10 seconds
  for price, liquidity, FDV, volume, transaction counts, 24h change and pool
  creation time.

### Crypto majors — 24/7

- **Universe** — BTC, ETH, SOL, BNB, XRP, DOGE, ADA, AVAX (USDT spot pairs).
- **Feed — Binance public klines** (`data-api.binance.vision/api/v3/klines`,
  fallback `api.binance.com`): 289 five-minute bars per symbol, fetched in
  parallel. Price is the last close; 1h/6h/24h changes come from closes;
  `volume_usd` is real quote (USDT) volume; `txns` is taker-buy versus
  taker-sell quote volume in whole dollars, so Flow's imbalance maths runs on
  genuine order flow. 24h high/low/range and bar count come from the trailing
  288 bars. Venue: `Binance Spot`. No API key, no account, no order endpoints.
- **Screening** — price must be positive and 24h quote volume at least
  **$25,000,000**; qualifying majors are ranked by 24h volume and the top 8 are
  admitted. Extra qualifiers are logged as `rank_cutoff`.

### FX majors — weekly session

- **Universe** — EURUSD, GBPUSD, USDJPY, USDCHF, USDCAD, AUDUSD, NZDUSD, EURGBP.
- **Feed — Yahoo Finance chart API** (`/v8/finance/chart/{PAIR}=X`,
  `interval=5m`, `range=5d`, fallback `query2`): price is
  `regularMarketPrice` (else last bar close); 1h/6h/24h changes come from
  closes. Spot FX has no consolidated volume, so `volume_usd` stays zero and
  `txns` holds up-bar versus down-bar counts per timeframe as a breadth proxy.
  Venue: `Interbank FX` — reference bars, not tradable quotes.
- **Session calendar** — Sunday 21:00 UTC to Friday 22:00 UTC. A pair is open
  when the feed shows a live bar/quote (`<= 15 min` old) **or** the weekly
  calendar says the session should be open; otherwise it is closed and marked
  at its last close. While closed, the 24h window covers the last live session
  (`bars_expected_24h = 0`, coverage 1.0) so a full Friday sample is not judged
  against an empty weekend.
- **Screening** — price must be positive; pairs with a trailing-24h history that
  reports under **50%** of the session bars expected (once at least 24 bars were
  expected) are rejected as `history`; a 24h range under **0.08%** is rejected
  as pegged/inactive (`volatility`). Qualifying pairs are ranked by 24h range
  and the top 8 are admitted; extras are logged as `rank_cutoff`.
- **Closed-market behaviour** — closed pairs are not evaluated, carry a
  `Market closed` decision (`reason_code: market_closed`, dashboard tag
  `CLOSED`), and are skipped by the entry, exit and stop logic. Held closed FX
  positions stay open with `market_closed = true`, `mark_stale = false` and
  `stop_pending = false`. Manual close returns HTTP `409` with code
  `market_closed`. One `Market closed · SYMBOL` ledger line is written when a
  pair closes, not one per cycle. On reopen the council resumes and a stop that
  is breached fills at the first observed mark.

### Shared behaviour

- **Fallback** — if `curl.exe` fails or is unavailable, the provider uses
  Python's `urllib`. If both fail, the error is shown and no trade is simulated.
  Yahoo requests send a browser User-Agent; Binance tries the data API host
  first, then the main API host.
- **Persistence** — `data/state.json` is a resumable checkpoint;
  `data/ledger.jsonl` is the append-only audit log across sessions. The
  checkpoint stores the current `session` (`id`, `index`, `started_at`,
  `stopped_at`, `status`, `stop_loss_pct`) and the recorded `sessions` history
  (summary fields, including each session's `stop_loss_pct`;
  full trade lists are rebuilt from the checkpoint's per-session records and
  served by `/api/sessions`). A stopped session stays stopped across restarts;
  starting a new session keeps all prior records and appends to the same ledger
  file. **Reset** is the only action that archives both files into
  `data/archive/` with a timestamp, clears open positions without inventing
  exit fills or fees, clears session history, restores $85.00, unpauses the
  desk and restarts numbering at Session #1. Old DEX-only checkpoints load
  cleanly and are upgraded to the multi-asset schema as DEX
  (`asset_class: "dex"`). Pre-session checkpoints become Session #1, and their
  existing ledger lines are backfilled with that session's id and index.
- **Snapshot metadata** — `meta` adds `fx_session_open`, `fx_reopens_at` (epoch
  of the next Sunday 21:00 UTC open, or `null` while open), `closed_markets`
  (ids of closed pairs) and `asset_class_counts`. `config` adds `radar_groups`,
  `asset_classes`, `stop_loss_min_pct` and `stop_loss_max_pct`; the active
  session's stop-loss is exposed as `session.stop_loss_pct`,
  `account.stop_loss_pct`, `config.stop_loss_pct` (the 25% default) and per
  position as `stop_pct` (the entry-time value) alongside `stop_price`.
  Ledger events carry `asset_class` for `entry`, `fee`,
  `exit` and decision events; the CSV export column set is unchanged.

---

## API

All responses are JSON unless noted. The server binds to loopback by default
and sends `no-store`/security headers.

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/state` | Full snapshot: `meta`, `account`, `positions`, `tokens`, `agents`, `rules`, `config`, `ledger`, `trade_history`, `equity_curve`, `cooldowns`, counters, current `session` and summary-only `sessions` history. Tokens and positions include `asset_class` and venue fields; `meta` includes `fx_session_open`, `fx_reopens_at`, `closed_markets` and `asset_class_counts`. |
| `GET` | `/api/health` | Liveness summary for scripts: status (includes `stopped` as healthy), paused, mode, cycle, tokens, equity, client count, per-class token counts (`asset_classes`), `fx_session_open`, and session fields (`session_id`, `session_index`, `session_status`, `stop_loss_pct`, `sessions_recorded`). |
| `GET` | `/api/sessions` | Current session summary and full recorded session history newest-first, including each session's closed `trades` and `settled_count`. |
| `GET` | `/api/stream` | Server-Sent Events. Emits `event: snapshot` with the same shape as `/api/state` whenever the desk changes. |
| `GET` | `/api/rules` | Rule summaries and the eight agent definitions. |
| `GET` | `/api/config` | Public numeric configuration. |
| `GET` | `/api/ledger?limit=N&type=fee,entry&session_id=…` | Newest-first ledger page from disk (`limit` 0…20000, default 500). Optional `session_id` (alias `session`) filters to one session; returns `total` (session-filtered events), `recorded_total` (whole ledger file), `returned` and `session_id`. |
| `GET` | `/api/ledger/export?format=csv\|jsonl\|json&type=…&session_id=…` | Chronological audit export as an attachment. Ignores `limit` and free-text search so the full filtered history is exported; honors `session_id`, keeps the CSV columns unchanged, and sends `X-Ledger-Total` (whole file) and `X-Ledger-Exported` (filtered rows). |
| `POST` | `/api/control` | Body `{"action":"pause"}`, `{"action":"resume"}`, `{"action":"run"}`, `{"action":"stop_session","confirm":true}`, `{"action":"start_session","stop_loss_pct":25}`, or `{"action":"reset","confirm":true}`. `start_session` accepts an optional `stop_loss_pct` percentage between 1 and 50 (default 25) and returns `400` with code `invalid_stop_loss` outside that range; the chosen value becomes the session's hard stop-loss. `run` queues one cycle, including while paused. `stop_session` and `reset` require `confirm: true`; pause, resume, run and close return `409` with code `session_stopped` while stopped, and `start_session` returns `409` with code `session_active` while active. |
| `POST` | `/api/positions/close` | Body `{"position_id":"pos_…"}`. Also available as `POST /api/positions/{id}/close`. Closes at the latest observed mark; returns `409` if the quote is stale, `409` with code `market_closed` for a closed FX pair, or `409` with code `session_stopped` while stopped. |

Ledger event types are `decision`, `rejected`, `entry`, `exit`, `fee` and
`system`. Every event carries an id, timestamp, title, readable message, level,
optional agent/token/amount, `asset_class` when tied to an instrument, an
`executed` flag where relevant, `session_id` and `session_index`, and structured
`meta`. FX decision actions include `CLOSED` (`reason_code: market_closed`)
alongside `ENTER`, `WATCH`, `HOLD`, `EXIT` and `REJECT`; session-stop exits use
`EXIT` with `reason_code: session_stop` and display as **Session stop**.

Example:

```powershell
curl.exe -s http://127.0.0.1:8765/api/health
curl.exe -s -X POST http://127.0.0.1:8765/api/control -H "Content-Type: application/json" -d '{"action":"pause"}'
curl.exe -s "http://127.0.0.1:8765/api/ledger/export?format=csv&type=entry,fee" -o octant-fees.csv
```

---

## Project layout

```
octant/
├─ octant/                 Python package (standard library only)
│  ├─ config.py            Mandate numbers, per-class universes/scales, rules text
│  ├─ agents.py            The eight class-aware agent scorers and rationales
│  ├─ provider.py          DEX (GeckoTerminal/DexScreener), Binance crypto and
│  │                       Yahoo FX adapters + composite OctantMarketProvider
│  ├─ desk.py              Trading engine: cycles, council gate, fills, FX calendar, ledger
│  ├─ store.py             state.json checkpoint, ledger.jsonl, archive/reset
│  ├─ web.py               ThreadingHTTPServer, SSE hub, API, static assets
│  ├─ server.py            CLI entry point (`python -m octant.server`)
│  └─ __main__.py          `python -m octant`
├─ static/
│  ├─ index.html           Dashboard markup and SVG icon sprite
│  ├─ styles.css           Dark editorial-terminal visual system
│  ├─ app.js               State, SSE/polling, rendering, dialogs, controls
│  ├─ favicon.ico
│  └─ fonts/               Locally served Instrument Sans + JetBrains Mono (OFL)
├─ tests/                  121 unittest cases with fake providers
├─ data/                   Runtime ledger, checkpoint and archive/
├─ run.bat / run.ps1       Windows launchers
└─ README.md
```

There is no trading or wallet SDK in the dependency tree and no code path that
signs or broadcasts a transaction.

---

## Tests

```powershell
python -m unittest discover -s tests -t .
```

The suite uses deterministic fake providers and a temporary data directory. It
covers the mandate arithmetic, sizing and fees, stops and thesis exits, the
council and Guardian gates, cooldowns, stale quotes, provider parsing and
failover, the ledger/store/reset behavior, the HTTP API, SSE, ledger export
filtering and security headers — plus the multi-asset layer: Binance kline and
Yahoo chart parsing, crypto volume/rank screening, FX session calendar and
coverage/range screening, provider partitioning and failure isolation, closed-FX
desk rules (no evaluations, entries, exits, stops or manual close; one-time
`CLOSED` event; reopen and stop fill), partial class failures, per-class agent
calibration and old-checkpoint upgrade — plus session lifecycle: stop settles
open positions at last marks and records history, new session restarts at $85
while preserving logs and records, guards return `409` codes, stopped sessions
survive restarts and keep the scheduler idle, reset archives and renumbers,
legacy checkpoints and ledgers are tagged as Session #1, and the session HTTP
endpoints and filtered ledger/export behave correctly.

The test modules are:

- `tests/test_agents.py` — scoring, stances and thresholds
- `tests/test_desk.py` — engine behavior, entries, exits, limits, persistence
- `tests/test_provider.py` — DEX market-data parsing and fallbacks
- `tests/test_multi_asset.py` — crypto/FX feeds, composite provider, multi-asset desk, class-aware agents
- `tests/test_web.py` — HTTP routes, controls, exports, SSE, static headers
- `tests/fakes.py` — scripted providers and fixtures

On PowerShell, `unittest` writes progress to stderr, so the shell may style a
passing run as a native-command error. Trust the final `Ran 121 tests ... OK`.

---

## Tuning and limits

Thresholds, fees, cadence and universe filters are constants in
`octant/config.py`. Changing them is supported for the engine, dashboard and
rule text, but existing tests encode the current numbers — run the suite after
editing.

Things to know before relying on the output:

- Simulated fills assume the full size trades at the observed mark. They do not
  model slippage, spread, MEV, priority fees, failed transactions, transfer
  taxes, financing or pool-specific fee tiers. That is especially optimistic for
  FX, where the Yahoo reference bar is not a tradable quote and retail spreads
  are a real cost.
- Crypto majors use Binance USDT spot pairs: "24h volume" is USDT quote volume
  and taker flow comes from kline taker-buy quote volume. FX pairs have no
  volume feed, so Flow uses up/down 5m bar breadth as a proxy, and a small
  sample is damped. The fixed eight-symbol universes mean newly listed majors
  are not discovered automatically.
- Market data comes from public APIs that can lag, rate-limit, gap or change
  shape: GeckoTerminal, DexScreener, Binance and Yahoo Finance. Trending lists
  are not a complete universe, and a Yahoo history gap on weekends can reject a
  pair as `history` until the next live session.
- FX trades continuously from Sunday 21:00 to Friday 22:00 UTC; there is no
  holiday calendar. A held FX position cannot be protected over the weekend,
  and public-holiday gaps or pegged sessions are only caught by the range and
  coverage filters.
- Scores are transparent heuristics, not predictions or investment advice.
- Stop checks happen once per ~10-second cycle, so a fast move can gap well
  past the session's chosen stop-loss before the desk observes it — including
  across the FX weekend gap, where the stop fills at the first observed reopen
  mark.
- The ledger is local plain-text JSONL; anyone with access to this folder can
  read or edit it. Do not expose the server to untrusted networks.
