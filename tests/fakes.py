"""Deterministic fakes for engine tests: a manual clock and a scripted market."""

from __future__ import annotations

import copy
from typing import Any

from octant import config


class FakeClock:
    def __init__(self, start: float = 1_800_000_000.0) -> None:
        self.now = float(start)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += float(seconds)
        return self.now


# A setup that passes every council gate when priced at 1.0.
STRONG: dict[str, Any] = {
    "price": 1.0,
    "liquidity_usd": 400_000.0,
    "fdv_usd": 4_000_000.0,
    "volume_usd": {"h1": 300_000.0, "h6": 1_200_000.0, "h24": 3_000_000.0},
    "changes": {"m5": 3.0, "h1": 8.0, "h6": 15.0, "h24": 30.0},
    "txns": {
        "m5": {"buys": 30, "sells": 15},
        "h1": {"buys": 400, "sells": 200},
        "h6": {"buys": 2000, "sells": 1200},
        "h24": {"buys": 6000, "sells": 4500},
    },
    "quote_symbol": "USDC",
    "age_hours": 120.0,
    "dex": "orca",
    "dex_name": "Orca",
}

# Strong, overextended momentum but slightly negative order flow: the Allocator
# should decline it (chartist is hot, flow is below zero).
HYPE: dict[str, Any] = {
    "price": 1.0,
    "liquidity_usd": 400_000.0,
    "fdv_usd": 4_000_000.0,
    "volume_usd": {"h1": 300_000.0, "h6": 1_200_000.0, "h24": 3_000_000.0},
    "changes": {"m5": 10.0, "h1": 30.0, "h6": 20.0, "h24": 15.0},
    "txns": {
        "m5": {"buys": 90, "sells": 10},
        "h1": {"buys": 1200, "sells": 3800},
        "h6": {"buys": 1200, "sells": 4800},
        "h24": {"buys": 4800, "sells": 7200},
    },
    "quote_symbol": "USDC",
    "age_hours": 120.0,
    "dex": "orca",
    "dex_name": "Orca",
}

# Mildly positive, unremarkable tape: the Allocator should only watch it.
MEH: dict[str, Any] = {
    "price": 1.0,
    "liquidity_usd": 400_000.0,
    "fdv_usd": 4_000_000.0,
    "volume_usd": {"h1": 120_000.0, "h6": 700_000.0, "h24": 2_800_000.0},
    "changes": {"m5": 0.1, "h1": 0.5, "h6": 1.0, "h24": 3.0},
    "txns": {
        "m5": {"buys": 22, "sells": 20},
        "h1": {"buys": 310, "sells": 300},
        "h6": {"buys": 1700, "sells": 1650},
        "h24": {"buys": 5500, "sells": 5300},
    },
    "quote_symbol": "USDC",
    "age_hours": 120.0,
    "dex": "orca",
    "dex_name": "Orca",
}


def strong(**overrides: Any) -> dict[str, Any]:
    data = copy.deepcopy(STRONG)
    data.update(overrides)
    return data


def hype(**overrides: Any) -> dict[str, Any]:
    data = copy.deepcopy(HYPE)
    data.update(overrides)
    return data


def meh(**overrides: Any) -> dict[str, Any]:
    data = copy.deepcopy(MEH)
    data.update(overrides)
    return data


class FakeProvider:
    """An in-memory market: listed pools for discovery, live marks for refresh."""

    name = "fake"

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.registry: dict[str, dict[str, Any]] = {}
        self.listed: dict[str, list[str]] = {group: [] for group in config.RADAR_GROUPS}
        self.rejected: dict[str, list[dict[str, Any]]] = {group: [] for group in config.RADAR_GROUPS}
        # Non-DEX groups are included in discovery only when they have something
        # to report or were opted in here, so DEX-only scripts stay identical.
        self.extra_groups: set[str] = set()
        self.discover_calls = 0
        self.refresh_calls = 0
        self.fail_discover = False
        self.discover_errors: dict[str, str] = {}
        self.fail_refresh = False
        self.refresh_errors: dict[str, str] = {}
        self.omit: set[str] = set()
        self.last_refresh_ids: list[str] = []

    # ---- market setup -------------------------------------------------
    def add(self, token_id: str, chain: str, symbol: str, *, listed: bool = True, **overrides: Any) -> dict[str, Any]:
        entry = copy.deepcopy(STRONG)
        entry.update(overrides)
        entry["id"] = token_id
        entry["chain"] = chain
        entry["symbol"] = symbol
        entry["name"] = overrides.get("name") or f"{symbol} Token"
        entry["token_address"] = overrides.get("token_address") or ("0x" + format(abs(hash(token_id)) % (16 ** 40), "040x"))
        entry["pool_address"] = overrides.get("pool_address") or ("pool-" + symbol.lower())
        entry["created_at"] = self.clock.now - float(entry.pop("age_hours")) * 3600.0
        self.registry[token_id] = entry
        if listed and token_id not in self.listed[chain]:
            self.listed[chain].append(token_id)
        return entry

    def unlist(self, token_id: str, chain: str) -> None:
        if token_id in self.listed[chain]:
            self.listed[chain].remove(token_id)

    def set_price(self, token_id: str, price: float) -> None:
        self.registry[token_id]["price"] = float(price)

    def update(self, token_id: str, **overrides: Any) -> None:
        self.registry[token_id].update(overrides)

    # ---- provider protocol --------------------------------------------
    def _pool(self, token_id: str) -> dict[str, Any]:
        entry = copy.deepcopy(self.registry[token_id])
        chain = entry["chain"]
        # ``mark_updated_at`` lets a test emulate a closed FX pair whose last
        # close is old even though the quote itself was just received.
        entry["updated_at"] = float(entry.get("mark_updated_at") or 0.0)
        entry["trending_rank"] = self.listed[chain].index(token_id) + 1
        if chain == "crypto":
            entry["source"] = "binance"
            entry["asset_class"] = "crypto"
            entry["pair_url"] = "https://www.binance.com/en/trade/" + str(entry["pool_address"])
        elif chain == "forex":
            entry["source"] = "yahoo"
            entry["asset_class"] = "forex"
            entry["pair_url"] = "https://finance.yahoo.com/quote/" + str(entry["pool_address"])
        else:
            entry["source"] = "geckoterminal"
            entry["pair_url"] = f"https://dexscreener.com/{chain}/{entry['pool_address']}"
        entry["image_url"] = ""
        entry["market_cap_usd"] = entry.get("fdv_usd")
        return entry

    def _quote(self, token_id: str) -> dict[str, Any]:
        entry = copy.deepcopy(self.registry[token_id])
        chain = entry["chain"]
        entry["updated_at"] = float(entry.get("mark_updated_at") or self.clock.now)
        entry["trending_rank"] = 1
        if chain == "crypto":
            entry["source"] = "binance"
            entry.setdefault("asset_class", "crypto")
            entry["pair_url"] = "https://www.binance.com/en/trade/" + str(entry["pool_address"])
        elif chain == "forex":
            entry["source"] = "yahoo"
            entry.setdefault("asset_class", "forex")
            entry["pair_url"] = "https://finance.yahoo.com/quote/" + str(entry["pool_address"])
        else:
            entry["source"] = "dexscreener"
            entry["pair_url"] = f"https://dexscreener.com/{chain}/{entry['pool_address']}"
        entry["image_url"] = ""
        entry["market_cap_usd"] = entry.get("fdv_usd")
        return entry

    def discover(self) -> dict[str, Any]:
        self.discover_calls += 1
        if self.fail_discover:
            raise RuntimeError("discovery feed unreachable (simulated)")
        result: dict[str, Any] = {"fetched_at": self.clock.now, "by_chain": {}, "errors": dict(self.discover_errors)}
        for chain in config.RADAR_GROUPS:
            if chain in self.discover_errors:
                continue
            has_content = bool(self.listed[chain] or self.rejected[chain])
            if chain not in config.DEX_CHAINS and not has_content and chain not in self.extra_groups:
                continue
            result["by_chain"][chain] = {
                "pools": [self._pool(token_id) for token_id in self.listed[chain]],
                "rejected": copy.deepcopy(self.rejected[chain]),
                "raw_count": len(self.listed[chain]) + len(self.rejected[chain]),
                "passing_count": len(self.listed[chain]),
            }
        return result

    def refresh(self, tokens: list[dict[str, Any]]) -> dict[str, Any]:
        self.refresh_calls += 1
        if self.fail_refresh:
            raise RuntimeError("DEX feed unreachable (simulated)")
        self.last_refresh_ids = [token["id"] for token in tokens]
        quotes: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        for token in tokens:
            token_id = token["id"]
            if token_id in self.omit or token_id not in self.registry:
                missing.append(token_id)
                continue
            quotes[token_id] = self._quote(token_id)
        return {
            "fetched_at": self.clock.now,
            "quotes": quotes,
            "missing": missing,
            "errors": dict(self.refresh_errors),
        }
