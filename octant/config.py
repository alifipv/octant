"""Static rules for the Octant paper-trading desk.

Every constraint the user asked for lives here, in one place, so the engine,
the dashboard and the test-suite all read the same numbers.
"""

from __future__ import annotations

APP_NAME = "Octant"
MODE = "paper"  # There is deliberately no live-trading code path.
STARTING_BALANCE = 85.0

# ---- Mandate ---------------------------------------------------------------
MAX_POSITIONS = 3
MAX_POSITION_PCT = 0.50       # of cash available at the moment of entry
STOP_LOSS_PCT = 0.25          # default hard stop at entry price * (1 - 0.25)
STOP_LOSS_MIN_PCT = 0.01      # operator may choose 1%..50% for each new session
STOP_LOSS_MAX_PCT = 0.50
FEE_RATE = 0.0025             # 0.25% per side, charged on entry and exit
MIN_ALLOCATION_USD = 2.00     # no dust positions below this total debit

# ---- Cadence ---------------------------------------------------------------
CYCLE_INTERVAL_SEC = 10.0
DISCOVERY_INTERVAL_SEC = 240.0
STALE_AFTER_SEC = 45.0        # a quote older than this skips a full cycle
RETRY_AFTER_FAILURE_SEC = 8.0
DISCOVERY_RETRY_SEC = 25.0
COOLDOWN_SEC = 90.0           # pause before re-entering a token just exited
HTTP_TIMEOUT_SEC = 18.0

# ---- Market radar ----------------------------------------------------------
# Three asset classes share one council, one ledger and one book:
#   dex    -> GeckoTerminal trending pools + DexScreener marks on Solana and BSC
#   crypto -> major spot pairs on Binance (5m klines: price, volume, taker flow)
#   forex  -> major pairs via Yahoo Finance 5m intraday bars (interbank reference)
DEX_CHAINS = ("solana", "bsc")
CHAINS = DEX_CHAINS            # DEX networks only (kept for DEX-only tooling)
ASSET_CLASSES = ("dex", "crypto", "forex")
ASSET_CLASS_LABELS = {"dex": "DEX", "crypto": "Crypto", "forex": "Forex"}
# Watchlist groups in display order. DEX groups are keyed by network; crypto and
# forex each use one group named after the asset class.
RADAR_GROUPS = ("solana", "bsc", "crypto", "forex")
CHAIN_LABELS = {
    "solana": "Solana", "bsc": "BSC", "crypto": "Crypto", "forex": "Forex", "dex": "DEX",
}
ASSET_CLASS_BY_GROUP = {"solana": "dex", "bsc": "dex", "crypto": "crypto", "forex": "forex"}

WATCHLIST_PER_CHAIN = 8
WATCHLIST_PER_CLASS = 8
MIN_LIQUIDITY_USD = 25_000.0
MIN_VOLUME_24H_USD = 100_000.0
EXCLUDED_BASE_SYMBOLS = {
    "SOL", "WSOL", "USDC", "USDT", "WBNB", "BNB", "FDUSD", "BUSD", "DAI",
    "WETH", "ETH", "WBTC", "BTCB", "USDE", "USD1", "USDS", "TUSD", "CAKE",
}

# Non-DEX quality floors.
MIN_CRYPTO_VOLUME_24H_USD = 25_000_000.0   # 24h spot quote volume floor for a crypto major
MIN_FOREX_RANGE_24H_PCT = 0.08             # below this a pair is pegged or inactive
MIN_FOREX_BARS_24H = 120                   # of 288 possible 5m bars; thinner data is not trusted
MIN_FOREX_COVERAGE = 0.50                  # share of session bars expected in the trailing 24h
MIN_FOREX_COVERAGE_BARS = 24               # do not judge coverage before the session has run 2h
SENTINEL_FOREX_COVERAGE = 0.35             # below this Sentinel vetoes the feed as unreliable
CRYPTO_KLINES_INTERVAL = "5m"
CRYPTO_KLINES_LIMIT = 289                  # 288 completed/current bars = 24h at 5m
FOREX_BAR_RANGE = "5d"
FOREX_BAR_INTERVAL = "5m"
FOREX_FRESH_BAR_SEC = 900.0                # a bar ending within 15 min proves the FX session is live
FX_WEEK_OPEN_UTC = (6, 21)                 # Sunday 21:00 UTC (weekday 6, Monday=0)
FX_WEEK_CLOSE_UTC = (4, 22)                # Friday 22:00 UTC

# Read-only instrument universes for the non-DEX asset classes.
CRYPTO_UNIVERSE = (
    {"key": "BTC", "symbol": "BTC", "name": "Bitcoin", "pair": "BTCUSDT", "quote": "USDT"},
    {"key": "ETH", "symbol": "ETH", "name": "Ethereum", "pair": "ETHUSDT", "quote": "USDT"},
    {"key": "SOL", "symbol": "SOL", "name": "Solana", "pair": "SOLUSDT", "quote": "USDT"},
    {"key": "BNB", "symbol": "BNB", "name": "BNB", "pair": "BNBUSDT", "quote": "USDT"},
    {"key": "XRP", "symbol": "XRP", "name": "XRP", "pair": "XRPUSDT", "quote": "USDT"},
    {"key": "DOGE", "symbol": "DOGE", "name": "Dogecoin", "pair": "DOGEUSDT", "quote": "USDT"},
    {"key": "ADA", "symbol": "ADA", "name": "Cardano", "pair": "ADAUSDT", "quote": "USDT"},
    {"key": "AVAX", "symbol": "AVAX", "name": "Avalanche", "pair": "AVAXUSDT", "quote": "USDT"},
)
FOREX_UNIVERSE = (
    {"key": "EURUSD", "symbol": "EUR/USD", "name": "Euro / US Dollar", "yahoo": "EURUSD=X", "base": "EUR", "quote": "USD"},
    {"key": "GBPUSD", "symbol": "GBP/USD", "name": "British Pound / US Dollar", "yahoo": "GBPUSD=X", "base": "GBP", "quote": "USD"},
    {"key": "USDJPY", "symbol": "USD/JPY", "name": "US Dollar / Japanese Yen", "yahoo": "USDJPY=X", "base": "USD", "quote": "JPY"},
    {"key": "USDCHF", "symbol": "USD/CHF", "name": "US Dollar / Swiss Franc", "yahoo": "USDCHF=X", "base": "USD", "quote": "CHF"},
    {"key": "USDCAD", "symbol": "USD/CAD", "name": "US Dollar / Canadian Dollar", "yahoo": "USDCAD=X", "base": "USD", "quote": "CAD"},
    {"key": "AUDUSD", "symbol": "AUD/USD", "name": "Australian Dollar / US Dollar", "yahoo": "AUDUSD=X", "base": "AUD", "quote": "USD"},
    {"key": "NZDUSD", "symbol": "NZD/USD", "name": "New Zealand Dollar / US Dollar", "yahoo": "NZDUSD=X", "base": "NZD", "quote": "USD"},
    {"key": "EURGBP", "symbol": "EUR/GBP", "name": "Euro / British Pound", "yahoo": "EURGBP=X", "base": "EUR", "quote": "GBP"},
)

# ---- Council thresholds ----------------------------------------------------
ENTRY_THRESHOLD = 30.0        # minimum Allocator conviction to propose an entry
ENTRY_CHARTIST_MIN = 12.0     # Chartist must be at least mildly bullish
ENTRY_FLOW_MIN = 0.0          # Flow must not be net negative
ENTRY_RISK_MAX = 58.0         # Skeptic risk above this blocks a fresh entry
SENTINEL_ENTRY_MIN = 58.0     # Sentinel stance must be "clear"
EXIT_CONVICTION = -18.0       # Allocator theses are exited at or below this
EXIT_RISK_PANIC = 62.0        # ...or when bear risk spikes while momentum fades
MAX_OPINION_LOG_BYTES = 8_000_000

# ---- Per-asset-class calibration -------------------------------------------
# Major crypto pairs and FX move far less than new memecoins, so the Chartist's
# percent-change inputs and the Skeptic's "stretched" levels are scaled per asset
# class. Scores stay on the same -100..+100 scale so every council gate applies
# unchanged. The DEX rows reproduce the original memecoin thresholds exactly.
MOMENTUM_SCALES = {
    "dex": {"m5": 15.0, "h1": 30.0, "h6": 60.0, "h24_log": 25.0},
    "crypto": {"m5": 1.0, "h1": 3.0, "h6": 7.0, "h24_log": 8.0},
    "forex": {"m5": 0.22, "h1": 0.60, "h6": 1.30, "h24_log": 1.0},
}
STRETCH_LEVELS = {
    "dex": {
        "spike_h1": 20.0, "hot_h1": 40.0, "parabolic_h24": 150.0, "extended_h24": 60.0,
        "drawdown_h6": -20.0, "rollover_h1": -8.0,
    },
    "crypto": {
        "spike_h1": 4.0, "hot_h1": 6.0, "parabolic_h24": 18.0, "extended_h24": 9.0,
        "drawdown_h6": -8.0, "rollover_h1": -1.8,
    },
    "forex": {
        "spike_h1": 0.75, "hot_h1": 1.10, "parabolic_h24": 1.8, "extended_h24": 1.1,
        "drawdown_h6": -1.3, "rollover_h1": -0.35,
    },
}

# ---- Display / history limits ---------------------------------------------
LEDGER_MEMORY = 250           # newest events kept in the live snapshot
EQUITY_CURVE_MAX = 720        # 10s cadence -> roughly two hours of tape
TRADE_HISTORY_MAX = 50
TAPE_SAMPLES_MAX = 36         # sparkline prices sent per token
SAMPLE_HISTORY_MAX = 180      # per-token marks kept for the price chart (30 min at 10s cadence)
CHART_MARKS_MAX = 180         # [t, price] marks sent to the dashboard per token
CHART_BARS_MAX = 48           # 5m OHLC bars sent per crypto/FX token (4 hours)

# Human-readable rule summary used by the API, dashboard and README.
RULES = [
    {
        "key": "mode",
        "label": "Execution mode",
        "value": "Paper only",
        "detail": "No wallets, no private keys, no exchange or DEX orders. Fills are simulated at observed market marks.",
    },
    {
        "key": "capital",
        "label": "Starting balance",
        "value": f"${STARTING_BALANCE:,.2f} per session",
        "detail": "Every trading session starts with $85.00 virtual cash. Stopping a session settles open positions at their last observed marks and records it in session history; a new session starts again at $85.00. Reset archives the ledger and history, then starts over.",
    },
    {
        "key": "positions",
        "label": "Position slots",
        "value": f"Maximum {MAX_POSITIONS} open",
        "detail": "At most three instruments can be held at once, across DEX memecoins, crypto majors and FX majors. One position per instrument; no pyramiding or leverage.",
    },
    {
        "key": "sizing",
        "label": "Position sizing",
        "value": f"≤ {int(MAX_POSITION_PCT * 100)}% of available cash",
        "detail": "A position's total debit (notional + entry fee) is capped at half of the cash available immediately before entry. The cap compounds down as cash is deployed.",
    },
    {
        "key": "stop",
        "label": "Stop-loss",
        "value": f"Choose {int(STOP_LOSS_MIN_PCT * 100)}%–{int(STOP_LOSS_MAX_PCT * 100)}% per session",
        "detail": (
            f"Default −{int(STOP_LOSS_PCT * 100)}% from entry. Each new session asks for a stop-loss between "
            f"{int(STOP_LOSS_MIN_PCT * 100)}% and {int(STOP_LOSS_MAX_PCT * 100)}%; every entry in that session registers "
            "a hard stop at entry × (1 − stop). It is checked on every cycle against the latest observed mark; "
            "gaps are filled at the observed mark. FX positions are not traded while the FX session is closed."
        ),
    },
    {
        "key": "fees",
        "label": "Trading fee",
        "value": f"{FEE_RATE * 100:.2f}% per side",
        "detail": "A simulated fee is charged on entry notional and again on gross exit proceeds. Every fee is written to the ledger as its own event.",
    },
    {
        "key": "exits",
        "label": "Thesis exit",
        "value": f"Conviction ≤ {EXIT_CONVICTION:+.0f} or risk spike",
        "detail": "Besides the hard stop, the council can exit a position when its thesis breaks: Allocator conviction falls to −18 or lower, or bear risk spikes to 62+ while momentum and flow both fade.",
    },
    {
        "key": "data",
        "label": "Market data",
        "value": "GeckoTerminal · DexScreener · Binance · Yahoo Finance",
        "detail": "DEX memecoins: trending Solana and BSC pools from GeckoTerminal, marked with DexScreener (liquidity, volume, transactions, pool age). Crypto majors: eight large-cap spot pairs on Binance, with 5m kline volume and taker-buy flow. FX majors: eight major pairs from Yahoo Finance 5m interbank bars (breadth and range, no volume feed). USD majors trade 24/7; FX follows the weekly session and closed pairs are marked at the last close with no entries or exits. If open-market marks go stale, trading pauses instead of guessing.",
    },
]
