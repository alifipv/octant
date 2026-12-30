"""Tests for the read-only market-data adapters (no external network access)."""

from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from octant import config, provider as provider_mod
from octant.provider import (
    GeckoDexProvider,
    ProviderError,
    _http_get_json,
    _parse_gecko_trending,
)


def gecko_token(address: str, symbol: str, name: str | None = None, image: str = "") -> dict:
    return {
        "id": f"solana_{address}",
        "type": "token",
        "attributes": {"address": address, "symbol": symbol, "name": name or f"{symbol} Token", "image_url": image},
    }


def gecko_pool(
    address: str,
    symbol: str,
    *,
    price: str = "1.25",
    liquidity: str = "400000",
    volume: dict | None = None,
    changes: dict | None = None,
    txns: dict | None = None,
    created: str = "2026-12-20T00:00:00Z",
    quote: str = "USDC",
    chain_prefix: str = "solana",
    dex: str = "orca",
    include: dict | None = None,
) -> dict:
    volume = volume or {"m5": "1000", "h1": "50000", "h6": "200000", "h24": "600000"}
    changes = changes or {"m5": "1.5", "h1": "4.2", "h6": "-2.0", "h24": "18.0"}
    txns = txns or {
        "m5": {"buys": 5, "sells": 3}, "h1": {"buys": 50, "sells": 40},
        "h6": {"buys": 200, "sells": 180}, "h24": {"buys": 900, "sells": 800},
    }
    base_addr = f"{chain_prefix}_{address}"
    quote_addr = f"{chain_prefix}_{quote}"
    return {
        "id": f"{chain_prefix}_{address}",
        "type": "pool",
        "attributes": {
            "address": address,
            "name": f"{symbol} / {quote}",
            "base_token_price_usd": price,
            "quote_token_price_usd": "1.0",
            "pool_created_at": created,
            "fdv_usd": "12500000",
            "market_cap_usd": "9000000",
            "reserve_in_usd": liquidity,
            "volume_usd": volume,
            "price_change_percentage": changes,
            "transactions": txns,
        },
        "relationships": {
            "base_token": {"data": {"id": base_addr, "type": "token"}},
            "quote_token": {"data": {"id": quote_addr, "type": "token"}},
            "dex": {"data": {"id": dex, "type": "dex"}},
        },
        "_base_addr": base_addr,
        "_quote_addr": quote_addr,
    }


def gecko_payload(pools: list[dict], chain: str = "solana") -> dict:
    included = {}
    for pool in pools:
        base_symbol = pool["attributes"]["name"].split("/")[0].strip()
        quote_symbol = pool["attributes"]["name"].split("/")[1].strip()
        base_id = pool.pop("_base_addr")
        quote_id = pool.pop("_quote_addr")
        included[base_id] = {
            "id": base_id, "type": "token",
            "attributes": {
                "address": base_id[len(chain) + 1:], "symbol": base_symbol,
                "name": f"{base_symbol} Token", "image_url": f"https://img.example/{base_symbol.lower()}.png",
            },
        }
        included[quote_id] = {"id": quote_id, "type": "token", "attributes": {"symbol": quote_symbol}}
        included["dex-orca"] = {"id": "dex-orca", "type": "dex", "attributes": {"name": "Orca"}}
    return {"data": pools, "included": list(included.values())}


def dex_pair(
    base_address: str,
    base_symbol: str,
    *,
    price: str = "2.5",
    pair_address: str | None = None,
    quote_symbol: str = "USDC",
    dex_id: str = "pumpswap",
    liquidity: float = 300000.0,
    volume24: float = 900000.0,
    created_ms: int = 1_766_000_000_000,
) -> dict:
    return {
        "chainId": "solana" if len(base_address) > 20 or base_symbol.isupper() else "solana",
        "dexId": dex_id,
        "url": f"https://dexscreener.com/solana/{pair_address or ('pair' + base_address.lower())}",
        "pairAddress": pair_address or f"pair{base_address}",
        "baseToken": {"address": base_address, "name": f"{base_symbol} Token", "symbol": base_symbol},
        "quoteToken": {"address": "quote", "name": quote_symbol, "symbol": quote_symbol},
        "priceUsd": price,
        "txns": {
            "m5": {"buys": 12, "sells": 9}, "h1": {"buys": 120, "sells": 90},
            "h6": {"buys": 700, "sells": 650}, "h24": {"buys": 3000, "sells": 2800},
        },
        "volume": {"h24": volume24, "h6": volume24 * 0.3, "h1": volume24 * 0.08, "m5": volume24 * 0.01},
        "priceChange": {"m5": 0.4, "h1": 2.1, "h6": 6.5, "h24": 22.0},
        "liquidity": {"usd": liquidity, "base": 1000, "quote": 500},
        "fdv": 8_000_000.0,
        "marketCap": 7_500_000.0,
        "pairCreatedAt": created_ms,
        "info": {"imageUrl": f"https://img.example/{base_symbol.lower()}.png"},
    }


class ParseGeckoTests(unittest.TestCase):
    def test_parse_trending_pool_with_included_metadata(self) -> None:
        payload = gecko_payload([gecko_pool("AAAaddr", "AAA")])
        pools, raw_count = _parse_gecko_trending(payload, "solana")
        self.assertEqual(raw_count, 1)
        self.assertEqual(len(pools), 1)
        pool = pools[0]
        self.assertEqual(pool["id"], "solana:AAAaddr")
        self.assertEqual(pool["chain"], "solana")
        self.assertEqual(pool["token_address"], "AAAaddr")
        self.assertEqual(pool["pool_address"], "AAAaddr")
        self.assertEqual(pool["symbol"], "AAA")
        self.assertEqual(pool["name"], "AAA Token")
        self.assertEqual(pool["quote_symbol"], "USDC")
        self.assertEqual(pool["dex"], "orca")
        self.assertEqual(pool["dex_name"], "Orca")
        self.assertEqual(pool["price"], 1.25)
        self.assertEqual(pool["liquidity_usd"], 400000.0)
        self.assertEqual(pool["fdv_usd"], 12_500_000.0)
        self.assertEqual(pool["market_cap_usd"], 9_000_000.0)
        self.assertEqual(pool["volume_usd"]["h24"], 600000.0)
        self.assertEqual(pool["volume_usd"]["h1"], 50000.0)
        self.assertEqual(pool["changes"]["h1"], 4.2)
        self.assertEqual(pool["changes"]["h6"], -2.0)
        self.assertEqual(pool["txns"]["h24"], {"buys": 900, "sells": 800})
        self.assertEqual(pool["txns"]["m5"], {"buys": 5, "sells": 3})
        self.assertEqual(pool["trending_rank"], 1)
        self.assertEqual(pool["created_at"], 1_797_724_800.0)  # 2026-12-20T00:00:00Z
        self.assertEqual(pool["image_url"], "https://img.example/aaa.png")
        self.assertEqual(pool["pair_url"], "https://www.geckoterminal.com/solana/pools/AAAaddr")
        self.assertEqual(pool["updated_at"], 0.0)

    def test_malformed_entries_are_skipped_not_fatal(self) -> None:
        good = gecko_pool("GOOD", "GOOD")
        payload = gecko_payload([good])
        payload["data"] = [{"id": "solana_broken", "attributes": None}, {"id": "x"}, payload["data"][0]]
        pools, raw_count = _parse_gecko_trending(payload, "solana")
        self.assertEqual(raw_count, 3)
        self.assertEqual([pool["symbol"] for pool in pools], ["GOOD"])

    def test_bsc_pool_ids_strip_the_network_prefix(self) -> None:
        pool = gecko_pool("0xAbC", "BSCX", chain_prefix="bsc", quote="WBNB", dex="pancakeswap_v2")
        payload = gecko_payload([pool], chain="bsc")
        pools, _ = _parse_gecko_trending(payload, "bsc")
        # BSC token ids are normalised to lowercase for dedupe; the on-chain address keeps its checksum casing.
        self.assertEqual(pools[0]["id"], "bsc:0xabc")
        self.assertEqual(pools[0]["token_address"], "0xAbC")
        self.assertEqual(pools[0]["quote_symbol"], "WBNB")
        # No included dex record matches "pancakeswap_v2", so the friendly mapping is used.
        self.assertEqual(pools[0]["dex_name"], "PancakeSwap v2")
        self.assertTrue(pools[0]["pair_url"].startswith("https://www.geckoterminal.com/bsc/pools/"))

    def test_missing_optional_fields_degrade_gracefully(self) -> None:
        pool = gecko_pool("MIN", "MIN")
        pool["attributes"]["fdv_usd"] = None
        pool["attributes"]["market_cap_usd"] = None
        pool["attributes"]["pool_created_at"] = "not-a-date"
        payload = gecko_payload([pool])
        payload["included"] = []
        pools, _ = _parse_gecko_trending(payload, "solana")
        parsed = pools[0]
        self.assertIsNone(parsed["fdv_usd"])
        self.assertIsNone(parsed["market_cap_usd"])
        self.assertIsNone(parsed["created_at"])
        self.assertEqual(parsed["symbol"], "MIN")  # falls back to the pool name
        self.assertEqual(parsed["quote_symbol"], "USD")  # no included quote token


class DiscoverTests(unittest.TestCase):
    def _run_discover(self, chains_payloads: dict, side_effect=None):
        calls: list[str] = []

        def fake_get(url: str, timeout: float = 0):
            calls.append(url)
            if side_effect is not None:
                return side_effect(url)
            for chain in config.CHAINS:
                if f"/networks/{chain}/" in url:
                    value = chains_payloads[chain]
                    if isinstance(value, Exception):
                        raise value
                    return value
            raise AssertionError("unexpected url " + url)

        with patch.object(provider_mod, "_http_get_json", side_effect=fake_get):
            result = GeckoDexProvider().discover()
        return result, calls

    def test_admits_top_pools_per_chain_and_logs_rejections(self) -> None:
        specs = []
        for index in range(10):
            specs.append(
                gecko_pool(
                    f"P{index}", f"T{index}",
                    liquidity=str(300_000 - index * 10_000),
                    volume={"m5": "100", "h1": "5000", "h6": "40000", "h24": "500000"},
                )
            )
        # STABLE is USDC-quoted base (skipped); T0..T7 pass; T8 is too thin; T9 is too quiet; ZERO has no price.
        sol_pools = [gecko_pool("STABLE", "USDC"), *specs]
        sol_pools[9]["attributes"]["reserve_in_usd"] = "10000"       # T8
        sol_pools[10]["attributes"]["volume_usd"]["h24"] = "5000"    # T9
        sol_pools.append(gecko_pool("ZERO", "ZERO", price="0"))
        sol_payload = gecko_payload(sol_pools)
        bsc_pool = gecko_pool("0xBSC1", "BSCA", chain_prefix="bsc", quote="WBNB", dex="pancakeswap_v2")
        bsc_payload = gecko_payload([bsc_pool], chain="bsc")

        result, calls = self._run_discover({"solana": sol_payload, "bsc": bsc_payload})

        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].startswith(provider_mod.GECKO_BASE + "/networks/solana/trending_pools?page=1"))
        self.assertIn("include=base_token,quote_token,dex", calls[0])
        self.assertTrue(calls[1].startswith(provider_mod.GECKO_BASE + "/networks/bsc/trending_pools?page=1"))
        self.assertEqual(result["errors"], {})
        sol = result["by_chain"]["solana"]
        self.assertEqual(sol["raw_count"], len(sol_pools))
        self.assertEqual(sol["passing_count"], 8)  # 10 specs minus thin/quiet; #8 and #9 qualifying
        self.assertEqual(len(sol["pools"]), config.WATCHLIST_PER_CHAIN)
        self.assertEqual([p["symbol"] for p in sol["pools"]], ["T0", "T1", "T2", "T3", "T4", "T5", "T6", "T7"])
        rejected_by_symbol = {r["symbol"]: r for r in sol["rejected"]}
        # Stablecoin/quote base is skipped silently.
        self.assertNotIn("USDC", rejected_by_symbol)
        self.assertNotIn("USDC", [p["symbol"] for p in sol["pools"]])
        self.assertEqual(rejected_by_symbol["T8"]["code"], "liquidity")
        self.assertIn("below the $25,000 floor", rejected_by_symbol["T8"]["reason"])
        self.assertEqual(rejected_by_symbol["T8"]["metrics"]["liquidity_usd"], 10000.0)
        self.assertEqual(rejected_by_symbol["T9"]["code"], "volume")
        self.assertIn("below the $100,000 floor", rejected_by_symbol["T9"]["reason"])
        self.assertEqual(rejected_by_symbol["ZERO"]["code"], "invalid_price")
        self.assertEqual(rejected_by_symbol["ZERO"]["metrics"]["trending_rank"], len(sol_pools))
        self.assertEqual(rejected_by_symbol["T8"]["token_id"], "solana:P8")
        self.assertEqual(rejected_by_symbol["T8"]["metrics"]["trending_rank"], 10)
        self.assertEqual(rejected_by_symbol["T9"]["metrics"]["volume_24h_usd"], 5000.0)

        bsc = result["by_chain"]["bsc"]
        self.assertEqual([p["symbol"] for p in bsc["pools"]], ["BSCA"])
        self.assertEqual(bsc["pools"][0]["chain"], "bsc")
        self.assertEqual(bsc["pools"][0]["dex_name"], "PancakeSwap v2")
        self.assertEqual(bsc["rejected"], [])

    def test_rank_cutoff_is_reported(self) -> None:
        count = config.WATCHLIST_PER_CHAIN + 3
        pools = [
            gecko_pool(f"R{index}", f"R{index}", liquidity=str(500_000 - index))
            for index in range(count)
        ]
        payload = gecko_payload(pools)
        result, _ = self._run_discover({"solana": payload, "bsc": gecko_payload([gecko_pool("0xB", "BCHAIN", chain_prefix="bsc")], chain="bsc")})
        sol = result["by_chain"]["solana"]
        self.assertEqual(len(sol["pools"]), config.WATCHLIST_PER_CHAIN)
        self.assertEqual(sol["passing_count"], count)
        cut = [r for r in sol["rejected"] if r["code"] == "rank_cutoff"]
        self.assertEqual([r["symbol"] for r in cut], [f"R{index}" for index in range(config.WATCHLIST_PER_CHAIN, count)])
        self.assertIn(f"only the top {config.WATCHLIST_PER_CHAIN} per chain", cut[0]["reason"])
        self.assertIn("ranked #9", cut[0]["reason"])

    def test_rate_limit_on_one_chain_is_isolated(self) -> None:
        bsc_payload = gecko_payload([gecko_pool("0xB", "BSCA", chain_prefix="bsc", quote="WBNB", dex="pancakeswap_v2")], chain="bsc")
        result, _ = self._run_discover({
            "solana": ProviderError("rate limited by market-data API (HTTP 429)", code="rate_limited", status=429),
            "bsc": bsc_payload,
        })
        self.assertIn("rate limited", result["errors"]["solana"])
        self.assertNotIn("solana", result["by_chain"])
        self.assertEqual([p["symbol"] for p in result["by_chain"]["bsc"]["pools"]], ["BSCA"])

    def test_empty_chain_is_reported_as_error(self) -> None:
        result, _ = self._run_discover({
            "solana": {"data": [], "included": []},
            "bsc": gecko_payload([gecko_pool("0xB", "BSCA", chain_prefix="bsc", quote="WBNB", dex="pancakeswap_v2")], chain="bsc"),
        })
        self.assertEqual(result["errors"]["solana"], "no trending pools returned")
        self.assertNotIn("solana", result["by_chain"])
        self.assertEqual(result["by_chain"]["bsc"]["passing_count"], 1)


class RefreshTests(unittest.TestCase):
    TOKENS = [
        {"id": "solana:AAA", "chain": "solana", "token_address": "AAA", "pool_address": "poolA", "symbol": "AAA", "quote_symbol": "USDC"},
        {"id": "solana:BBB", "chain": "solana", "token_address": "BBB", "pool_address": "poolB", "symbol": "BBB", "quote_symbol": "USDC"},
        {"id": "solana:DDD", "chain": "solana", "token_address": "DDD", "pool_address": "poolD", "symbol": "DDD", "quote_symbol": "USDC"},
        {"id": "bsc:CCC", "chain": "bsc", "token_address": "CCC", "pool_address": "poolC", "symbol": "CCC", "quote_symbol": "WBNB"},
    ]

    def _run_refresh(self, handler):
        calls: list[str] = []

        def fake_get(url: str, timeout: float = 0):
            calls.append(url)
            return handler(url)

        with patch.object(provider_mod, "_http_get_json", side_effect=fake_get):
            result = GeckoDexProvider().refresh([dict(token) for token in self.TOKENS])
        return result, calls

    def test_quotes_are_batched_per_chain_and_pairs_are_matched(self) -> None:
        wrong_pool = dex_pair("AAA", "AAA", pair_address="other-pool", price="99.0", liquidity=9_000_000)
        right_pool = dex_pair("AAA", "AAA", pair_address="poolA", price="1.25", liquidity=400000)
        bbb_small = dex_pair("BBB", "BBB", pair_address="poolB-small", price="0.5", liquidity=50_000)
        bbb_large = dex_pair("BBB", "BBB", pair_address="poolB-large", price="0.75", liquidity=900_000, dex_id="raydium")
        ccc = dex_pair("CCC", "CCC", pair_address="poolC", price="3.5", liquidity=250_000, dex_id="pancakeswap_v2", quote_symbol="WBNB")

        def handler(url: str):
            if "/tokens/v1/solana/" in url:
                return [wrong_pool, right_pool, bbb_small, bbb_large]
            if "/tokens/v1/bsc/" in url:
                return [ccc]
            raise AssertionError("unexpected url " + url)

        result, calls = self._run_refresh(handler)
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].startswith(provider_mod.DEX_BASE + "/tokens/v1/solana/AAA,BBB,DDD"))
        self.assertTrue(calls[1].startswith(provider_mod.DEX_BASE + "/tokens/v1/bsc/CCC"))
        self.assertEqual(result["errors"], {})
        self.assertEqual(result["missing"], ["solana:DDD"])
        self.assertEqual(set(result["quotes"]), {"solana:AAA", "solana:BBB", "bsc:CCC"})

        aaa = result["quotes"]["solana:AAA"]
        self.assertEqual(aaa["pool_address"], "poolA")  # the pool we discovered wins over a richer look-alike
        self.assertEqual(aaa["price"], 1.25)
        self.assertEqual(aaa["dex"], "pumpswap")
        self.assertEqual(aaa["dex_name"], "PumpSwap")
        self.assertEqual(aaa["pair_url"], "https://dexscreener.com/solana/poolA")
        self.assertEqual(aaa["quote_symbol"], "USDC")
        self.assertEqual(aaa["symbol"], "AAA")
        self.assertEqual(aaa["name"], "AAA Token")
        self.assertEqual(aaa["liquidity_usd"], 400000.0)
        self.assertEqual(aaa["fdv_usd"], 8_000_000.0)
        self.assertEqual(aaa["market_cap_usd"], 7_500_000.0)
        self.assertEqual(aaa["volume_usd"]["h24"], 900000.0)
        self.assertEqual(aaa["changes"]["h6"], 6.5)
        self.assertEqual(aaa["txns"]["h1"], {"buys": 120, "sells": 90})
        self.assertEqual(aaa["created_at"], 1_766_000_000.0)
        self.assertEqual(aaa["updated_at"], result["fetched_at"])
        self.assertEqual(aaa["source"], "dexscreener")
        self.assertEqual(aaa["image_url"], "https://img.example/aaa.png")
        self.assertEqual(aaa["quote_symbol"], "USDC")

        bbb = result["quotes"]["solana:BBB"]
        self.assertEqual(bbb["pool_address"], "poolB-large")  # missing exact pool -> highest-liquidity pair
        self.assertEqual(bbb["price"], 0.75)
        self.assertEqual(bbb["dex_name"], "Raydium")
        self.assertEqual(bbb["liquidity_usd"], 900_000.0)

        bsc_quote = result["quotes"]["bsc:CCC"]
        self.assertEqual(bsc_quote["dex_name"], "PancakeSwap v2")
        self.assertEqual(bsc_quote["quote_symbol"], "WBNB")
        self.assertEqual(bsc_quote["price"], 3.5)

    def test_chain_failure_does_not_break_the_other_chain(self) -> None:
        def handler(url: str):
            if "/solana/" in url:
                raise ProviderError("rate limited by market-data API (HTTP 429)", code="rate_limited", status=429)
            return [dex_pair("CCC", "CCC", pair_address="poolC", price="3.5", dex_id="pancakeswap_v2")]

        result, _ = self._run_refresh(handler)
        self.assertIn("rate limited", result["errors"]["solana"])
        self.assertEqual(set(result["quotes"]), {"bsc:CCC"})
        # A chain-level failure is reported in `errors`; its tokens simply receive no new quote.
        self.assertEqual(result["missing"], [])
        self.assertGreater(result["fetched_at"], 0)

    def test_empty_chain_list_means_tokens_are_missing(self) -> None:
        def handler(url: str):
            if "/bsc/" in url:
                return [dex_pair("CCC", "CCC", pair_address="poolC", price="3.5", dex_id="pancakeswap_v2")]
            return []

        result, _ = self._run_refresh(handler)
        self.assertEqual(sorted(result["missing"]), ["solana:AAA", "solana:BBB", "solana:DDD"])
        self.assertEqual(set(result["quotes"]), {"bsc:CCC"})
        self.assertEqual(result["errors"], {})

    def test_invalid_prices_are_ignored(self) -> None:
        bad = dex_pair("AAA", "AAA", pair_address="poolA", price="not-a-number")
        good = dex_pair("AAA", "AAA", pair_address="other", price="2.0")

        def handler(url: str):
            if "/bsc/" in url:
                return [dex_pair("CCC", "CCC", pair_address="poolC", price="3.5", dex_id="pancakeswap_v2")]
            return [bad, good]

        result, _ = self._run_refresh(handler)
        self.assertEqual(result["quotes"]["solana:AAA"]["price"], 2.0)
        self.assertEqual(result["quotes"]["solana:AAA"]["pool_address"], "other")


class HttpHelperTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # silence test server
                pass

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/ok":
                    body = json.dumps({"hello": "world", "n": 3}).encode()
                    self.send_response(200)
                elif self.path == "/rate":
                    body = json.dumps({"error": "slow down"}).encode()
                    self.send_response(429)
                elif self.path == "/error":
                    body = json.dumps({"error": "upstream unavailable"}).encode()
                    self.send_response(503)
                elif self.path == "/badjson":
                    body = b"<html>not json</html>"
                    self.send_response(200)
                else:
                    body = b""
                    self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.server.daemon_threads = True
        cls.thread = threading.Thread(target=cls.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=2)

    def test_ok_json(self) -> None:
        self.assertEqual(_http_get_json(self.base + "/ok", timeout=5), {"hello": "world", "n": 3})

    def test_rate_limit_maps_to_typed_error(self) -> None:
        with self.assertRaises(ProviderError) as caught:
            _http_get_json(self.base + "/rate", timeout=5)
        self.assertEqual(caught.exception.code, "rate_limited")
        self.assertEqual(caught.exception.status, 429)
        self.assertIn("429", str(caught.exception))

    def test_http_error_includes_provider_detail(self) -> None:
        with self.assertRaises(ProviderError) as caught:
            _http_get_json(self.base + "/error", timeout=5)
        self.assertEqual(caught.exception.code, "http")
        self.assertEqual(caught.exception.status, 503)
        self.assertIn("503", str(caught.exception))
        self.assertIn("upstream unavailable", str(caught.exception))

    def test_invalid_json_is_reported(self) -> None:
        with self.assertRaises(ProviderError) as caught:
            _http_get_json(self.base + "/badjson", timeout=5)
        self.assertEqual(caught.exception.code, "invalid_json")

    def test_connection_failure_is_reported(self) -> None:
        with self.assertRaises(ProviderError) as caught:
            _http_get_json("http://127.0.0.1:9/unreachable", timeout=2)
        self.assertEqual(caught.exception.code, "network")


if __name__ == "__main__":
    unittest.main()
