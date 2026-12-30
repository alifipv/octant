"""The eight agents of the Octant desk.

Each agent is a small, deterministic analyst. Given the same market snapshot
and position state it always reaches the same opinion, which keeps the
simulation explainable, testable and auditable. Every opinion carries a
human-readable summary so the dashboard can show *why* a decision was made.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

from . import config

# Ordered desk roster. `icon` maps to an inline SVG symbol in the dashboard.
AGENTS: list[dict[str, Any]] = [
    {
        "id": "scout",
        "index": 1,
        "name": "Scout",
        "role": "Market scanner",
        "icon": "radar",
        "score_type": "quality",
        "score_label": "Feed quality",
        "tagline": "Keeps DEX, crypto and FX on the radar",
        "description": (
            "Watches GeckoTerminal trending pools on Solana and BSC, Binance 5m klines for eight major "
            "crypto pairs and Yahoo Finance 5m bars for eight FX majors. Screens out thin or inactive "
            "markets, admits the top eight per chain or asset class and timestamps every quote."
        ),
    },
    {
        "id": "chartist",
        "index": 2,
        "name": "Chartist",
        "role": "Technical momentum",
        "icon": "candles",
        "score_type": "directional",
        "score_label": "Momentum",
        "tagline": "Reads multi-timeframe price action",
        "description": (
            "Blends 5-minute, 1-hour, 6-hour and 24-hour price changes into a momentum score from "
            "−100 to +100. Moves are normalised per asset class (memecoin, crypto major, FX major) "
            "so the same score means the same thing everywhere. Needs a positive tape before capital "
            "can be proposed."
        ),
    },
    {
        "id": "flow",
        "index": 3,
        "name": "Flow",
        "role": "Order-flow detective",
        "icon": "waves",
        "score_type": "directional",
        "score_label": "Order flow",
        "tagline": "Counts which side is paying the spread",
        "description": (
            "Measures buyer versus seller pressure across timeframes: buys vs sells on DEX pools, "
            "taker-buy vs taker-sell quote volume on Binance spot, and up vs down 5m bars as a "
            "breadth proxy on FX. Also reads whether recent volume is expanding or fading relative "
            "to the 24-hour pace."
        ),
    },
    {
        "id": "sentinel",
        "index": 4,
        "name": "Sentinel",
        "role": "Liquidity & market-structure risk",
        "icon": "shield",
        "score_type": "quality",
        "score_label": "Market quality",
        "tagline": "Can veto any setup",
        "description": (
            "Vets pool depth, liquidity-to-FDV, turnover, pool age and quote asset on DEX tokens; "
            "venue, volume tier, 24h range and bar coverage on crypto majors; venue, session, USD leg, "
            "range regime and bar coverage on FX majors. A veto blocks new capital regardless of how "
            "strong the momentum looks."
        ),
    },
    {
        "id": "advocate",
        "index": 5,
        "name": "Advocate",
        "role": "Bull researcher",
        "icon": "trendUp",
        "score_type": "directional",
        "score_label": "Long thesis",
        "tagline": "Makes the strongest evidence-based case to buy",
        "description": (
            "Synthesises momentum, order flow and market quality into the strongest honest bull case. "
            "A negative score means there is no case worth making."
        ),
    },
    {
        "id": "skeptic",
        "index": 6,
        "name": "Skeptic",
        "role": "Bear researcher",
        "icon": "alert",
        "score_type": "risk",
        "score_label": "Bear risk",
        "tagline": "Stress-tests every thesis",
        "description": (
            "Hunts for overextension, fading flow, thin depth or liquidity, reversal patterns and structure risk. "
            "Overextension levels are scaled per asset class; crypto volume, bar coverage and FX session/range "
            "regimes are checked. Outputs a bear-risk score from 0 to 100; 58+ blocks new entries."
        ),
    },
    {
        "id": "allocator",
        "index": 7,
        "name": "Allocator",
        "role": "Portfolio manager",
        "icon": "layers",
        "score_type": "directional",
        "score_label": "Conviction",
        "tagline": "Turns research into proposals",
        "description": (
            "Weighs the four research inputs into a conviction score, proposes entries above the "
            "+30 bar, ranks competing setups and recommends holding or exiting open positions."
        ),
    },
    {
        "id": "guardian",
        "index": 8,
        "name": "Guardian",
        "role": "Risk officer & auditor",
        "icon": "lock",
        "score_type": "compliance",
        "score_label": "Risk gate",
        "tagline": "Every order needs its approval",
        "description": (
            "Enforces the three-position cap, the 50%-of-available-cash sizing rule, the stop-loss "
            "chosen for the current session, cooldowns, fee accounting and paper-only mode. Logs every "
            "approval and block."
        ),
    },
]

AGENT_BY_ID = {agent["id"]: agent for agent in AGENTS}


# ---------------------------------------------------------------------------
# Small formatting helpers (kept dependency-free and deterministic)
# ---------------------------------------------------------------------------

def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def _clip(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _signed_pct(value: float, digits: int = 1) -> str:
    return f"{value:+.{digits}f}%".replace("-", "−")


def _stop_pct_text(value: float) -> str:
    rounded = round(float(value), 2)
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def _position_stop_pct(position: dict[str, Any]) -> float:
    """Entry-time stop-loss percentage for a position (falls back to deriving it from prices)."""
    raw = position.get("stop_loss_pct")
    if raw is not None and not isinstance(raw, bool):
        try:
            stored = float(raw)
        except (TypeError, ValueError):
            stored = 0.0
        if math.isfinite(stored) and stored > 0:
            return stored
    entry = _num(position.get("entry_price"))
    stop = _num(position.get("stop_price"))
    if entry > 0 and stop > 0:
        derived = (1.0 - stop / entry) * 100.0
        if math.isfinite(derived) and derived > 0:
            return derived
    return config.STOP_LOSS_PCT * 100.0


def _usd_compact(value: float) -> str:
    value = abs(value)
    if value >= 1_000_000_000:
        return f"${value / 1_000_000_000:.1f}B"
    if value >= 1_000_000:
        return f"${value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"${value / 1_000:.1f}k"
    return f"${value:,.0f}"


def _age_text(hours: float | None) -> str:
    if hours is None:
        return "age unknown"
    if hours < 1:
        return f"age {max(1, int(round(hours * 60)))}m"
    if hours < 48:
        return f"age {hours:.1f}h"
    return f"age {hours / 24:.1f}d"


def _share(buys: float, sells: float) -> float:
    total = buys + sells
    return buys / total if total > 0 else 0.5


def _imbalance(buys: float, sells: float) -> float:
    total = buys + sells
    return (buys - sells) / total if total > 0 else 0.0


def _txns(txns: dict[str, Any], tf: str) -> tuple[float, float]:
    entry = txns.get(tf) or {}
    return max(0.0, _num(entry.get("buys"))), max(0.0, _num(entry.get("sells")))


def _changes(token: dict[str, Any]) -> dict[str, float]:
    raw = token.get("changes") or {}
    return {tf: _num(raw.get(tf)) for tf in ("m5", "h1", "h6", "h24")}


def _volumes(token: dict[str, Any]) -> dict[str, float]:
    raw = token.get("volume_usd") or {}
    return {tf: max(0.0, _num(raw.get(tf))) for tf in ("h1", "h6", "h24")}


# ---------------------------------------------------------------------------
# Asset-class awareness
# ---------------------------------------------------------------------------
# One council serves three markets that move on very different scales. These
# helpers read the asset class from the token (defaulting to DEX for older
# checkpoints) and pick the wording and calibration for that class.

def _asset_class(token: dict[str, Any]) -> str:
    raw = str(token.get("asset_class") or "").lower()
    if raw in config.MOMENTUM_SCALES:
        return raw
    return str(config.ASSET_CLASS_BY_GROUP.get(str(token.get("chain") or ""), "dex"))


def _scales(token: dict[str, Any]) -> dict[str, float]:
    return config.MOMENTUM_SCALES[_asset_class(token)]


def _stretch(token: dict[str, Any]) -> dict[str, float]:
    return config.STRETCH_LEVELS[_asset_class(token)]


def _market_word(token: dict[str, Any]) -> str:
    """What to call the venue structure: a DEX pool, a crypto market or an FX pair."""
    return {"crypto": "market", "forex": "pair"}.get(_asset_class(token), "pool")


def _quality_word(token: dict[str, Any]) -> str:
    """What to call Sentinel's quality score in prose."""
    return {"crypto": "market", "forex": "FX"}.get(_asset_class(token), "pool")


def _is_closed(token: dict[str, Any]) -> bool:
    return token.get("market_open") is False


# ---------------------------------------------------------------------------
# Agent 01 — Scout
# ---------------------------------------------------------------------------

def scout_opinion(token: dict[str, Any], now: float) -> dict[str, Any]:
    age = max(0.0, now - _num(token.get("updated_at"), 0.0))
    fresh = age <= config.STALE_AFTER_SEC
    chain_label = config.CHAIN_LABELS.get(token.get("chain", ""), token.get("chain", "?"))
    cls = _asset_class(token)
    closed = _is_closed(token)
    quality = 100.0 if age <= 12 else _clip(100.0 - (age - 12) * 1.4, 20.0, 100.0)
    if not fresh:
        quality = min(quality, 35.0)
    quote = token.get("quote_symbol") or "USD"
    dex = token.get("dex_name") or token.get("dex") or "DEX"
    if cls == "dex":
        if fresh:
            summary = f"{chain_label} trending pool on {dex} · {quote} quote · mark updated {int(age)}s ago."
            stance, label, tone = "clear", "On feed", "pos"
        else:
            summary = f"Quote is {int(age)}s old on {chain_label} — beyond the {int(config.STALE_AFTER_SEC)}s freshness limit."
            stance, label, tone = "caution", "Stale", "warn"
    else:
        kind = "major crypto pair" if cls == "crypto" else "FX major"
        if closed:
            summary = (
                f"{chain_label} session is closed · {kind} on {dex} is marked at its last close. "
                "No entries or exits until the session reopens."
            )
            stance, label, tone = "closed", "Market closed", "neutral"
            quality = 50.0
        elif fresh:
            summary = f"{chain_label} {kind} on {dex} · {quote} quote · mark updated {int(age)}s ago."
            stance, label, tone = "clear", "On feed", "pos"
        else:
            summary = f"Quote is {int(age)}s old on {chain_label} {kind} — beyond the {int(config.STALE_AFTER_SEC)}s freshness limit."
            stance, label, tone = "caution", "Stale", "warn"
    return {
        "agent": "scout",
        "stance": stance,
        "label": label,
        "tone": tone,
        "score": round(quality, 1),
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# Agent 02 — Chartist
# ---------------------------------------------------------------------------

def chartist_opinion(token: dict[str, Any]) -> dict[str, Any]:
    c = _changes(token)
    # Full-scale moves per asset class: 15/30/60% for memecoins (the original
    # calibration), 1/3/7% for crypto majors and 0.22/0.60/1.30% for FX majors.
    scale = _scales(token)
    r5 = _clip(c["m5"], -scale["m5"], scale["m5"]) / scale["m5"] * 100.0
    r1 = _clip(c["h1"], -scale["h1"], scale["h1"]) / scale["h1"] * 100.0
    r6 = _clip(c["h6"], -scale["h6"], scale["h6"]) / scale["h6"] * 100.0
    # Log-compress the 24h number so a +3,000% meme candle does not swamp the tape.
    r24 = math.copysign(math.log1p(abs(c["h24"]) / scale["h24_log"]) * 20.0, c["h24"])
    score = 0.30 * r5 + 0.32 * r1 + 0.24 * r6 + 0.14 * _clip(r24, -100.0, 100.0)
    score = _clip(score, -100.0, 100.0)

    if score >= 15:
        stance, label, tone = "bullish", "Bullish", "pos"
    elif score <= -15:
        stance, label, tone = "bearish", "Bearish", "neg"
    else:
        stance, label, tone = "neutral", "Neutral", "neutral"

    aligned_up = c["m5"] > 0 and c["h1"] > 0 and c["h6"] > 0
    aligned_down = c["m5"] < 0 and c["h1"] < 0 and c["h6"] < 0
    if aligned_up:
        read = "Trend is aligned upward across 5m, 1h and 6h."
    elif aligned_down:
        read = "Sellers control all three shorter horizons."
    elif c["h1"] > 0 > c["h6"]:
        read = "Short-term bounce inside a weaker 6h trend."
    elif c["h1"] < 0 < c["h6"]:
        read = "Pullback inside a still-positive 6h trend."
    else:
        read = "No clean multi-timeframe trend."

    summary = (
        f"5m {_signed_pct(c['m5'])} · 1h {_signed_pct(c['h1'])} · "
        f"6h {_signed_pct(c['h6'])} · 24h {_signed_pct(c['h24'])}. {read}"
    )
    return {
        "agent": "chartist",
        "stance": stance,
        "label": label,
        "tone": tone,
        "score": round(score, 1),
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# Agent 03 — Flow
# ---------------------------------------------------------------------------

def flow_opinion(token: dict[str, Any]) -> dict[str, Any]:
    txns = token.get("txns") or {}
    vols = _volumes(token)
    weights = {"m5": 0.10, "h1": 0.35, "h6": 0.30, "h24": 0.25}
    weighted = 0.0
    weight_sum = 0.0
    for tf, weight in weights.items():
        buys, sells = _txns(txns, tf)
        if buys + sells > 0:
            weighted += weight * _imbalance(buys, sells)
            weight_sum += weight
    pressure = (weighted / weight_sum * 100.0) if weight_sum > 0 else 0.0

    # Recent volume versus the 24h run-rate. A 1.0 ratio is "average pace".
    pace = 1.0
    if vols["h24"] > 0:
        pace = vols["h1"] / (vols["h24"] / 24.0)
    activity = _clip((pace - 1.0) * 20.0, -20.0, 20.0)

    # Damp very thin samples (a single trade should not read as 100% pressure).
    cls = _asset_class(token)
    h1_buys, h1_sells = _txns(txns, "h1")
    h1_count = h1_buys + h1_sells
    if cls == "crypto":
        # Binance taker volume is quoted in USDT millions; the sample is deep.
        sample_factor = 1.0
    elif cls == "forex":
        # Breadth comes from at most twelve 5m bars in the last hour, so damp it.
        sample_factor = _clip(math.sqrt(h1_count / 24.0), 0.45, 1.0)
    elif h1_count > 0:
        sample_factor = _clip(math.sqrt(h1_count / 25.0), 0.45, 1.0)
    else:
        sample_factor = 0.7
    score = _clip((pressure * 0.85 + activity * 0.55) * sample_factor, -100.0, 100.0)

    if score >= 8:
        stance, label, tone = "bullish", "Bullish", "pos"
    elif score <= -8:
        stance, label, tone = "bearish", "Bearish", "neg"
    else:
        stance, label, tone = "neutral", "Neutral", "neutral"

    # Pick the most informative timeframe for the buy-share headline.
    primary = "h24"
    for tf in ("h1", "h6", "h24"):
        b, s = _txns(txns, tf)
        if b + s > 0:
            primary = tf
            break
    pb, ps = _txns(txns, primary)
    share = _share(pb, ps) * 100.0

    pace_text = "no 24h volume to compare" if vols["h24"] <= 0 else f"1h volume at {pace:.2f}× its 24h pace"
    if cls == "crypto":
        # txns carries USDT taker-buy / taker-sell volume for crypto majors.
        summary = (
            f"{primary} taker-buy share {share:.0f}% ({_usd_compact(pb)} vs {_usd_compact(ps)}) · "
            f"{pace_text}."
        )
    elif cls == "forex":
        # txns carries up / down 5m bar counts for FX majors (breadth proxy).
        summary = (
            f"{primary} up-bar share {share:.0f}% ({int(pb)} up vs {int(ps)} down 5m bars) · "
            "breadth proxy; spot FX has no volume feed."
        )
    else:
        thin = " Thin 1h sample." if 0 < h1_count < 10 else ""
        summary = (
            f"{primary} buy share {share:.0f}% ({int(pb):,} buys vs {int(ps):,} sells) · "
            f"{pace_text}.{thin}"
        )
    return {
        "agent": "flow",
        "stance": stance,
        "label": label,
        "tone": tone,
        "score": round(score, 1),
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# Agent 04 — Sentinel
# ---------------------------------------------------------------------------

def _sentinel_crypto_model(token: dict[str, Any]) -> tuple[float, bool, str]:
    """Market-structure quality for a crypto major on a spot exchange."""
    price = _num(token.get("price"))
    vol24 = _volumes(token)["h24"]
    quote = (token.get("quote_symbol") or "").upper()
    venue = token.get("venue_name") or token.get("dex_name") or "Spot"
    venue_id = str(token.get("venue") or token.get("dex") or "").lower()
    rng = max(0.0, _num(token.get("range_24h_pct")))
    bars = int(_num(token.get("bars_24h")))
    score = 50.0

    if venue_id in ("binance_spot", "binance"):
        score += 8
    if quote in {"USDT", "USDC", "FDUSD", "BUSD", "USD"}:
        score += 6

    # 24h spot quote volume tiers.
    if vol24 >= 500_000_000:
        score += 22
    elif vol24 >= 150_000_000:
        score += 18
    elif vol24 >= 50_000_000:
        score += 13
    elif vol24 >= config.MIN_CRYPTO_VOLUME_24H_USD:
        score += 5
    else:
        score -= 30

    # 24h range regime: calm is fine, dead is not, chaotic is risky.
    if 0.6 <= rng <= 12.0:
        score += 8
    elif 0.3 <= rng < 0.6:
        score += 3
    elif 12.0 < rng <= 20.0:
        score += 2
    elif rng > 20.0:
        score -= 6
    else:
        score -= 6

    # Kline completeness: 288 five-minute bars make a full day.
    if bars >= 280:
        score += 6
    elif bars >= 240:
        score += 2
    elif bars < 200:
        score -= 8

    if price <= 0:
        score -= 30
    score = _clip(score, 0.0, 100.0)
    hard_fail = (
        price <= 0
        or vol24 < config.MIN_CRYPTO_VOLUME_24H_USD / 2.0
        or bars < 200
    )
    range_text = f"{rng:.2f}% 24h range" if rng > 0 else "24h range n/a"
    bars_text = f"{bars}/288 5m bars" if bars else "kline depth n/a"
    summary = (
        f"{venue} spot · {_usd_compact(vol24)} 24h volume · {range_text} · {bars_text} · "
        f"{quote or 'unknown'} quote."
    )
    if hard_fail:
        summary = (
            f"Veto: 24h volume {_usd_compact(vol24)} / kline depth {bars}/288 fails desk minimums. " + summary
        )
    return score, hard_fail, summary


def _sentinel_forex_model(token: dict[str, Any], now: float) -> tuple[float, bool, str]:
    """Market-structure quality for an FX major on interbank reference bars."""
    del now  # FX quality is fully described by the quote fields.
    price = _num(token.get("price"))
    venue = token.get("venue_name") or token.get("dex_name") or "Interbank FX"
    venue_id = str(token.get("venue") or token.get("dex") or "").lower()
    rng = max(0.0, _num(token.get("range_24h_pct")))
    bars = int(_num(token.get("bars_24h")))
    expected = max(0.0, _num(token.get("bars_expected_24h"), 0.0))
    coverage = _num(token.get("bar_coverage"), 1.0)
    base = str(token.get("base_symbol") or "").upper()
    quote = str(token.get("quote_symbol") or "").upper()
    usd_leg = bool(token.get("usd_leg")) or "USD" in {base, quote}
    market_open = token.get("market_open") is not False
    score = 50.0

    if venue_id == "interbank":
        score += 6
    if market_open:
        score += 6
    else:
        score -= 15
    if usd_leg:
        score += 6

    # 24h range regime: FX majors usually travel 0.25%-1.6% in a day.
    if 0.25 <= rng <= 1.6:
        score += 10
    elif config.MIN_FOREX_RANGE_24H_PCT <= rng < 0.25:
        score += 2
    elif 1.6 < rng <= 2.5:
        score += 2
    elif rng > 2.5:
        score -= 8
    else:
        score -= 20

    # Bar coverage against what the weekly session could have printed.
    if expected >= config.MIN_FOREX_COVERAGE_BARS:
        if coverage >= 0.9:
            score += 8
        elif coverage >= 0.75:
            score += 3
        elif coverage >= config.MIN_FOREX_COVERAGE:
            score -= 2
        else:
            score -= 12
    elif expected <= 0:
        # Weekend / holiday: the bars shown are the last live session's.
        score += 2

    if price <= 0:
        score -= 30
    elif price < 0.01 or price > 1000.0:
        score -= 20
    score = _clip(score, 0.0, 100.0)
    hard_fail = (
        price <= 0
        or price < 0.01
        or price > 1000.0
        or rng < config.MIN_FOREX_RANGE_24H_PCT
        or (expected >= config.MIN_FOREX_COVERAGE_BARS and coverage < config.SENTINEL_FOREX_COVERAGE)
    )
    if expected > 0:
        coverage_text = f"{bars} of ~{int(expected)} session bars in 24h ({coverage * 100:.0f}%)"
    else:
        coverage_text = f"{bars} 5m bars in the last live session"
    session_text = "open" if market_open else "closed"
    summary = (
        f"{venue} · {rng:.2f}% 24h range · {coverage_text} · {base or '?'}/{quote or '?'} · "
        f"session {session_text}."
    )
    if hard_fail:
        summary = "Veto: FX range or bar coverage fails desk minimums. " + summary
    return score, hard_fail, summary


def sentinel_opinion(token: dict[str, Any], now: float) -> dict[str, Any]:
    cls = _asset_class(token)
    if cls == "dex":
        return _sentinel_dex_opinion(token, now)
    if cls == "crypto":
        score, hard_fail, summary = _sentinel_crypto_model(token)
    else:
        score, hard_fail, summary = _sentinel_forex_model(token, now)
    if hard_fail or score < 42:
        stance, label, tone = "veto", "Veto", "neg"
    elif score < config.SENTINEL_ENTRY_MIN:
        stance, label, tone = "caution", "Caution", "warn"
    else:
        stance, label, tone = "clear", "Clear", "pos"
    return {
        "agent": "sentinel",
        "stance": stance,
        "label": label,
        "tone": tone,
        "score": round(score, 1),
        "summary": summary,
    }


def _sentinel_dex_opinion(token: dict[str, Any], now: float) -> dict[str, Any]:
    liq = max(0.0, _num(token.get("liquidity_usd")))
    fdv = _num(token.get("fdv_usd"))
    vols = _volumes(token)
    vol24 = vols["h24"]
    created = _num(token.get("created_at"), 0.0)
    age_hours = max(0.0, (now - created) / 3600.0) if created > 0 else None
    quote = (token.get("quote_symbol") or "").upper()
    price = _num(token.get("price"))

    score = 50.0

    # Pool depth.
    if liq >= 1_000_000:
        score += 22
    elif liq >= 250_000:
        score += 18
    elif liq >= 100_000:
        score += 13
    elif liq >= 50_000:
        score += 8
    elif liq >= config.MIN_LIQUIDITY_USD:
        score += 2
    else:
        score -= 38
    deep_text = _usd_compact(liq)

    # Liquidity relative to valuation.
    liq_ratio = (liq / fdv) if fdv > 0 else None
    if liq_ratio is not None:
        if 0.01 <= liq_ratio <= 0.55:
            score += 8
        elif 0.003 <= liq_ratio < 0.01:
            score += 2
        elif liq_ratio > 0.55:
            score += 4
        else:
            score -= 6

    # Turnover: volume relative to pool depth.
    turnover = (vol24 / liq) if liq > 0 else 0.0
    if 1.0 <= turnover <= 15.0:
        score += 10
    elif 0.3 <= turnover < 1.0:
        score += 4
    elif 15.0 < turnover <= 30.0:
        score += 2
    elif 30.0 < turnover <= 60.0:
        score -= 4
    elif turnover > 60.0:
        score -= 10
    else:
        score -= 4

    # Pool age.
    if age_hours is not None:
        if age_hours >= 72:
            score += 8
        elif age_hours >= 24:
            score += 5
        elif age_hours >= 6:
            score += 1
        elif age_hours >= 1:
            score -= 4
        else:
            score -= 12

    # Quote asset: stable-quoted pools avoid a second layer of volatility.
    if quote in {"USDC", "USDT", "FDUSD", "BUSD", "USDE"}:
        score += 4
    elif quote in {"SOL", "WSOL", "WBNB", "BNB", "ETH", "WETH"}:
        score += 2
    else:
        score += 0

    if price <= 0:
        score -= 30

    score = _clip(score, 0.0, 100.0)

    hard_fail = (
        price <= 0
        or liq < config.MIN_LIQUIDITY_USD
        or vol24 < config.MIN_VOLUME_24H_USD / 2.0
    )
    if hard_fail or score < 42:
        stance, label, tone = "veto", "Veto", "neg"
    elif score < config.SENTINEL_ENTRY_MIN:
        stance, label, tone = "caution", "Caution", "warn"
    else:
        stance, label, tone = "clear", "Clear", "pos"

    ratio_text = f"{liq_ratio * 100:.1f}% of FDV" if liq_ratio is not None else "FDV n/a"
    quote_text = quote or "unknown"
    summary = (
        f"{deep_text} pool depth · {ratio_text} · {turnover:.1f}× daily turnover · "
        f"{_age_text(age_hours)} · {quote_text} quote."
    )
    if hard_fail:
        summary = (
            f"Veto: depth {deep_text} / 24h volume {_usd_compact(vol24)} fails desk minimums. "
            + summary
        )
    return {
        "agent": "sentinel",
        "stance": stance,
        "label": label,
        "tone": tone,
        "score": round(score, 1),
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# Agent 05 — Advocate (bull researcher)
# ---------------------------------------------------------------------------

def advocate_opinion(
    token: dict[str, Any], chartist: dict[str, Any], flow: dict[str, Any], sentinel: dict[str, Any]
) -> dict[str, Any]:
    c = _changes(token)
    quality = _num(sentinel.get("score"))
    chart = _num(chartist.get("score"))
    flow_score = _num(flow.get("score"))

    base = 0.50 * chart + 0.35 * flow_score + 0.15 * ((quality - 55.0) * 1.7)
    if chart > 10 and flow_score > 5:
        base += 8.0
    elif chart < -10 and flow_score < -5:
        base -= 8.0
    if c["h6"] > 0 and c["h1"] > 0 and c["h24"] > 0:
        base += 3.0
    if c["h1"] > 0 and c["h6"] < 0:
        base -= 4.0
    if quality < 50:
        base -= 12.0
    score = _clip(base, -100.0, 100.0)

    if score >= 20:
        stance, label, tone = "bullish", "Bullish", "pos"
    elif score <= -10:
        stance, label, tone = "bearish", "Bearish", "neg"
    else:
        stance, label, tone = "neutral", "Neutral", "neutral"

    # The "notable move" bars scale with each asset class; DEX stays at 3%/3%.
    scale = _scales(token)
    h1_gate = 3.0 * scale["h1"] / config.MOMENTUM_SCALES["dex"]["h1"]
    h6_gate = 3.0 * scale["h6"] / config.MOMENTUM_SCALES["dex"]["h6"]
    quality_word = _quality_word(token)
    strengths: list[str] = []
    if c["h1"] > h1_gate:
        strengths.append(f"1h momentum {_signed_pct(c['h1'])}")
    if c["h6"] > h6_gate:
        strengths.append(f"6h trend {_signed_pct(c['h6'])}")
    if flow_score > 5:
        strengths.append(f"buy-side flow {flow_score:+.0f}")
    if quality >= 58:
        strengths.append(f"{quality_word} quality {quality:.0f}/100")
    weaknesses: list[str] = []
    if chart < 12:
        weaknesses.append(f"momentum only {chart:+.0f}")
    if flow_score < 3:
        weaknesses.append(f"flow only {flow_score:+.0f}")
    if c["h1"] > 0 > c["h6"]:
        weaknesses.append("the bounce is fighting a negative 6h trend")
    if quality < 58:
        weaknesses.append(f"{quality_word} quality {quality:.0f}/100 is short of the 58 bar")

    if score >= 20:
        summary = (
            "Long case: " + ", ".join(strengths[:3]) + "."
            if strengths
            else f"Long case is thin but positive at {score:+.0f}."
        )
    elif weaknesses:
        summary = "No clean long case: " + "; ".join(weaknesses[:2]) + "."
    else:
        summary = f"No compelling long case; bull inputs net to {score:+.0f}."

    return {
        "agent": "advocate",
        "stance": stance,
        "label": label,
        "tone": tone,
        "score": round(score, 1),
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# Agent 06 — Skeptic (bear researcher)
# ---------------------------------------------------------------------------

def skeptic_opinion(
    token: dict[str, Any],
    now: float,
    chartist: dict[str, Any],
    flow: dict[str, Any],
    sentinel: dict[str, Any],
) -> dict[str, Any]:
    c = _changes(token)
    txns = token.get("txns") or {}
    vols = _volumes(token)
    liq = max(0.0, _num(token.get("liquidity_usd")))
    fdv = _num(token.get("fdv_usd"))
    created = _num(token.get("created_at"), 0.0)
    age_hours = max(0.0, (now - created) / 3600.0) if created > 0 else None
    chart = _num(chartist.get("score"))
    flow_score = _num(flow.get("score"))
    quality = _num(sentinel.get("score"))

    risk = 25.0
    drivers: list[tuple[float, str]] = []

    def add(points: float, text: str | None = None) -> None:
        nonlocal risk
        risk += points
        if text and points > 0:
            drivers.append((points, text))

    cls = _asset_class(token)
    st = _stretch(token)

    # Overextension / reversal patterns (levels scale by asset class; the DEX
    # row reproduces the original memecoin levels exactly).
    if c["h1"] > st["spike_h1"] and c["h6"] < 0:
        add(15, f"1h spike {_signed_pct(c['h1'])} is fighting a {_signed_pct(c['h6'])} 6h trend")
    if c["h1"] > st["hot_h1"]:
        add(6, f"1h move {_signed_pct(c['h1'])} is overextended")
    if c["h24"] > st["parabolic_h24"]:
        add(8, f"parabolic 24h gain {_signed_pct(c['h24'])}")
    elif c["h24"] > st["extended_h24"]:
        add(4, f"extended 24h gain {_signed_pct(c['h24'])}")
    if c["h6"] < st["drawdown_h6"]:
        add(6, f"6h drawdown {_signed_pct(c['h6'])}")
    if c["h6"] > 0 and c["h1"] < st["rollover_h1"]:
        add(5, f"1h rollover {_signed_pct(c['h1'])} inside a positive 6h trend")

    # Negative momentum and flow.
    if chart < 0:
        add(min(18.0, -chart * 0.25), f"Chartist reads {chart:+.0f}")
    if flow_score < 0:
        add(min(14.0, -flow_score * 0.20), f"order flow reads {flow_score:+.0f}")
    buys24, sells24 = _txns(txns, "h24")
    if buys24 + sells24 > 0:
        sell_share = sells24 / (buys24 + sells24)
        if cls == "crypto":
            if sell_share > 0.55:
                add(6, f"taker sellers are {sell_share * 100:.0f}% of 24h quote volume")
            elif sell_share > 0.50:
                add(2, f"24h taker-sell share is {sell_share * 100:.0f}%")
        elif cls == "forex":
            if sell_share > 0.55:
                add(6, f"down bars are {sell_share * 100:.0f}% of the 24h sample")
            elif sell_share > 0.50:
                add(2, f"down-bar share is {sell_share * 100:.0f}%")
        elif sell_share > 0.55:
            add(6, f"sellers are {sell_share * 100:.0f}% of 24h trades")
        elif sell_share > 0.50:
            add(2, f"24h sell share is {sell_share * 100:.0f}%")

    # Structural risks.
    if cls == "dex":
        if liq < 50_000:
            add(10, f"only {_usd_compact(liq)} of pool depth")
        elif liq < 100_000:
            add(4, f"modest {_usd_compact(liq)} pool depth")
        elif liq >= 1_000_000:
            add(-6)
        elif liq >= 250_000:
            add(-4)
        if age_hours is not None:
            if age_hours < 6:
                add(12, f"pool is only {_age_text(age_hours).replace('age ', '')} old")
            elif age_hours < 24:
                add(7, f"pool is only {_age_text(age_hours).replace('age ', '')} old")
        turnover = vols["h24"] / liq if liq > 0 else 0.0
        if turnover > 30:
            add(6, f"{turnover:.0f}× daily turnover smacks of speculative churn")
        if fdv > 0 and liq / fdv < 0.006:
            add(5, f"liquidity is only {liq / fdv * 100:.2f}% of FDV")
        if quality < 58:
            add(6, f"Sentinel pool quality is {quality:.0f}/100")
        if vols["h24"] > 0 and vols["h1"] / (vols["h24"] / 24.0) < 0.55:
            add(4, "1h volume is fading versus the 24h pace")
    elif cls == "crypto":
        vol24 = vols["h24"]
        if vol24 < 50_000_000:
            add(8, f"only {_usd_compact(vol24)} of 24h spot volume")
        elif vol24 < 150_000_000:
            add(4, f"modest {_usd_compact(vol24)} of 24h spot volume")
        elif vol24 >= 1_000_000_000:
            add(-6)
        elif vol24 >= 400_000_000:
            add(-4)
        rng = _num(token.get("range_24h_pct"))
        if rng > 12.0:
            add(5, f"24h range {rng:.1f}% is disorderly")
        elif rng > 8.0:
            add(2, f"24h range {rng:.1f}% is stretched")
        bars = int(_num(token.get("bars_24h")))
        if bars < 260:
            add(6, f"only {bars} of 288 five-minute bars reported")
        if quality < 58:
            add(6, f"Sentinel market quality is {quality:.0f}/100")
        if vol24 > 0 and vols["h1"] / (vol24 / 24.0) < 0.55:
            add(4, "1h volume is fading versus the 24h pace")
    else:
        rng = _num(token.get("range_24h_pct"))
        if rng > 2.2:
            add(6, f"24h range {rng:.2f}% is disorderly for a major pair")
        elif rng > 1.6:
            add(3, f"24h range {rng:.2f}% is running hot")
        elif 0 < rng < 0.15:
            add(4, f"24h range {rng:.2f}% is unusually quiet")
        if token.get("market_open") is False:
            add(10, "the FX session is closed")
        else:
            bar_age = now - _num(token.get("updated_at"), now)
            if bar_age > 300:
                add(5, f"the latest FX bar is {int(bar_age / 60)}m old")
        expected = float(_num(token.get("bars_expected_24h"), 0.0))
        coverage = _num(token.get("bar_coverage"), 1.0)
        if expected >= config.MIN_FOREX_COVERAGE_BARS and coverage < 0.9:
            add(5 if coverage >= 0.75 else 8, f"only {coverage * 100:.0f}% of expected session bars reported")
        base_leg = str(token.get("base_symbol") or "").upper()
        quote_leg = str(token.get("quote_symbol") or "").upper()
        if not (bool(token.get("usd_leg")) or "USD" in {base_leg, quote_leg}):
            add(2, "cross pair without a USD leg")
        if quality < 58:
            add(6, f"Sentinel FX quality is {quality:.0f}/100")

    risk = _clip(risk, 0.0, 100.0)
    if risk >= 58:
        stance, label, tone = "high_risk", "High risk", "neg"
    elif risk >= 38:
        stance, label, tone = "caution", "Caution", "warn"
    else:
        stance, label, tone = "low_risk", "Low risk", "pos"

    drivers.sort(key=lambda item: item[0], reverse=True)
    if drivers:
        summary = "Bear case: " + "; ".join(text for _, text in drivers[:2]) + "."
    elif cls == "crypto":
        summary = "No material red flags beyond normal crypto-major volatility."
    elif cls == "forex":
        summary = "No material red flags; the pair is trading inside its normal session range."
    else:
        summary = "No material red flags beyond normal memecoin volatility."

    return {
        "agent": "skeptic",
        "stance": stance,
        "label": label,
        "tone": tone,
        "score": round(risk, 1),
        "summary": summary,
    }


# ---------------------------------------------------------------------------
# Agent 07 — Allocator (portfolio manager)
# ---------------------------------------------------------------------------

def compute_conviction(
    chartist: dict[str, Any],
    flow: dict[str, Any],
    advocate: dict[str, Any],
    skeptic: dict[str, Any],
) -> float:
    bear_directional = 100.0 - 2.0 * _num(skeptic.get("score"), 50.0)
    conviction = (
        0.38 * _num(chartist.get("score"))
        + 0.30 * _num(flow.get("score"))
        + 0.20 * _num(advocate.get("score"))
        + 0.12 * bear_directional
    )
    return round(_clip(conviction, -100.0, 100.0), 1)


def allocator_opinion(
    token: dict[str, Any],
    conviction: float,
    position: dict[str, Any] | None,
    chartist: dict[str, Any],
    flow: dict[str, Any],
    sentinel: dict[str, Any],
    skeptic: dict[str, Any],
) -> dict[str, Any]:
    chart = _num(chartist.get("score"))
    flow_score = _num(flow.get("score"))
    risk = _num(skeptic.get("score"), 50.0)
    sentinel_stance = sentinel.get("stance")

    if position is not None:
        stop_price = _num(position.get("stop_price"))
        if conviction <= config.EXIT_CONVICTION or (
            risk >= config.EXIT_RISK_PANIC and chart <= 5 and flow_score <= 0
        ):
            if conviction <= config.EXIT_CONVICTION:
                why = f"conviction {conviction:+.0f} is at or below the {config.EXIT_CONVICTION:+.0f} exit line"
            else:
                why = f"bear risk {risk:.0f} is above {config.EXIT_RISK_PANIC:.0f} while momentum and flow have faded"
            return {
                "agent": "allocator",
                "stance": "exit",
                "label": "Exit",
                "tone": "neg",
                "score": conviction,
                "summary": f"Thesis broken: {why}. Exit proposed.",
            }
        stop_text = _stop_pct_text(_position_stop_pct(position))
        return {
            "agent": "allocator",
            "stance": "hold",
            "label": "Hold",
            "tone": "pos" if conviction >= 0 else "neutral",
            "score": conviction,
            "summary": (
                f"Thesis intact: conviction {conviction:+.0f}, bear risk {risk:.0f}. "
                f"Hold with the {stop_text}% stop at ${stop_price:.6g}."
            ),
        }

    blockers: list[str] = []
    if conviction < config.ENTRY_THRESHOLD:
        blockers.append(f"conviction {conviction:+.0f} below the +{config.ENTRY_THRESHOLD:.0f} entry bar")
    if chart < config.ENTRY_CHARTIST_MIN:
        blockers.append(f"momentum {chart:+.0f} below +{config.ENTRY_CHARTIST_MIN:.0f}")
    if flow_score < config.ENTRY_FLOW_MIN:
        blockers.append(f"flow {flow_score:+.0f} is negative")
    if risk > config.ENTRY_RISK_MAX:
        blockers.append(f"bear risk {risk:.0f} above the {config.ENTRY_RISK_MAX:.0f} ceiling")
    if sentinel_stance != "clear":
        blockers.append(f"Sentinel is {str(sentinel.get('label', 'not clear')).lower()}")

    if sentinel_stance == "veto":
        return {
            "agent": "allocator",
            "stance": "reject",
            "label": "Reject",
            "tone": "neg",
            "score": conviction,
            "summary": f"No entry: Sentinel vetoes this {_market_word(token)} ({blockers[-1]}).",
        }

    if not blockers:
        return {
            "agent": "allocator",
            "stance": "enter",
            "label": "Entry",
            "tone": "pos",
            "score": conviction,
            "summary": (
                f"Setup qualified: conviction {conviction:+.0f} clears the +{config.ENTRY_THRESHOLD:.0f} bar "
                f"with momentum {chart:+.0f}, flow {flow_score:+.0f} and bear risk {risk:.0f}."
            ),
        }

    # A setup with real momentum or conviction that fails a gate is not merely
    # "watched": the desk actively declines it, and that rejection is logged.
    tempting = chart >= 15 or conviction >= config.ENTRY_THRESHOLD
    if tempting:
        return {
            "agent": "allocator",
            "stance": "reject",
            "label": "Decline",
            "tone": "neg",
            "score": conviction,
            "summary": "Declined: " + "; ".join(blockers[:2]) + ".",
        }
    return {
        "agent": "allocator",
        "stance": "watch",
        "label": "Watch",
        "tone": "warn" if (chart > 8 or conviction > 12) else "neutral",
        "score": conviction,
        "summary": "Watch only: " + "; ".join(blockers[:2]) + ".",
    }


# ---------------------------------------------------------------------------
# Agent 08 — Guardian (risk officer & auditor)
# ---------------------------------------------------------------------------

def guardian_standby_opinion(token: dict[str, Any], sentinel: dict[str, Any]) -> dict[str, Any]:
    if sentinel.get("stance") == "veto":
        return {
            "agent": "guardian",
            "stance": "blocked",
            "label": "Blocked",
            "tone": "neg",
            "score": 0.0,
            "summary": "Upstream Sentinel veto — no order reaches the risk gate.",
        }
    return {
        "agent": "guardian",
        "stance": "standby",
        "label": "Standby",
        "tone": "neutral",
        "score": 50.0,
        "summary": "No entry proposed this cycle. Constraints monitored; paper-only mode intact.",
    }


def guardian_position_opinion(position: dict[str, Any], token: dict[str, Any]) -> dict[str, Any]:
    stop_price = _num(position.get("stop_price"))
    mark = _num(token.get("price"), _num(position.get("mark_price")))
    entry = _num(position.get("entry_price"), 1.0)
    stop_text = _stop_pct_text(_position_stop_pct(position))
    distance = ((mark / stop_price) - 1.0) * 100.0 if stop_price > 0 else 0.0
    if mark <= stop_price:
        summary = (
            f"Stop-loss breached at ${stop_price:.6g} (−{stop_text}% from ${entry:.6g}); "
            f"exit is being processed at the observed mark."
        )
        stance, label, tone = "approved", "Stop hit", "neg"
    else:
        summary = (
            f"Stop active at ${stop_price:.6g} (−{stop_text}% from ${entry:.6g}); mark is {distance:+.1f}% above it. "
            f"Paper-only controls intact."
        )
        stance, label, tone = "approved", "Approved", "pos"
    return {
        "agent": "guardian",
        "stance": stance,
        "label": label,
        "tone": tone,
        "score": 100.0,
        "summary": summary,
    }


def guardian_approved_opinion(
    allocation: float,
    stop_loss_pct: float | None = None,
    stop_price: float | None = None,
) -> dict[str, Any]:
    pct = config.STOP_LOSS_PCT * 100.0 if stop_loss_pct is None else float(stop_loss_pct)
    stop_text = _stop_pct_text(pct)
    where = f" at ${float(stop_price):.6g}" if stop_price and stop_price > 0 else ""
    return {
        "agent": "guardian",
        "stance": "approved",
        "label": "Approved",
        "tone": "pos",
        "score": 100.0,
        "summary": (
            f"Cleared: paper-only, slot available, debit ${allocation:,.2f} ≤ 50% of available cash, "
            f"{config.FEE_RATE * 100:.2f}% fee reserved and {stop_text}% stop registered{where}."
        ),
    }


def guardian_blocked_opinion(reason: str, code: str = "blocked") -> dict[str, Any]:
    return {
        "agent": "guardian",
        "stance": "blocked",
        "label": "Blocked",
        "tone": "neg",
        "score": 0.0,
        "summary": f"{reason}",
        "code": code,
    }


# ---------------------------------------------------------------------------
# Complete per-token evaluation
# ---------------------------------------------------------------------------

def evaluate_token(
    token: dict[str, Any],
    position: dict[str, Any] | None,
    now: float,
) -> dict[str, Any]:
    """Run agents 01–07 for one token and return opinions + headline numbers."""
    scout = scout_opinion(token, now)
    chartist = chartist_opinion(token)
    flow = flow_opinion(token)
    sentinel = sentinel_opinion(token, now)
    advocate = advocate_opinion(token, chartist, flow, sentinel)
    skeptic = skeptic_opinion(token, now, chartist, flow, sentinel)
    conviction = compute_conviction(chartist, flow, advocate, skeptic)
    allocator = allocator_opinion(token, conviction, position, chartist, flow, sentinel, skeptic)
    guardian = (
        guardian_position_opinion(position, token)
        if position is not None
        else guardian_standby_opinion(token, sentinel)
    )
    opinions = {
        "scout": scout,
        "chartist": chartist,
        "flow": flow,
        "sentinel": sentinel,
        "advocate": advocate,
        "skeptic": skeptic,
        "allocator": allocator,
        "guardian": guardian,
    }
    return {
        "opinions": opinions,
        "asset_class": _asset_class(token),
        "conviction": conviction,
        "momentum": chartist["score"],
        "flow": flow["score"],
        "quality": sentinel["score"],
        "risk": skeptic["score"],
        "allocator_stance": allocator["stance"],
        "sentinel_stance": sentinel["stance"],
    }


def utc_iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
