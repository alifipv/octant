"""Live market-data adapters for the Octant paper desk.

Discovery: GeckoTerminal ``/trending_pools`` for Solana and BSC, including
base/quote token metadata. Marks: DexScreener ``/tokens/v1`` batched by chain.

The adapter is read-only. It cannot place orders, sign transactions or touch
a wallet. Network calls shell out to ``curl`` when available (fast and robust
on Windows) and otherwise fall back to the Python standard library.
"""

from __future__ import annotations

import json
import math
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any

from . import config

GECKO_BASE = "https://api.geckoterminal.com/api/v2"
DEX_BASE = "https://api.dexscreener.com"
USER_AGENT = "OctantPaperDesk/1.0 (paper trading simulation; read-only market data)"

# Crypto majors: Binance public spot klines (no key, no account, read-only).
BINANCE_HOSTS = ("https://data-api.binance.vision", "https://api.binance.com")
# FX majors: Yahoo Finance public chart endpoint (intraday 5m bars).
YAHOO_HOSTS = ("https://query1.finance.yahoo.com", "https://query2.finance.yahoo.com")
YAHOO_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
# Five-minute bar look-backs that make up 1h, 6h and 24h.
BAR_LOOKBACK = {"m5": 1, "h1": 12, "h6": 72, "h24": 288}

DEX_NAMES = {
    "pumpswap": "PumpSwap",
    "pumpfun": "Pump.fun",
    "raydium": "Raydium",
    "raydium-clmm": "Raydium CLMM",
    "orca": "Orca",
    "meteora": "Meteora",
    "meteora-dlmm": "Meteora DLMM",
    "lifinity": "Lifinity",
    "pancakeswap_v2": "PancakeSwap v2",
    "pancakeswap-v3-bsc": "PancakeSwap v3",
    "pancakeswap-infinity-clmm": "PancakeSwap Infinity",
    "pancakeswap-infinity-bin": "PancakeSwap Infinity",
    "uniswap-bsc": "Uniswap BSC",
    "biswap": "BiSwap",
    "mdex": "MDEX",
    "apeswap": "ApeSwap",
    "thena": "THENA",
}


class ProviderError(RuntimeError):
    """A market-data request failed in a way the desk should know about."""

    def __init__(self, message: str, code: str = "error", status: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        number = float(value)
        return number
    except (TypeError, ValueError):
        return default


def _epoch_from_ms(value: Any) -> float | None:
    number = _num(value, 0.0)
    return number / 1000.0 if number > 0 else None


def _epoch_from_iso(value: Any) -> float | None:
    if not value:
        return None
    try:
        text = str(value).replace("Z", "+00:00")
        return datetime.fromisoformat(text).astimezone(timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _http_get_json(
    url: str, timeout: float = config.HTTP_TIMEOUT_SEC, headers: dict[str, str] | None = None
) -> Any:
    """GET JSON using curl when present, else urllib. Raises ProviderError.

    ``headers`` lets a host-specific caller override the default User-Agent (Yahoo
    Finance rejects the desk's own UA). Existing callers pass only ``url``.
    """
    custom = {str(key): str(value) for key, value in (headers or {}).items()}
    curl = shutil.which("curl")
    if curl:
        cmd = [curl, "-sS", "--compressed", "-m", str(int(max(2, timeout)))]
        if not any(key.lower() == "user-agent" for key in custom):
            cmd += ["-H", f"User-Agent: {USER_AGENT}"]
        if not any(key.lower() == "accept" for key in custom):
            cmd += ["-H", "Accept: application/json"]
        for key, value in custom.items():
            cmd += ["-H", f"{key}: {value}"]
        cmd += ["-w", "\n%{http_code}", url]
        creationflags = 0
        if sys.platform == "win32":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout + 3,
                creationflags=creationflags,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ProviderError(f"network request failed: {exc}", code="network") from exc
        if proc.returncode != 0:
            detail = (proc.stderr or "").strip().splitlines()
            message = detail[-1][:180] if detail else f"curl exit {proc.returncode}"
            raise ProviderError(f"network request failed: {message}", code="network")
        body, _, status_text = proc.stdout.rpartition("\n")
        try:
            status = int(status_text.strip())
        except ValueError:
            body, status = proc.stdout, 0
    else:
        request_headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        for key, value in custom.items():
            for existing in [name for name in request_headers if name.lower() == key.lower()]:
                request_headers.pop(existing)
            request_headers[key] = value
        request = urllib.request.Request(url, headers=request_headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                status = int(response.status)
                body = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            status = int(exc.code)
            body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ProviderError(f"network request failed: {exc}", code="network") from exc

    if status == 429:
        raise ProviderError("rate limited by market-data API (HTTP 429)", code="rate_limited", status=status)
    if status < 200 or status >= 300:
        detail = ""
        try:
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                detail = str(parsed.get("error") or parsed.get("message") or "")[:160]
        except (ValueError, TypeError):
            pass
        suffix = f": {detail}" if detail else ""
        raise ProviderError(f"market-data API returned HTTP {status}{suffix}", code="http", status=status)
    try:
        return json.loads(body)
    except ValueError as exc:
        raise ProviderError("market-data API returned invalid JSON", code="invalid_json") from exc


def _parse_gecko_trending(payload: dict[str, Any], chain: str) -> tuple[list[dict[str, Any]], int]:
    included: dict[str, dict[str, Any]] = {}
    for item in payload.get("included", []) or []:
        if isinstance(item, dict) and item.get("id"):
            included[item["id"]] = item

    pools: list[dict[str, Any]] = []
    raw = payload.get("data", []) or []
    for rank, item in enumerate(raw, start=1):
        try:
            attrs = item.get("attributes") or {}
            rel = item.get("relationships") or {}
            base_id = ((rel.get("base_token") or {}).get("data") or {}).get("id", "")
            quote_id = ((rel.get("quote_token") or {}).get("data") or {}).get("id", "")
            dex_id = ((rel.get("dex") or {}).get("data") or {}).get("id", "")
            base_inc = included.get(base_id, {}).get("attributes") or {}
            quote_inc = included.get(quote_id, {}).get("attributes") or {}
            dex_inc = included.get(dex_id, {}).get("attributes") or {}

            prefix = chain + "_"
            token_address = base_id[len(prefix):] if base_id.startswith(prefix) else base_id
            if not token_address:
                continue
            symbol = str(base_inc.get("symbol") or attrs.get("name", "?").split("/")[0]).strip()
            name = str(base_inc.get("name") or symbol).strip()
            quote_symbol = str(quote_inc.get("symbol") or "").strip() or "USD"
            pool_address = str(attrs.get("address") or item.get("id", "").removeprefix(prefix))
            dex_name = str(dex_inc.get("name") or DEX_NAMES.get(dex_id) or dex_id or "DEX").strip()
            created_at = _epoch_from_iso(attrs.get("pool_created_at"))
            price = _num(attrs.get("base_token_price_usd"))
            liquidity = _num(attrs.get("reserve_in_usd"))
            fdv = attrs.get("fdv_usd")
            fdv_usd = _num(fdv) if fdv is not None else None
            market_cap = attrs.get("market_cap_usd")
            market_cap_usd = _num(market_cap) if market_cap is not None else None
            volumes_raw = attrs.get("volume_usd") or {}
            changes_raw = attrs.get("price_change_percentage") or {}
            txns_raw = attrs.get("transactions") or {}
            volume_usd = {tf: max(0.0, _num(volumes_raw.get(tf))) for tf in ("h1", "h6", "h24")}
            changes = {tf: _num(changes_raw.get(tf)) for tf in ("m5", "h1", "h6", "h24")}
            txns: dict[str, dict[str, int]] = {}
            for tf in ("m5", "h1", "h6", "h24"):
                entry = txns_raw.get(tf) or {}
                txns[tf] = {"buys": int(max(0, _num(entry.get("buys")))), "sells": int(max(0, _num(entry.get("sells"))))}

            token_key = token_address.lower() if chain == "bsc" else token_address
            pools.append(
                {
                    "id": f"{chain}:{token_key}",
                    "chain": chain,
                    "token_address": token_address,
                    "pool_address": pool_address,
                    "symbol": symbol,
                    "name": name,
                    "quote_symbol": quote_symbol,
                    "dex": dex_id,
                    "dex_name": dex_name,
                    "pair_url": f"https://www.geckoterminal.com/{chain}/pools/{pool_address}",
                    "image_url": str(base_inc.get("image_url") or ""),
                    "price": price,
                    "liquidity_usd": liquidity,
                    "fdv_usd": fdv_usd,
                    "market_cap_usd": market_cap_usd,
                    "volume_usd": volume_usd,
                    "changes": changes,
                    "txns": txns,
                    "created_at": created_at,
                    "updated_at": 0.0,
                    "source": "geckoterminal",
                    "trending_rank": rank,
                }
            )
        except Exception:  # A single malformed pool must never break the scan.
            continue
    return pools, len(raw)


def _reject(chain: str, pool: dict[str, Any], reason: str, code: str) -> dict[str, Any]:
    return {
        "token_id": pool["id"],
        "chain": chain,
        "symbol": pool["symbol"],
        "name": pool["name"],
        "pool_address": pool["pool_address"],
        "token_address": pool["token_address"],
        "reason": reason,
        "code": code,
        "metrics": {
            "liquidity_usd": pool["liquidity_usd"],
            "volume_24h_usd": pool["volume_usd"]["h24"],
            "trending_rank": pool["trending_rank"],
        },
    }


class GeckoDexProvider:
    """Read-only live provider: GeckoTerminal discovery + DexScreener marks."""

    name = "geckoterminal+dexscreener"

    def discover(self) -> dict[str, Any]:
        fetched_at = time.time()
        result: dict[str, Any] = {"fetched_at": fetched_at, "by_chain": {}, "errors": {}}
        for chain in config.CHAINS:
            url = (
                f"{GECKO_BASE}/networks/{chain}/trending_pools?page=1"
                "&include=base_token,quote_token,dex"
            )
            try:
                payload = _http_get_json(url)
            except ProviderError as exc:
                result["errors"][chain] = str(exc)
                continue
            if not isinstance(payload, dict):
                result["errors"][chain] = "unexpected discovery payload"
                continue
            pools, raw_count = _parse_gecko_trending(payload, chain)
            if not pools:
                result["errors"][chain] = "no trending pools returned"
                continue

            seen: set[str] = set()
            passing: list[dict[str, Any]] = []
            rejected: list[dict[str, Any]] = []
            chain_label = config.CHAIN_LABELS[chain]
            for pool in pools:
                key = pool["id"]
                if key in seen:
                    continue
                seen.add(key)
                if pool["symbol"].upper() in config.EXCLUDED_BASE_SYMBOLS:
                    continue  # Quote asset or stablecoin, not a tradable opportunity.
                if pool["price"] <= 0:
                    rejected.append(_reject(chain, pool, "no valid USD price", "invalid_price"))
                elif pool["liquidity_usd"] < config.MIN_LIQUIDITY_USD:
                    rejected.append(
                        _reject(
                            chain, pool,
                            f"pool depth ${pool['liquidity_usd']:,.0f} is below the ${config.MIN_LIQUIDITY_USD:,.0f} floor",
                            "liquidity",
                        )
                    )
                elif pool["volume_usd"]["h24"] < config.MIN_VOLUME_24H_USD:
                    rejected.append(
                        _reject(
                            chain, pool,
                            f"24h volume ${pool['volume_usd']['h24']:,.0f} is below the ${config.MIN_VOLUME_24H_USD:,.0f} floor",
                            "volume",
                        )
                    )
                else:
                    passing.append(pool)

            admitted = passing[: config.WATCHLIST_PER_CHAIN]
            for index, pool in enumerate(passing[config.WATCHLIST_PER_CHAIN:], start=config.WATCHLIST_PER_CHAIN + 1):
                rejected.append(
                    _reject(
                        chain, pool,
                        f"ranked #{index} among qualifying {chain_label} pools; only the top {config.WATCHLIST_PER_CHAIN} per chain make the watchlist",
                        "rank_cutoff",
                    )
                )
            result["by_chain"][chain] = {
                "pools": admitted,
                "rejected": rejected,
                "raw_count": raw_count,
                "passing_count": len(passing),
            }
        return result

    def refresh(self, tokens: list[dict[str, Any]]) -> dict[str, Any]:
        fetched_at = time.time()
        quotes: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        errors: dict[str, str] = {}

        for chain in config.CHAINS:
            group = [token for token in tokens if token.get("chain") == chain]
            if not group:
                continue
            addresses = list(dict.fromkeys(token["token_address"] for token in group))
            url = f"{DEX_BASE}/tokens/v1/{chain}/{','.join(addresses)}"
            try:
                payload = _http_get_json(url)
            except ProviderError as exc:
                errors[chain] = str(exc)
                continue
            if not isinstance(payload, list):
                errors[chain] = "unexpected DexScreener payload"
                continue

            for token in group:
                token_addr = str(token["token_address"]).lower()
                candidates = []
                for pair in payload:
                    if not isinstance(pair, dict):
                        continue
                    base = pair.get("baseToken") or {}
                    if str(base.get("address", "")).lower() != token_addr:
                        continue
                    if _num(pair.get("priceUsd")) <= 0:
                        continue
                    candidates.append(pair)
                if not candidates:
                    missing.append(token["id"])
                    continue
                wanted_pool = str(token.get("pool_address", "")).lower()
                chosen = next(
                    (pair for pair in candidates if str(pair.get("pairAddress", "")).lower() == wanted_pool),
                    None,
                )
                if chosen is None:
                    chosen = max(candidates, key=lambda pair: _num((pair.get("liquidity") or {}).get("usd")))
                quote = self._parse_dex_pair(chosen, token, fetched_at)
                if quote:
                    quotes[token["id"]] = quote
                else:
                    missing.append(token["id"])

        return {"fetched_at": fetched_at, "quotes": quotes, "missing": missing, "errors": errors}

    @staticmethod
    def _parse_dex_pair(pair: dict[str, Any], token: dict[str, Any], fetched_at: float) -> dict[str, Any] | None:
        try:
            price = _num(pair.get("priceUsd"))
            if price <= 0:
                return None
            base = pair.get("baseToken") or {}
            quote_token = pair.get("quoteToken") or {}
            liquidity_obj = pair.get("liquidity") or {}
            volume_raw = pair.get("volume") or {}
            change_raw = pair.get("priceChange") or {}
            txns_raw = pair.get("txns") or {}
            info = pair.get("info") or {}
            dex_id = str(pair.get("dexId") or token.get("dex") or "dex")
            pair_address = str(pair.get("pairAddress") or token.get("pool_address") or "")
            created_at = _epoch_from_ms(pair.get("pairCreatedAt")) or token.get("created_at")
            fdv = _num(pair.get("fdv"), -1.0)
            mcap = _num(pair.get("marketCap"), -1.0)
            txns: dict[str, dict[str, int]] = {}
            for tf in ("m5", "h1", "h6", "h24"):
                entry = txns_raw.get(tf) or {}
                txns[tf] = {"buys": int(max(0, _num(entry.get("buys")))), "sells": int(max(0, _num(entry.get("sells"))))}
            image = str(info.get("imageUrl") or token.get("image_url") or "")
            return {
                "id": token["id"],
                "chain": token["chain"],
                "token_address": token.get("token_address", base.get("address", "")),
                "pool_address": pair_address or token.get("pool_address", ""),
                "symbol": str(base.get("symbol") or token.get("symbol") or "?"),
                "name": str(base.get("name") or token.get("name") or base.get("symbol") or "?"),
                "quote_symbol": str(quote_token.get("symbol") or token.get("quote_symbol") or "USD"),
                "dex": dex_id,
                "dex_name": DEX_NAMES.get(dex_id) or token.get("dex_name") or dex_id.replace("_", " ").replace("-", " ").title(),
                "pair_url": str(pair.get("url") or token.get("pair_url") or ""),
                "image_url": image,
                "price": price,
                "liquidity_usd": max(0.0, _num(liquidity_obj.get("usd"))),
                "fdv_usd": (fdv if fdv >= 0 else token.get("fdv_usd")),
                "market_cap_usd": (mcap if mcap >= 0 else token.get("market_cap_usd")),
                "volume_usd": {tf: max(0.0, _num(volume_raw.get(tf))) for tf in ("h1", "h6", "h24")},
                "changes": {tf: _num(change_raw.get(tf)) for tf in ("m5", "h1", "h6", "h24")},
                "txns": txns,
                "created_at": created_at,
                "updated_at": fetched_at,
                "source": "dexscreener",
                "trending_rank": token.get("trending_rank"),
            }
        except Exception:
            return None




# ---------------------------------------------------------------------------
# Crypto majors — Binance spot 5m klines
# ---------------------------------------------------------------------------

def _error_text(exc: BaseException) -> str:
    return (str(exc).strip() or type(exc).__name__)[:200]


def _fetch_all(items: list[Any], fetcher: Any, max_workers: int = 8) -> list[tuple[Any, Any, str | None]]:
    """Fetch several symbols concurrently; results keep the input order."""
    if not items:
        return []
    workers = max(1, min(int(max_workers), len(items)))
    outcomes: list[tuple[Any, Any, str | None]] = []
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="octant-feed") as pool:
        futures = [pool.submit(fetcher, item) for item in items]
        for item, future in zip(items, futures):
            try:
                outcomes.append((item, future.result(), None))
            except Exception as exc:  # One bad symbol never sinks the scan.
                outcomes.append((item, None, _error_text(exc)))
    return outcomes


def _pct_changes(closes: list[float], current: float | None = None) -> dict[str, float]:
    """Percent change over 1, 12, 72 and 288 five-minute bars."""
    if not closes:
        return {tf: 0.0 for tf in BAR_LOOKBACK}
    last = closes[-1] if current is None else current
    changes: dict[str, float] = {}
    for tf, lookback in BAR_LOOKBACK.items():
        ref = closes[max(0, len(closes) - 1 - lookback)]
        changes[tf] = ((last / ref) - 1.0) * 100.0 if ref > 0 and last > 0 else 0.0
    return changes


def _parse_binance_bars(payload: Any) -> list[dict[str, float]]:
    if not isinstance(payload, list):
        raise ProviderError("unexpected Binance kline payload", code="invalid_payload")
    bars: list[dict[str, float]] = []
    for row in payload:
        if not isinstance(row, (list, tuple)) or len(row) < 11:
            continue
        opened = _num(row[0], 0.0) / 1000.0
        close = _num(row[4], 0.0)
        if opened <= 0 or close <= 0:
            continue
        high = _num(row[2], 0.0)
        low = _num(row[3], 0.0)
        qv = max(0.0, _num(row[7], 0.0))
        tbq = max(0.0, _num(row[10], 0.0))
        bars.append(
            {
                "t": opened,
                "open": _num(row[1], close),
                "high": high if high > 0 else close,
                "low": low if low > 0 else close,
                "close": close,
                "qv": qv,
                "tbq": min(tbq, qv),
            }
        )
    bars.sort(key=lambda bar: bar["t"])
    return bars


def _compact_ohlc(bars: list[dict[str, float]], limit: int | None = None) -> list[list[float]]:
    """Compact ``[t, open, high, low, close]`` rows for the dashboard candlestick view."""
    tail = bars[-limit:] if limit else bars
    rows: list[list[float]] = []
    for bar in tail:
        opened = _num(bar.get("t"), 0.0)
        op = _num(bar.get("open"), 0.0)
        close = _num(bar.get("close"), 0.0)
        if opened <= 0 or op <= 0 or close <= 0:
            continue
        high = max(_num(bar.get("high"), 0.0), op, close)
        low = _num(bar.get("low"), 0.0)
        low = min(low, op, close) if low > 0 else min(op, close)
        rows.append([opened, op, high, low, close])
    return rows


def _parse_binance_quote(spec: dict[str, Any], payload: Any, fetched_at: float) -> dict[str, Any]:
    """Turn a Binance 5m kline series into the desk's shared quote shape.

    Volume is real quote-asset volume. ``txns`` holds US-dollar taker-buy and
    taker-sell volume per timeframe, so Flow's buy/sell imbalance maths runs on
    genuine order-flow data. ``liquidity_usd`` is not applicable on a spot
    order book and is reported as 0.
    """
    bars = _parse_binance_bars(payload)
    if len(bars) < 8:
        raise ProviderError("not enough 5m klines returned", code="invalid_payload")
    price = bars[-1]["close"]
    closes = [bar["close"] for bar in bars]
    volumes: dict[str, float] = {}
    txns: dict[str, dict[str, int]] = {}
    for tf, lookback in BAR_LOOKBACK.items():
        window = bars[-lookback:]
        qv = sum(bar["qv"] for bar in window)
        tbq = sum(bar["tbq"] for bar in window)
        if tf in ("h1", "h6", "h24"):
            volumes[tf] = qv
        txns[tf] = {"buys": int(round(tbq)), "sells": int(round(max(0.0, qv - tbq)))}
    day = bars[-BAR_LOOKBACK["h24"]:]
    high24 = max(bar["high"] for bar in day)
    lows = [bar["low"] for bar in day if bar["low"] > 0]
    low24 = min(lows) if lows else price
    range24 = ((high24 - low24) / low24 * 100.0) if low24 > 0 else 0.0
    last_open = bars[-1]["t"]
    bar_end = last_open + 300.0
    live = (fetched_at - bar_end) <= config.FOREX_FRESH_BAR_SEC
    updated_at = fetched_at if live else bar_end
    symbol = str(spec["symbol"])
    pair = str(spec["pair"])
    return {
        "id": f"crypto:{spec['key']}",
        "asset_class": "crypto",
        "chain": "crypto",
        "token_address": str(spec["key"]),
        "pool_address": pair,
        "symbol": symbol,
        "name": str(spec.get("name") or symbol),
        "base_symbol": symbol,
        "quote_symbol": str(spec.get("quote") or "USDT"),
        "dex": "binance_spot",
        "dex_name": "Binance Spot",
        "venue": "binance_spot",
        "venue_name": "Binance Spot",
        "pair_url": f"https://www.binance.com/en/trade/{urllib.parse.quote(pair)}?type=spot",
        "image_url": f"https://bin.bnbstatic.com/static/assets/logos/{urllib.parse.quote(symbol)}.png",
        "price": price,
        "liquidity_usd": 0.0,
        "fdv_usd": None,
        "market_cap_usd": None,
        "volume_usd": volumes,
        "changes": _pct_changes(closes),
        "txns": txns,
        "created_at": None,
        "updated_at": updated_at,
        "source": "binance",
        "trending_rank": None,
        "market_open": True,
        "market_status": "open",
        "range_24h_pct": round(range24, 4),
        "high_24h": high24,
        "low_24h": low24,
        "bars_24h": len(day),
        "bars": _compact_ohlc(bars, config.CHART_BARS_MAX),
        "usd_leg": True,
    }


def _asset_reject(quote: dict[str, Any], reason: str, code: str, metrics: dict[str, Any]) -> dict[str, Any]:
    return {
        "token_id": quote.get("id"),
        "chain": quote.get("chain"),
        "asset_class": quote.get("asset_class"),
        "symbol": quote.get("symbol") or "?",
        "name": quote.get("name") or quote.get("symbol") or "?",
        "pool_address": quote.get("pool_address") or "",
        "token_address": quote.get("token_address") or "",
        "reason": reason,
        "code": code,
        "metrics": metrics,
    }


def _spec_for_token(token: dict[str, Any], known: dict[str, dict[str, Any]], asset_class: str) -> dict[str, Any]:
    """Resolve a watchlist token to its universe spec, tolerating older checkpoints."""
    key = str(token.get("token_address") or token.get("symbol") or "")
    spec = known.get(key)
    if spec is not None:
        return spec
    symbol = str(token.get("symbol") or key or "?")
    if asset_class == "forex":
        return {
            "key": key or symbol,
            "symbol": symbol,
            "name": str(token.get("name") or symbol),
            "yahoo": str(token.get("pool_address") or f"{key}=X"),
            "base": str(token.get("base_symbol") or ""),
            "quote": str(token.get("quote_symbol") or "USD"),
        }
    return {
        "key": key or symbol,
        "symbol": symbol,
        "name": str(token.get("name") or symbol),
        "pair": str(token.get("pool_address") or f"{key}USDT"),
        "quote": str(token.get("quote_symbol") or "USDT"),
    }


class CryptoMajorProvider:
    """Read-only crypto-major feed: Binance spot 5m klines for a fixed universe."""

    name = "binance"
    group = "crypto"

    def __init__(self, universe: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None):
        source = config.CRYPTO_UNIVERSE if universe is None else universe
        self.universe = [dict(spec) for spec in source]

    @staticmethod
    def kline_url(host: str, spec: dict[str, Any]) -> str:
        query = urllib.parse.urlencode(
            {
                "symbol": spec["pair"],
                "interval": config.CRYPTO_KLINES_INTERVAL,
                "limit": config.CRYPTO_KLINES_LIMIT,
            }
        )
        return f"{host}/api/v3/klines?{query}"

    def _fetch(self, spec: dict[str, Any], fetched_at: float) -> dict[str, Any]:
        last_error: ProviderError | None = None
        for host in BINANCE_HOSTS:
            try:
                payload = _http_get_json(self.kline_url(host, spec))
            except ProviderError as exc:
                last_error = exc
                continue
            return _parse_binance_quote(spec, payload, fetched_at)
        raise last_error or ProviderError("Binance request failed", code="network")

    def discover(self) -> dict[str, Any]:
        fetched_at = time.time()
        result: dict[str, Any] = {"fetched_at": fetched_at, "by_chain": {}, "errors": {}}
        outcomes = _fetch_all(self.universe, lambda spec: self._fetch(spec, fetched_at))
        passing: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        failures: list[str] = []
        for spec, quote, error in outcomes:
            if error is not None or quote is None:
                failures.append(f"{spec['symbol']}: {error or 'no data'}")
                continue
            vol24 = quote["volume_usd"]["h24"]
            if quote["price"] <= 0:
                rejected.append(_asset_reject(quote, "no valid USD price", "invalid_price", {"volume_24h_usd": vol24}))
            elif vol24 < config.MIN_CRYPTO_VOLUME_24H_USD:
                rejected.append(
                    _asset_reject(
                        quote,
                        f"24h volume ${vol24:,.0f} is below the ${config.MIN_CRYPTO_VOLUME_24H_USD:,.0f} floor",
                        "volume",
                        {"volume_24h_usd": vol24, "bars_24h": quote.get("bars_24h")},
                    )
                )
            else:
                passing.append(quote)

        if passing:
            passing.sort(key=lambda item: item["volume_usd"]["h24"], reverse=True)
            admitted = passing[: config.WATCHLIST_PER_CLASS]
            for rank, quote in enumerate(admitted, start=1):
                quote["trending_rank"] = rank
            for index in range(config.WATCHLIST_PER_CLASS, len(passing)):
                quote = passing[index]
                rejected.append(
                    _asset_reject(
                        quote,
                        f"ranked #{index + 1} among qualifying crypto majors; only the top "
                        f"{config.WATCHLIST_PER_CLASS} per asset class make the watchlist",
                        "rank_cutoff",
                        {"volume_24h_usd": quote["volume_usd"]["h24"]},
                    )
                )
            result["by_chain"]["crypto"] = {
                "pools": admitted,
                "rejected": rejected,
                "raw_count": len(self.universe),
                "passing_count": len(passing),
            }
        elif rejected:
            result["by_chain"]["crypto"] = {
                "pools": [],
                "rejected": rejected,
                "raw_count": len(self.universe),
                "passing_count": 0,
            }
        if failures:
            result["errors"]["crypto"] = "; ".join(failures)[:300]
        return result

    def refresh(self, tokens: list[dict[str, Any]]) -> dict[str, Any]:
        fetched_at = time.time()
        quotes: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        errors: dict[str, str] = {}
        known = {str(spec["key"]): spec for spec in self.universe}
        specs: list[dict[str, Any]] = []
        ids_by_key: dict[str, list[str]] = {}
        token_by_id: dict[str, dict[str, Any]] = {}
        for token in tokens:
            spec = _spec_for_token(token, known, "crypto")
            if spec["key"] not in ids_by_key:
                specs.append(spec)
                ids_by_key[spec["key"]] = []
            ids_by_key[spec["key"]].append(str(token["id"]))
            token_by_id[str(token["id"])] = token

        failures: list[str] = []
        for spec, quote, error in _fetch_all(specs, lambda item: self._fetch(item, fetched_at)):
            ids = ids_by_key.get(spec["key"]) or []
            if error is not None or quote is None:
                failures.append(f"{spec['symbol']}: {error or 'no data'}")
                continue
            if quote["price"] <= 0:
                missing.extend(ids)
                continue
            for token_id in ids:
                item = dict(quote)
                item["id"] = token_id
                rank = (token_by_id.get(token_id) or {}).get("trending_rank")
                if rank is not None:
                    item["trending_rank"] = rank
                quotes[token_id] = item
        if failures:
            errors["crypto"] = "; ".join(failures)[:300]
        return {"fetched_at": fetched_at, "quotes": quotes, "missing": missing, "errors": errors}


# ---------------------------------------------------------------------------
# Forex majors — Yahoo Finance 5m intraday chart
# ---------------------------------------------------------------------------

def _parse_yahoo_chart(payload: Any) -> tuple[list[dict[str, float]], dict[str, Any]]:
    """Extract OHLC bars and meta from a Yahoo Finance chart response."""
    if not isinstance(payload, dict) or not isinstance(payload.get("chart"), dict):
        raise ProviderError("unexpected Yahoo Finance payload", code="invalid_payload")
    chart = payload["chart"]
    error = chart.get("error")
    if error:
        detail = error.get("description") if isinstance(error, dict) else str(error)
        raise ProviderError(f"Yahoo Finance: {detail or 'chart error'}", code="http")
    results = chart.get("result")
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        raise ProviderError("Yahoo Finance returned no chart result", code="invalid_payload")
    result = results[0]
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    timestamps = result.get("timestamp") if isinstance(result.get("timestamp"), list) else []
    indicators = result.get("indicators") if isinstance(result.get("indicators"), dict) else {}
    quote_list = indicators.get("quote") if isinstance(indicators.get("quote"), list) else []
    quote = quote_list[0] if quote_list and isinstance(quote_list[0], dict) else {}
    opens = quote.get("open") if isinstance(quote.get("open"), list) else []
    highs = quote.get("high") if isinstance(quote.get("high"), list) else []
    lows = quote.get("low") if isinstance(quote.get("low"), list) else []
    closes = quote.get("close") if isinstance(quote.get("close"), list) else []
    bars: list[dict[str, float]] = []
    for index, stamp in enumerate(timestamps):
        ts = _num(stamp, 0.0)
        close = _num(closes[index], 0.0) if index < len(closes) else 0.0
        if ts <= 0 or close <= 0:
            continue  # Yahoo pads missing intervals with nulls; skip them.
        op = _num(opens[index], 0.0) if index < len(opens) else 0.0
        hi = _num(highs[index], 0.0) if index < len(highs) else 0.0
        lo = _num(lows[index], 0.0) if index < len(lows) else 0.0
        bars.append(
            {
                "t": ts,
                "open": op if op > 0 else close,
                "high": hi if hi > 0 else close,
                "low": lo if lo > 0 else close,
                "close": close,
            }
        )
    bars.sort(key=lambda bar: bar["t"])
    return bars, meta


def _fx_week_expected_open(epoch: float) -> bool:
    """Spot FX weekly session: Sunday 21:00 UTC through Friday 22:00 UTC."""
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    open_day, open_hour = config.FX_WEEK_OPEN_UTC
    close_day, close_hour = config.FX_WEEK_CLOSE_UTC
    weekday = dt.weekday()  # Monday=0 .. Sunday=6
    if weekday == close_day:
        return dt.hour < close_hour
    if weekday == open_day:
        return dt.hour >= open_hour
    if close_day < open_day:
        return not (close_day < weekday < open_day)
    return not (weekday > close_day or weekday < open_day)


def _fx_expected_bars_completed(now: float, hours: float = 24.0) -> int:
    """Count 5m buckets the weekly FX session could have completed in the trailing window."""
    start = now - hours * 3600.0
    cursor = math.floor(start / 300.0) * 300.0
    count = 0
    while cursor + 300.0 <= now:
        if cursor >= start and _fx_week_expected_open(cursor + 150.0):
            count += 1
        cursor += 300.0
    return count


def _parse_yahoo_quote(spec: dict[str, Any], payload: Any, fetched_at: float) -> dict[str, Any]:
    """Turn a Yahoo Finance 5m FX chart into the desk's shared quote shape.

    Spot FX has no consolidated volume, so ``volume_usd`` stays zero and ``txns``
    holds the count of up vs down 5m bars per timeframe (a tape-breadth proxy).
    ``market_open`` is False only when the weekly session is closed and the feed
    shows no recent bar; closed pairs keep their last close with no fake updates.
    """
    bars, meta = _parse_yahoo_chart(payload)
    if len(bars) < 12:
        raise ProviderError("not enough intraday bars returned", code="invalid_payload")
    closes = [bar["close"] for bar in bars]
    meta_price = _num(meta.get("regularMarketPrice"), 0.0)
    price = meta_price if meta_price > 0 else closes[-1]
    if price <= 0:
        raise ProviderError("no valid price in FX chart", code="invalid_payload")
    txns: dict[str, dict[str, int]] = {}
    for tf, lookback in BAR_LOOKBACK.items():
        window = bars[-lookback:]
        txns[tf] = {
            "buys": sum(1 for bar in window if bar["close"] > bar["open"]),
            "sells": sum(1 for bar in window if bar["close"] < bar["open"]),
        }
    window_start = fetched_at - 86400.0
    day = [bar for bar in bars if bar["t"] >= window_start][-BAR_LOOKBACK["h24"]:]
    if day:
        expected_bars = _fx_expected_bars_completed(fetched_at)
        coverage = min(1.0, len(day) / expected_bars) if expected_bars > 0 else 1.0
    else:
        # Weekend / holiday: no bars in the trailing 24h. Report the last live
        # session's 24h window so the pair still has a range while it is closed.
        last_ts = bars[-1]["t"]
        day = [bar for bar in bars if bar["t"] >= last_ts - 86400.0][-BAR_LOOKBACK["h24"]:]
        expected_bars = 0
        coverage = 1.0
    high24 = max(bar["high"] for bar in day)
    lows = [bar["low"] for bar in day if bar["low"] > 0]
    low24 = min(lows) if lows else price
    range24 = ((high24 - low24) / low24 * 100.0) if low24 > 0 else 0.0
    last_bar_ts = bars[-1]["t"]
    market_ts = max(_num(meta.get("regularMarketTime"), 0.0), last_bar_ts + 300.0)
    live = (fetched_at - market_ts) <= config.FOREX_FRESH_BAR_SEC
    expected_open = _fx_week_expected_open(fetched_at)
    market_open = bool(live or expected_open)
    updated_at = fetched_at if live else market_ts
    base = str(spec.get("base") or "").upper()
    quote = str(spec.get("quote") or "").upper()
    return {
        "id": f"forex:{spec['key']}",
        "asset_class": "forex",
        "chain": "forex",
        "token_address": str(spec["key"]),
        "pool_address": str(spec["yahoo"]),
        "symbol": str(spec["symbol"]),
        "name": str(spec.get("name") or spec["symbol"]),
        "base_symbol": base,
        "quote_symbol": quote or "USD",
        "dex": "interbank",
        "dex_name": "Interbank FX",
        "venue": "interbank",
        "venue_name": "Interbank FX",
        "pair_url": f"https://finance.yahoo.com/quote/{urllib.parse.quote(str(spec['yahoo']), safe='=^')}/",
        "image_url": "",
        "price": price,
        "liquidity_usd": 0.0,
        "fdv_usd": None,
        "market_cap_usd": None,
        "volume_usd": {"h1": 0.0, "h6": 0.0, "h24": 0.0},
        "changes": _pct_changes(closes, price),
        "txns": txns,
        "created_at": None,
        "updated_at": updated_at,
        "source": "yahoo",
        "trending_rank": None,
        "market_open": market_open,
        "market_status": "open" if market_open else "closed",
        "range_24h_pct": round(range24, 4),
        "high_24h": high24,
        "low_24h": low24,
        "bars_24h": len(day),
        "bars_expected_24h": expected_bars,
        "bar_coverage": round(coverage, 4),
        "bars": _compact_ohlc(bars, config.CHART_BARS_MAX),
        "usd_leg": "USD" in (base, quote),
    }


class ForexProvider:
    """Read-only FX-major feed: Yahoo Finance 5m intraday charts."""

    name = "yahoo"
    group = "forex"

    def __init__(self, universe: tuple[dict[str, Any], ...] | list[dict[str, Any]] | None = None):
        source = config.FOREX_UNIVERSE if universe is None else universe
        self.universe = [dict(spec) for spec in source]

    @staticmethod
    def chart_url(host: str, spec: dict[str, Any]) -> str:
        query = urllib.parse.urlencode(
            {
                "interval": config.FOREX_BAR_INTERVAL,
                "range": config.FOREX_BAR_RANGE,
                "includePrePost": "false",
            }
        )
        symbol = urllib.parse.quote(str(spec["yahoo"]), safe="=^")
        return f"{host}/v8/finance/chart/{symbol}?{query}"

    def _fetch(self, spec: dict[str, Any], fetched_at: float) -> dict[str, Any]:
        last_error: ProviderError | None = None
        headers = {"User-Agent": YAHOO_USER_AGENT}
        for host in YAHOO_HOSTS:
            try:
                payload = _http_get_json(self.chart_url(host, spec), headers=headers)
            except ProviderError as exc:
                last_error = exc
                continue
            return _parse_yahoo_quote(spec, payload, fetched_at)
        raise last_error or ProviderError("Yahoo Finance request failed", code="network")

    def discover(self) -> dict[str, Any]:
        fetched_at = time.time()
        result: dict[str, Any] = {"fetched_at": fetched_at, "by_chain": {}, "errors": {}}
        outcomes = _fetch_all(self.universe, lambda spec: self._fetch(spec, fetched_at))
        passing: list[dict[str, Any]] = []
        rejected: list[dict[str, Any]] = []
        failures: list[str] = []
        for spec, quote, error in outcomes:
            if error is not None or quote is None:
                failures.append(f"{spec['symbol']}: {error or 'no data'}")
                continue
            rng = _num(quote.get("range_24h_pct"), 0.0)
            bars = int(_num(quote.get("bars_24h"), 0.0))
            expected = float(_num(quote.get("bars_expected_24h"), 0.0))
            coverage = _num(quote.get("bar_coverage"), 1.0)
            metrics = {"range_24h_pct": rng, "bars_24h": bars, "bars_expected_24h": expected, "bar_coverage": coverage}
            if quote["price"] <= 0:
                rejected.append(_asset_reject(quote, "no valid price", "invalid_price", metrics))
            elif expected >= config.MIN_FOREX_COVERAGE_BARS and coverage < config.MIN_FOREX_COVERAGE:
                rejected.append(
                    _asset_reject(
                        quote,
                        f"incomplete intraday history: {bars} of ~{int(expected)} five-minute bars in the last 24h "
                        f"({coverage * 100:.0f}% coverage)",
                        "history",
                        metrics,
                    )
                )
            elif rng < config.MIN_FOREX_RANGE_24H_PCT:
                rejected.append(
                    _asset_reject(
                        quote,
                        f"24h range {rng:.2f}% is below the {config.MIN_FOREX_RANGE_24H_PCT:.2f}% floor (pegged or inactive)",
                        "volatility",
                        metrics,
                    )
                )
            else:
                passing.append(quote)

        if passing:
            passing.sort(key=lambda item: _num(item.get("range_24h_pct"), 0.0), reverse=True)
            admitted = passing[: config.WATCHLIST_PER_CLASS]
            for rank, quote in enumerate(admitted, start=1):
                quote["trending_rank"] = rank
            for index in range(config.WATCHLIST_PER_CLASS, len(passing)):
                quote = passing[index]
                rejected.append(
                    _asset_reject(
                        quote,
                        f"ranked #{index + 1} among qualifying FX majors; only the top "
                        f"{config.WATCHLIST_PER_CLASS} per asset class make the watchlist",
                        "rank_cutoff",
                        {"range_24h_pct": quote.get("range_24h_pct"), "bars_24h": quote.get("bars_24h")},
                    )
                )
            result["by_chain"]["forex"] = {
                "pools": admitted,
                "rejected": rejected,
                "raw_count": len(self.universe),
                "passing_count": len(passing),
            }
        elif rejected:
            result["by_chain"]["forex"] = {
                "pools": [],
                "rejected": rejected,
                "raw_count": len(self.universe),
                "passing_count": 0,
            }
        if failures:
            result["errors"]["forex"] = "; ".join(failures)[:300]
        return result

    def refresh(self, tokens: list[dict[str, Any]]) -> dict[str, Any]:
        fetched_at = time.time()
        quotes: dict[str, dict[str, Any]] = {}
        missing: list[str] = []
        errors: dict[str, str] = {}
        known = {str(spec["key"]): spec for spec in self.universe}
        specs: list[dict[str, Any]] = []
        ids_by_key: dict[str, list[str]] = {}
        token_by_id: dict[str, dict[str, Any]] = {}
        for token in tokens:
            spec = _spec_for_token(token, known, "forex")
            if spec["key"] not in ids_by_key:
                specs.append(spec)
                ids_by_key[spec["key"]] = []
            ids_by_key[spec["key"]].append(str(token["id"]))
            token_by_id[str(token["id"])] = token

        failures: list[str] = []
        for spec, quote, error in _fetch_all(specs, lambda item: self._fetch(item, fetched_at)):
            ids = ids_by_key.get(spec["key"]) or []
            if error is not None or quote is None:
                failures.append(f"{spec['symbol']}: {error or 'no data'}")
                continue
            if quote["price"] <= 0:
                missing.extend(ids)
                continue
            for token_id in ids:
                item = dict(quote)
                item["id"] = token_id
                rank = (token_by_id.get(token_id) or {}).get("trending_rank")
                if rank is not None:
                    item["trending_rank"] = rank
                quotes[token_id] = item
        if failures:
            errors["forex"] = "; ".join(failures)[:300]
        return {"fetched_at": fetched_at, "quotes": quotes, "missing": missing, "errors": errors}


# ---------------------------------------------------------------------------
# Composite multi-asset provider
# ---------------------------------------------------------------------------

class OctantMarketProvider:
    """Read-only multi-asset provider: DEX pools + crypto majors + FX majors.

    The DEX adapter is untouched: crypto and FX each live in their own adapter
    and the composite only partitions tokens by asset class and merges results.
    """

    name = "geckoterminal+dexscreener+binance+yahoo"

    def __init__(self, dex: Any = None, crypto: Any = None, forex: Any = None):
        self.dex = dex or GeckoDexProvider()
        self.crypto = crypto or CryptoMajorProvider()
        self.forex = forex or ForexProvider()
        self.parts = (self.dex, self.crypto, self.forex)

    def discover(self) -> dict[str, Any]:
        fetched_at = time.time()
        result: dict[str, Any] = {"fetched_at": fetched_at, "by_chain": {}, "errors": {}}
        for part in self.parts:
            group = getattr(part, "group", None)
            try:
                sub = part.discover()
            except Exception as exc:  # A failed asset class never blocks the others.
                detail = _error_text(exc)
                for key in ([group] if group else list(config.DEX_CHAINS)):
                    result["errors"][str(key)] = detail
                continue
            if not isinstance(sub, dict):
                continue
            for key, value in (sub.get("by_chain") or {}).items():
                result["by_chain"][str(key)] = value
            for key, value in (sub.get("errors") or {}).items():
                result["errors"][str(key)] = str(value)
        return result

    def refresh(self, tokens: list[dict[str, Any]]) -> dict[str, Any]:
        fetched_at = time.time()
        result: dict[str, Any] = {"fetched_at": fetched_at, "quotes": {}, "missing": [], "errors": {}}
        buckets: dict[str, list[dict[str, Any]]] = {"dex": [], "crypto": [], "forex": []}
        for token in tokens:
            cls = str(
                token.get("asset_class")
                or config.ASSET_CLASS_BY_GROUP.get(str(token.get("chain") or ""), "dex")
            )
            buckets.get(cls, buckets["dex"]).append(token)
        for part, cls in ((self.dex, "dex"), (self.crypto, "crypto"), (self.forex, "forex")):
            group = buckets.get(cls) or []
            if not group:
                continue
            error_key = str(getattr(part, "group", None) or "dex")
            try:
                sub = part.refresh(group)
            except Exception as exc:
                result["errors"][error_key] = _error_text(exc)
                continue
            if not isinstance(sub, dict):
                result["errors"][error_key] = "unexpected refresh payload"
                continue
            for key, quote in (sub.get("quotes") or {}).items():
                result["quotes"][key] = quote
            result["missing"].extend(sub.get("missing") or [])
            for key, value in (sub.get("errors") or {}).items():
                result["errors"][str(key)] = str(value)
        return result


def quote_from_pool(pool: dict[str, Any], fetched_at: float) -> dict[str, Any]:
    """Use fresh GeckoTerminal discovery data as a mark when Dex refresh misses."""
    quote = {key: pool[key] for key in (
        "id", "chain", "token_address", "pool_address", "symbol", "name", "quote_symbol",
        "dex", "dex_name", "pair_url", "image_url", "price", "liquidity_usd", "fdv_usd",
        "market_cap_usd", "volume_usd", "changes", "txns", "created_at", "trending_rank",
    )}
    quote["updated_at"] = fetched_at
    quote["source"] = "geckoterminal"
    return quote
