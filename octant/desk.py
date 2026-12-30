"""The Octant trading desk: market loop, eight-agent council and paper ledger.

Only simulated accounting exists in this module. There is no wallet, no
signing key and no order-placement client. Every fill is an internal ledger
entry marked against the latest observed market price.

Three asset classes share the book: DEX memecoins (Solana, BSC), crypto majors
(Binance spot) and FX majors (Yahoo Finance interbank bars). DEX groups are
keyed by network; crypto and forex each use one watchlist group. FX pairs are
marked at their last close while the weekly FX session is closed and are not
entered, exited or stopped until it reopens.
"""

from __future__ import annotations

import copy
import math
import os
import sys
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from . import __version__, config
from .agents import (
    AGENTS,
    evaluate_token,
    guardian_approved_opinion,
    guardian_blocked_opinion,
    utc_iso,
)

EVENT_TYPES = ("decision", "rejected", "entry", "exit", "fee", "system")


class DeskError(RuntimeError):
    """An operator action could not be completed (maps to an HTTP error)."""

    def __init__(self, message: str, status: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.status = status
        self.code = code


# ---------------------------------------------------------------------------
# Formatting helpers for human-readable ledger messages
# ---------------------------------------------------------------------------

def _fmt_price(value: float) -> str:
    if value >= 1:
        text = f"{value:,.4f}".rstrip("0").rstrip(".")
        return f"${text}"
    if value >= 0.0001:
        text = f"{value:.8f}".rstrip("0")
        return f"${text}"
    return f"${value:.4e}"


def _fmt_usd(value: float) -> str:
    return f"−${abs(value):,.2f}" if value < 0 else f"${value:,.2f}"


def _fmt_signed_usd(value: float) -> str:
    sign = "+" if value >= 0 else "−"
    return f"{sign}${abs(value):,.2f}"


def _fmt_pct(value: float, digits: int = 1) -> str:
    return f"{value:+.{digits}f}%".replace("-", "−")


def _fmt_qty(value: float) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:,.2f}M"
    if value >= 10_000:
        return f"{value:,.0f}"
    if value >= 1:
        return f"{value:,.4f}".rstrip("0").rstrip(".")
    return f"{value:.6g}"


def _fmt_stop_pct(value: float) -> str:
    """Compact display for a stop-loss percentage (25, 12.5, ...)."""
    rounded = round(float(value), 2)
    if abs(rounded - round(rounded)) < 1e-9:
        return str(int(round(rounded)))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


def _default_stop_loss_pct() -> float:
    return round(config.STOP_LOSS_PCT * 100.0, 4)


def _validate_stop_loss_pct(value: Any) -> float:
    """Validate an operator-chosen stop-loss percentage (percent, not fraction)."""
    low = config.STOP_LOSS_MIN_PCT * 100.0
    high = config.STOP_LOSS_MAX_PCT * 100.0
    message = f"Stop-loss must be between {_fmt_stop_pct(low)}% and {_fmt_stop_pct(high)}% below entry."
    if isinstance(value, bool) or value is None:
        raise DeskError(message, status=400, code="invalid_stop_loss")
    try:
        pct = float(value)
    except (TypeError, ValueError):
        raise DeskError(message, status=400, code="invalid_stop_loss") from None
    if not math.isfinite(pct) or pct < low or pct > high:
        raise DeskError(message, status=400, code="invalid_stop_loss")
    return round(pct, 4)


def _safe_stop_loss_pct(value: Any) -> float:
    """Coerce a stored stop-loss percentage, falling back to the mandate default."""
    default = _default_stop_loss_pct()
    if isinstance(value, bool) or value is None:
        return default
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return default
    low = config.STOP_LOSS_MIN_PCT * 100.0
    high = config.STOP_LOSS_MAX_PCT * 100.0
    if not math.isfinite(pct) or pct < low or pct > high:
        return default
    return round(pct, 4)


def _position_stop_pct(pos: dict[str, Any], default_pct: float | None = None) -> float:
    """The entry-time stop-loss percentage stored on a position, or derived from its stop price."""
    fallback = _safe_stop_loss_pct(default_pct)
    raw = pos.get("stop_loss_pct")
    if raw is not None and not isinstance(raw, bool):
        try:
            stored = float(raw)
        except (TypeError, ValueError):
            stored = 0.0
        if math.isfinite(stored) and stored > 0:
            return round(stored, 4)
    entry = _num(pos.get("entry_price"))
    stop = _num(pos.get("stop_price"))
    if entry > 0 and stop > 0:
        derived = (1.0 - stop / entry) * 100.0
        if math.isfinite(derived) and derived > 0:
            return round(derived, 4)
    return fallback


def _provider_error_text(exc: BaseException) -> str:
    text = str(exc).strip() or type(exc).__name__
    return text[:240]


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None:
            return default
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _copy_volume(raw: Any) -> dict[str, float]:
    raw = raw if isinstance(raw, dict) else {}
    return {tf: max(0.0, _num(raw.get(tf))) for tf in ("h1", "h6", "h24")}


def _copy_changes(raw: Any) -> dict[str, float]:
    raw = raw if isinstance(raw, dict) else {}
    return {tf: _num(raw.get(tf)) for tf in ("m5", "h1", "h6", "h24")}


def _copy_txns(raw: Any) -> dict[str, dict[str, int]]:
    raw = raw if isinstance(raw, dict) else {}
    result: dict[str, dict[str, int]] = {}
    for tf in ("m5", "h1", "h6", "h24"):
        entry = raw.get(tf) if isinstance(raw.get(tf), dict) else {}
        result[tf] = {
            "buys": int(max(0, _num(entry.get("buys")))),
            "sells": int(max(0, _num(entry.get("sells")))),
        }
    return result


def _copy_bars(raw: Any) -> list[list[float]]:
    """Sanitize compact ``[t, open, high, low, close]`` chart bars."""
    if not isinstance(raw, (list, tuple)):
        return []
    bars: list[list[float]] = []
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) < 5:
            continue
        t = _num(row[0])
        op = _num(row[1])
        close = _num(row[4])
        if t <= 0 or op <= 0 or close <= 0:
            continue
        high = max(_num(row[2]), op, close)
        low = _num(row[3])
        low = min(low, op, close) if low > 0 else min(op, close)
        bars.append([t, op, high, low, close])
    bars.sort(key=lambda bar: bar[0])
    return bars[-config.CHART_BARS_MAX:]


def _token_class(token: dict[str, Any]) -> str:
    """Asset class of a token, defaulting to DEX for checkpoints from before multi-asset."""
    raw = str(token.get("asset_class") or "")
    if raw in config.ASSET_CLASSES:
        return raw
    return str(config.ASSET_CLASS_BY_GROUP.get(str(token.get("chain") or ""), "dex"))


def _fx_reopen_epoch(now: float) -> float:
    """Next weekly FX open (Sunday 21:00 UTC) strictly after ``now``."""
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    open_day, open_hour = config.FX_WEEK_OPEN_UTC
    days_ahead = (open_day - dt.weekday()) % 7
    candidate = (dt + timedelta(days=days_ahead)).replace(hour=open_hour, minute=0, second=0, microsecond=0)
    if candidate.timestamp() <= now:
        candidate += timedelta(days=7)
    return candidate.timestamp()


def _fx_reopen_text(now: float) -> str:
    dt = datetime.fromtimestamp(_fx_reopen_epoch(now), tz=timezone.utc)
    return dt.strftime("%a %d %b %H:%M UTC")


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


def _is_forex_closed(token: dict[str, Any]) -> bool:
    """True for an FX pair whose weekly session is closed."""
    return _token_class(token) == "forex" and token.get("market_open") is False


def _token_is_fresh(token: dict[str, Any], now: float) -> bool:
    """Freshness of the quote feed for a token.

    Open markets (and every DEX pool) are fresh while their mark is recent.
    A closed FX pair keeps its last close, so its freshness is judged by when
    the desk last *received* a successful quote, not by the age of that close.
    """
    if _num(token.get("price")) <= 0:
        return False
    if _is_forex_closed(token):
        received = _num(token.get("quote_received_at")) or _num(token.get("updated_at"))
        return (now - received) <= config.STALE_AFTER_SEC
    return (now - _num(token.get("updated_at"))) <= config.STALE_AFTER_SEC


def _closed_market_reason(token: dict[str, Any], now: float) -> str:
    symbol = token.get("symbol") or "?"
    price = _num(token.get("price"))
    mark = f"last close of {_fmt_price(price)}" if price > 0 else "no valid mark"
    if _token_is_fresh(token, now):
        feed = "The quote feed is live."
    else:
        received = _num(token.get("quote_received_at")) or _num(token.get("updated_at"))
        feed = f"The last successful quote was {int(max(0.0, now - received))}s ago."
    return (
        f"FX session closed; {symbol} is marked at its {mark}. {feed} "
        f"No entries, exits or stop fills are simulated until the session reopens ({_fx_reopen_text(now)})."
    )


class TradingDesk:
    """Stateful paper-trading engine with an optional background scheduler."""

    def __init__(
        self,
        provider: Any,
        store: Any,
        clock: Callable[[], float] = time.time,
        on_update: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.provider = provider
        self.store = store
        self.clock = clock
        self.on_update = on_update

        self._state_lock = threading.RLock()
        self._cycle_lock = threading.Lock()
        self._wake_event = threading.Event()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._force_once = False
        self._paused = False
        self._stale_mode = False
        self._closed_ids: set[str] = set()
        self._snapshot_cache: dict[str, Any] = {}
        self._started_mono = time.monotonic()

        loaded = self.store.load_state()
        if loaded:
            self._apply_payload(loaded)
            self._paused = False
            self._stale_mode = False
            self._force_once = False
            if self._needs_ledger_backfill:
                # Checkpoints written before sessions existed: tag every legacy ledger line once.
                tag_ledger = getattr(self.store, "tag_ledger_session", None)
                if callable(tag_ledger):
                    try:
                        tag_ledger(self.session["id"], self.session["index"])
                    except Exception:
                        pass
                self._needs_ledger_backfill = False
            now = self.clock()
            if self.session.get("status") != "active":
                # A stopped session stays stopped across restarts until a new session is started.
                self.meta["status"] = "stopped"
                self._snapshot_cache = self._snapshot_locked()
            else:
                self.meta["next_cycle_at"] = now
                self.meta["next_discovery_at"] = now
                self.meta["status"] = "starting"
                self.meta["last_error"] = None
                pending: list[dict[str, Any]] = []
                restored_cash = _num(self.account.get("cash"))
                self._log_event(
                    pending, "system", "Desk restored",
                    f"Paper desk restored from checkpoint: session #{self.session.get('index', 1)}, "
                    f"stop-loss {_fmt_stop_pct(self._stop_loss_pct_locked())}%, "
                    f"{len(self.positions)} open position(s), ${restored_cash:,.2f} cash, "
                    f"cycle #{self.meta.get('cycle_number', 0)}. "
                    f"Mode remains PAPER ONLY; marks will refresh on the next scan.",
                    agent="Guardian",
                )
                self._finish_locked(pending)
        else:
            self._apply_payload(self._fresh_payload())
            pending = []
            self._log_event(
                pending, "system", "Paper desk armed",
                f"${config.STARTING_BALANCE:,.2f} virtual balance loaded. Mode: PAPER ONLY. "
                f"Limits: max {config.MAX_POSITIONS} positions, ≤{int(config.MAX_POSITION_PCT * 100)}% of "
                f"available cash per entry, {_fmt_stop_pct(config.STOP_LOSS_PCT * 100.0)}% default hard stop-loss "
                f"(chosen per session from {_fmt_stop_pct(config.STOP_LOSS_MIN_PCT * 100.0)}% to "
                f"{_fmt_stop_pct(config.STOP_LOSS_MAX_PCT * 100.0)}%), "
                f"{config.FEE_RATE * 100:.2f}% fee per side. Waiting for the first live scan.",
                agent="Guardian",
            )
            self._finish_locked(pending)

    # ------------------------------------------------------------------
    # Internal state payloads
    # ------------------------------------------------------------------
    def _fresh_payload(
        self,
        session_index: int = 1,
        sessions: list[dict[str, Any]] | None = None,
        stop_loss_pct: float | None = None,
    ) -> dict[str, Any]:
        now = self.clock()
        pct = _default_stop_loss_pct() if stop_loss_pct is None else _validate_stop_loss_pct(stop_loss_pct)
        return {
            "version": __version__,
            "started_at": now,
            "session": {
                "id": "ses_" + uuid.uuid4().hex[:12],
                "index": max(1, int(_num(session_index, 1))),
                "started_at": now,
                "stopped_at": None,
                "status": "active",
                "stop_loss_pct": pct,
            },
            "sessions": copy.deepcopy(list(sessions or [])),
            "meta": {
                "cycle_number": 0,
                "last_cycle_at": None,
                "last_market_at": None,
                "next_cycle_at": now,
                "next_discovery_at": 0.0,
                "last_discovery_at": None,
                "status": "starting",
                "last_error": None,
            },
            "account": {
                "starting_balance": config.STARTING_BALANCE,
                "cash": config.STARTING_BALANCE,
                "realized_pnl": 0.0,
                "fees_paid": 0.0,
                "wins": 0,
                "losses": 0,
                "scratches": 0,
            },
            "tokens": {},
            "positions": {},
            "ledger": [],
            "equity_curve": [{"t": now, "equity": config.STARTING_BALANCE}],
            "trade_history": [],
            "counters": {
                "decisions": 0, "rejections": 0, "entries": 0, "exits": 0, "fees": 0, "events_total": 0,
            },
            "cooldowns": {},
        }

    def _payload_snapshot(self) -> dict[str, Any]:
        return copy.deepcopy({
            "version": __version__,
            "started_at": self.started_at,
            "session": self.session,
            "sessions": self.sessions,
            "meta": self.meta,
            "account": self.account,
            "tokens": self.tokens,
            "positions": self.positions,
            "ledger": self.ledger,
            "equity_curve": self.equity_curve,
            "trade_history": self.trade_history,
            "counters": self.counters,
            "cooldowns": self.cooldowns,
            "_paused": self._paused,
            "_stale_mode": self._stale_mode,
            "_closed_ids": sorted(self._closed_ids),
        })

    def _apply_payload(self, payload: dict[str, Any]) -> None:
        fresh = self._fresh_payload()
        self.started_at = _num(payload.get("started_at"), fresh["started_at"])
        raw_sessions = payload.get("sessions")
        self.sessions = (
            [copy.deepcopy(item) for item in raw_sessions if isinstance(item, dict)]
            if isinstance(raw_sessions, list) else []
        )
        raw_session = payload.get("session")
        legacy_session = not (isinstance(raw_session, dict) and raw_session.get("id"))
        if not legacy_session:
            status = raw_session.get("status") if raw_session.get("status") in ("active", "stopped") else "active"
            raw_stopped = raw_session.get("stopped_at")
            stopped_at = _num(raw_stopped) if raw_stopped is not None else None
            if status != "stopped":
                stopped_at = None
            elif stopped_at is None:
                stopped_at = _num(raw_session.get("started_at"), self.started_at)
            self.session = {
                "id": str(raw_session["id"]),
                "index": max(1, int(_num(raw_session.get("index"), 1))),
                "started_at": _num(raw_session.get("started_at"), self.started_at),
                "stopped_at": stopped_at,
                "status": status,
                "stop_loss_pct": _safe_stop_loss_pct(raw_session.get("stop_loss_pct")),
            }
        else:
            # Checkpoints written before sessions existed become Session #1.
            self.session = {
                "id": "ses_" + uuid.uuid4().hex[:12],
                "index": 1,
                "started_at": self.started_at,
                "stopped_at": None,
                "status": "active",
                "stop_loss_pct": _default_stop_loss_pct(),
            }
        self.meta = {**fresh["meta"], **(payload.get("meta") or {})}
        self.account = {**fresh["account"], **(payload.get("account") or {})}
        self.tokens = payload.get("tokens") if isinstance(payload.get("tokens"), dict) else {}
        self.positions = payload.get("positions") if isinstance(payload.get("positions"), dict) else {}
        self.ledger = list(payload.get("ledger") or [])[: config.LEDGER_MEMORY]
        if legacy_session:
            for event in self.ledger:
                if isinstance(event, dict) and not event.get("session_id"):
                    event["session_id"] = self.session["id"]
                    event["session_index"] = self.session["index"]
        self._needs_ledger_backfill = legacy_session
        curve = payload.get("equity_curve")
        self.equity_curve = list(curve) if isinstance(curve, list) and curve else fresh["equity_curve"]
        self.trade_history = list(payload.get("trade_history") or [])[: config.TRADE_HISTORY_MAX]
        self.counters = {**fresh["counters"], **(payload.get("counters") or {})}
        self.cooldowns = {
            str(k): _num(v) for k, v in (payload.get("cooldowns") or {}).items() if _num(v) > 0
        }
        self._paused = bool(payload.get("_paused", getattr(self, "_paused", False)))
        self._stale_mode = bool(payload.get("_stale_mode", getattr(self, "_stale_mode", False)))
        self._closed_ids = {
            str(item) for item in (payload.get("_closed_ids", getattr(self, "_closed_ids", set())) or [])
        }
        # Defensive cleanup after a restart or an older checkpoint.
        self.meta["cycle_number"] = int(_num(self.meta.get("cycle_number"), 0))
        self.account["starting_balance"] = _num(self.account.get("starting_balance"), config.STARTING_BALANCE)
        if not (self.account.get("starting_balance") > 0):
            self.account["starting_balance"] = config.STARTING_BALANCE
        for pos in self.positions.values():
            if isinstance(pos, dict):
                pos["stop_loss_pct"] = _position_stop_pct(pos, self.session.get("stop_loss_pct"))
        for token in self.tokens.values():
            if not isinstance(token, dict):
                continue
            token.setdefault("samples", [])
            token.setdefault("opinions", {})
            token.setdefault("decision", None)
            token.setdefault("updated_at", 0.0)
            # Checkpoints written before multi-asset support carry only DEX tokens.
            cls = _token_class(token)
            token["asset_class"] = cls
            token.setdefault("market_open", True)
            token["market_open"] = token.get("market_open") is not False
            if not token.get("market_status"):
                token["market_status"] = "open" if token["market_open"] else "closed"
            if not token.get("venue"):
                token["venue"] = token.get("dex") or ""
            if not token.get("venue_name"):
                token["venue_name"] = token.get("dex_name") or ""
            if not _num(token.get("quote_received_at")):
                token["quote_received_at"] = _num(token.get("updated_at"))
            if not token.get("source"):
                token["source"] = "geckoterminal" if cls == "dex" else "unknown"
            token.setdefault("range_24h_pct", None)
            token.setdefault("high_24h", None)
            token.setdefault("low_24h", None)
            token.setdefault("bars_24h", None)
            token.setdefault("bar_coverage", None)
            token.setdefault("usd_leg", None)

    # ------------------------------------------------------------------
    # Ledger events
    # ------------------------------------------------------------------
    def _log_event(
        self,
        pending: list[dict[str, Any]],
        event_type: str,
        title: str,
        message: str,
        *,
        level: str = "info",
        token: dict[str, Any] | None = None,
        action: str | None = None,
        amount: float | None = None,
        agent: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ts = self.clock()
        asset_class = _token_class(token) if token else None
        event: dict[str, Any] = {
            "id": "evt_" + uuid.uuid4().hex[:14],
            "ts": ts,
            "iso": utc_iso(ts),
            "session_id": self.session.get("id"),
            "session_index": int(self.session.get("index", 1)),
            "type": event_type,
            "title": title,
            "message": message,
            "level": level,
            "action": action,
            "token_id": (token or {}).get("id") or (token or {}).get("token_id"),
            "symbol": (token or {}).get("symbol"),
            "chain": (token or {}).get("chain"),
            "asset_class": asset_class,
            "agent": agent,
            "amount": None if amount is None else round(float(amount), 10),
            "executed": (meta or {}).get("executed"),
            "meta": meta or {},
        }
        self.ledger.insert(0, event)
        if len(self.ledger) > config.LEDGER_MEMORY:
            del self.ledger[config.LEDGER_MEMORY:]
        pending.append(event)
        counter_key = {
            "decision": "decisions",
            "rejected": "rejections",
            "entry": "entries",
            "exit": "exits",
            "fee": "fees",
        }.get(event_type)
        if counter_key:
            self.counters[counter_key] = int(self.counters.get(counter_key, 0)) + 1
        self.counters["events_total"] = int(self.counters.get("events_total", 0)) + 1
        return event

    # ------------------------------------------------------------------
    # Session descriptors + history records
    # ------------------------------------------------------------------
    def _session_stopped_locked(self) -> bool:
        return self.session.get("status") == "stopped"

    def _stop_loss_pct_locked(self) -> float:
        return _safe_stop_loss_pct(self.session.get("stop_loss_pct"))

    def _public_session_record(self, record: dict[str, Any], *, include_trades: bool = False) -> dict[str, Any]:
        """Stable, summary-only view of a session record (trades optional)."""
        raw_stopped = record.get("stopped_at")
        status = record.get("status") if record.get("status") in ("active", "stopped") else "stopped"
        raw_win_rate = record.get("win_rate")
        out: dict[str, Any] = {
            "id": str(record.get("id") or ""),
            "index": max(1, int(_num(record.get("index"), 1))),
            "started_at": _num(record.get("started_at"), 0.0),
            "stopped_at": _num(raw_stopped) if raw_stopped is not None else None,
            "status": status,
            "starting_balance": _num(record.get("starting_balance"), config.STARTING_BALANCE),
            "equity": _num(record.get("equity")),
            "cash": _num(record.get("cash")),
            "realized_pnl": _num(record.get("realized_pnl")),
            "total_pnl": _num(record.get("total_pnl")),
            "total_return_pct": _num(record.get("total_return_pct")),
            "fees_paid": _num(record.get("fees_paid")),
            "closed_trades": int(_num(record.get("closed_trades"))),
            "open_positions": int(_num(record.get("open_positions"))),
            "wins": int(_num(record.get("wins"))),
            "losses": int(_num(record.get("losses"))),
            "scratches": int(_num(record.get("scratches"))),
            "win_rate": None if raw_win_rate is None else _num(raw_win_rate),
            "cycles": int(_num(record.get("cycles"))),
            "events_total": int(_num(record.get("events_total"))),
            "settled_count": int(_num(record.get("settled_count"))),
            "stop_loss_pct": _safe_stop_loss_pct(record.get("stop_loss_pct")),
        }
        if include_trades:
            trades = record.get("trades")
            out["trades"] = (
                copy.deepcopy([item for item in trades if isinstance(item, dict)])
                if isinstance(trades, list) else []
            )
        return out

    def _session_summary_locked(self) -> dict[str, Any]:
        metrics = self._account_metrics_locked()
        out: dict[str, Any] = dict(self.session)
        out["stop_loss_pct"] = self._stop_loss_pct_locked()
        for key in (
            "starting_balance", "equity", "cash", "realized_pnl", "total_pnl", "total_return_pct",
            "fees_paid", "closed_trades", "open_positions", "wins", "losses", "scratches", "win_rate",
        ):
            out[key] = metrics.get(key)
        out["cycles"] = int(_num(self.meta.get("cycle_number")))
        out["events_total"] = int(_num(self.counters.get("events_total")))
        out["settled_count"] = 0
        if self.session.get("status") == "stopped":
            for item in self.sessions:
                if isinstance(item, dict) and item.get("id") == self.session.get("id"):
                    out["settled_count"] = int(_num(item.get("settled_count")))
                    break
        return out

    def _sessions_public_locked(self) -> list[dict[str, Any]]:
        ordered = sorted(
            (item for item in self.sessions if isinstance(item, dict)),
            key=lambda item: int(_num(item.get("index"), 0)),
            reverse=True,
        )
        return [self._public_session_record(item) for item in ordered]

    def session_history(self) -> dict[str, Any]:
        """Recorded sessions newest-first, including per-session trade copies."""
        with self._state_lock:
            ordered = sorted(
                (item for item in self.sessions if isinstance(item, dict)),
                key=lambda item: int(_num(item.get("index"), 0)),
                reverse=True,
            )
            return {
                "current": self._session_summary_locked(),
                "sessions": [self._public_session_record(item, include_trades=True) for item in ordered],
            }

    # ------------------------------------------------------------------
    # Persistence + broadcast
    # ------------------------------------------------------------------
    def _finish_locked(self, pending: list[dict[str, Any]]) -> dict[str, Any]:
        if pending:
            self.store.append_events(pending)
        payload = {
            "version": __version__,
            "started_at": self.started_at,
            "session": self.session,
            "sessions": self.sessions,
            "meta": self.meta,
            "account": self.account,
            "tokens": self.tokens,
            "positions": self.positions,
            "ledger": self.ledger,
            "equity_curve": self.equity_curve,
            "trade_history": self.trade_history,
            "counters": self.counters,
            "cooldowns": self.cooldowns,
        }
        self.store.save_state(payload)
        snapshot = self._snapshot_locked()
        self._snapshot_cache = snapshot
        if self.on_update is not None:
            try:
                self.on_update(snapshot)
            except Exception:
                pass
        return snapshot

    @property
    def snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            if not self._snapshot_cache:
                self._snapshot_cache = self._snapshot_locked()
            return self._snapshot_cache

    def _account_metrics_locked(self) -> dict[str, Any]:
        now = self.clock()
        acc = self.account
        deployed = 0.0
        unrealized = 0.0
        for pos in self.positions.values():
            token = self.tokens.get(pos.get("token_id"))
            mark = _num(token.get("price") if token else pos.get("mark_price"))
            market_value = _num(pos.get("quantity")) * mark
            deployed += market_value
            unrealized += market_value - _num(pos.get("entry_spend"))
        cash = _num(acc.get("cash"))
        starting = _num(acc.get("starting_balance"), config.STARTING_BALANCE)
        equity = cash + deployed
        realized = _num(acc.get("realized_pnl"))
        total_pnl = equity - starting
        wins = int(_num(acc.get("wins")))
        losses = int(_num(acc.get("losses")))
        scratches = int(_num(acc.get("scratches")))
        closed = wins + losses + scratches
        return {
            "starting_balance": starting,
            "cash": cash,
            "deployed": deployed,
            "equity": equity,
            "unrealized_pnl": unrealized,
            "realized_pnl": realized,
            "total_pnl": total_pnl,
            "total_return_pct": (total_pnl / starting * 100.0) if starting > 0 else 0.0,
            "unrealized_pct": (unrealized / starting * 100.0) if starting > 0 else 0.0,
            "realized_pct": (realized / starting * 100.0) if starting > 0 else 0.0,
            "fees_paid": _num(acc.get("fees_paid")),
            "open_positions": len(self.positions),
            "exposure_pct": (deployed / equity * 100.0) if equity > 0 else 0.0,
            "wins": wins,
            "losses": losses,
            "scratches": scratches,
            "closed_trades": closed,
            "win_rate": (wins / closed * 100.0) if closed > 0 else None,
            "next_allocation_cap": cash * config.MAX_POSITION_PCT,
            "max_positions": config.MAX_POSITIONS,
            "max_position_pct": config.MAX_POSITION_PCT * 100.0,
            "stop_loss_pct": self._stop_loss_pct_locked(),
            "fee_rate": config.FEE_RATE,
            "cooldown_sec": config.COOLDOWN_SEC,
            "updated_at": now,
        }

    def _public_position_locked(self, pos: dict[str, Any], now: float) -> dict[str, Any]:
        token = self.tokens.get(pos.get("token_id")) or {}
        mark = _num(token.get("price"), _num(pos.get("mark_price"), pos.get("entry_price")))
        qty = _num(pos.get("quantity"))
        entry_price = _num(pos.get("entry_price"))
        entry_spend = _num(pos.get("entry_spend"))
        stop_price = _num(pos.get("stop_price"))
        market_value = qty * mark
        unrealized = market_value - entry_spend
        exit_fee_estimate = market_value * config.FEE_RATE
        net_if_closed = market_value - exit_fee_estimate
        updated_at = _num(token.get("updated_at"), now)
        age = now - updated_at
        cls = _token_class(token) if token else str(pos.get("asset_class") or "dex")
        closed = bool(token) and _is_forex_closed(token)
        if closed:
            # The weekly session is closed: the last close is not stale, and a
            # stop cannot fill until the market reopens.
            received = _num(token.get("quote_received_at"), updated_at)
            stale = (now - received) > config.STALE_AFTER_SEC
        else:
            stale = age > config.STALE_AFTER_SEC
        market_open = (token.get("market_open") is not False) if token else True
        price_return = ((mark / entry_price) - 1.0) * 100.0 if entry_price > 0 else 0.0
        distance = ((mark / stop_price) - 1.0) * 100.0 if stop_price > 0 else 0.0
        return {
            "id": pos.get("id"),
            "token_id": pos.get("token_id"),
            "symbol": token.get("symbol") or pos.get("symbol") or "?",
            "name": token.get("name") or pos.get("name") or "",
            "chain": token.get("chain") or pos.get("chain") or "",
            "asset_class": cls,
            "venue": token.get("venue") or token.get("dex") or pos.get("venue") or "",
            "venue_name": token.get("venue_name") or token.get("dex_name") or pos.get("venue_name") or "",
            "market_open": market_open,
            "market_status": "open" if market_open else "closed",
            "market_closed": closed,
            "image_url": token.get("image_url") or pos.get("image_url") or "",
            "pair_url": token.get("pair_url") or pos.get("pair_url") or "",
            "dex_name": token.get("dex_name") or pos.get("dex_name") or "",
            "quote_symbol": token.get("quote_symbol") or pos.get("quote_symbol") or "",
            "quantity": qty,
            "entry_price": entry_price,
            "entry_notional": _num(pos.get("entry_notional")),
            "entry_fee": _num(pos.get("entry_fee")),
            "entry_spend": entry_spend,
            "mark_price": mark,
            "stop_price": stop_price,
            "stop_pct": _position_stop_pct(pos, self._stop_loss_pct_locked()),
            "market_value": market_value,
            "unrealized_pnl": unrealized,
            "unrealized_pct": (unrealized / entry_spend * 100.0) if entry_spend > 0 else 0.0,
            "price_return_pct": price_return,
            "distance_to_stop_pct": distance,
            "exit_fee_estimate": exit_fee_estimate,
            "net_if_closed": net_if_closed,
            "net_pnl_if_closed": net_if_closed - entry_spend,
            "opened_at": _num(pos.get("opened_at")),
            "age_sec": max(0.0, now - _num(pos.get("opened_at"), now)),
            "mark_age_sec": max(0.0, age),
            "quote_received_at": token.get("quote_received_at"),
            "mark_stale": stale,
            "stop_pending": bool(stale and not closed and mark <= stop_price),
            "conviction_at_entry": _num(pos.get("conviction_at_entry")),
            "entry_reason": pos.get("entry_reason") or "",
            "decision": token.get("decision"),
        }

    def _public_token_locked(
        self, token: dict[str, Any], held_ids: set[str], pos_by_token: dict[str, dict[str, Any]], now: float
    ) -> dict[str, Any]:
        token_id = token.get("id", "")
        updated_at = _num(token.get("updated_at"))
        age = max(0.0, now - updated_at) if updated_at else None
        cls = _token_class(token)
        closed = _is_forex_closed(token)
        received_at = _num(token.get("quote_received_at")) or updated_at
        feed_age = max(0.0, now - received_at) if received_at else age
        if closed:
            # A closed FX pair is fresh while successful quotes keep arriving,
            # even though the last close itself can be days old.
            age = feed_age
        stale = age is None or age > config.STALE_AFTER_SEC
        samples = token.get("samples") or []
        tape = [round(_num(point[1]), 12) for point in samples[-config.TAPE_SAMPLES_MAX:] if isinstance(point, (list, tuple)) and len(point) >= 2]
        marks = [
            [round(_num(point[0]), 3), round(_num(point[1]), 12)]
            for point in samples[-config.CHART_MARKS_MAX:]
            if isinstance(point, (list, tuple)) and len(point) >= 2 and _num(point[0]) > 0 and _num(point[1]) > 0
        ]
        bars = _copy_bars(token.get("bars"))
        tape_change = None
        if len(tape) >= 2 and tape[0] > 0:
            tape_change = (tape[-1] / tape[0] - 1.0) * 100.0
        cooldown_until = _num(self.cooldowns.get(token_id))
        decision = token.get("decision") or {
            "action": "WATCH", "label": "Awaiting scan", "executed": False,
            "reason": "This token has not been reviewed by the council yet.",
            "conviction": None, "updated_at": None,
        }
        position = pos_by_token.get(token_id)
        metrics = token.get("metrics") or {}
        market_open = token.get("market_open") is not False
        return {
            "id": token_id,
            "chain": token.get("chain"),
            "asset_class": cls,
            "token_address": token.get("token_address"),
            "pool_address": token.get("pool_address"),
            "symbol": token.get("symbol") or "?",
            "name": token.get("name") or token.get("symbol") or "?",
            "quote_symbol": token.get("quote_symbol") or "USD",
            "base_symbol": token.get("base_symbol") or token.get("symbol") or "",
            "dex": token.get("dex"),
            "dex_name": token.get("dex_name") or token.get("dex") or "DEX",
            "venue": token.get("venue") or token.get("dex") or "",
            "venue_name": token.get("venue_name") or token.get("dex_name") or token.get("dex") or "",
            "pair_url": token.get("pair_url") or "",
            "image_url": token.get("image_url") or "",
            "price": _num(token.get("price")),
            "liquidity_usd": _num(token.get("liquidity_usd")),
            "fdv_usd": token.get("fdv_usd"),
            "market_cap_usd": token.get("market_cap_usd"),
            "volume_usd": _copy_volume(token.get("volume_usd")),
            "changes": _copy_changes(token.get("changes")),
            "txns": _copy_txns(token.get("txns")),
            "created_at": token.get("created_at"),
            "updated_at": updated_at,
            "source": token.get("source"),
            "quote_received_at": received_at,
            "quote_age_sec": age,
            "mark_age_sec": max(0.0, now - updated_at) if updated_at else None,
            "stale": bool(stale),
            "market_open": market_open,
            "market_status": "open" if market_open else "closed",
            "market_closed": closed,
            "range_24h_pct": token.get("range_24h_pct"),
            "high_24h": token.get("high_24h"),
            "low_24h": token.get("low_24h"),
            "bars_24h": token.get("bars_24h"),
            "bars_expected_24h": token.get("bars_expected_24h"),
            "bar_coverage": token.get("bar_coverage"),
            "usd_leg": token.get("usd_leg"),
            "trending_rank": token.get("trending_rank"),
            "added_at": token.get("added_at"),
            "held": token_id in held_ids,
            "position_id": position.get("id") if position else None,
            "cooldown_until": cooldown_until if cooldown_until > now else None,
            "cooldown_remaining_sec": max(0.0, cooldown_until - now) if cooldown_until > now else 0.0,
            "conviction": token.get("conviction"),
            "momentum": metrics.get("momentum"),
            "flow_score": metrics.get("flow"),
            "quality": metrics.get("quality"),
            "risk": metrics.get("risk"),
            "metrics": metrics,
            "opinions": token.get("opinions") or {},
            "decision": decision,
            "decision_at": token.get("decision_at"),
            "last_eval_at": token.get("last_eval_at"),
            "tape": tape,
            "tape_change_pct": tape_change,
            "marks": marks,
            "bars": bars,
        }

    def _snapshot_locked(self) -> dict[str, Any]:
        now = self.clock()
        held_ids = {pos.get("token_id") for pos in self.positions.values()}
        pos_by_token = {pos.get("token_id"): pos for pos in self.positions.values()}
        positions = sorted(
            (self._public_position_locked(pos, now) for pos in self.positions.values()),
            key=lambda item: item.get("opened_at") or 0.0,
        )
        tokens = [
            self._public_token_locked(token, held_ids, pos_by_token, now)
            for token in self.tokens.values()
        ]
        account = self._account_metrics_locked()
        meta = dict(self.meta)
        meta.update({
            "app": "Octant",
            "version": __version__,
            "mode": config.MODE,
            "paper_only": True,
            "paused": self._paused,
            "server_time": now,
            "uptime_sec": round(time.monotonic() - self._started_mono, 1),
            "data_source": getattr(self.provider, "name", "unknown"),
            "cycle_interval_sec": config.CYCLE_INTERVAL_SEC,
            "discovery_interval_sec": config.DISCOVERY_INTERVAL_SEC,
            "stale_after_sec": config.STALE_AFTER_SEC,
            "cooldown_sec": config.COOLDOWN_SEC,
            "data_age_sec": (max(0.0, now - _num(self.meta.get("last_market_at")))) if self.meta.get("last_market_at") else None,
            "fx_session_open": _fx_week_expected_open(now),
            "fx_reopens_at": None if _fx_week_expected_open(now) else _fx_reopen_epoch(now),
            "closed_markets": [
                token.get("id") for token in self.tokens.values() if _is_forex_closed(token)
            ],
            "asset_class_counts": {
                cls: sum(1 for token in self.tokens.values() if _token_class(token) == cls)
                for cls in config.ASSET_CLASSES
            },
        })
        curve = [
            {"t": _num(point.get("t")), "equity": _num(point.get("equity"))}
            for point in self.equity_curve if isinstance(point, dict)
        ]
        return {
            "meta": meta,
            "session": self._session_summary_locked(),
            "sessions": self._sessions_public_locked(),
            "account": account,
            "positions": positions,
            "tokens": tokens,
            "equity_curve": curve,
            "ledger": list(self.ledger),
            "agents": AGENTS,
            "rules": config.RULES,
            "counters": dict(self.counters),
            "trade_history": list(self.trade_history),
            "cooldowns": {key: value for key, value in self.cooldowns.items() if value > now},
            "config": {
                "starting_balance": config.STARTING_BALANCE,
                "max_positions": config.MAX_POSITIONS,
                "max_position_pct": config.MAX_POSITION_PCT * 100.0,
                "stop_loss_pct": config.STOP_LOSS_PCT * 100.0,
                "stop_loss_min_pct": config.STOP_LOSS_MIN_PCT * 100.0,
                "stop_loss_max_pct": config.STOP_LOSS_MAX_PCT * 100.0,
                "fee_rate": config.FEE_RATE,
                "min_allocation_usd": config.MIN_ALLOCATION_USD,
                "cycle_interval_sec": config.CYCLE_INTERVAL_SEC,
                "discovery_interval_sec": config.DISCOVERY_INTERVAL_SEC,
                "stale_after_sec": config.STALE_AFTER_SEC,
                "cooldown_sec": config.COOLDOWN_SEC,
                "radar_groups": list(config.RADAR_GROUPS),
                "asset_classes": list(config.ASSET_CLASSES),
            },
        }

    # ------------------------------------------------------------------
    # Scheduler + operator controls
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._scheduler_loop, name="octant-desk", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    def _scheduler_loop(self) -> None:
        while not self._stop_event.is_set():
            now = self.clock()
            with self._state_lock:
                paused = self._paused
                stopped = self._session_stopped_locked()
                due = now >= _num(self.meta.get("next_cycle_at"), now)
                force = self._force_once and not stopped
                if stopped:
                    self._force_once = False
                elif force:
                    self._force_once = False
            if stopped:
                pass
            elif force or (due and not paused):
                try:
                    self.run_cycle(ignore_paused=force)
                except Exception as exc:  # run_cycle handles its own errors; this is a last resort.
                    self._handle_crash(exc)
                self._wake_event.clear()
                continue
            with self._state_lock:
                paused = self._paused
                stopped = self._session_stopped_locked()
                force_waiting = self._force_once
                next_at = _num(self.meta.get("next_cycle_at"), now)
            if stopped or (paused and not force_waiting):
                wait = 0.5
            else:
                wait = max(0.05, min(1.0, next_at - self.clock()))
            self._wake_event.wait(wait)
            self._wake_event.clear()

    def _handle_crash(self, exc: BaseException) -> None:
        if os.environ.get("OCTANT_DEBUG"):
            traceback.print_exc()
        with self._state_lock:
            pending: list[dict[str, Any]] = []
            now = self.clock()
            self._log_event(
                pending, "system", "Cycle error",
                f"Council cycle hit an unexpected error and was skipped safely: {type(exc).__name__}: {_provider_error_text(exc)}",
                level="negative", agent="Guardian",
            )
            if self._session_stopped_locked():
                self.meta["status"] = "stopped"
                self.meta["next_cycle_at"] = None
            else:
                self.meta["status"] = "degraded"
                self.meta["last_error"] = f"cycle error: {type(exc).__name__}"
                self.meta["next_cycle_at"] = now + config.CYCLE_INTERVAL_SEC
            self._finish_locked(pending)

    def _require_active_locked(self, verb: str) -> None:
        if self._session_stopped_locked():
            raise DeskError(
                f"The trading session is stopped; start a new session before trying to {verb}.",
                status=409, code="session_stopped",
            )

    def pause(self) -> dict[str, Any]:
        with self._state_lock:
            self._require_active_locked("pause")
            if not self._paused:
                self._paused = True
                self._force_once = False
                pending: list[dict[str, Any]] = []
                self._log_event(
                    pending, "system", "Desk paused",
                    "Operator paused the desk. Marks, council reviews and simulated execution are frozen until resumed.",
                    level="warning", agent="Guardian",
                )
                self._finish_locked(pending)
            self._wake_event.set()
            return self.snapshot

    def resume(self) -> dict[str, Any]:
        with self._state_lock:
            self._require_active_locked("resume")
            if self._paused:
                self._paused = False
                now = self.clock()
                self.meta["next_cycle_at"] = now
                pending: list[dict[str, Any]] = []
                self._log_event(
                    pending, "system", "Desk resumed",
                    "Operator resumed the desk. The council will re-open with live marks on the next cycle.",
                    agent="Guardian",
                )
                self._finish_locked(pending)
            self._wake_event.set()
            return self.snapshot

    def request_cycle(self) -> dict[str, Any]:
        with self._state_lock:
            self._require_active_locked("run a cycle")
            self._force_once = True
            self._wake_event.set()
            return self.snapshot

    def reset(self) -> dict[str, Any]:
        with self._cycle_lock:
            with self._state_lock:
                archived = self.store.archive_active()
                self._paused = False
                self._stale_mode = False
                self._force_once = False
                self._apply_payload(self._fresh_payload())
                self._closed_ids = set()
                self._started_mono = time.monotonic()
                now = self.clock()
                self.meta["next_cycle_at"] = now
                self.meta["next_discovery_at"] = now
                pending: list[dict[str, Any]] = []
                note = f" Prior ledger archived ({len(archived)} file(s))." if archived else ""
                self._log_event(
                    pending, "system", "Paper account reset",
                    f"Operator reset the paper account to ${config.STARTING_BALANCE:,.2f}. "
                    f"Open positions, P&L, fees, recorded sessions and all history cleared; "
                    f"stop-loss reset to the {_fmt_stop_pct(_default_stop_loss_pct())}% default; "
                    f"mode remains PAPER ONLY.{note}",
                    level="warning", agent="Guardian",
                )
                snapshot = self._finish_locked(pending)
                self._wake_event.set()
                return snapshot

    def stop_session(self) -> dict[str, Any]:
        """Stop the current trading session, settling open positions at their last observed marks.

        Idempotent: stopping an already stopped session leaves the record untouched.
        """
        with self._cycle_lock:
            with self._state_lock:
                if self._session_stopped_locked():
                    return self.snapshot
                now = self.clock()
                pending: list[dict[str, Any]] = []
                settled = 0
                for position_id in sorted(self.positions.keys()):
                    pos = self.positions.get(position_id)
                    if not isinstance(pos, dict):
                        continue
                    token = self.tokens.get(pos.get("token_id"))
                    mark = _num(
                        token.get("price") if isinstance(token, dict) else None,
                        _num(pos.get("mark_price"), _num(pos.get("entry_price"))),
                    )
                    if not (mark > 0):
                        mark = _num(pos.get("entry_price"))
                    if not (mark > 0):
                        continue
                    symbol = (token or {}).get("symbol") or pos.get("symbol") or "?"
                    reason = (
                        f"Session stop: operator stopped the trading session and the desk settled {symbol} "
                        f"at the last observed mark of {_fmt_price(mark)} with the standard exit fee. "
                        f"The {_fmt_stop_pct(self._stop_loss_pct_locked())}% stop and agent exits remain unchanged "
                        "for future positions."
                    )
                    self._log_event(
                        pending, "decision", f"Exit \u00b7 {symbol}",
                        f"Session stop chosen by operator; settling the open position at the last observed mark ({_fmt_price(mark)}).",
                        level="warning", token=token if isinstance(token, dict) else None, action="EXIT",
                        agent="Operator",
                        meta={
                            "executed": True, "reason_code": "session_stop",
                            "conviction": (token or {}).get("conviction") if isinstance(token, dict) else None,
                        },
                    )
                    self._execute_exit_locked(
                        pos, token if isinstance(token, dict) else {}, mark, now,
                        "session_stop", reason, "Operator", pending,
                    )
                    if isinstance(token, dict):
                        token["decision"] = {
                            "action": "EXIT", "label": "Session stop", "executed": True, "reason": reason,
                            "conviction": token.get("conviction"), "reason_code": "session_stop", "updated_at": now,
                        }
                        token["decision_at"] = now
                    settled += 1
                if settled:
                    self._append_equity_locked(now)
                self.cooldowns = {}
                self._paused = False
                self._stale_mode = False
                self._force_once = False
                self.session["status"] = "stopped"
                self.session["stopped_at"] = now
                metrics = self._account_metrics_locked()
                self.meta["status"] = "stopped"
                self.meta["next_cycle_at"] = None
                self.meta["next_discovery_at"] = None
                self.meta["last_error"] = None
                index = int(self.session.get("index", 1))
                settled_note = (
                    f"{settled} open position(s) settled at their last observed marks with the standard exit fee"
                    if settled else "no open positions to settle"
                )
                self._log_event(
                    pending, "system", "Session stopped",
                    f"Session #{index} stopped by operator. Final equity {_fmt_usd(metrics['equity'])} "
                    f"({_fmt_signed_usd(metrics['total_pnl'])}, {_fmt_pct(metrics['total_return_pct'], 2)}); "
                    f"{int(metrics['closed_trades'])} closed trade(s); {settled_note}. "
                    f"All prior logs and session history are kept; start a new session to trade again.",
                    level="warning", agent="Guardian",
                )
                record = self._session_summary_locked()
                record["settled_count"] = settled
                record["trades"] = copy.deepcopy(self.trade_history)
                self.sessions = [
                    item for item in self.sessions
                    if not (isinstance(item, dict) and item.get("id") == record.get("id"))
                ]
                self.sessions.append(record)
                snapshot = self._finish_locked(pending)
                self._wake_event.set()
                return snapshot

    def start_session(self, stop_loss_pct: float | None = None) -> dict[str, Any]:
        """Start a fresh $85 paper session with the operator's chosen stop-loss."""
        with self._cycle_lock:
            with self._state_lock:
                if not self._session_stopped_locked():
                    raise DeskError(
                        "The current session is still active. Stop it before starting a new session.",
                        status=409, code="session_active",
                    )
                pct = (
                    _default_stop_loss_pct()
                    if stop_loss_pct is None
                    else _validate_stop_loss_pct(stop_loss_pct)
                )
                prior = self._session_summary_locked()
                known_indexes = [int(_num(item.get("index"), 0)) for item in self.sessions if isinstance(item, dict)]
                prior_index = max(known_indexes + [int(_num(prior.get("index"), 1))])
                next_index = prior_index + 1
                kept_sessions = copy.deepcopy([item for item in self.sessions if isinstance(item, dict)])
                self._paused = False
                self._stale_mode = False
                self._force_once = False
                self._apply_payload(self._fresh_payload(
                    session_index=next_index, sessions=kept_sessions, stop_loss_pct=pct,
                ))
                self._closed_ids = set()
                now = self.clock()
                self.meta["next_cycle_at"] = now
                self.meta["next_discovery_at"] = now
                pending: list[dict[str, Any]] = []
                self._log_event(
                    pending, "system", "New session started",
                    f"Session #{next_index} started with ${config.STARTING_BALANCE:,.2f} virtual balance. "
                    f"Hard stop-loss set at {_fmt_stop_pct(pct)}% below entry. "
                    f"Session #{int(_num(prior.get('index'), 1))} closed at {_fmt_usd(prior.get('equity'))} "
                    f"({_fmt_signed_usd(prior.get('total_pnl'))}, {_fmt_pct(prior.get('total_return_pct'), 2)}); "
                    f"{len(kept_sessions)} session(s) kept in history and all prior logs are preserved. "
                    "Mode remains PAPER ONLY.",
                    agent="Guardian",
                )
                snapshot = self._finish_locked(pending)
                self._wake_event.set()
                return snapshot

    def close_position(self, position_id: str) -> dict[str, Any]:
        pending: list[dict[str, Any]] = []
        with self._cycle_lock:
            with self._state_lock:
                self._require_active_locked("close a position")
                pos = self.positions.get(position_id) or next(
                    (item for item in self.positions.values() if item.get("id") == position_id), None
                )
                if pos is None:
                    raise DeskError("Position not found; it may already be closed.", status=404, code="not_found")
                token = self.tokens.get(pos.get("token_id"))
                if token is None:
                    raise DeskError("Token for this position is no longer on the watchlist.", status=409, code="no_token")
                now = self.clock()
                if _is_forex_closed(token):
                    raise DeskError(
                        "FX session is closed; this position can be exited once the market reopens "
                        f"({_fx_reopen_text(now)}).",
                        status=409, code="market_closed",
                    )
                if not _token_is_fresh(token, now):
                    raise DeskError("Quote is stale; wait for a fresh mark before closing.", status=409, code="stale_quote")
                mark = _num(token.get("price"))
                if mark <= 0:
                    raise DeskError("No valid mark available for this position.", status=409, code="no_price")
                symbol = token.get("symbol") or "?"
                mark_word = "DEX mark" if _token_class(token) == "dex" else "market mark"
                reason = (
                    f"Manual desk override: operator closed {symbol} at the observed mark of "
                    f"{_fmt_price(mark)}. The {_fmt_stop_pct(self._stop_loss_pct_locked())}% stop and agent exits "
                    "remain unchanged for future positions."
                )
                self._log_event(
                    pending, "decision", f"Exit · {symbol}",
                    f"Manual exit chosen by operator at the observed {mark_word} ({_fmt_price(mark)}).",
                    level="warning", token=token, action="EXIT", agent="Operator",
                    meta={"executed": True, "reason_code": "manual", "conviction": token.get("conviction")},
                )
                trade = self._execute_exit_locked(pos, token, mark, now, "manual", reason, "Operator", pending)
                token["decision"] = {
                    "action": "EXIT", "label": "Manual exit", "executed": True, "reason": reason,
                    "conviction": token.get("conviction"), "reason_code": "manual", "updated_at": now,
                }
                token["decision_at"] = now
                self._append_equity_locked(now)
                self._finish_locked(pending)
                return self.snapshot

    # ------------------------------------------------------------------
    # Cycle orchestration (network I/O happens outside the state lock)
    # ------------------------------------------------------------------
    def run_cycle(self, ignore_paused: bool = False) -> bool:
        """Run one full scan. Returns True when a cycle was committed."""
        if not self._cycle_lock.acquire(blocking=False):
            return False
        try:
            with self._state_lock:
                if self._session_stopped_locked():
                    return False
                if self._paused and not ignore_paused:
                    return False
                now = self.clock()
                tokens_view = [copy.deepcopy(token) for token in self.tokens.values()]
                need_discovery = (not tokens_view) or (
                    now >= _num(self.meta.get("next_discovery_at"), 0.0)
                )

            discovery: dict[str, Any] | None = None
            discovery_error: str | None = None
            if need_discovery:
                try:
                    discovery = self.provider.discover()
                except Exception as exc:
                    discovery_error = _provider_error_text(exc)

            refresh: dict[str, Any] | None = None
            refresh_error: str | None = None
            if tokens_view:
                try:
                    refresh = self.provider.refresh(tokens_view)
                except Exception as exc:
                    refresh_error = _provider_error_text(exc)

            with self._state_lock:
                if self._session_stopped_locked():
                    return False
                if self._paused and not ignore_paused:
                    return False
                backup = self._payload_snapshot()
                try:
                    return self._commit_cycle_locked(
                        discovery=discovery,
                        discovery_error=discovery_error,
                        refresh=refresh,
                        refresh_error=refresh_error,
                    )
                except Exception as exc:
                    if os.environ.get("OCTANT_DEBUG"):
                        traceback.print_exc()
                    self._apply_payload(backup)
                    pending: list[dict[str, Any]] = []
                    now2 = self.clock()
                    self._log_event(
                        pending, "system", "Cycle error",
                        f"Council cycle aborted safely and the checkpoint was rolled back: "
                        f"{type(exc).__name__}: {_provider_error_text(exc)}",
                        level="negative", agent="Guardian",
                    )
                    self.meta["status"] = "degraded"
                    self.meta["last_error"] = f"cycle error: {type(exc).__name__}: {_provider_error_text(exc)}"
                    self.meta["next_cycle_at"] = now2 + config.CYCLE_INTERVAL_SEC
                    return self._finish_locked(pending)
        finally:
            self._cycle_lock.release()

    def _commit_cycle_locked(
        self,
        *,
        discovery: dict[str, Any] | None,
        discovery_error: str | None,
        refresh: dict[str, Any] | None,
        refresh_error: str | None,
    ) -> bool:
        pending: list[dict[str, Any]] = []
        now = self.clock()

        discovery_err = self._apply_discovery_locked(discovery, discovery_error, now, pending)
        refresh_err = self._apply_refresh_locked(refresh, refresh_error, now)
        parts = [part for part in (discovery_err, refresh_err) if part]
        combined_error = "; ".join(parts) if parts else None
        self.meta["last_error"] = combined_error

        fresh_ids = {
            token_id for token_id, token in self.tokens.items()
            if _token_is_fresh(token, now)
        }
        self._closed_ids = {
            token_id for token_id, token in self.tokens.items() if _is_forex_closed(token)
        }
        if not fresh_ids:
            return self._finish_stale_cycle_locked(now, pending)

        if self._stale_mode:
            self._log_event(
                pending, "system", "Market feed restored",
                f"Fresh marks are back ({len(fresh_ids)} of {len(self.tokens)} tokens live). "
                "The council resumes normal evaluation; no backlog of stale decisions is replayed.",
                agent="Guardian",
            )
            self._stale_mode = False

        self._run_council_locked(now, fresh_ids, pending)

        all_fresh = len(fresh_ids) == len(self.tokens)
        error_parts = [part for part in (combined_error,) if part]
        if not all_fresh:
            stale_count = len(self.tokens) - len(fresh_ids)
            error_parts.append(f"{stale_count} token(s) had no fresh quote this cycle")
        self.meta["cycle_number"] = int(self.meta.get("cycle_number", 0)) + 1
        self.meta["last_cycle_at"] = now
        self.meta["last_market_at"] = max(
            (_num(token.get("updated_at")) for token in self.tokens.values()), default=None
        )
        self.meta["last_feed_at"] = max(
            (_num(token.get("quote_received_at")) or _num(token.get("updated_at")) for token in self.tokens.values()),
            default=None,
        )
        self.meta["next_cycle_at"] = now + config.CYCLE_INTERVAL_SEC
        self.meta["status"] = "live" if (all_fresh and not error_parts) else "degraded"
        self.meta["last_error"] = "; ".join(error_parts) if error_parts else None
        return self._finish_locked(pending)

    # ------------------------------------------------------------------
    # Market data application
    # ------------------------------------------------------------------
    def _new_token_from_pool(
        self, pool: dict[str, Any], mark_time: float, now: float, received_at: float | None = None
    ) -> dict[str, Any]:
        chain = str(pool.get("chain") or "")
        cls = str(pool.get("asset_class") or config.ASSET_CLASS_BY_GROUP.get(chain, "dex"))
        if cls not in config.ASSET_CLASSES:
            cls = "dex"
        market_open = pool.get("market_open") is not False
        token: dict[str, Any] = {
            "id": pool["id"],
            "chain": pool["chain"],
            "asset_class": cls,
            "token_address": pool["token_address"],
            "pool_address": pool["pool_address"],
            "symbol": pool.get("symbol") or "?",
            "name": pool.get("name") or pool.get("symbol") or "?",
            "quote_symbol": pool.get("quote_symbol") or "USD",
            "base_symbol": pool.get("base_symbol") or pool.get("symbol") or "?",
            "dex": pool.get("dex") or "",
            "dex_name": pool.get("dex_name") or "DEX",
            "venue": pool.get("venue") or pool.get("dex") or "",
            "venue_name": pool.get("venue_name") or pool.get("dex_name") or "DEX",
            "pair_url": pool.get("pair_url") or "",
            "image_url": pool.get("image_url") or "",
            "price": max(0.0, _num(pool.get("price"))),
            "liquidity_usd": max(0.0, _num(pool.get("liquidity_usd"))),
            "fdv_usd": pool.get("fdv_usd"),
            "market_cap_usd": pool.get("market_cap_usd"),
            "volume_usd": _copy_volume(pool.get("volume_usd")),
            "changes": _copy_changes(pool.get("changes")),
            "txns": _copy_txns(pool.get("txns")),
            "created_at": pool.get("created_at"),
            "updated_at": mark_time,
            "source": pool.get("source") or ("geckoterminal" if cls == "dex" else "unknown"),
            "trending_rank": pool.get("trending_rank"),
            "market_open": market_open,
            "market_status": pool.get("market_status") or ("open" if market_open else "closed"),
            "range_24h_pct": pool.get("range_24h_pct"),
            "high_24h": pool.get("high_24h"),
            "low_24h": pool.get("low_24h"),
            "bars_24h": pool.get("bars_24h"),
            "bars_expected_24h": pool.get("bars_expected_24h"),
            "bar_coverage": pool.get("bar_coverage"),
            "usd_leg": pool.get("usd_leg"),
            "bars": _copy_bars(pool.get("bars")),
            # When the desk received the quote (discovery time), which can be
            # later than the mark itself for a closed FX pair's last close.
            "quote_received_at": _num(received_at, mark_time) if received_at is not None else mark_time,
            "added_at": now,
            "samples": [[mark_time, max(0.0, _num(pool.get("price")))]],
            "conviction": None,
            "metrics": {},
            "opinions": {},
            "decision": None,
            "decision_at": None,
            "last_eval_at": None,
            "carried": False,
        }
        return token

    def _merge_market_fields(
        self, token: dict[str, Any], source: dict[str, Any], *, from_discovery: bool
    ) -> None:
        for key in ("symbol", "name", "quote_symbol", "dex", "dex_name"):
            value = source.get(key)
            if value:
                token[key] = str(value)
        for key in ("venue", "venue_name", "base_symbol"):
            value = source.get(key)
            if value:
                token[key] = str(value)
        source_class = source.get("asset_class")
        if source_class in config.ASSET_CLASSES:
            token["asset_class"] = source_class
        new_pool = str(source.get("pool_address") or "")
        old_pool = str(token.get("pool_address") or "")
        old_url = str(token.get("pair_url") or "")
        if from_discovery and old_url.startswith("https://dexscreener.com") and new_pool.lower() == old_pool.lower():
            pass  # Keep the DexScreener link while preserving a fresh Gecko mark.
        elif source.get("pair_url"):
            token["pair_url"] = str(source["pair_url"])
        if new_pool:
            token["pool_address"] = new_pool
        if source.get("image_url"):
            token["image_url"] = str(source["image_url"])
        if source.get("token_address"):
            token["token_address"] = str(source["token_address"])
        if from_discovery or not token.get("created_at"):
            if source.get("created_at"):
                token["created_at"] = _num(source["created_at"])
        token["price"] = max(0.0, _num(source.get("price"), _num(token.get("price"))))
        token["liquidity_usd"] = max(0.0, _num(source.get("liquidity_usd"), _num(token.get("liquidity_usd"))))
        if "fdv_usd" in source:
            token["fdv_usd"] = source.get("fdv_usd")
        if "market_cap_usd" in source:
            token["market_cap_usd"] = source.get("market_cap_usd")
        token["volume_usd"] = _copy_volume(source.get("volume_usd"))
        token["changes"] = _copy_changes(source.get("changes"))
        token["txns"] = _copy_txns(source.get("txns"))
        if "market_open" in source:
            market_open = source.get("market_open") is not False
            token["market_open"] = market_open
            token["market_status"] = source.get("market_status") or ("open" if market_open else "closed")
        for key in ("range_24h_pct", "high_24h", "low_24h", "bars_24h", "bars_expected_24h", "bar_coverage", "usd_leg"):
            if key in source:
                token[key] = source.get(key)
        if "bars" in source:
            bars = _copy_bars(source.get("bars"))
            if bars:
                token["bars"] = bars
        if from_discovery and source.get("trending_rank") is not None:
            token["trending_rank"] = source.get("trending_rank")

    def _append_sample_locked(self, token: dict[str, Any], ts: float, price: float) -> None:
        if price <= 0:
            return
        samples = token.setdefault("samples", [])
        if samples and isinstance(samples[-1], (list, tuple)) and len(samples[-1]) >= 2:
            last_t = _num(samples[-1][0])
            if abs(ts - last_t) < 0.75:
                samples[-1] = [ts, price]
            elif ts >= last_t:
                samples.append([ts, price])
            else:
                samples[-1] = [ts, price]
        else:
            samples.append([ts, price])
        if len(samples) > config.SAMPLE_HISTORY_MAX:
            del samples[: len(samples) - config.SAMPLE_HISTORY_MAX]

    def _apply_discovery_locked(
        self,
        discovery: dict[str, Any] | None,
        discovery_error: str | None,
        now: float,
        pending: list[dict[str, Any]],
    ) -> str | None:
        """Merge a discovery scan into the watchlist and log screened-out pools."""
        errors: dict[str, str] = {}
        by_chain: dict[str, Any] = {}
        fetched_at = now
        if isinstance(discovery, dict):
            by_chain = discovery.get("by_chain") or {}
            errors = {str(k): str(v) for k, v in (discovery.get("errors") or {}).items()}
            fetched_at = min(_num(discovery.get("fetched_at"), now), now)

        notes: list[str] = []
        if by_chain:
            held_ids = {pos.get("token_id") for pos in self.positions.values()}
            previous = list(self.tokens.values())
            next_tokens: dict[str, dict[str, Any]] = {}
            extra_groups = [str(group) for group in by_chain if group not in config.RADAR_GROUPS]
            for chain in list(config.RADAR_GROUPS) + extra_groups:
                chain_label = config.CHAIN_LABELS.get(chain, chain)
                prev_chain = [token for token in previous if token.get("chain") == chain]
                entry = by_chain.get(chain) or {}
                pools = entry.get("pools") or []
                if not pools:
                    # A group with nothing admissible (or absent from the scan)
                    # keeps whatever the desk was already watching there.
                    for old in prev_chain:
                        next_tokens[old["id"]] = old
                    self._log_discovery_rejections_locked(pending, chain, chain_label, entry.get("rejected") or [])
                    continue

                admitted_ids: set[str] = set()
                for pool in pools:
                    pool_id = pool.get("id")
                    if not pool_id or pool_id in admitted_ids:
                        continue
                    admitted_ids.add(pool_id)
                    pool_time = min(_num(pool.get("updated_at")) or fetched_at, now)
                    existing = self.tokens.get(pool_id)
                    if existing is None:
                        token = self._new_token_from_pool(pool, pool_time, now, fetched_at)
                    else:
                        token = existing
                        self._merge_market_fields(token, pool, from_discovery=True)
                        token["updated_at"] = pool_time
                        if pool.get("source"):
                            token["source"] = str(pool["source"])
                        token["quote_received_at"] = fetched_at
                        token["carried"] = False
                        self._append_sample_locked(token, pool_time, _num(token.get("price")))
                    next_tokens[pool_id] = token

                for old in prev_chain:
                    if old.get("id") in held_ids and old.get("id") not in admitted_ids:
                        old["carried"] = True
                        next_tokens.setdefault(old["id"], old)

                self._log_discovery_rejections_locked(pending, chain, chain_label, entry.get("rejected") or [])
                notes.append(f"{len(admitted_ids)} {chain_label}")

            if notes:
                self.tokens = next_tokens

        # The original DEX wording is kept whenever only DEX groups were scanned.
        dex_only = all(str(group) in config.DEX_CHAINS for group in by_chain) if by_chain else True
        screened_word = "trending pools" if dex_only else "market candidates"

        def _rejected_total() -> int:
            return sum(
                len((entry or {}).get("rejected") or [])
                for entry in by_chain.values() if isinstance(entry, dict)
            )

        if not notes:
            if discovery_error or errors:
                self.meta["next_discovery_at"] = now + config.DISCOVERY_RETRY_SEC
                detail = discovery_error or "; ".join(
                    f"{config.CHAIN_LABELS.get(chain, chain)}: {message}" for chain, message in errors.items()
                )
                self._log_event(
                    pending, "system", "Market scan failed",
                    f"Discovery scan could not reach a live data source ({detail}). Watchlist unchanged; "
                    f"retrying in {int(config.DISCOVERY_RETRY_SEC)}s. No trades are simulated on stale marks.",
                    level="warning", agent="Scout", meta={"stage": "discovery"},
                )
                return f"discovery: {detail}"
            if by_chain:
                rejected_count = _rejected_total()
                self.meta["last_discovery_at"] = fetched_at
                self.meta["next_discovery_at"] = now + config.DISCOVERY_INTERVAL_SEC
                message = (
                    f"Watchlist refreshed: nothing met the desk minimums ({len(self.tokens)} tokens carried; "
                    f"{rejected_count} {screened_word} screened out). "
                    f"Next discovery in {int(config.DISCOVERY_INTERVAL_SEC / 60)} min."
                )
                self._log_event(
                    pending, "system", "Market scan complete", message, agent="Scout",
                    meta={"admitted": [], "screened_out": rejected_count},
                )
            return None

        self.cooldowns = {
            token_id: expiry for token_id, expiry in self.cooldowns.items()
            if expiry > now and token_id in self.tokens
        }
        rejected_count = _rejected_total()
        self.meta["last_discovery_at"] = fetched_at
        if errors:
            self.meta["next_discovery_at"] = now + config.DISCOVERY_RETRY_SEC
            detail = "; ".join(
                f"{config.CHAIN_LABELS.get(chain, chain)}: {message}" for chain, message in errors.items()
            )
            partial_word = "pools" if dex_only else "market candidates"
            message = (
                f"Watchlist refreshed: {' + '.join(notes)} admitted ({len(self.tokens)} tokens monitored; "
                f"{rejected_count} {partial_word} screened out). Partial discovery failure — {detail}. "
                f"Retrying discovery in {int(config.DISCOVERY_RETRY_SEC)}s."
            )
            self._log_event(
                pending, "system", "Market scan complete", message, level="warning", agent="Scout",
                meta={"admitted": notes, "screened_out": rejected_count, "partial": True},
            )
            return f"partial discovery: {detail}"

        self.meta["next_discovery_at"] = now + config.DISCOVERY_INTERVAL_SEC
        message = (
            f"Watchlist refreshed: {' + '.join(notes)} admitted ({len(self.tokens)} tokens monitored; "
            f"{rejected_count} {screened_word} screened out). "
            f"Next discovery in {int(config.DISCOVERY_INTERVAL_SEC / 60)} min."
        )
        self._log_event(
            pending, "system", "Market scan complete", message, agent="Scout",
            meta={"admitted": notes, "screened_out": rejected_count},
        )
        return None

    def _log_discovery_rejections_locked(
        self,
        pending: list[dict[str, Any]],
        chain: str,
        chain_label: str,
        rejected_items: list[Any],
    ) -> None:
        for rejected in rejected_items:
            if not isinstance(rejected, dict):
                continue
            symbol = rejected.get("symbol") or "?"
            asset_class = rejected.get("asset_class") or config.ASSET_CLASS_BY_GROUP.get(chain, "dex")
            self._log_event(
                pending, "rejected", f"Rejected · {symbol}",
                f"Scout screened out {symbol} on {chain_label}: "
                f"{rejected.get('reason') or 'did not meet desk minimums'}.",
                level="warning",
                token={"id": rejected.get("token_id"), "symbol": symbol, "chain": chain, "asset_class": asset_class},
                action="SCREENED_OUT", agent="Scout",
                meta={
                    "stage": "discovery",
                    "code": rejected.get("code"),
                    "metrics": rejected.get("metrics") or {},
                },
            )

    def _apply_refresh_locked(
        self, refresh: dict[str, Any] | None, refresh_error: str | None, now: float
    ) -> str | None:
        parts: list[str] = []
        if isinstance(refresh, dict):
            rf_at = min(_num(refresh.get("fetched_at"), now), now)
            quotes = refresh.get("quotes") or {}
            for token_id, quote in quotes.items():
                token = self.tokens.get(token_id)
                if token is None or not isinstance(quote, dict):
                    continue
                self._merge_market_fields(token, quote, from_discovery=False)
                stamp = min(_num(quote.get("updated_at"), rf_at), now)
                if stamp <= 0:
                    stamp = rf_at
                token["updated_at"] = stamp
                # When the desk last heard from the feed, independent of how old
                # the underlying bar/close is (closed FX keeps its last close).
                token["quote_received_at"] = rf_at
                if quote.get("source"):
                    token["source"] = str(quote["source"])
                elif not token.get("source"):
                    token["source"] = "dexscreener" if _token_class(token) == "dex" else "unknown"
                self._append_sample_locked(token, stamp, _num(token.get("price")))
            for chain, message in (refresh.get("errors") or {}).items():
                parts.append(f"{config.CHAIN_LABELS.get(chain, chain)} marks: {message}")
            missing = refresh.get("missing") or []
            if missing and not parts:
                groups_missing: dict[str, list[str]] = {}
                for tid in missing:
                    item = self.tokens.get(tid)
                    if item is None:
                        continue
                    groups_missing.setdefault(_token_class(item), []).append(str(item.get("symbol") or "?"))
                missing_labels = {
                    "dex": "no fresh DexScreener pair for ",
                    "crypto": "no fresh Binance quote for ",
                    "forex": "no fresh Yahoo Finance quote for ",
                }
                for cls in config.ASSET_CLASSES:
                    symbols = groups_missing.get(cls) or []
                    if not symbols:
                        continue
                    shown = ", ".join(symbols[:4]) + ("…" if len(symbols) > 4 else "")
                    parts.append(missing_labels[cls] + shown)
        if refresh_error:
            parts.insert(0, f"mark refresh: {refresh_error}")
        return "; ".join(parts) if parts else None

    def _closed_decision_locked(self, token: dict[str, Any], now: float) -> dict[str, Any]:
        return {
            "action": "CLOSED",
            "label": "Market closed",
            "executed": False,
            "reason": _closed_market_reason(token, now),
            "conviction": token.get("conviction"),
            "reason_code": "market_closed",
            "updated_at": now,
        }

    def _finish_stale_cycle_locked(self, now: float, pending: list[dict[str, Any]]) -> bool:
        closed_ids: set[str] = set()
        for token in self.tokens.values():
            if _is_forex_closed(token):
                closed_ids.add(str(token.get("id")))
                token["decision"] = self._closed_decision_locked(token, now)
                token["decision_at"] = now
                continue
            age = max(0.0, now - _num(token.get("updated_at")))
            token["decision"] = {
                "action": "STALE",
                "label": "Stale quote",
                "executed": False,
                "reason": (
                    f"Quote is {int(age)}s old (limit {int(config.STALE_AFTER_SEC)}s). "
                    "Capital is frozen for this token until a fresh mark arrives."
                ),
                "conviction": token.get("conviction"),
                "updated_at": now,
            }
            token["decision_at"] = now
        self._closed_ids = closed_ids
        if not self._stale_mode:
            cause = self.meta.get("last_error") or "market data unavailable"
            if self.tokens:
                self._log_event(
                    pending, "system", "Trading paused — stale marks",
                    f"No fresh market marks within {int(config.STALE_AFTER_SEC)}s. The council will not evaluate "
                    f"stale prices, and no entries, exits or fees are simulated until data returns. Cause: {cause}",
                    level="warning", agent="Guardian",
                )
            else:
                self._log_event(
                    pending, "system", "Waiting for market data",
                    f"No watchlist yet and discovery has not succeeded ({cause}). Retrying automatically; "
                    "no simulated trades are made without live prices.",
                    level="warning", agent="Scout",
                )
            self._stale_mode = True
        self.meta["cycle_number"] = int(self.meta.get("cycle_number", 0)) + 1
        self.meta["last_cycle_at"] = now
        self.meta["next_cycle_at"] = now + config.CYCLE_INTERVAL_SEC
        self.meta["status"] = "degraded"
        return self._finish_locked(pending)

    # ------------------------------------------------------------------
    # The council: evaluate, exit, rank, gate, enter, log
    # ------------------------------------------------------------------
    def _run_council_locked(self, now: float, fresh_ids: set[str], pending: list[dict[str, Any]]) -> None:
        positions_by_token = {pos.get("token_id"): pos for pos in self.positions.values()}
        # Closed FX pairs are not evaluated: no entries, exits or stop fills.
        closed_ids = {tid for tid, token in self.tokens.items() if _is_forex_closed(token)}
        self._closed_ids = set(closed_ids)
        evals: dict[str, dict[str, Any]] = {}
        for token_id in self.tokens:
            if token_id not in fresh_ids or token_id in closed_ids:
                continue
            token = self.tokens[token_id]
            evals[token_id] = evaluate_token(token, positions_by_token.get(token_id), now)

        decisions: dict[str, dict[str, Any]] = {}

        # ---- 1. Exits first: hard stop-losses, then broken theses ----------
        for pos in sorted(list(self.positions.values()), key=lambda item: _num(item.get("opened_at"))):
            token_id = pos.get("token_id")
            token = self.tokens.get(token_id)
            evaluation = evals.get(token_id)
            if token is None or evaluation is None:
                continue
            mark = _num(token.get("price"))
            allocator = evaluation["opinions"]["allocator"]
            symbol = token.get("symbol") or "?"
            reason_code: str | None = None
            trigger: str | None = None
            reason = ""
            entry_price = _num(pos.get("entry_price"))
            stop_price = _num(pos.get("stop_price"))

            if mark <= stop_price:
                reason_code = "stop_loss"
                trigger = "Guardian"
                pct_from_entry = ((mark / entry_price) - 1.0) * 100.0 if entry_price > 0 else 0.0
                position_stop_pct = _position_stop_pct(pos, self._stop_loss_pct_locked())
                reason = (
                    f"Hard stop-loss triggered: observed mark {_fmt_price(mark)} is {_fmt_pct(pct_from_entry, 1)} from the "
                    f"entry mark, at or below the −{_fmt_stop_pct(position_stop_pct)}% stop at {_fmt_price(stop_price)}. "
                    "Exiting the full position at the observed mark."
                )
            elif allocator.get("stance") == "exit":
                reason_code = "thesis_exit"
                trigger = "Allocator"
                reason = allocator.get("summary") or "Thesis broken; exit proposed by the Allocator."

            if reason_code is not None and trigger is not None:
                label = "Stopped out" if reason_code == "stop_loss" else "Thesis exit"
                decisions[token_id] = {
                    "action": "EXIT", "label": label, "executed": True, "reason": reason,
                    "conviction": evaluation["conviction"], "reason_code": reason_code, "updated_at": now,
                }
                self._log_event(
                    pending, "decision", f"Exit · {symbol}", reason, level="warning", token=token,
                    action="EXIT", agent=trigger,
                    meta={"executed": True, "reason_code": reason_code, "conviction": evaluation["conviction"]},
                )
                self._execute_exit_locked(pos, token, mark, now, reason_code, reason, trigger, pending)

        # ---- 2. Entries: rank qualified setups, then ask Guardian ----------
        held_ids = {pos.get("token_id") for pos in self.positions.values()}
        candidates = [
            token_id for token_id, evaluation in evals.items()
            if token_id not in held_ids and evaluation["opinions"]["allocator"].get("stance") == "enter"
        ]
        candidates.sort(
            key=lambda token_id: (
                evals[token_id]["conviction"],
                _num(self.tokens[token_id].get("liquidity_usd")),
            ),
            reverse=True,
        )
        for token_id in candidates:
            token = self.tokens[token_id]
            evaluation = evals[token_id]
            allocator = evaluation["opinions"]["allocator"]
            symbol = token.get("symbol") or "?"
            approved, gate_reason, sizing = self._guardian_gate_locked(token, now)
            if not approved:
                code = str(sizing.get("code") or "blocked")
                evaluation["opinions"]["guardian"] = guardian_blocked_opinion(gate_reason, code)
                decisions[token_id] = {
                    "action": "REJECT", "label": "Risk blocked", "executed": False, "reason": gate_reason,
                    "conviction": evaluation["conviction"], "reason_code": code, "updated_at": now,
                }
                self._log_event(
                    pending, "decision", f"Reject · {symbol}",
                    f"Allocator proposed an entry (conviction {evaluation['conviction']:+.0f}), "
                    f"but Guardian blocked it: {gate_reason}",
                    level="warning", token=token, action="REJECT", agent="Allocator",
                    meta={"executed": False, "reason_code": code, "conviction": evaluation["conviction"]},
                )
                self._log_event(
                    pending, "rejected", f"Rejected · {symbol}",
                    f"Guardian risk gate: {gate_reason}",
                    level="warning", token=token, action="BLOCKED", agent="Guardian",
                    meta={"stage": "risk_gate", "code": code, "conviction": evaluation["conviction"]},
                )
                continue

            evaluation["opinions"]["guardian"] = guardian_approved_opinion(
                sizing["allocation"],
                stop_loss_pct=_num(sizing.get("stop_loss_pct"), self._stop_loss_pct_locked()),
                stop_price=_num(sizing.get("stop_price")),
            )
            cash_before = _num(sizing.get("cash_before"))
            entry_reason = str(allocator.get("summary") or "Setup qualified.")
            reason = (
                f"{entry_reason} Guardian approved a {_fmt_usd(sizing['allocation'])} paper debit "
                f"(≤50% of the {_fmt_usd(cash_before)} cash available before entry)."
            )
            decisions[token_id] = {
                "action": "ENTER", "label": "Entered", "executed": True, "reason": reason,
                "conviction": evaluation["conviction"], "reason_code": "entry", "updated_at": now,
            }
            self._log_event(
                pending, "decision", f"Buy · {symbol}", reason, level="positive", token=token,
                action="ENTER", agent="Allocator",
                meta={
                    "executed": True, "conviction": evaluation["conviction"],
                    "allocation": sizing["allocation"], "fee": sizing["fee"], "reason_code": "entry",
                },
            )
            self._execute_entry_locked(token, sizing, now, evaluation["conviction"], entry_reason, pending)
            held_ids.add(token_id)

        # ---- 3. Everything else gets a logged WATCH / HOLD / REJECT --------
        for token_id in self.tokens:
            if token_id not in evals or token_id in decisions:
                continue
            token = self.tokens[token_id]
            evaluation = evals[token_id]
            allocator = evaluation["opinions"]["allocator"]
            symbol = token.get("symbol") or "?"
            if token_id in held_ids:
                reason = str(allocator.get("summary") or (
                    "Position remains within its risk limits; "
                    f"{_fmt_stop_pct(self._stop_loss_pct_locked())}% stop stays active."
                ))
                decisions[token_id] = {
                    "action": "HOLD", "label": "Hold", "executed": False, "reason": reason,
                    "conviction": evaluation["conviction"], "reason_code": "hold", "updated_at": now,
                }
                self._log_event(
                    pending, "decision", f"Hold · {symbol}", reason, level="info", token=token,
                    action="HOLD", agent="Allocator",
                    meta={"executed": False, "conviction": evaluation["conviction"], "reason_code": "hold"},
                )
            elif allocator.get("stance") == "reject":
                reason = str(allocator.get("summary") or "Declined by the council.")
                decisions[token_id] = {
                    "action": "REJECT", "label": "Declined", "executed": False, "reason": reason,
                    "conviction": evaluation["conviction"], "reason_code": "council", "updated_at": now,
                }
                self._log_event(
                    pending, "decision", f"Reject · {symbol}", reason, level="warning", token=token,
                    action="REJECT", agent="Allocator",
                    meta={"executed": False, "conviction": evaluation["conviction"], "reason_code": "council"},
                )
                self._log_event(
                    pending, "rejected", f"Rejected · {symbol}",
                    f"Council declined {symbol}: {reason}",
                    level="warning", token=token, action="DECLINED", agent="Allocator",
                    meta={"stage": "council", "code": "council", "conviction": evaluation["conviction"]},
                )
            else:
                reason = str(allocator.get("summary") or "No qualified setup.")
                decisions[token_id] = {
                    "action": "WATCH", "label": "Watch", "executed": False, "reason": reason,
                    "conviction": evaluation["conviction"], "reason_code": "watch", "updated_at": now,
                }
                self._log_event(
                    pending, "decision", f"Watch · {symbol}", reason, level="info", token=token,
                    action="WATCH", agent="Allocator",
                    meta={"executed": False, "conviction": evaluation["conviction"], "reason_code": "watch"},
                )

        # ---- 4. Store opinions and decisions on every token ----------------
        for token_id, evaluation in evals.items():
            token = self.tokens.get(token_id)
            if token is None:
                continue
            token["opinions"] = evaluation["opinions"]
            token["conviction"] = evaluation["conviction"]
            token["metrics"] = {
                "momentum": evaluation["momentum"],
                "flow": evaluation["flow"],
                "quality": evaluation["quality"],
                "risk": evaluation["risk"],
                "allocator_stance": evaluation["allocator_stance"],
                "sentinel_stance": evaluation["sentinel_stance"],
            }
            token["decision"] = decisions[token_id]
            token["decision_at"] = now
            token["last_eval_at"] = now

        for token_id, token in self.tokens.items():
            if token_id in evals:
                continue
            if _is_forex_closed(token):
                previous = token.get("decision") or {}
                decision = self._closed_decision_locked(token, now)
                token["decision"] = decision
                token["decision_at"] = now
                if previous.get("action") != "CLOSED":
                    # One ledger line per pair when its session closes, not one
                    # every cycle for as long as the weekend lasts.
                    self._log_event(
                        pending, "decision", f"Market closed · {token.get('symbol') or '?'}",
                        decision["reason"], level="info", token=token, action="CLOSED", agent="Scout",
                        meta={"executed": False, "reason_code": "market_closed", "conviction": token.get("conviction")},
                    )
                continue
            age = max(0.0, now - _num(token.get("updated_at")))
            token["decision"] = {
                "action": "STALE",
                "label": "Stale quote",
                "executed": False,
                "reason": (
                    f"Quote is {int(age)}s old (limit {int(config.STALE_AFTER_SEC)}s). "
                    "Capital is frozen for this token until a fresh mark arrives."
                ),
                "conviction": token.get("conviction"),
                "updated_at": now,
            }
            token["decision_at"] = now

        self.cooldowns = {
            token_id: expiry for token_id, expiry in self.cooldowns.items()
            if expiry > now and token_id in self.tokens
        }
        self._append_equity_locked(now)

    def _guardian_gate_locked(self, token: dict[str, Any], now: float) -> tuple[bool, str, dict[str, Any]]:
        token_id = token.get("id")
        symbol = token.get("symbol") or "?"
        if len(self.positions) >= config.MAX_POSITIONS:
            return False, (
                f"Portfolio full: {len(self.positions)}/{config.MAX_POSITIONS} position slots are in use."
            ), {"code": "position_limit"}
        if any(pos.get("token_id") == token_id for pos in self.positions.values()):
            return False, (
                f"Already holding {symbol}; the desk does not add to an existing position."
            ), {"code": "already_held"}
        cooldown_until = _num(self.cooldowns.get(token_id))
        if cooldown_until > now:
            remaining = int(math.ceil(cooldown_until - now))
            return False, (
                f"Cooldown active: {symbol} was exited recently; {remaining}s remain before re-entry is allowed."
            ), {"code": "cooldown"}
        cash = _num(self.account.get("cash"))
        allocation = cash * config.MAX_POSITION_PCT
        if allocation < config.MIN_ALLOCATION_USD:
            return False, (
                f"Cash {_fmt_usd(cash)} leaves a maximum debit of {_fmt_usd(allocation)}, "
                f"below the {_fmt_usd(config.MIN_ALLOCATION_USD)} minimum."
            ), {"code": "capital"}
        price = _num(token.get("price"))
        if price <= 0:
            return False, "No valid mark is available for sizing.", {"code": "invalid_price"}
        fee = allocation * config.FEE_RATE / (1.0 + config.FEE_RATE)
        notional = allocation - fee
        if notional <= 0:
            return False, "Sizing produced zero notional.", {"code": "capital"}
        quantity = notional / price
        stop_pct = self._stop_loss_pct_locked()
        stop_price = price * (1.0 - stop_pct / 100.0)
        return True, "", {
            "cash_before": cash,
            "allocation": allocation,
            "fee": fee,
            "notional": notional,
            "quantity": quantity,
            "price": price,
            "stop_price": stop_price,
            "stop_loss_pct": stop_pct,
        }

    def _execute_entry_locked(
        self,
        token: dict[str, Any],
        sizing: dict[str, Any],
        now: float,
        conviction: float,
        entry_reason: str,
        pending: list[dict[str, Any]],
    ) -> dict[str, Any]:
        symbol = token.get("symbol") or "?"
        price = _num(sizing["price"])
        allocation = _num(sizing["allocation"])
        fee = _num(sizing["fee"])
        notional = _num(sizing["notional"])
        quantity = _num(sizing["quantity"])
        stop_price = _num(sizing["stop_price"])
        stop_pct = _num(sizing.get("stop_loss_pct"), self._stop_loss_pct_locked())
        cash_before = _num(sizing.get("cash_before"))
        position_id = "pos_" + uuid.uuid4().hex[:10]
        position = {
            "id": position_id,
            "token_id": token["id"],
            "symbol": symbol,
            "name": token.get("name") or symbol,
            "chain": token.get("chain"),
            "asset_class": _token_class(token),
            "venue": token.get("venue") or token.get("dex") or "",
            "venue_name": token.get("venue_name") or token.get("dex_name") or "",
            "image_url": token.get("image_url") or "",
            "pair_url": token.get("pair_url") or "",
            "dex_name": token.get("dex_name") or "",
            "quote_symbol": token.get("quote_symbol") or "USD",
            "opened_at": now,
            "entry_price": price,
            "quantity": quantity,
            "entry_notional": notional,
            "entry_fee": fee,
            "entry_spend": allocation,
            "stop_price": stop_price,
            "stop_loss_pct": stop_pct,
            "mark_price": price,
            "conviction_at_entry": conviction,
            "entry_reason": entry_reason,
        }
        self.positions[position_id] = position
        self.account["cash"] = round(_num(self.account.get("cash")) - allocation, 10)
        self.account["fees_paid"] = _num(self.account.get("fees_paid")) + fee

        entry_message = (
            f"Paper buy: {_fmt_qty(quantity)} {symbol} at {_fmt_price(price)}. Debit {_fmt_usd(allocation)} = "
            f"{_fmt_usd(notional)} notional + {_fmt_usd(fee)} fee. Hard stop registered at {_fmt_price(stop_price)} "
            f"(−{_fmt_stop_pct(stop_pct)}%). The debit is 50% of the {_fmt_usd(cash_before)} cash available before entry."
        )
        self._log_event(
            pending, "entry", f"Entry filled · {symbol}", entry_message, level="positive", token=token,
            action="BUY", amount=-allocation, agent="Allocator",
            meta={
                "position_id": position_id, "price": price, "quantity": quantity, "notional": notional,
                "fee": fee, "allocation": allocation, "stop_price": stop_price, "stop_loss_pct": stop_pct,
                "conviction": conviction, "cash_before": cash_before,
                "max_position_pct": config.MAX_POSITION_PCT * 100.0,
            },
        )
        fee_message = (
            f"Entry fee at {config.FEE_RATE * 100:.2f}% of the {_fmt_usd(notional)} notional: {_fmt_usd(fee)}. "
            f"Included in the {_fmt_usd(allocation)} paper debit."
        )
        self._log_event(
            pending, "fee", f"Entry fee · {symbol}", fee_message, level="info", token=token,
            action="ENTRY_FEE", amount=-fee, agent="Guardian",
            meta={
                "fee_kind": "entry", "position_id": position_id, "rate": config.FEE_RATE,
                "basis": notional, "fee": fee,
            },
        )
        return position

    def _execute_exit_locked(
        self,
        pos: dict[str, Any],
        token: dict[str, Any],
        price: float,
        now: float,
        reason_code: str,
        reason: str,
        trigger_agent: str,
        pending: list[dict[str, Any]],
    ) -> dict[str, Any]:
        symbol = token.get("symbol") or pos.get("symbol") or "?"
        position_id = str(pos.get("id"))
        token_id = str(pos.get("token_id"))
        quantity = _num(pos.get("quantity"))
        entry_price = _num(pos.get("entry_price"))
        entry_spend = _num(pos.get("entry_spend"))
        entry_fee = _num(pos.get("entry_fee"))
        entry_notional = _num(pos.get("entry_notional"))
        gross = quantity * price
        exit_fee = gross * config.FEE_RATE
        net = gross - exit_fee
        pnl = net - entry_spend
        pnl_pct = (pnl / entry_spend * 100.0) if entry_spend > 0 else 0.0
        price_return = ((price / entry_price) - 1.0) * 100.0 if entry_price > 0 else 0.0

        self.positions.pop(position_id, None)
        self.account["cash"] = round(_num(self.account.get("cash")) + net, 10)
        self.account["fees_paid"] = _num(self.account.get("fees_paid")) + exit_fee
        self.account["realized_pnl"] = _num(self.account.get("realized_pnl")) + pnl
        if pnl > 1e-9:
            self.account["wins"] = int(_num(self.account.get("wins"))) + 1
        elif pnl < -1e-9:
            self.account["losses"] = int(_num(self.account.get("losses"))) + 1
        else:
            self.account["scratches"] = int(_num(self.account.get("scratches"))) + 1
        self.cooldowns[token_id] = now + config.COOLDOWN_SEC

        trade_id = "trd_" + uuid.uuid4().hex[:10]
        trade = {
            "id": trade_id,
            "position_id": position_id,
            "token_id": token_id,
            "symbol": symbol,
            "name": token.get("name") or pos.get("name") or symbol,
            "chain": token.get("chain") or pos.get("chain"),
            "asset_class": _token_class(token) if token else str(pos.get("asset_class") or "dex"),
            "venue": token.get("venue") or token.get("dex") or pos.get("venue") or "",
            "venue_name": token.get("venue_name") or token.get("dex_name") or pos.get("venue_name") or "",
            "image_url": token.get("image_url") or pos.get("image_url") or "",
            "pair_url": token.get("pair_url") or pos.get("pair_url") or "",
            "opened_at": _num(pos.get("opened_at")),
            "closed_at": now,
            "duration_sec": max(0.0, now - _num(pos.get("opened_at"), now)),
            "entry_price": entry_price,
            "exit_price": price,
            "quantity": quantity,
            "entry_notional": entry_notional,
            "entry_fee": entry_fee,
            "entry_spend": entry_spend,
            "exit_gross": gross,
            "exit_fee": exit_fee,
            "exit_net": net,
            "realized_pnl": pnl,
            "realized_pct": pnl_pct,
            "price_return_pct": price_return,
            "stop_loss_pct": _position_stop_pct(pos, self._stop_loss_pct_locked()),
            "reason_code": reason_code,
            "reason": reason,
            "trigger_agent": trigger_agent,
        }
        self.trade_history.insert(0, trade)
        if len(self.trade_history) > config.TRADE_HISTORY_MAX:
            del self.trade_history[config.TRADE_HISTORY_MAX:]

        kind_label = {
            "stop_loss": "Hard stop-loss", "thesis_exit": "Thesis exit", "manual": "Manual override",
            "session_stop": "Session stop",
        }.get(reason_code, reason_code)
        exit_message = (
            f"Paper sell: {_fmt_qty(quantity)} {symbol} at {_fmt_price(price)}. Gross {_fmt_usd(gross)} − "
            f"{_fmt_usd(exit_fee)} exit fee = {_fmt_usd(net)} net proceeds. Realized P&L {_fmt_signed_usd(pnl)} "
            f"({_fmt_pct(pnl_pct, 2)}) after both fees; price return {_fmt_pct(price_return, 2)} from entry. Trigger: {kind_label}."
        )
        self._log_event(
            pending, "exit", f"Exit filled · {symbol}", exit_message,
            level="negative" if pnl < 0 else "positive", token=token, action="SELL", amount=gross,
            agent=trigger_agent,
            meta={
                "trade_id": trade_id, "position_id": position_id, "price": price, "quantity": quantity,
                "gross": gross, "exit_fee": exit_fee, "net": net, "pnl": pnl, "pnl_pct": pnl_pct,
                "price_return_pct": price_return, "reason_code": reason_code, "entry_spend": entry_spend,
                "entry_fee": entry_fee,
            },
        )
        fee_message = (
            f"Exit fee at {config.FEE_RATE * 100:.2f}% of the {_fmt_usd(gross)} gross proceeds: {_fmt_usd(exit_fee)}. "
            "Deducted from paper proceeds."
        )
        self._log_event(
            pending, "fee", f"Exit fee · {symbol}", fee_message, level="info", token=token,
            action="EXIT_FEE", amount=-exit_fee, agent="Guardian",
            meta={
                "fee_kind": "exit", "position_id": position_id, "trade_id": trade_id,
                "rate": config.FEE_RATE, "basis": gross, "fee": exit_fee,
            },
        )
        return trade

    def _append_equity_locked(self, now: float) -> None:
        deployed = 0.0
        for pos in self.positions.values():
            token = self.tokens.get(pos.get("token_id")) or {}
            mark = _num(token.get("price"), _num(pos.get("mark_price")))
            deployed += _num(pos.get("quantity")) * mark
        equity = _num(self.account.get("cash")) + deployed
        if self.equity_curve and abs(_num(self.equity_curve[-1].get("t")) - now) < 1.0:
            self.equity_curve[-1] = {"t": now, "equity": equity}
        else:
            self.equity_curve.append({"t": now, "equity": equity})
        if len(self.equity_curve) > config.EQUITY_CURVE_MAX:
            del self.equity_curve[: len(self.equity_curve) - config.EQUITY_CURVE_MAX]


