"""Multi-asset tests: crypto-major and FX feeds, composite provider, desk rules, agents."""

from __future__ import annotations

import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest.mock import patch

import octant.provider as provider_mod
from octant import config
from octant.agents import chartist_opinion, evaluate_token, flow_opinion, sentinel_opinion
from octant.desk import DeskError, TradingDesk, _fx_reopen_epoch, _fx_week_expected_open, _token_is_fresh
from octant.provider import (
    CryptoMajorProvider,
    ForexProvider,
    GeckoDexProvider,
    OctantMarketProvider,
    ProviderError,
    _fx_expected_bars_completed,
    _parse_binance_bars,
    _parse_binance_quote,
    _parse_yahoo_chart,
    _parse_yahoo_quote,
)
from octant.store import StateStore
from tests.fakes import STRONG, FakeClock, FakeProvider

# Fixed UTC anchors (see test_desk for engine conventions).
FX_OPEN = 1781697600.0     # Wed 2026-06-17 12:00 UTC — weekly FX session open
FX_CLOSED = 1781956800.0   # Sat 2026-06-20 12:00 UTC — weekly FX session closed
FX_REOPEN = 1782075600.0   # Sun 2026-06-21 21:00 UTC — next weekly open
FRI_CLOSE = 1781906400.0   # Fri 2026-06-19 22:00 UTC

BTC_SPEC = {"key": "BTC", "symbol": "BTC", "name": "Bitcoin", "pair": "BTCUSDT", "quote": "USDT"}
EURUSD_SPEC = {"key": "EURUSD", "symbol": "EUR/USD", "name": "Euro / US Dollar", "yahoo": "EURUSD=X", "base": "EUR", "quote": "USD"}
EURGBP_SPEC = {"key": "EURGBP", "symbol": "EUR/GBP", "name": "Euro / British Pound", "yahoo": "EURGBP=X", "base": "EUR", "quote": "GBP"}


def events(snapshot: dict, etype: str | None = None, **match) -> list[dict]:
    out = []
    for event in snapshot["ledger"]:
        if etype is not None and event.get("type") != etype:
            continue
        if all(event.get(key) == value for key, value in match.items()):
            out.append(event)
    return out


def crypto_setup(symbol: str = "BTC", name: str = "Bitcoin", price: float = 50_000.0, **overrides) -> dict:
    """A strong crypto-major tape that clears every council gate when the market is open."""
    data = {
        "name": name,
        "price": price,
        "liquidity_usd": 0.0,
        "fdv_usd": None,
        "quote_symbol": "USDT",
        "base_symbol": symbol,
        "venue": "binance_spot",
        "venue_name": "Binance Spot",
        "dex": "binance_spot",
        "dex_name": "Binance Spot",
        "volume_usd": {"h1": 1_200_000_000.0, "h6": 5_000_000_000.0, "h24": 20_000_000_000.0},
        "changes": {"m5": 0.9, "h1": 2.4, "h6": 5.5, "h24": 9.0},
        "txns": {
            "m5": {"buys": 60_000_000, "sells": 30_000_000},
            "h1": {"buys": 720_000_000, "sells": 480_000_000},
            "h6": {"buys": 3_100_000_000, "sells": 1_900_000_000},
            "h24": {"buys": 12_000_000_000, "sells": 8_000_000_000},
        },
        "range_24h_pct": 3.6,
        "high_24h": price * 1.02,
        "low_24h": price * 0.985,
        "bars_24h": 288,
        "usd_leg": True,
        "market_open": True,
        "market_status": "open",
        "age_hours": 0.0,
    }
    data.update(overrides)
    return data


def forex_setup(base: str = "EUR", quote: str = "USD", price: float = 1.07, **overrides) -> dict:
    """A strong open-session FX-major tape (breadth bars, no volume feed)."""
    data = {
        "name": f"{base} / {quote}",
        "price": price,
        "liquidity_usd": 0.0,
        "fdv_usd": None,
        "quote_symbol": quote,
        "base_symbol": base,
        "venue": "interbank",
        "venue_name": "Interbank FX",
        "dex": "interbank",
        "dex_name": "Interbank FX",
        "volume_usd": {"h1": 0.0, "h6": 0.0, "h24": 0.0},
        "changes": {"m5": 0.06, "h1": 0.22, "h6": 0.5, "h24": 0.8},
        "txns": {
            "m5": {"buys": 4, "sells": 1},
            "h1": {"buys": 10, "sells": 2},
            "h6": {"buys": 45, "sells": 27},
            "h24": {"buys": 160, "sells": 128},
        },
        "range_24h_pct": 0.72,
        "high_24h": price * 1.004,
        "low_24h": price * 0.997,
        "bars_24h": 288,
        "bars_expected_24h": 288,
        "bar_coverage": 1.0,
        "usd_leg": "USD" in (base, quote),
        "market_open": True,
        "market_status": "open",
        "age_hours": 0.0,
    }
    data.update(overrides)
    return data


# ---------------------------------------------------------------------------
# Crypto majors — Binance 5m klines
# ---------------------------------------------------------------------------


def binance_rows(
    start_sec: float,
    count: int,
    *,
    price: float = 100.0,
    step: float = 1.0,
    qv: float = 1_000.0,
    tbq: float = 600.0,
    qv_step: float = 0.0,
    tbq_step: float = 0.0,
) -> list[list]:
    """Synthetic Binance kline rows: [open_time, o, h, l, c, vol, close_time, qv, n, tbb, tbq, ignore]."""
    rows = []
    for i in range(count):
        opened_ms = int(round((start_sec + i * 300.0) * 1000.0))
        close = price + i * step
        open_ = price + (i - 1) * step if i > 0 else price
        high = close + 2.0
        low = open_ - 1.0
        q = qv + i * qv_step
        tb = tbq + i * tbq_step
        rows.append(
            [opened_ms, str(open_), str(high), str(low), str(close), "1.0", opened_ms + 299_999, str(q), 10, "0.5", str(tb), "0"]
        )
    return rows


class CryptoFeedTests(unittest.TestCase):
    def test_binance_bars_and_quote_math(self) -> None:
        last_open = FX_OPEN - 300.0
        first_open = last_open - 11 * 300.0
        rows = binance_rows(first_open, 12, price=100.0, step=1.0, qv=1000.0, tbq=600.0, qv_step=1000.0, tbq_step=600.0)
        rows.append(["bad-row"])  # malformed rows are skipped; the series still parses

        bars = _parse_binance_bars(rows)
        self.assertEqual(len(bars), 12)
        self.assertEqual(bars[0]["t"], first_open)
        self.assertEqual(bars[-1]["close"], 111.0)
        self.assertEqual(bars[-1]["qv"], 12_000.0)
        self.assertEqual(bars[-1]["tbq"], 7_200.0)

        fetched_at = last_open + 300.0 + 60.0  # last bar closed 60s ago — live
        quote = _parse_binance_quote(BTC_SPEC, rows, fetched_at)

        self.assertEqual(quote["id"], "crypto:BTC")
        self.assertEqual(quote["asset_class"], "crypto")
        self.assertEqual(quote["chain"], "crypto")
        self.assertEqual(quote["symbol"], "BTC")
        self.assertEqual(quote["quote_symbol"], "USDT")
        self.assertEqual(quote["venue"], "binance_spot")
        self.assertEqual(quote["venue_name"], "Binance Spot")
        self.assertEqual(quote["source"], "binance")
        self.assertTrue(quote["market_open"])
        self.assertEqual(quote["market_status"], "open")
        self.assertEqual(quote["price"], 111.0)
        self.assertEqual(quote["updated_at"], fetched_at)
        # Volume is real quote volume for the 1h / 6h / 24h windows (12 bars exist at most).
        self.assertEqual(quote["volume_usd"], {"h1": 78_000.0, "h6": 78_000.0, "h24": 78_000.0})
        # Taker-buy quote volume vs the rest of quote volume, in whole dollars.
        self.assertEqual(quote["txns"]["m5"], {"buys": 7_200, "sells": 4_800})
        self.assertEqual(quote["txns"]["h1"], {"buys": 46_800, "sells": 31_200})
        self.assertEqual(quote["txns"]["h24"], {"buys": 46_800, "sells": 31_200})
        self.assertEqual(quote["bars_24h"], 12)
        # Compact OHLC rows for the dashboard candlestick view: [t, o, h, l, c].
        self.assertEqual(len(quote["bars"]), 12)
        last = quote["bars"][-1]
        self.assertEqual(len(last), 5)
        for got, want in zip(last, (last_open, 110.0, 113.0, 109.0, 111.0)):
            self.assertAlmostEqual(got, want, places=9)
        self.assertAlmostEqual(quote["high_24h"], 113.0, places=9)
        self.assertAlmostEqual(quote["low_24h"], 99.0, places=9)
        self.assertAlmostEqual(quote["range_24h_pct"], (113.0 - 99.0) / 99.0 * 100.0, places=3)
        closes = [100.0 + i for i in range(12)]
        self.assertAlmostEqual(quote["changes"]["h1"], (111.0 / closes[0] - 1.0) * 100.0, places=9)
        self.assertAlmostEqual(quote["changes"]["m5"], (111.0 / closes[-2] - 1.0) * 100.0, places=9)
        self.assertTrue(quote["usd_leg"])
        self.assertEqual(quote["liquidity_usd"], 0.0)

    def test_stale_klines_are_pinned_to_the_bar_close_time(self) -> None:
        last_open = FX_OPEN - 300.0
        rows = binance_rows(last_open - 8 * 300.0, 9)
        fetched_at = last_open + 300.0 + config.FOREX_FRESH_BAR_SEC + 120.0
        quote = _parse_binance_quote(BTC_SPEC, rows, fetched_at)
        self.assertEqual(quote["updated_at"], last_open + 300.0)
        self.assertTrue(quote["market_open"])  # crypto spot never has a weekly close

    def test_binance_payload_shape_errors(self) -> None:
        with self.assertRaises(ProviderError) as ctx:
            _parse_binance_bars({"not": "a list"})
        self.assertEqual(ctx.exception.code, "invalid_payload")
        with self.assertRaises(ProviderError):
            _parse_binance_quote(BTC_SPEC, binance_rows(FX_OPEN, 3), FX_OPEN)

    def test_crypto_discover_volume_floor_rank_cutoff_and_top_eight(self) -> None:
        now = FX_OPEN
        start = now - 288 * 300.0
        symbols = [f"SYM{i}" for i in range(10)]
        volumes = {"SYM0": 10_000_000.0}
        for index in range(1, 10):
            volumes[f"SYM{index}"] = 1_000_000_000.0 - index * 100_000_000.0  # 900M .. 100M
        universe = [
            {"key": sym, "symbol": sym, "name": f"{sym} Coin", "pair": f"{sym}USDT", "quote": "USDT"} for sym in symbols
        ]
        payloads = {
            f"{sym}USDT": binance_rows(
                start, 288, price=100.0, step=0.0, qv=volumes[sym] / 288.0, tbq=volumes[sym] / 288.0 * 0.6
            )
            for sym in symbols
        }
        seen_urls: list[str] = []

        def fake_get(url, timeout=None, headers=None):
            seen_urls.append(url)
            symbol = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["symbol"][0]
            return payloads[symbol]

        with patch.object(provider_mod, "_http_get_json", side_effect=fake_get):
            result = CryptoMajorProvider(universe).discover()

        self.assertTrue(all(url.startswith(provider_mod.BINANCE_HOSTS[0] + "/api/v3/klines?") for url in seen_urls))
        self.assertIn("interval=5m", seen_urls[0])
        self.assertIn("limit=289", seen_urls[0])
        self.assertEqual(result["errors"], {})
        entry = result["by_chain"]["crypto"]
        self.assertEqual([pool["symbol"] for pool in entry["pools"]], [f"SYM{i}" for i in range(1, 9)])
        self.assertEqual([pool["trending_rank"] for pool in entry["pools"]], list(range(1, 9)))
        self.assertEqual(entry["raw_count"], 10)
        self.assertEqual(entry["passing_count"], 9)
        codes = {item["symbol"]: item["code"] for item in entry["rejected"]}
        self.assertEqual(codes, {"SYM0": "volume", "SYM9": "rank_cutoff"})
        low = next(item for item in entry["rejected"] if item["symbol"] == "SYM0")
        self.assertIn("below the $25,000,000 floor", low["reason"])
        self.assertEqual(low["token_id"], "crypto:SYM0")
        self.assertEqual(low["asset_class"], "crypto")
        self.assertEqual(low["chain"], "crypto")
        cutoff = next(item for item in entry["rejected"] if item["symbol"] == "SYM9")
        self.assertIn("ranked #9 among qualifying crypto majors", cutoff["reason"])

    def test_crypto_discover_isolates_a_failed_symbol(self) -> None:
        now = FX_OPEN
        start = now - 288 * 300.0
        universe = [
            {"key": "BTC", "symbol": "BTC", "name": "Bitcoin", "pair": "BTCUSDT", "quote": "USDT"},
            {"key": "BAD", "symbol": "BAD", "name": "Broken", "pair": "BADUSDT", "quote": "USDT"},
        ]
        good = binance_rows(start, 288, price=100.0, step=0.0, qv=1_000_000.0, tbq=600_000.0)

        def fake_get(url, timeout=None, headers=None):
            symbol = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["symbol"][0]
            if symbol == "BADUSDT":
                raise ProviderError("Binance klines HTTP 503", code="http", status=503)
            return good

        with patch.object(provider_mod, "_http_get_json", side_effect=fake_get):
            result = CryptoMajorProvider(universe).discover()
        entry = result["by_chain"]["crypto"]
        self.assertEqual([pool["symbol"] for pool in entry["pools"]], ["BTC"])
        self.assertIn("BAD: Binance klines HTTP 503", result["errors"]["crypto"])
        self.assertEqual(entry["raw_count"], 2)

    def test_crypto_refresh_remaps_ids_tolerates_legacy_tokens_and_reports_failures(self) -> None:
        now = FX_OPEN
        start = now - 288 * 300.0
        payloads = {
            "BTCUSDT": binance_rows(start, 288, price=50_000.0, step=0.0, qv=50_000_000.0, tbq=30_000_000.0),
            "ETHUSDT": [["bad"]],
        }
        universe = [
            {"key": "BTC", "symbol": "BTC", "name": "Bitcoin", "pair": "BTCUSDT", "quote": "USDT"},
            {"key": "ETH", "symbol": "ETH", "name": "Ethereum", "pair": "ETHUSDT", "quote": "USDT"},
        ]
        tokens = [
            {"id": "crypto:BTC", "token_address": "BTC", "symbol": "BTC", "chain": "crypto", "asset_class": "crypto", "trending_rank": 3},
            # A token without token_address / asset_class resolves through its symbol and chain.
            {"id": "crypto:BTC-legacy", "symbol": "BTC", "chain": "crypto"},
            {"id": "crypto:ETH", "token_address": "ETH", "symbol": "ETH", "chain": "crypto", "asset_class": "crypto"},
        ]

        def fake_get(url, timeout=None, headers=None):
            symbol = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)["symbol"][0]
            return payloads[symbol]

        with patch.object(provider_mod, "_http_get_json", side_effect=fake_get):
            result = CryptoMajorProvider(universe).refresh(tokens)

        self.assertEqual(set(result["quotes"]), {"crypto:BTC", "crypto:BTC-legacy"})
        self.assertEqual(result["quotes"]["crypto:BTC"]["id"], "crypto:BTC")
        self.assertEqual(result["quotes"]["crypto:BTC"]["trending_rank"], 3)
        self.assertEqual(result["quotes"]["crypto:BTC-legacy"]["id"], "crypto:BTC-legacy")
        self.assertIsNone(result["quotes"]["crypto:BTC-legacy"]["trending_rank"])
        self.assertEqual(result["quotes"]["crypto:BTC"]["price"], 50_000.0)
        self.assertEqual(result["missing"], [])
        self.assertIn("ETH", result["errors"]["crypto"])


# ---------------------------------------------------------------------------
# FX majors — Yahoo Finance 5m charts
# ---------------------------------------------------------------------------


def yahoo_payload(
    bars: list[tuple[float, float, float, float, float]],
    *,
    price: float | None = None,
    market_time: float | None = None,
    symbol: str = "EURUSD=X",
) -> dict:
    return {
        "chart": {
            "result": [
                {
                    "meta": {
                        "symbol": symbol,
                        "regularMarketPrice": bars[-1][4] if price is None else price,
                        "regularMarketTime": (bars[-1][0] + 60.0) if market_time is None else market_time,
                        "exchangeTimezoneName": "Europe/London",
                    },
                    "timestamp": [int(round(bar[0])) for bar in bars],
                    "indicators": {
                        "quote": [
                            {
                                "open": [bar[1] for bar in bars],
                                "high": [bar[2] for bar in bars],
                                "low": [bar[3] for bar in bars],
                                "close": [bar[4] for bar in bars],
                            }
                        ]
                    },
                }
            ],
            "error": None,
        }
    }


def fx_trend_bars(last_start: float, count: int, *, start_price: float = 1.07, step: float = 0.00005, spread: float = 0.001):
    bars: list[tuple[float, float, float, float, float]] = []
    for i in range(count):
        t = last_start - (count - 1 - i) * 300.0
        close = start_price + i * step
        open_ = close - step if i > 0 else close
        bars.append((t, open_, close + spread, open_ - spread, close))
    return bars


def fx_flat_bars(end_start: float, count: int, *, price: float = 1.0, range_amp: float = 0.0):
    """Bars closing exactly at ``end_start``: flat tape with an optional first-low/last-high range."""
    bars: list[tuple[float, float, float, float, float]] = []
    for i in range(count):
        t = end_start - (count - 1 - i) * 300.0
        high = price + range_amp if i == count - 1 else price
        low = price - range_amp if i == 0 else price
        bars.append((t, price, high, low, price))
    return bars


class ForexFeedTests(unittest.TestCase):
    def test_fx_weekly_session_boundaries(self) -> None:
        def ts(*parts: int) -> float:
            from datetime import datetime, timezone

            return datetime(*parts, tzinfo=timezone.utc).timestamp()

        self.assertTrue(_fx_week_expected_open(ts(2026, 6, 17, 12, 0)))    # Wednesday
        self.assertTrue(_fx_week_expected_open(ts(2026, 6, 19, 21, 59)))   # Friday before the close
        self.assertFalse(_fx_week_expected_open(ts(2026, 6, 19, 22, 0)))   # Friday close
        self.assertFalse(_fx_week_expected_open(ts(2026, 6, 20, 12, 0)))   # Saturday
        self.assertFalse(_fx_week_expected_open(ts(2026, 6, 21, 20, 59)))  # Sunday before the open
        self.assertTrue(_fx_week_expected_open(ts(2026, 6, 21, 21, 0)))    # Sunday open
        self.assertTrue(_fx_week_expected_open(ts(2026, 6, 22, 0, 10)))    # Monday

    def test_fx_expected_bars_completed_counts_only_open_session_buckets(self) -> None:
        self.assertEqual(_fx_expected_bars_completed(FX_OPEN), 288)        # midweek: a full 24h of bars
        self.assertEqual(_fx_expected_bars_completed(FX_CLOSED), 120)      # Sat noon: only Friday 12:00-22:00
        self.assertEqual(_fx_expected_bars_completed(FX_CLOSED - 12 * 3600), 264)  # Sat 00:00: the full Friday session
        self.assertEqual(_fx_expected_bars_completed(1782075600.0 + 3600.0), 12)  # Sun 22:00: one hour after open
        self.assertEqual(_fx_expected_bars_completed(1782075600.0 - 12 * 3600.0), 0)  # Sun 09:00: still closed

    def test_desk_fx_reopen_helpers(self) -> None:
        self.assertTrue(_fx_week_expected_open(FX_OPEN))
        self.assertFalse(_fx_week_expected_open(FX_CLOSED))
        self.assertEqual(_fx_reopen_epoch(FX_CLOSED), FX_REOPEN)
        # While the session is open, the helper points at the *next* weekly open.
        self.assertEqual(_fx_reopen_epoch(FX_OPEN), 1782075600.0)
        self.assertEqual(_fx_reopen_epoch(FX_REOPEN - 1.0), FX_REOPEN)

    def test_yahoo_chart_parsing_skips_null_bars_and_sorts(self) -> None:
        payload = {
            "chart": {
                "result": [
                    {
                        "meta": {"regularMarketPrice": 1.2},
                        "timestamp": [1600, 1000, 1300],
                        "indicators": {
                            "quote": [
                                {"open": [1.15, 1.0, None], "high": [1.25, 1.1, None], "low": [1.1, 0.9, None], "close": [1.2, 1.1, None]}
                            ]
                        },
                    }
                ],
                "error": None,
            }
        }
        bars, meta = _parse_yahoo_chart(payload)
        self.assertEqual([bar["t"] for bar in bars], [1000.0, 1600.0])
        self.assertEqual([bar["close"] for bar in bars], [1.1, 1.2])
        self.assertEqual(meta["regularMarketPrice"], 1.2)

        with self.assertRaises(ProviderError) as ctx:
            _parse_yahoo_chart({"chart": {"result": None, "error": {"description": "No data found"}}})
        self.assertIn("No data found", str(ctx.exception))
        with self.assertRaises(ProviderError):
            _parse_yahoo_chart({"chart": {"result": [], "error": None}})
        with self.assertRaises(ProviderError):
            _parse_yahoo_chart(["not", "a", "dict"])

    def test_yahoo_quote_open_midweek(self) -> None:
        fetched_at = FX_OPEN
        bars = fx_trend_bars(fetched_at - 300.0, 288)
        payload = yahoo_payload(bars)
        quote = _parse_yahoo_quote(EURUSD_SPEC, payload, fetched_at)

        last_close = bars[-1][4]
        self.assertEqual(quote["id"], "forex:EURUSD")
        self.assertEqual(quote["asset_class"], "forex")
        self.assertEqual(quote["chain"], "forex")
        self.assertEqual(quote["symbol"], "EUR/USD")
        self.assertEqual(quote["base_symbol"], "EUR")
        self.assertEqual(quote["quote_symbol"], "USD")
        self.assertEqual(quote["dex"], "interbank")
        self.assertEqual(quote["venue"], "interbank")
        self.assertEqual(quote["venue_name"], "Interbank FX")
        self.assertEqual(quote["source"], "yahoo")
        self.assertIn("EURUSD=X", quote["pair_url"])
        self.assertAlmostEqual(quote["price"], last_close, places=12)
        self.assertTrue(quote["market_open"])
        self.assertEqual(quote["market_status"], "open")
        self.assertEqual(quote["updated_at"], fetched_at)
        self.assertEqual(quote["volume_usd"], {"h1": 0.0, "h6": 0.0, "h24": 0.0})
        self.assertEqual(quote["txns"]["m5"], {"buys": 1, "sells": 0})
        self.assertEqual(quote["txns"]["h1"], {"buys": 12, "sells": 0})
        self.assertEqual(quote["txns"]["h6"], {"buys": 72, "sells": 0})
        self.assertEqual(quote["txns"]["h24"], {"buys": 287, "sells": 0})
        self.assertEqual(quote["bars_24h"], 288)
        self.assertEqual(quote["bars_expected_24h"], 288)
        self.assertEqual(quote["bar_coverage"], 1.0)
        # The dashboard only receives the latest 48 five-minute bars (4 hours).
        self.assertEqual(len(quote["bars"]), config.CHART_BARS_MAX)
        self.assertAlmostEqual(quote["bars"][-1][0], bars[-1][0], places=9)
        self.assertAlmostEqual(quote["bars"][-1][4], last_close, places=12)
        self.assertAlmostEqual(quote["high_24h"], bars[-1][4] + 0.001, places=12)
        self.assertAlmostEqual(quote["low_24h"], bars[0][3], places=12)
        expected_range = (quote["high_24h"] - quote["low_24h"]) / quote["low_24h"] * 100.0
        self.assertAlmostEqual(quote["range_24h_pct"], expected_range, places=3)
        closes = [bar[4] for bar in bars]
        self.assertAlmostEqual(quote["changes"]["h1"], (last_close / closes[-13] - 1.0) * 100.0, places=9)
        self.assertAlmostEqual(quote["changes"]["h24"], (last_close / closes[0] - 1.0) * 100.0, places=9)
        self.assertTrue(quote["usd_leg"])

    def test_yahoo_quote_meta_price_missing_falls_back_to_last_close(self) -> None:
        fetched_at = FX_OPEN
        bars = fx_trend_bars(fetched_at - 300.0, 24)
        payload = yahoo_payload(bars, price=0.0)
        quote = _parse_yahoo_quote(EURUSD_SPEC, payload, fetched_at)
        self.assertAlmostEqual(quote["price"], bars[-1][4], places=12)
        # Too few bars for the 24h coverage window is still reported honestly.
        self.assertEqual(quote["bars_24h"], 24)
        self.assertEqual(quote["bars_expected_24h"], 288)
        self.assertAlmostEqual(quote["bar_coverage"], 24 / 288, places=4)

    def test_yahoo_quote_cross_pair_has_no_usd_leg(self) -> None:
        fetched_at = FX_OPEN
        payload = yahoo_payload(fx_trend_bars(fetched_at - 300.0, 288, start_price=0.85, step=0.00002, spread=0.0005), symbol="EURGBP=X")
        quote = _parse_yahoo_quote(EURGBP_SPEC, payload, fetched_at)
        self.assertEqual(quote["id"], "forex:EURGBP")
        self.assertEqual(quote["base_symbol"], "EUR")
        self.assertEqual(quote["quote_symbol"], "GBP")
        self.assertFalse(quote["usd_leg"])

    def test_yahoo_quote_closed_weekend_with_trailing_bars_and_without(self) -> None:
        last_start = FRI_CLOSE - 300.0  # Friday 21:55 UTC, the last bar of the week
        bars = fx_trend_bars(last_start, 288)
        market_time = last_start + 60.0
        payload = yahoo_payload(bars, market_time=market_time)

        # Saturday noon: trailing 24h (Fri 12:00 -> Sat 12:00) holds exactly the 120 open-session bars.
        quote = _parse_yahoo_quote(EURUSD_SPEC, payload, FX_CLOSED)
        self.assertFalse(quote["market_open"])
        self.assertEqual(quote["market_status"], "closed")
        self.assertFalse(_fx_week_expected_open(FX_CLOSED))
        self.assertEqual(quote["updated_at"], FRI_CLOSE)
        self.assertNotEqual(quote["updated_at"], FX_CLOSED)
        self.assertEqual(quote["bars_24h"], 120)
        self.assertEqual(quote["bars_expected_24h"], 120)
        self.assertEqual(quote["bar_coverage"], 1.0)
        self.assertGreater(quote["range_24h_pct"], 0.08)

        # Late Saturday (23:00 UTC): no bars at all in the trailing 24h, so the last live
        # session's 24h window is reported and coverage is not judged (expected = 0).
        late_sat = FX_CLOSED + 11 * 3600.0
        quote = _parse_yahoo_quote(EURUSD_SPEC, payload, late_sat)
        self.assertFalse(quote["market_open"])
        self.assertEqual(quote["updated_at"], FRI_CLOSE)
        self.assertEqual(quote["bars_24h"], 288)
        self.assertEqual(quote["bars_expected_24h"], 0)
        self.assertEqual(quote["bar_coverage"], 1.0)
        self.assertGreater(quote["range_24h_pct"], 0.08)

        # A live weekend print (fresh regularMarketTime) proves the session is open.
        live_quote = _parse_yahoo_quote(EURUSD_SPEC, yahoo_payload(bars, market_time=FX_CLOSED - 5.0), FX_CLOSED)
        self.assertTrue(live_quote["market_open"])
        self.assertEqual(live_quote["updated_at"], FX_CLOSED)

    def test_forex_discover_rejects_history_volatility_and_rank_cutoff(self) -> None:
        now = FX_OPEN
        end_start = now - 300.0
        keys = [f"P{i}" for i in range(9)]  # P0 smallest range .. P8 largest range
        universe = [
            {"key": key, "symbol": f"{key}/USD", "name": f"Pair {key}", "yahoo": f"{key}=X", "base": key, "quote": "USD"}
            for key in keys
        ]
        universe.append({"key": "SPARSE", "symbol": "SPR/USD", "name": "Sparse Pair", "yahoo": "SPARSE=X", "base": "SPR", "quote": "USD"})
        universe.append({"key": "FLAT", "symbol": "FLT/USD", "name": "Flat Pair", "yahoo": "FLAT=X", "base": "FLT", "quote": "USD"})
        universe.append({"key": "BROKEN", "symbol": "BRK/USD", "name": "Broken Pair", "yahoo": "BROKEN=X", "base": "BRK", "quote": "USD"})
        payloads: dict[str, dict] = {}
        for index, key in enumerate(keys):
            amp = 0.0005 * (index + 1)
            payloads[f"{key}=X"] = yahoo_payload(fx_flat_bars(end_start, 288, range_amp=amp), symbol=f"{key}=X")
        payloads["SPARSE=X"] = yahoo_payload(fx_flat_bars(end_start, 14, range_amp=0.01), symbol="SPARSE=X")
        payloads["FLAT=X"] = yahoo_payload(fx_flat_bars(end_start, 288, range_amp=0.0), symbol="FLAT=X")
        error_payload = {"chart": {"result": None, "error": {"description": "No data found"}}}
        seen_headers: list[dict] = []

        def fake_get(url, timeout=None, headers=None):
            seen_headers.append(dict(headers or {}))
            if "/BROKEN=X" in url:
                return error_payload
            symbol = urllib.parse.unquote(url.split("/v8/finance/chart/", 1)[1].split("?", 1)[0])
            return payloads[symbol]

        with patch.object(provider_mod, "_http_get_json", side_effect=fake_get):
            with patch.object(provider_mod.time, "time", return_value=now):
                result = ForexProvider(universe).discover()

        self.assertTrue(seen_headers)
        for headers in seen_headers:
            self.assertEqual(headers.get("User-Agent"), provider_mod.YAHOO_USER_AGENT)
        entry = result["by_chain"]["forex"]
        # Sorted by 24h range, best first: P8 .. P1 admitted, P0 is rank 9 and cut.
        self.assertEqual([pool["symbol"] for pool in entry["pools"]], [f"P{i}/USD" for i in range(8, 0, -1)])
        self.assertEqual([pool["trending_rank"] for pool in entry["pools"]], list(range(1, 9)))
        self.assertEqual(entry["raw_count"], 12)
        self.assertEqual(entry["passing_count"], 9)
        codes = {item["symbol"]: item["code"] for item in entry["rejected"]}
        self.assertEqual(codes, {"SPR/USD": "history", "FLT/USD": "volatility", "P0/USD": "rank_cutoff"})
        sparse = next(item for item in entry["rejected"] if item["symbol"] == "SPR/USD")
        self.assertIn("incomplete intraday history: 14 of ~288 five-minute bars in the last 24h", sparse["reason"])
        self.assertIn("(5% coverage)", sparse["reason"])
        flat = next(item for item in entry["rejected"] if item["symbol"] == "FLT/USD")
        self.assertIn("below the 0.08% floor", flat["reason"])
        self.assertEqual(flat["code"], "volatility")
        cutoff = next(item for item in entry["rejected"] if item["symbol"] == "P0/USD")
        self.assertIn("ranked #9 among qualifying FX majors", cutoff["reason"])
        self.assertIn("BRK/USD: Yahoo Finance: No data found", result["errors"]["forex"])
        self.assertFalse(any(pool["symbol"] == "BRK/USD" for pool in entry["pools"]))

    def test_forex_discover_runs_in_the_weekend_closed_regime(self) -> None:
        """A weekend shutdown leaves a zero passing count but still reports why pairs were cut."""
        universe = [{"key": "SPARSE", "symbol": "SPR/USD", "name": "Sparse Pair", "yahoo": "SPARSE=X", "base": "SPR", "quote": "USD"}]
        # 14 Saturday bars parse fine but cover only 14 of the 120 open-session bars of the trailing 24h.
        payload = yahoo_payload(fx_flat_bars(FX_CLOSED - 300.0, 14, range_amp=0.01), symbol="SPARSE=X")

        def fake_get(url, timeout=None, headers=None):
            return payload

        with patch.object(provider_mod, "_http_get_json", side_effect=fake_get):
            with patch.object(provider_mod.time, "time", return_value=FX_CLOSED):
                result = ForexProvider(universe).discover()
        entry = result["by_chain"]["forex"]
        self.assertEqual(entry["pools"], [])
        self.assertEqual(entry["passing_count"], 0)
        self.assertEqual(entry["rejected"][0]["code"], "history")
        self.assertEqual(result["errors"], {})

    def test_forex_refresh_remaps_ids_and_reports_failed_pair(self) -> None:
        now = FX_OPEN
        start = now - 300.0
        payloads = {"EURUSD=X": yahoo_payload(fx_trend_bars(start, 288), symbol="EURUSD=X")}
        error_payload = {"chart": {"result": None, "error": {"description": "No data found"}}}
        universe = [
            {"key": "EURUSD", "symbol": "EUR/USD", "name": "Euro / US Dollar", "yahoo": "EURUSD=X", "base": "EUR", "quote": "USD"},
            {"key": "GBPUSD", "symbol": "GBP/USD", "name": "British Pound / US Dollar", "yahoo": "GBPUSD=X", "base": "GBP", "quote": "USD"},
        ]
        tokens = [
            {"id": "forex:EURUSD", "token_address": "EURUSD", "symbol": "EUR/USD", "chain": "forex", "asset_class": "forex", "trending_rank": 2},
            {"id": "forex:EURUSD-dup", "token_address": "EURUSD", "symbol": "EUR/USD", "chain": "forex"},
            {"id": "forex:GBPUSD", "token_address": "GBPUSD", "symbol": "GBP/USD", "chain": "forex", "asset_class": "forex"},
        ]

        def fake_get(url, timeout=None, headers=None):
            if "/GBPUSD=X" in url:
                return error_payload
            return payloads["EURUSD=X"]

        with patch.object(provider_mod, "_http_get_json", side_effect=fake_get):
            with patch.object(provider_mod.time, "time", return_value=now):
                result = ForexProvider(universe).refresh(tokens)

        self.assertEqual(set(result["quotes"]), {"forex:EURUSD", "forex:EURUSD-dup"})
        self.assertEqual(result["quotes"]["forex:EURUSD"]["id"], "forex:EURUSD")
        self.assertEqual(result["quotes"]["forex:EURUSD"]["trending_rank"], 2)
        self.assertEqual(result["quotes"]["forex:EURUSD-dup"]["id"], "forex:EURUSD-dup")
        self.assertIsNone(result["quotes"]["forex:EURUSD-dup"]["trending_rank"])
        self.assertEqual(result["quotes"]["forex:EURUSD"]["source"], "yahoo")
        self.assertEqual(result["missing"], [])
        self.assertIn("GBP/USD: Yahoo Finance: No data found", result["errors"]["forex"])


# ---------------------------------------------------------------------------
# Composite provider
# ---------------------------------------------------------------------------


class DummyPart:
    def __init__(self, group, *, discover=None, refresh=None, fail_discover=None, fail_refresh=None):
        self.group = group
        self._discover = discover
        self._refresh = refresh
        self._fail_discover = fail_discover
        self._fail_refresh = fail_refresh
        self.discover_calls = 0
        self.refresh_calls = 0
        self.refresh_tokens: list[list[str]] = []

    def discover(self):
        self.discover_calls += 1
        if self._fail_discover:
            raise RuntimeError(self._fail_discover)
        return self._discover

    def refresh(self, tokens):
        self.refresh_calls += 1
        self.refresh_tokens.append([token["id"] for token in tokens])
        if self._fail_refresh:
            raise RuntimeError(self._fail_refresh)
        return self._refresh


def _by_chain(group: str, pool_id: str) -> dict:
    return {
        "fetched_at": 1.0,
        "by_chain": {group: {"pools": [{"id": pool_id}], "rejected": [], "raw_count": 1, "passing_count": 1}},
        "errors": {},
    }


class CompositeProviderTests(unittest.TestCase):
    def test_default_parts_are_the_three_real_adapters(self) -> None:
        provider = OctantMarketProvider()
        self.assertIsInstance(provider.dex, GeckoDexProvider)
        self.assertIsInstance(provider.crypto, CryptoMajorProvider)
        self.assertIsInstance(provider.forex, ForexProvider)
        self.assertEqual(provider.name, "geckoterminal+dexscreener+binance+yahoo")

    def test_discover_merges_groups_and_isolates_a_failed_part(self) -> None:
        dex = DummyPart(
            None,
            discover={
                "fetched_at": 1.0,
                "by_chain": {
                    "solana": {"pools": [{"id": "solana:AAA"}], "rejected": []},
                    "bsc": {"pools": [], "rejected": []},
                },
                "errors": {},
            },
        )
        crypto = DummyPart("crypto", fail_discover="Binance unreachable")
        forex = DummyPart(
            "forex",
            discover={
                "fetched_at": 1.0,
                "by_chain": {"forex": {"pools": [{"id": "forex:EURUSD"}], "rejected": []}},
                "errors": {"forex": "GBP/USD: timeout"},
            },
        )
        merged = OctantMarketProvider(dex=dex, crypto=crypto, forex=forex).discover()
        self.assertEqual(set(merged["by_chain"]), {"solana", "bsc", "forex"})
        self.assertEqual(merged["by_chain"]["forex"]["pools"][0]["id"], "forex:EURUSD")
        self.assertEqual(merged["errors"], {"crypto": "Binance unreachable", "forex": "GBP/USD: timeout"})
        self.assertGreater(merged["fetched_at"], 0.0)

    def test_discover_maps_a_failed_dex_part_to_both_dex_chains(self) -> None:
        dex = DummyPart(None, fail_discover="GeckoTerminal HTTP 429")
        crypto = DummyPart("crypto", discover=_by_chain("crypto", "crypto:BTC"))
        forex = DummyPart("forex", discover={"fetched_at": 1.0, "by_chain": {}, "errors": {}})
        merged = OctantMarketProvider(dex=dex, crypto=crypto, forex=forex).discover()
        self.assertEqual(merged["errors"], {"solana": "GeckoTerminal HTTP 429", "bsc": "GeckoTerminal HTTP 429"})
        self.assertEqual(set(merged["by_chain"]), {"crypto"})

    def test_refresh_partitions_tokens_by_class_and_skips_empty_buckets(self) -> None:
        dex = DummyPart(
            None,
            refresh={"fetched_at": 1.0, "quotes": {"solana:AAA": {"id": "solana:AAA", "price": 1.0}}, "missing": [], "errors": {}},
        )
        crypto = DummyPart(
            "crypto",
            refresh={
                "fetched_at": 1.0,
                "quotes": {"crypto:BTC": {"id": "crypto:BTC", "price": 100.0}, "crypto:ETH": {"id": "crypto:ETH", "price": 10.0}},
                "missing": ["crypto:SOL"],
                "errors": {"crypto": "SOL: timeout"},
            },
        )
        forex = DummyPart(
            "forex",
            refresh={"fetched_at": 1.0, "quotes": {"forex:EURUSD": {"id": "forex:EURUSD", "price": 1.07}}, "missing": [], "errors": {}},
        )
        provider = OctantMarketProvider(dex=dex, crypto=crypto, forex=forex)
        tokens = [
            {"id": "solana:AAA", "chain": "solana"},
            {"id": "crypto:BTC", "chain": "crypto", "asset_class": "crypto"},
            {"id": "crypto:ETH", "chain": "crypto"},  # legacy token: class inferred from the chain
            {"id": "forex:EURUSD", "chain": "forex"},
            {"id": "weird", "chain": "unknown", "asset_class": "dex"},
        ]
        result = provider.refresh(tokens)

        self.assertEqual(dex.refresh_tokens, [["solana:AAA", "weird"]])
        self.assertEqual(crypto.refresh_tokens, [["crypto:BTC", "crypto:ETH"]])
        self.assertEqual(forex.refresh_tokens, [["forex:EURUSD"]])
        self.assertEqual(set(result["quotes"]), {"solana:AAA", "crypto:BTC", "crypto:ETH", "forex:EURUSD"})
        self.assertEqual(result["missing"], ["crypto:SOL"])
        self.assertEqual(result["errors"], {"crypto": "SOL: timeout"})

        # With no crypto or FX tokens the non-DEX parts are never called.
        dex_only = OctantMarketProvider(dex=dex, crypto=crypto, forex=forex)
        dex_only.refresh([{"id": "solana:AAA", "chain": "solana", "asset_class": "dex"}])
        self.assertEqual(dex.refresh_calls, 2)
        self.assertEqual((crypto.refresh_calls, forex.refresh_calls), (1, 1))

    def test_refresh_isolates_a_failed_part(self) -> None:
        dex = DummyPart(None, fail_refresh="DexScreener down")
        crypto = DummyPart(
            "crypto", refresh={"quotes": {"crypto:BTC": {"id": "crypto:BTC", "price": 100.0}}, "missing": [], "errors": {}}
        )
        forex = DummyPart(
            "forex", refresh={"quotes": {"forex:EURUSD": {"id": "forex:EURUSD", "price": 1.07}}, "missing": [], "errors": {}}
        )
        provider = OctantMarketProvider(dex=dex, crypto=crypto, forex=forex)
        tokens = [
            {"id": "solana:AAA", "chain": "solana", "asset_class": "dex"},
            {"id": "crypto:BTC", "chain": "crypto", "asset_class": "crypto"},
            {"id": "forex:EURUSD", "chain": "forex", "asset_class": "forex"},
        ]
        result = provider.refresh(tokens)
        self.assertEqual(result["errors"], {"dex": "DexScreener down"})
        self.assertEqual(set(result["quotes"]), {"crypto:BTC", "forex:EURUSD"})
        self.assertEqual(result["missing"], [])


# ---------------------------------------------------------------------------
# Desk behaviour across asset classes
# ---------------------------------------------------------------------------


class MultiAssetDeskBase(unittest.TestCase):
    START = FX_OPEN

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.clock = FakeClock(self.START)
        self.provider = FakeProvider(self.clock)
        self.store = StateStore(self.data_dir)
        self.updates: list[dict] = []
        self.desk = TradingDesk(self.provider, self.store, clock=self.clock, on_update=self.updates.append)

    def run_cycle(self, desk: TradingDesk | None = None) -> dict:
        desk = desk or self.desk
        committed = desk.run_cycle()
        self.assertTrue(committed, "cycle should have been committed")
        return desk.snapshot

    def token_by_id(self, snapshot: dict, token_id: str) -> dict:
        return next(token for token in snapshot["tokens"] if token["id"] == token_id)

    def new_events(self, before_ids: set[str], snapshot: dict) -> list[dict]:
        return [event for event in snapshot["ledger"] if event["id"] not in before_ids]


class MixedAssetEntryTests(MultiAssetDeskBase):
    def test_mixed_watchlist_entries_record_class_and_venue_everywhere(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA", liquidity_usd=400_000.0)
        self.provider.add("crypto:BTC", "crypto", "BTC", token_address="BTC", pool_address="BTCUSDT", **crypto_setup())
        self.provider.add(
            "forex:EURUSD", "forex", "EUR/USD", token_address="EURUSD", pool_address="EURUSD=X", **forex_setup()
        )

        snap = self.run_cycle()

        self.assertEqual(snap["meta"]["status"], "live")
        self.assertEqual(snap["meta"]["last_error"], None)
        self.assertEqual(snap["meta"]["asset_class_counts"], {"dex": 1, "crypto": 1, "forex": 1})
        self.assertTrue(snap["meta"]["fx_session_open"])
        self.assertIsNone(snap["meta"]["fx_reopens_at"])
        self.assertEqual(snap["meta"]["closed_markets"], [])
        self.assertEqual(snap["config"]["radar_groups"], ["solana", "bsc", "crypto", "forex"])
        self.assertEqual(snap["config"]["asset_classes"], ["dex", "crypto", "forex"])

        # --- watchlist tokens ------------------------------------------------
        dex_token = self.token_by_id(snap, "solana:AAA")
        self.assertEqual(dex_token["asset_class"], "dex")
        self.assertEqual(dex_token["venue"], "orca")
        self.assertEqual(dex_token["venue_name"], "Orca")
        self.assertEqual(dex_token["market_status"], "open")
        self.assertTrue(dex_token["market_open"])
        self.assertFalse(dex_token["market_closed"])

        crypto_token = self.token_by_id(snap, "crypto:BTC")
        self.assertEqual(crypto_token["chain"], "crypto")
        self.assertEqual(crypto_token["asset_class"], "crypto")
        self.assertEqual(crypto_token["source"], "binance")
        self.assertEqual(crypto_token["venue"], "binance_spot")
        self.assertEqual(crypto_token["venue_name"], "Binance Spot")
        self.assertEqual(crypto_token["quote_symbol"], "USDT")
        self.assertEqual(crypto_token["price"], 50_000.0)
        self.assertEqual(crypto_token["range_24h_pct"], 3.6)
        self.assertEqual(crypto_token["bars_24h"], 288)
        self.assertTrue(crypto_token["usd_leg"])
        self.assertTrue(crypto_token["market_open"])
        self.assertFalse(crypto_token["stale"])
        self.assertEqual(crypto_token["quote_received_at"], self.clock.now)
        self.assertEqual(crypto_token["decision"]["action"], "ENTER")
        self.assertTrue(crypto_token["decision"]["executed"])

        fx_token = self.token_by_id(snap, "forex:EURUSD")
        self.assertEqual(fx_token["chain"], "forex")
        self.assertEqual(fx_token["asset_class"], "forex")
        self.assertEqual(fx_token["source"], "yahoo")
        self.assertEqual(fx_token["venue"], "interbank")
        self.assertEqual(fx_token["venue_name"], "Interbank FX")
        self.assertEqual(fx_token["base_symbol"], "EUR")
        self.assertEqual(fx_token["quote_symbol"], "USD")
        self.assertTrue(fx_token["usd_leg"])
        self.assertEqual(fx_token["bars_expected_24h"], 288)
        self.assertEqual(fx_token["bar_coverage"], 1.0)
        self.assertTrue(fx_token["market_open"])
        self.assertFalse(fx_token["market_closed"])
        self.assertEqual(fx_token["decision"]["action"], "ENTER")

        # --- positions: same sizing rules, class-tagged ------------------------
        positions = {pos["symbol"]: pos for pos in snap["positions"]}
        self.assertEqual(set(positions), {"AAA", "BTC", "EUR/USD"})
        self.assertEqual(positions["AAA"]["asset_class"], "dex")
        self.assertEqual(positions["AAA"]["venue"], "orca")
        self.assertEqual(positions["AAA"]["venue_name"], "Orca")
        self.assertEqual(positions["BTC"]["asset_class"], "crypto")
        self.assertEqual(positions["BTC"]["venue"], "binance_spot")
        self.assertEqual(positions["BTC"]["venue_name"], "Binance Spot")
        self.assertEqual(positions["EUR/USD"]["asset_class"], "forex")
        self.assertEqual(positions["EUR/USD"]["venue"], "interbank")
        self.assertEqual(positions["EUR/USD"]["venue_name"], "Interbank FX")
        for pos in positions.values():
            self.assertTrue(pos["market_open"])
            self.assertFalse(pos["market_closed"])
            self.assertFalse(pos["mark_stale"])
            self.assertFalse(pos["stop_pending"])

        # 50% of remaining cash per entry, regardless of asset class.
        spends = sorted(pos["entry_spend"] for pos in positions.values())
        for got, want in zip(spends, [10.625, 21.25, 42.5]):
            self.assertAlmostEqual(got, want, places=9)
        for pos in positions.values():
            self.assertAlmostEqual(pos["stop_price"], pos["entry_price"] * 0.75, places=12)
            self.assertAlmostEqual(pos["entry_fee"], pos["entry_notional"] * config.FEE_RATE, places=12)

        # --- ledger: entries, fees and scan summary carry the class -----------
        entry_events = events(snap, "entry")
        self.assertEqual(len(entry_events), 3)
        class_by_symbol = {event["symbol"]: event["asset_class"] for event in entry_events}
        self.assertEqual(class_by_symbol, {"AAA": "dex", "BTC": "crypto", "EUR/USD": "forex"})
        for event in entry_events:
            self.assertIn(event["asset_class"], {"dex", "crypto", "forex"})
            self.assertIn("Paper buy:", event["message"])
            self.assertEqual(event["action"], "BUY")
        self.assertEqual(len(events(snap, "fee")), 3)
        fee_classes = {event["symbol"]: event["asset_class"] for event in events(snap, "fee")}
        self.assertEqual(fee_classes, {"AAA": "dex", "BTC": "crypto", "EUR/USD": "forex"})

        scan = events(snap, "system", title="Market scan complete")
        self.assertEqual(len(scan), 1)
        self.assertIn("1 Solana + 1 Crypto + 1 Forex admitted", scan[0]["message"])
        self.assertIn("3 tokens monitored", scan[0]["message"])
        self.assertEqual(scan[0]["meta"]["admitted"], ["1 Solana", "1 Crypto", "1 Forex"])
        # DEX-only wording is reserved for scans that only covered DEX groups.
        self.assertNotIn("trending pools", scan[0]["message"])
        self.assertEqual(snap["counters"]["entries"], 3)

    def test_snapshot_exposes_chart_marks_and_capped_bars(self) -> None:
        raw_bars = [[FX_OPEN - 300.0 * (60 - i), 100.0 + i, 102.0 + i, 99.0 + i, 100.5 + i] for i in range(60)]
        self.provider.add(
            "crypto:BTC", "crypto", "BTC", token_address="BTC", pool_address="BTCUSDT",
            **crypto_setup(bars=raw_bars),
        )
        self.provider.add("solana:AAA", "solana", "AAA", liquidity_usd=400_000.0)

        first = self.run_cycle()
        btc = self.token_by_id(first, "crypto:BTC")
        self.assertEqual(len(btc["bars"]), config.CHART_BARS_MAX)
        self.assertEqual(len(btc["bars"][0]), 5)
        self.assertEqual(btc["bars"][-1], raw_bars[-1])
        self.assertEqual(len(btc["marks"]), 1)
        dex = self.token_by_id(first, "solana:AAA")
        self.assertEqual(dex["bars"], [])
        self.assertEqual(len(dex["marks"]), 1)
        self.assertEqual(dex["tape"], [dex["price"]])

        self.clock.advance(config.CYCLE_INTERVAL_SEC)
        self.provider.set_price("solana:AAA", 1.25)
        second = self.run_cycle()
        dex2 = self.token_by_id(second, "solana:AAA")
        self.assertEqual(len(dex2["marks"]), 2)
        self.assertEqual(dex2["marks"][-1], [self.clock.now, 1.25])
        self.assertLess(dex2["marks"][0][0], dex2["marks"][-1][0])
        self.assertEqual(dex2["tape"], [dex["price"], 1.25])
        btc2 = self.token_by_id(second, "crypto:BTC")
        self.assertEqual(len(btc2["marks"]), 2)
        self.assertEqual(len(btc2["bars"]), config.CHART_BARS_MAX)

    def test_multi_asset_discovery_rejections_are_logged_with_class(self) -> None:
        self.provider.add("crypto:BTC", "crypto", "BTC", token_address="BTC", pool_address="BTCUSDT", **crypto_setup())
        self.provider.rejected["crypto"] = [
            {
                "token_id": "crypto:DOGE",
                "chain": "crypto",
                "asset_class": "crypto",
                "symbol": "DOGE",
                "name": "Dogecoin",
                "reason": "24h volume $22,386,192 is below the $25,000,000 floor",
                "code": "volume",
                "metrics": {"volume_24h_usd": 22_386_192.0},
            }
        ]
        self.provider.rejected["forex"] = [
            {
                "token_id": "forex:GBPUSD",
                "chain": "forex",
                "asset_class": "forex",
                "symbol": "GBP/USD",
                "name": "British Pound / US Dollar",
                "reason": "incomplete intraday history: 6 of ~125 five-minute bars in the last 24h (5% coverage)",
                "code": "history",
                "metrics": {"bars_24h": 6, "bars_expected_24h": 125, "bar_coverage": 0.048},
            }
        ]

        snap = self.run_cycle()

        screened = events(snap, "rejected", action="SCREENED_OUT")
        self.assertEqual(len(screened), 2)
        by_symbol = {event["symbol"]: event for event in screened}
        doge = by_symbol["DOGE"]
        self.assertEqual(doge["title"], "Rejected · DOGE")
        self.assertIn("Scout screened out DOGE on Crypto: 24h volume $22,386,192", doge["message"])
        self.assertEqual(doge["token_id"], "crypto:DOGE")
        self.assertEqual(doge["chain"], "crypto")
        self.assertEqual(doge["asset_class"], "crypto")
        self.assertEqual(doge["agent"], "Scout")
        self.assertEqual(doge["meta"]["stage"], "discovery")
        self.assertEqual(doge["meta"]["code"], "volume")
        self.assertEqual(doge["meta"]["metrics"]["volume_24h_usd"], 22_386_192.0)
        pound = by_symbol["GBP/USD"]
        self.assertIn("Scout screened out GBP/USD on Forex: incomplete intraday history", pound["message"])
        self.assertEqual(pound["asset_class"], "forex")
        self.assertEqual(pound["meta"]["code"], "history")

        scan = events(snap, "system", title="Market scan complete")
        self.assertEqual(len(scan), 1)
        self.assertIn("1 Crypto admitted", scan[0]["message"])
        self.assertIn("2 market candidates screened out", scan[0]["message"])
        self.assertEqual(scan[0]["meta"]["screened_out"], 2)
        # Only the admitted pair is on the watchlist.
        self.assertEqual([token["id"] for token in snap["tokens"]], ["crypto:BTC"])
        self.assertEqual(snap["meta"]["asset_class_counts"], {"dex": 0, "crypto": 1, "forex": 0})

    def test_partial_discovery_failure_keeps_that_class_and_taints_the_scan(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA", liquidity_usd=400_000.0)
        self.provider.add("crypto:BTC", "crypto", "BTC", token_address="BTC", pool_address="BTCUSDT", **crypto_setup())
        self.provider.add(
            "forex:EURUSD", "forex", "EUR/USD", token_address="EURUSD", pool_address="EURUSD=X", **forex_setup()
        )
        snap = self.run_cycle()
        self.assertEqual(len(snap["tokens"]), 3)

        self.clock.advance(config.DISCOVERY_INTERVAL_SEC + 1.0)
        self.provider.discover_errors = {"crypto": "Binance klines HTTP 503"}
        before_ids = {event["id"] for event in snap["ledger"]}
        snap = self.run_cycle()

        # The crypto group was absent from the scan: its prior token is carried, not deleted.
        self.assertEqual({token["id"] for token in snap["tokens"]}, {"solana:AAA", "crypto:BTC", "forex:EURUSD"})
        crypto_token = self.token_by_id(snap, "crypto:BTC")
        self.assertFalse(crypto_token["stale"])
        self.assertEqual(crypto_token["decision"]["action"], "HOLD")
        # The carried token was refreshed with a fresh quote, so it stays live.
        self.assertEqual(crypto_token["quote_received_at"], self.clock.now)

        new = self.new_events(before_ids, snap)
        scan = [event for event in new if event["type"] == "system" and event["title"] == "Market scan complete"]
        self.assertEqual(len(scan), 1)
        scan = scan[0]
        self.assertEqual(scan["level"], "warning")
        self.assertIn("1 Solana + 1 Forex admitted", scan["message"])
        self.assertIn("3 tokens monitored", scan["message"])
        self.assertIn("Partial discovery failure — Crypto: Binance klines HTTP 503.", scan["message"])
        self.assertNotIn("trending pools", scan["message"])
        self.assertEqual(scan["meta"]["partial"], True)
        self.assertEqual(scan["meta"]["admitted"], ["1 Solana", "1 Forex"])
        self.assertEqual(snap["meta"]["next_discovery_at"], self.clock.now + config.DISCOVERY_RETRY_SEC)
        self.assertEqual(snap["meta"]["last_error"], "partial discovery: Crypto: Binance klines HTTP 503")
        self.assertEqual(snap["meta"]["status"], "degraded")
        self.assertEqual(len(snap["positions"]), 3)

    def test_failed_refresh_class_goes_stale_without_pausing_other_classes(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA", liquidity_usd=400_000.0)
        self.provider.add("crypto:BTC", "crypto", "BTC", token_address="BTC", pool_address="BTCUSDT", **crypto_setup())
        self.provider.add(
            "forex:EURUSD", "forex", "EUR/USD", token_address="EURUSD", pool_address="EURUSD=X", **forex_setup()
        )
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 3)
        cycle_before = snap["meta"]["cycle_number"]

        # Next cycle: the Binance bucket fails while DEX and Yahoo answer normally.
        self.clock.advance(60.0)
        self.provider.omit.add("crypto:BTC")
        self.provider.refresh_errors = {"crypto": "Binance klines HTTP 503"}
        before_ids = {event["id"] for event in snap["ledger"]}
        snap = self.run_cycle()

        self.assertEqual(snap["meta"]["cycle_number"], cycle_before + 1)
        self.assertEqual(snap["meta"]["status"], "degraded")
        self.assertIn("Crypto marks: Binance klines HTTP 503", snap["meta"]["last_error"])
        self.assertIn("1 token(s) had no fresh quote this cycle", snap["meta"]["last_error"])

        crypto_token = self.token_by_id(snap, "crypto:BTC")
        self.assertTrue(crypto_token["stale"])
        self.assertEqual(crypto_token["decision"]["action"], "STALE")
        self.assertEqual(crypto_token["decision"]["label"], "Stale quote")
        self.assertEqual(crypto_token["quote_age_sec"], 60.0)
        # The crypto position is frozen, not stopped out, and its mark did not move.
        crypto_pos = next(pos for pos in snap["positions"] if pos["symbol"] == "BTC")
        self.assertTrue(crypto_pos["mark_stale"])
        self.assertFalse(crypto_pos["stop_pending"])
        self.assertEqual(crypto_pos["mark_price"], 50_000.0)

        for token_id in ("solana:AAA", "forex:EURUSD"):
            token = self.token_by_id(snap, token_id)
            self.assertFalse(token["stale"])
            self.assertNotEqual(token["decision"]["action"], "STALE")
            self.assertEqual(token["quote_received_at"], self.clock.now)
        self.assertEqual(len(snap["positions"]), 3)
        self.assertEqual(snap["trade_history"], [])
        new = self.new_events(before_ids, snap)
        self.assertFalse(any(event["title"] == "Trading paused — stale marks" for event in new))

    def test_old_schema_checkpoint_loads_as_dex_and_keeps_trading(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA", liquidity_usd=400_000.0)
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 1)

        # Strip every multi-asset field from the saved checkpoint to mimic a v1 state.json.
        state = self.store.load_state()
        self.assertIsInstance(state, dict)
        for token in state["tokens"].values():
            for key in (
                "asset_class", "market_open", "market_status", "venue", "venue_name", "base_symbol",
                "quote_received_at", "range_24h_pct", "high_24h", "low_24h", "bars_24h",
                "bars_expected_24h", "bar_coverage", "usd_leg",
            ):
                token.pop(key, None)
            self.assertEqual(token["chain"], "solana")
        for position in state["positions"].values():
            for key in ("asset_class", "venue", "venue_name"):
                position.pop(key, None)
        state.pop("_closed_ids", None)
        self.store.save_state(state)

        reloaded = TradingDesk(self.provider, self.store, clock=self.clock, on_update=self.updates.append)
        snap = reloaded.snapshot
        token = self.token_by_id(snap, "solana:AAA")
        self.assertEqual(token["asset_class"], "dex")
        self.assertTrue(token["market_open"])
        self.assertEqual(token["market_status"], "open")
        self.assertFalse(token["market_closed"])
        self.assertEqual(token["venue"], "orca")
        self.assertEqual(token["venue_name"], "Orca")
        self.assertEqual(token["quote_received_at"], token["updated_at"])
        self.assertEqual(token["source"], "geckoterminal")
        pos = snap["positions"][0]
        self.assertEqual(pos["asset_class"], "dex")
        self.assertEqual(pos["venue"], "orca")
        self.assertEqual(pos["venue_name"], "Orca")
        self.assertFalse(pos["market_closed"])
        meta = snap["meta"]
        self.assertEqual(meta["asset_class_counts"], {"dex": 1, "crypto": 0, "forex": 0})
        self.assertEqual(meta["closed_markets"], [])
        self.assertTrue(meta["fx_session_open"])

        # The upgraded desk keeps trading normally.
        self.clock.advance(config.CYCLE_INTERVAL_SEC)
        snap = self.run_cycle(reloaded)
        self.assertEqual(snap["meta"]["status"], "live")
        self.assertEqual(len(snap["positions"]), 1)
        self.assertEqual(self.token_by_id(snap, "solana:AAA")["asset_class"], "dex")


class ClosedForexDeskTests(MultiAssetDeskBase):
    START = FX_CLOSED
    CLOSED_MARK_TS = FRI_CLOSE - 3600.0  # last close from the Friday session

    def add_closed_usdjpy(self) -> None:
        self.provider.add(
            "forex:USDJPY", "forex", "USD/JPY", token_address="USDJPY", pool_address="USDJPY=X",
            **forex_setup(
                base="USD", quote="JPY", price=161.8,
                market_open=False, market_status="closed", mark_updated_at=self.CLOSED_MARK_TS,
                bars_24h=265, bars_expected_24h=0, bar_coverage=1.0, range_24h_pct=0.55,
                changes={"m5": 0.0, "h1": 0.05, "h6": -0.1, "h24": 0.2},
            ),
        )

    def test_closed_fx_is_not_evaluated_entered_or_stopped_and_logs_one_decision(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA", liquidity_usd=400_000.0)
        self.provider.add("crypto:BTC", "crypto", "BTC", token_address="BTC", pool_address="BTCUSDT", **crypto_setup())
        self.add_closed_usdjpy()

        snap = self.run_cycle()

        # DEX and crypto trade as usual; the closed FX pair is carried, not evaluated.
        self.assertEqual({pos["symbol"] for pos in snap["positions"]}, {"AAA", "BTC"})
        self.assertEqual(snap["account"]["open_positions"], 2)
        self.assertEqual(snap["meta"]["asset_class_counts"], {"dex": 1, "crypto": 1, "forex": 1})
        self.assertFalse(snap["meta"]["fx_session_open"])
        self.assertEqual(snap["meta"]["fx_reopens_at"], FX_REOPEN)
        self.assertEqual(snap["meta"]["closed_markets"], ["forex:USDJPY"])
        self.assertEqual(snap["meta"]["status"], "live")
        self.assertEqual(snap["meta"]["last_error"], None)

        fx_token = self.token_by_id(snap, "forex:USDJPY")
        self.assertEqual(fx_token["asset_class"], "forex")
        self.assertEqual(fx_token["market_open"], False)
        self.assertEqual(fx_token["market_status"], "closed")
        self.assertTrue(fx_token["market_closed"])
        self.assertFalse(fx_token["stale"])  # the feed is live even though the market is shut
        self.assertEqual(fx_token["quote_age_sec"], 0.0)
        self.assertEqual(fx_token["quote_received_at"], self.clock.now)
        self.assertEqual(fx_token["updated_at"], self.CLOSED_MARK_TS)
        self.assertAlmostEqual(fx_token["mark_age_sec"], FX_CLOSED - self.CLOSED_MARK_TS, places=6)
        self.assertEqual(fx_token["price"], 161.8)
        self.assertEqual(fx_token["bars_expected_24h"], 0)
        self.assertEqual(fx_token["bar_coverage"], 1.0)
        self.assertEqual(fx_token["range_24h_pct"], 0.55)
        self.assertEqual(fx_token["source"], "yahoo")
        self.assertEqual(fx_token["venue_name"], "Interbank FX")

        decision = fx_token["decision"]
        self.assertEqual(decision["action"], "CLOSED")
        self.assertEqual(decision["label"], "Market closed")
        self.assertFalse(decision["executed"])
        self.assertEqual(decision["reason_code"], "market_closed")
        self.assertIsNone(decision["conviction"])
        self.assertEqual(decision["updated_at"], self.clock.now)
        self.assertIn("FX session closed", decision["reason"])
        self.assertIn("last close of $161.8", decision["reason"])
        self.assertIn("The quote feed is live.", decision["reason"])
        self.assertIn("21:00 UTC", decision["reason"])
        # No agent ran on the closed pair.
        self.assertEqual(fx_token["opinions"], {})
        self.assertEqual(fx_token["metrics"], {})
        self.assertEqual(fx_token["last_eval_at"], None)
        self.assertFalse(any(pos["token_id"] == "forex:USDJPY" for pos in snap["positions"]))

        closed_events = events(snap, "decision", action="CLOSED")
        self.assertEqual(len(closed_events), 1)
        event = closed_events[0]
        self.assertEqual(event["title"], "Market closed · USD/JPY")
        self.assertEqual(event["symbol"], "USD/JPY")
        self.assertEqual(event["chain"], "forex")
        self.assertEqual(event["asset_class"], "forex")
        self.assertEqual(event["agent"], "Scout")
        self.assertFalse(event["executed"])
        self.assertEqual(event["level"], "info")
        self.assertEqual(event["meta"]["reason_code"], "market_closed")
        self.assertEqual(event["meta"]["executed"], False)
        self.assertIn("No entries, exits or stop fills", event["message"])
        self.assertEqual(events(snap, "entry", symbol="USD/JPY"), [])

        # A second cycle while still closed refreshes the CLOSED mark but logs nothing new.
        self.clock.advance(config.CYCLE_INTERVAL_SEC)
        before_ids = {item["id"] for item in snap["ledger"]}
        snap = self.run_cycle()
        fx_token = self.token_by_id(snap, "forex:USDJPY")
        self.assertEqual(fx_token["decision"]["action"], "CLOSED")
        self.assertEqual(fx_token["quote_received_at"], self.clock.now)
        self.assertEqual(fx_token["updated_at"], self.CLOSED_MARK_TS)
        new = self.new_events(before_ids, snap)
        self.assertFalse(any(item["action"] == "CLOSED" and item["type"] == "decision" for item in new))
        self.assertEqual(len(events(snap, "decision", action="CLOSED")), 1)

    def test_stale_feed_for_closed_fx_marks_it_stale_without_pausing_open_classes(self) -> None:
        self.provider.add("crypto:BTC", "crypto", "BTC", token_address="BTC", pool_address="BTCUSDT", **crypto_setup())
        self.add_closed_usdjpy()
        snap = self.run_cycle()
        self.assertEqual(len(snap["tokens"]), 2)

        self.clock.advance(60.0)
        self.provider.omit.add("forex:USDJPY")
        snap = self.run_cycle()

        fx_token = self.token_by_id(snap, "forex:USDJPY")
        self.assertTrue(fx_token["stale"])
        self.assertEqual(fx_token["quote_age_sec"], 60.0)
        self.assertTrue(fx_token["market_closed"])
        self.assertEqual(fx_token["decision"]["action"], "CLOSED")  # still closed, never stale-evaluated
        self.assertIn("The last successful quote was 60s ago.", fx_token["decision"]["reason"])
        crypto_token = self.token_by_id(snap, "crypto:BTC")
        self.assertFalse(crypto_token["stale"])
        self.assertNotEqual(crypto_token["decision"]["action"], "CLOSED")
        self.assertEqual(snap["meta"]["status"], "degraded")
        self.assertIn("no fresh Yahoo Finance quote for USD/JPY", snap["meta"]["last_error"])
        # BTC still entered while the closed FX feed was stale.
        self.assertEqual([pos["symbol"] for pos in snap["positions"]], ["BTC"])

    def test_closed_fx_position_is_held_through_the_weekend_then_stop_fills_on_reopen(self) -> None:
        self.provider.add("forex:EURUSD", "forex", "EUR/USD", token_address="EURUSD", pool_address="EURUSD=X", **forex_setup())

        # Wednesday: the pair is open and the council enters.
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 1)
        pos = snap["positions"][0]
        self.assertEqual(pos["asset_class"], "forex")
        self.assertEqual(pos["venue"], "interbank")
        self.assertEqual(pos["venue_name"], "Interbank FX")
        position_id = pos["id"]
        entry_price = pos["entry_price"]
        self.assertAlmostEqual(entry_price, 1.07, places=12)
        self.assertAlmostEqual(pos["stop_price"], entry_price * 0.75, places=12)

        # Saturday: session closed, the last close has collapsed far below the stop.
        self.provider.update(
            "forex:EURUSD", market_open=False, market_status="closed", mark_updated_at=self.CLOSED_MARK_TS, price=0.50
        )
        self.clock.now = FX_CLOSED
        before_ids = {item["id"] for item in snap["ledger"]}
        snap = self.run_cycle()

        self.assertEqual(len(snap["positions"]), 1)  # no stop fill while closed
        pos = snap["positions"][0]
        self.assertTrue(pos["market_closed"])
        self.assertFalse(pos["market_open"])
        self.assertEqual(pos["market_status"], "closed")
        self.assertFalse(pos["stop_pending"])  # a pending stop would be misleading while shut
        self.assertFalse(pos["mark_stale"])    # marks are not stale; the market is closed
        self.assertEqual(pos["mark_price"], 0.50)  # marked at the last close
        self.assertLess(pos["mark_price"], pos["stop_price"])
        self.assertEqual(snap["trade_history"], [])
        self.assertEqual(events(snap, "exit"), [])
        self.assertEqual(snap["account"]["open_positions"], 1)
        self.assertFalse(snap["meta"]["fx_session_open"])
        self.assertEqual(snap["meta"]["fx_reopens_at"], FX_REOPEN)
        self.assertEqual(snap["meta"]["closed_markets"], ["forex:EURUSD"])
        self.assertEqual(self.token_by_id(snap, "forex:EURUSD")["decision"]["action"], "CLOSED")

        new = self.new_events(before_ids, snap)
        closed_events = [item for item in new if item["type"] == "decision" and item["action"] == "CLOSED"]
        self.assertEqual(len(closed_events), 1)
        self.assertEqual(closed_events[0]["title"], "Market closed · EUR/USD")
        self.assertFalse(closed_events[0]["executed"])
        # No agent evaluation ran for the held closed pair: the old opinions are kept as-is.
        self.assertEqual(self.token_by_id(snap, "forex:EURUSD")["decision_at"], self.clock.now)

        # A manual close is refused with a typed, retryable error and the position stays open.
        with self.assertRaises(DeskError) as ctx:
            self.desk.close_position(position_id)
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "market_closed")
        self.assertIn("FX session is closed", str(ctx.exception))
        self.assertIn("21:00 UTC", str(ctx.exception))
        snap = self.desk.snapshot
        self.assertEqual(len(snap["positions"]), 1)

        # Checkpoint round trip preserves the class-aware position/token state.
        reloaded = TradingDesk(self.provider, self.store, clock=self.clock, on_update=self.updates.append)
        snap = reloaded.snapshot
        self.assertEqual(snap["meta"]["closed_markets"], ["forex:EURUSD"])
        self.assertEqual(snap["meta"]["fx_reopens_at"], FX_REOPEN)
        self.assertEqual(snap["positions"][0]["asset_class"], "forex")
        self.assertTrue(snap["positions"][0]["market_closed"])
        self.assertEqual(self.token_by_id(snap, "forex:EURUSD")["decision"]["action"], "CLOSED")

        # Sunday 21:00 UTC reopen: price gaps below the stop, so the stop fills at the observed mark.
        self.provider.update("forex:EURUSD", market_open=True, market_status="open", mark_updated_at=0.0, price=0.70)
        self.clock.now = FX_REOPEN + 60.0
        before_ids = {item["id"] for item in snap["ledger"]}
        snap = self.run_cycle(reloaded)

        self.assertEqual(snap["positions"], [])
        self.assertEqual(len(snap["trade_history"]), 1)
        trade = snap["trade_history"][0]
        self.assertEqual(trade["symbol"], "EUR/USD")
        self.assertEqual(trade["asset_class"], "forex")
        self.assertEqual(trade["venue"], "interbank")
        self.assertEqual(trade["venue_name"], "Interbank FX")
        self.assertEqual(trade["reason_code"], "stop_loss")
        self.assertEqual(trade["trigger_agent"], "Guardian")
        self.assertEqual(trade["exit_price"], 0.70)
        self.assertLess(trade["realized_pnl"], 0)
        self.assertAlmostEqual(trade["exit_fee"], trade["exit_gross"] * config.FEE_RATE, places=12)
        self.assertTrue(snap["meta"]["fx_session_open"])
        self.assertIsNone(snap["meta"]["fx_reopens_at"])
        self.assertEqual(snap["meta"]["closed_markets"], [])
        self.assertEqual(snap["meta"]["status"], "live")
        self.assertEqual(snap["cooldowns"].get("forex:EURUSD"), self.clock.now + config.COOLDOWN_SEC)

        fx_token = self.token_by_id(snap, "forex:EURUSD")
        self.assertTrue(fx_token["market_open"])
        self.assertFalse(fx_token["market_closed"])
        self.assertNotEqual(fx_token["decision"]["action"], "CLOSED")
        self.assertTrue(fx_token["opinions"])  # evaluated again after the reopen
        new = self.new_events(before_ids, snap)
        exits = [item for item in new if item["type"] == "exit"]
        self.assertEqual(len(exits), 1)
        self.assertEqual(exits[0]["asset_class"], "forex")
        self.assertIn("Hard stop-loss", exits[0]["message"])
        self.assertIn("Paper sell:", exits[0]["message"])
        # The stop filled above the 0.50 weekend quote: the weekend mark never triggered a fill.
        self.assertGreater(trade["exit_price"], 0.50)


class AllClosedFeedStaleTests(MultiAssetDeskBase):
    START = FX_CLOSED

    def test_closed_fx_with_a_dead_feed_uses_the_stale_cycle_path(self) -> None:
        self.provider.add(
            "forex:USDJPY", "forex", "USD/JPY", token_address="USDJPY", pool_address="USDJPY=X",
            **forex_setup(
                base="USD", quote="JPY", price=161.8,
                market_open=False, market_status="closed", mark_updated_at=FRI_CLOSE - 3600.0,
                bars_24h=265, bars_expected_24h=0, bar_coverage=1.0, range_24h_pct=0.55,
            ),
        )
        snap = self.run_cycle()
        self.assertEqual(snap["meta"]["status"], "live")
        self.assertEqual(self.token_by_id(snap, "forex:USDJPY")["decision"]["action"], "CLOSED")
        self.assertEqual(len(events(snap, "decision", action="CLOSED")), 1)
        before_ids = {item["id"] for item in snap["ledger"]}

        self.clock.advance(60.0)
        self.provider.omit.add("forex:USDJPY")
        snap = self.run_cycle()

        self.assertEqual(snap["meta"]["status"], "degraded")
        self.assertIn("no fresh Yahoo Finance quote for USD/JPY", snap["meta"]["last_error"])
        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["trade_history"], [])
        token = self.token_by_id(snap, "forex:USDJPY")
        self.assertTrue(token["stale"])
        self.assertEqual(token["decision"]["action"], "CLOSED")
        self.assertEqual(token["decision"]["reason_code"], "market_closed")
        self.assertIn("The last successful quote was 60s ago.", token["decision"]["reason"])
        new = self.new_events(before_ids, snap)
        self.assertFalse(any(item["type"] == "decision" for item in new))
        paused = [item for item in new if item["type"] == "system" and item["title"] == "Trading paused — stale marks"]
        self.assertEqual(len(paused), 1)
        self.assertIn("Yahoo Finance", paused[0]["message"])


# ---------------------------------------------------------------------------
# Council calibration per asset class
# ---------------------------------------------------------------------------


def dex_agent_token(now: float, **overrides) -> dict:
    token = {
        "id": "solana:TEST",
        "chain": "solana",
        "symbol": "TEST",
        "name": "TEST Token",
        "quote_symbol": "USDC",
        "dex": "orca",
        "dex_name": "Orca",
        "price": 1.0,
        "liquidity_usd": 400_000.0,
        "fdv_usd": 4_000_000.0,
        "created_at": now - 120 * 3600.0,
        "updated_at": now,
        "source": "dexscreener",
        "samples": [],
    }
    for key in ("volume_usd", "changes", "txns", "age_hours"):
        if key in STRONG:
            token[key] = STRONG[key]
    token.pop("age_hours", None)
    token.update(overrides)
    return token


def crypto_agent_token(now: float, **overrides) -> dict:
    setup = crypto_setup()
    setup.pop("age_hours", None)
    token = {
        "id": "crypto:BTC",
        "chain": "crypto",
        "asset_class": "crypto",
        "symbol": "BTC",
        "name": "Bitcoin",
        "created_at": now,
        "updated_at": now,
        "source": "binance",
        "samples": [],
    }
    token.update(setup)
    token.update(overrides)
    return token


def forex_agent_token(now: float, **overrides) -> dict:
    setup = forex_setup()
    setup.pop("age_hours", None)
    token = {
        "id": "forex:EURUSD",
        "chain": "forex",
        "asset_class": "forex",
        "symbol": "EUR/USD",
        "name": "Euro / US Dollar",
        "created_at": now,
        "updated_at": now,
        "source": "yahoo",
        "samples": [],
    }
    token.update(setup)
    token.update(overrides)
    return token


class AgentClassCalibrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.now = FX_OPEN

    def test_strong_crypto_and_forex_setups_qualify_via_evaluate_token(self) -> None:
        for token, cls in (
            (crypto_agent_token(self.now), "crypto"),
            (forex_agent_token(self.now), "forex"),
        ):
            result = evaluate_token(token, None, self.now)
            self.assertEqual(result["asset_class"], cls)
            self.assertEqual(set(result["opinions"]), {"scout", "chartist", "flow", "sentinel", "advocate", "skeptic", "allocator", "guardian"})
            self.assertGreaterEqual(result["conviction"], config.ENTRY_THRESHOLD, cls)
            self.assertEqual(result["allocator_stance"], "enter", cls)
            self.assertEqual(result["sentinel_stance"], "clear", cls)
            self.assertIn("Setup qualified", result["opinions"]["allocator"]["summary"])
            self.assertEqual(result["opinions"]["guardian"]["stance"], "standby")
            self.assertIn("On feed", result["opinions"]["scout"]["label"])

    def test_chartist_scales_with_asset_class(self) -> None:
        changes = {"m5": 0.15, "h1": 0.6, "h6": 1.2, "h24": 1.5}
        dex = chartist_opinion(dex_agent_token(self.now, changes=changes))
        crypto = chartist_opinion(crypto_agent_token(self.now, changes=changes))
        forex = chartist_opinion(forex_agent_token(self.now, changes=changes))
        # FX majors are judged on a 0.22/0.60/1.30% full-scale move, crypto on 1/3/7%, memecoins on 15/30/60%.
        self.assertGreater(forex["score"], crypto["score"])
        self.assertGreater(crypto["score"], dex["score"])
        self.assertGreaterEqual(forex["score"], 60.0)
        self.assertLess(abs(dex["score"]), 5.0)
        self.assertEqual(dex["stance"], "neutral")
        self.assertEqual(forex["stance"], "bullish")

    def test_flow_wording_and_units_match_the_feed(self) -> None:
        crypto = flow_opinion(crypto_agent_token(self.now))
        self.assertIn("taker-buy share", crypto["summary"])
        self.assertIn("$720.0M vs $480.0M", crypto["summary"])
        self.assertIn("1h volume at", crypto["summary"])
        self.assertNotIn("buys vs", crypto["summary"])

        forex = flow_opinion(forex_agent_token(self.now))
        self.assertIn("up-bar share", forex["summary"])
        self.assertIn("10 up vs 2 down 5m bars", forex["summary"])
        self.assertIn("breadth proxy; spot FX has no volume feed", forex["summary"])
        self.assertNotIn("1h volume at", forex["summary"])
        self.assertNotIn("taker-buy", forex["summary"])
        self.assertGreater(forex["score"], 0.0)

        # With no volume feed at all, the crypto summary drops the pace clause instead of inventing one.
        no_volume = crypto_agent_token(self.now, volume_usd={"h1": 0.0, "h6": 0.0, "h24": 0.0})
        self.assertIn("no 24h volume to compare", flow_opinion(no_volume)["summary"])

        dex = flow_opinion(dex_agent_token(self.now))
        self.assertIn("buy share", dex["summary"])
        self.assertIn("buys vs", dex["summary"])
        self.assertNotIn("taker-buy", dex["summary"])

    def test_crypto_sentinel_vetoes_thin_volume_or_shallow_klines(self) -> None:
        thin = crypto_agent_token(
            self.now,
            volume_usd={"h1": 1_000_000.0, "h6": 4_000_000.0, "h24": 10_000_000.0},
        )
        sentinel = sentinel_opinion(thin, self.now)
        self.assertEqual(sentinel["stance"], "veto")
        self.assertIn("Veto:", sentinel["summary"])
        self.assertIn("Binance Spot spot", sentinel["summary"])
        result = evaluate_token(thin, None, self.now)
        self.assertEqual(result["allocator_stance"], "reject")
        self.assertEqual(result["opinions"]["allocator"]["label"], "Reject")
        self.assertIn("Sentinel vetoes this market", result["opinions"]["allocator"]["summary"])
        self.assertEqual(result["opinions"]["guardian"]["stance"], "blocked")

        # Between half and all of the volume floor Sentinel is cautious (not a hard veto), so no entry is allowed.
        borderline = crypto_agent_token(
            self.now,
            volume_usd={"h1": 2_000_000.0, "h6": 8_000_000.0, "h24": 20_000_000.0},
        )
        cautious = sentinel_opinion(borderline, self.now)
        self.assertEqual(cautious["stance"], "caution")
        self.assertLess(cautious["score"], config.SENTINEL_ENTRY_MIN)
        self.assertGreaterEqual(cautious["score"], 42.0)
        borderline_result = evaluate_token(borderline, None, self.now)
        self.assertNotEqual(borderline_result["allocator_stance"], "enter")
        self.assertEqual(borderline_result["sentinel_stance"], "caution")

        shallow = crypto_agent_token(self.now, bars_24h=120)
        self.assertEqual(sentinel_opinion(shallow, self.now)["stance"], "veto")

        # A crypto token without the new fields (legacy default) still works via chain lookup.
        legacy = crypto_agent_token(self.now, asset_class=None)
        legacy.pop("asset_class")
        self.assertEqual(evaluate_token(legacy, None, self.now)["asset_class"], "crypto")

    def test_forex_sentinel_penalises_pegged_pairs_closed_sessions_and_missing_usd_leg(self) -> None:
        open_quote = sentinel_opinion(forex_agent_token(self.now), self.now)
        self.assertEqual(open_quote["stance"], "clear")
        self.assertIn("session open", open_quote["summary"])
        self.assertIn("288 of ~288 session bars", open_quote["summary"])

        closed = sentinel_opinion(forex_agent_token(self.now, market_open=False), self.now)
        self.assertAlmostEqual(open_quote["score"] - closed["score"], 21.0, places=6)
        self.assertIn("session closed", closed["summary"])

        weekend = sentinel_opinion(forex_agent_token(self.now, market_open=False, bars_expected_24h=0, bars_24h=265), self.now)
        self.assertIn("265 5m bars in the last live session", weekend["summary"])
        # Closed costs 21 vs open, and the weekend sample loses the +8 full-coverage bonus and gets +2 instead.
        self.assertAlmostEqual(open_quote["score"] - weekend["score"], 27.0, places=6)
        self.assertEqual(weekend["stance"], "clear")

        pegged = forex_agent_token(self.now, range_24h_pct=0.03)
        self.assertEqual(sentinel_opinion(pegged, self.now)["stance"], "veto")
        self.assertIn("Veto:", sentinel_opinion(pegged, self.now)["summary"])

        cross = sentinel_opinion(
            forex_agent_token(
                self.now, base_symbol="EUR", quote_symbol="GBP", symbol="EUR/GBP", id="forex:EURGBP", usd_leg=False
            ),
            self.now,
        )
        self.assertEqual(cross["stance"], "clear")
        self.assertIn("EUR/GBP", cross["summary"])
        self.assertAlmostEqual(open_quote["score"] - cross["score"], 6.0, places=6)

        thin_tape = forex_agent_token(
            self.now,
            bars_24h=30,
            bars_expected_24h=288,
            bar_coverage=30 / 288,
        )
        vetoed = sentinel_opinion(thin_tape, self.now)
        self.assertEqual(vetoed["stance"], "veto")
        self.assertIn("Veto: FX range or bar coverage fails desk minimums.", vetoed["summary"])

        thin_result = evaluate_token(thin_tape, None, self.now)
        self.assertEqual(thin_result["allocator_stance"], "reject")
        self.assertIn("Sentinel vetoes this pair", thin_result["opinions"]["allocator"]["summary"])

    def test_token_freshness_helper_distinguishes_closed_fx_from_open_marks(self) -> None:
        closed_fx = {
            "chain": "forex",
            "asset_class": "forex",
            "market_open": False,
            "price": 1.07,
            "updated_at": FX_CLOSED - 3600.0,
            "quote_received_at": FX_CLOSED,
        }
        self.assertTrue(_token_is_fresh(closed_fx, FX_CLOSED + 10.0))
        self.assertFalse(_token_is_fresh(closed_fx, FX_CLOSED + 46.0))
        # Legacy checkpoints without quote_received_at fall back to the mark time.
        legacy = dict(closed_fx)
        legacy.pop("quote_received_at")
        self.assertFalse(_token_is_fresh(legacy, FX_CLOSED + 10.0))
        # Open markets always go by the mark time.
        open_crypto = {"chain": "crypto", "market_open": True, "price": 100.0, "updated_at": FX_CLOSED, "quote_received_at": FX_CLOSED + 30.0}
        self.assertTrue(_token_is_fresh(open_crypto, FX_CLOSED + 10.0))
        self.assertFalse(_token_is_fresh(open_crypto, FX_CLOSED + 46.0))
        # A zero/absent price is never fresh, even for a closed FX pair.
        self.assertFalse(_token_is_fresh(dict(closed_fx, price=0.0), FX_CLOSED))


if __name__ == "__main__":
    unittest.main()
