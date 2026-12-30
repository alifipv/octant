"""Local HTTP server + server-sent events for the Octant dashboard.

Everything here is read-mostly: static assets, the live state snapshot, the
audit ledger, an SSE stream and a handful of operator controls. There are no
outbound order endpoints anywhere in this project.
"""

from __future__ import annotations

import csv
import io
import json
import os
import queue
import sys
import threading
import time
import traceback
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import __version__, config
from .desk import DeskError, TradingDesk

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = PROJECT_ROOT / "static"

CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".txt": "text/plain; charset=utf-8",
    ".webmanifest": "application/manifest+json",
}

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
    "Cross-Origin-Opener-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'none'; "
        "script-src 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' https: data:; "
        "font-src 'self'; "
        "connect-src 'self'; "
        "base-uri 'none'; "
        "form-action 'none'; "
        "frame-ancestors 'none'"
    ),
}

MAX_BODY_BYTES = 16_384
ACCESS_LOG = bool(os.environ.get("OCTANT_ACCESS_LOG"))


# ---------------------------------------------------------------------------
# Server-sent events fan-out
# ---------------------------------------------------------------------------
class SSEHub:
    """Fan out desk snapshots to connected dashboards without ever blocking."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[Any]] = set()
        self._closed = False
        self._last: str | None = None
        self._last_seq = 0
        self._seq_lock = threading.Lock()

    def publish(self, snapshot: dict[str, Any]) -> None:
        try:
            payload = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            return
        with self._seq_lock:
            self._last_seq += 1
            seq = self._last_seq
        message = {"type": "snapshot", "seq": seq, "data": snapshot}
        with self._lock:
            if self._closed:
                return
            self._last = payload
            subscribers = list(self._subscribers)
        for sub in subscribers:
            try:
                if sub.full():
                    try:
                        sub.get_nowait()
                    except queue.Empty:
                        pass
                sub.put_nowait(message)
            except queue.Full:
                pass

    def subscribe(self) -> tuple[queue.Queue[Any], str | None, int]:
        sub: queue.Queue[Any] = queue.Queue(maxsize=4)
        with self._lock:
            self._subscribers.add(sub)
            last = self._last
            seq = self._last_seq
        return sub, last, seq

    def unsubscribe(self, sub: queue.Queue[Any]) -> None:
        with self._lock:
            self._subscribers.discard(sub)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            subscribers = list(self._subscribers)
            self._subscribers.clear()
        for sub in subscribers:
            try:
                sub.put_nowait(None)
            except queue.Full:
                try:
                    sub.get_nowait()
                except queue.Empty:
                    pass
                try:
                    sub.put_nowait(None)
                except queue.Full:
                    pass

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


# ---------------------------------------------------------------------------
# Ledger export helpers
# ---------------------------------------------------------------------------
def filter_ledger(
    events: list[dict[str, Any]],
    types: set[str] | None,
    limit: int,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return newest-first events matching ``types`` (and optional session) capped to ``limit``."""
    if limit <= 0:
        return []
    selected: list[dict[str, Any]] = []
    for event in reversed(events):
        if types and str(event.get("type")) not in types:
            continue
        if session_id and str(event.get("session_id") or "") != session_id:
            continue
        selected.append(event)
        if len(selected) >= limit:
            break
    return selected


def session_filter(query: dict[str, list[str]]) -> str | None:
    raw = (query.get("session_id") or query.get("session") or [""])[0].strip()
    return raw or None


def ledger_to_csv(events: list[dict[str, Any]]) -> str:
    """Chronological CSV export of the append-only ledger."""
    buffer = io.StringIO()
    fields = [
        "id", "ts", "iso", "type", "level", "action", "title", "message", "agent",
        "token_id", "symbol", "chain", "amount", "meta_json",
    ]
    writer = csv.DictWriter(buffer, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
    writer.writeheader()
    for event in events:
        meta = event.get("meta")
        writer.writerow({
            "id": event.get("id", ""),
            "ts": event.get("ts", ""),
            "iso": event.get("iso", ""),
            "type": event.get("type", ""),
            "level": event.get("level", ""),
            "action": event.get("action") or "",
            "title": event.get("title", ""),
            "message": event.get("message", ""),
            "agent": event.get("agent") or "",
            "token_id": event.get("token_id") or "",
            "symbol": event.get("symbol") or "",
            "chain": event.get("chain") or "",
            "amount": "" if event.get("amount") is None else event.get("amount"),
            "meta_json": json.dumps(meta, ensure_ascii=False, separators=(",", ":")) if meta else "",
        })
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# HTTP server
# ---------------------------------------------------------------------------
class OctantHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address: tuple[str, int], desk: TradingDesk, hub: SSEHub, static_dir: Path):
        self.desk = desk
        self.hub = hub
        self.static_dir = static_dir.resolve()
        self.stopping = threading.Event()
        super().__init__(address, OctantRequestHandler)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionError, BrokenPipeError, ConnectionResetError, ConnectionAbortedError)):
            return
        if ACCESS_LOG or os.environ.get("OCTANT_DEBUG"):
            super().handle_error(request, client_address)


class OctantRequestHandler(BaseHTTPRequestHandler):
    server: OctantHTTPServer
    protocol_version = "HTTP/1.1"
    server_version = "Octant/" + __version__
    sys_version = ""

    # ---- logging -------------------------------------------------------
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002 - stdlib signature
        if ACCESS_LOG:
            sys.stderr.write("%s - %s\n" % (self.address_string(), format % args))

    def log_error(self, format: str, *args: Any) -> None:  # noqa: A002
        if ACCESS_LOG:
            super().log_error(format, *args)

    # ---- low-level response helpers -------------------------------------
    def _security_headers(self) -> None:
        for key, value in SECURITY_HEADERS.items():
            self.send_header(key, value)

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache: str = "no-store",
        extra_headers: dict[str, str] | None = None,
        head_only: bool = False,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self._security_headers()
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if not head_only and self.command != "HEAD":
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                self.close_connection = True

    def _send_json(
        self,
        status: int,
        payload: Any,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
        self._send_bytes(status, body, "application/json; charset=utf-8", extra_headers=extra_headers)

    def _send_error_json(self, status: int, message: str, code: str = "error") -> None:
        self._send_json(status, {"ok": False, "error": message, "code": code})

    def _not_found(self, message: str = "Not found") -> None:
        if urllib.parse.urlsplit(self.path).path.startswith("/api/"):
            self._send_error_json(404, message, "not_found")
        else:
            body = (message or "Not found").encode("utf-8")
            self._send_bytes(404, body, "text/plain; charset=utf-8")

    # ---- routing ---------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        try:
            self._route_get()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except Exception:
            self._handle_unexpected()

    def do_HEAD(self) -> None:  # noqa: N802
        self.do_GET()

    def do_POST(self) -> None:  # noqa: N802
        try:
            self._route_post()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except DeskError as exc:
            self._send_error_json(exc.status, str(exc), exc.code)
        except Exception:
            self._handle_unexpected()

    def _handle_unexpected(self) -> None:
        if ACCESS_LOG or os.environ.get("OCTANT_DEBUG"):
            traceback.print_exc()
        try:
            self._send_error_json(500, "Internal server error", "internal")
        except Exception:
            self.close_connection = True

    def _route_get(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(parsed.path)
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=False)

        if path in ("/", "/index.html"):
            self._serve_static_file("index.html", cache="no-store")
            return
        if path == "/favicon.ico":
            self._serve_static_file("favicon.ico", cache="public, max-age=86400")
            return
        if path.startswith("/static/"):
            self._serve_static_file(path[len("/static/"):])
            return
        if path == "/api/state":
            self._send_json(200, self.server.desk.snapshot)
            return
        if path == "/api/health":
            self._serve_health()
            return
        if path == "/api/stream":
            self._serve_stream()
            return
        if path == "/api/sessions":
            self._serve_sessions()
            return
        if path == "/api/ledger":
            self._serve_ledger(query)
            return
        if path == "/api/ledger/export":
            self._serve_ledger_export(query)
            return
        if path == "/api/rules":
            self._send_json(200, {"rules": config.RULES, "agents": self.server.desk.snapshot.get("agents", [])})
            return
        if path == "/api/config":
            self._send_json(200, self.server.desk.snapshot.get("config", {}))
            return
        self._not_found()

    # ---- static files ------------------------------------------------------
    def _serve_static_file(self, relative: str, cache: str | None = None) -> None:
        root = self.server.static_dir
        candidate = (root / relative.lstrip("/")).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            self._not_found("Not found")
            return
        if not candidate.is_file():
            self._not_found("Not found")
            return
        suffix = candidate.suffix.lower()
        content_type = CONTENT_TYPES.get(suffix, "application/octet-stream")
        if cache is None:
            if suffix in (".woff2", ".woff"):
                cache = "public, max-age=31536000, immutable"
            elif suffix in (".svg", ".png", ".ico"):
                cache = "public, max-age=3600"
            else:
                cache = "no-cache"
        try:
            body = candidate.read_bytes()
        except OSError:
            self._send_error_json(500, "Unable to read static asset", "static_read")
            return
        self._send_bytes(200, body, content_type, cache=cache)

    # ---- API: health -------------------------------------------------------
    def _serve_health(self) -> None:
        desk = self.server.desk
        snap = desk.snapshot
        meta = snap.get("meta", {})
        account = snap.get("account", {})
        session = snap.get("session") or {}
        sessions = snap.get("sessions") or []
        payload = {
            "ok": meta.get("status") in ("live", "starting", "degraded", "paused", "stopped"),
            "status": meta.get("status"),
            "paused": meta.get("paused"),
            "session_id": session.get("id"),
            "session_index": session.get("index"),
            "session_status": session.get("status"),
            "stop_loss_pct": session.get("stop_loss_pct"),
            "sessions_recorded": len(sessions),
            "mode": config.MODE,
            "paper_only": True,
            "version": __version__,
            "server_time": meta.get("server_time"),
            "cycle_number": meta.get("cycle_number"),
            "last_cycle_at": meta.get("last_cycle_at"),
            "last_market_at": meta.get("last_market_at"),
            "last_error": meta.get("last_error"),
            "tokens": len(snap.get("tokens", [])),
            "asset_classes": meta.get("asset_class_counts"),
            "fx_session_open": meta.get("fx_session_open"),
            "open_positions": account.get("open_positions"),
            "equity": account.get("equity"),
            "sse_clients": self.server.hub.subscriber_count,
            "ledger_events_total": snap.get("counters", {}).get("events_total"),
        }
        self._send_json(200, payload)

    # ---- API: sessions ------------------------------------------------------
    def _serve_sessions(self) -> None:
        data = self.server.desk.session_history()
        self._send_json(200, {"ok": True, **data})

    # ---- API: ledger -------------------------------------------------------
    def _serve_ledger(self, query: dict[str, list[str]]) -> None:
        store = self.server.desk.store
        all_events = store.read_ledger()
        types_raw = (query.get("type") or [""])[0]
        types = {part.strip().lower() for part in types_raw.split(",") if part.strip()} or None
        session_id = session_filter(query)
        try:
            limit = int((query.get("limit") or ["500"])[0])
        except ValueError:
            limit = 500
        limit = max(0, min(limit, 20_000))
        matching = [
            event for event in all_events
            if not session_id or str(event.get("session_id") or "") == session_id
        ]
        events = filter_ledger(all_events, types, limit, session_id)
        self._send_json(200, {
            "ok": True,
            "total": len(matching),
            "recorded_total": len(all_events),
            "returned": len(events),
            "types": sorted(types) if types else None,
            "session_id": session_id,
            "events": events,
        })

    def _serve_ledger_export(self, query: dict[str, list[str]]) -> None:
        store = self.server.desk.store
        all_events = store.read_ledger()
        types_raw = (query.get("type") or [""])[0]
        types = {part.strip().lower() for part in types_raw.split(",") if part.strip()} or None
        session_id = session_filter(query)
        events = [
            event for event in all_events
            if (not types or str(event.get("type")) in types)
            and (not session_id or str(event.get("session_id") or "") == session_id)
        ]
        fmt = (query.get("format") or ["csv"])[0].lower()
        stamp = time.strftime("%Y%m%d-%H%M%S", time.gmtime())
        headers = {"X-Ledger-Total": str(len(all_events)), "X-Ledger-Exported": str(len(events))}
        if fmt == "jsonl":
            lines = "".join(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n" for event in events)
            self._send_bytes(
                200, lines.encode("utf-8"), "application/x-ndjson; charset=utf-8",
                extra_headers={**headers, "Content-Disposition": f'attachment; filename="octant-ledger-{stamp}.jsonl"'},
            )
            return
        if fmt == "json":
            body = json.dumps({"exported_at": time.time(), "events": events}, ensure_ascii=False, indent=2).encode("utf-8")
            self._send_bytes(
                200, body, "application/json; charset=utf-8",
                extra_headers={**headers, "Content-Disposition": f'attachment; filename="octant-ledger-{stamp}.json"'},
            )
            return
        if fmt != "csv":
            self._send_error_json(400, "format must be csv, json or jsonl", "bad_request")
            return
        csv_text = ledger_to_csv(events)
        self._send_bytes(
            200, csv_text.encode("utf-8"), "text/csv; charset=utf-8",
            extra_headers={**headers, "Content-Disposition": f'attachment; filename="octant-ledger-{stamp}.csv"'},
        )

    # ---- API: SSE stream ---------------------------------------------------
    def _serve_stream(self) -> None:
        hub = self.server.hub
        sub, last_payload, _seq = hub.subscribe()
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-store, no-transform")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self._security_headers()
        self.end_headers()
        try:
            self.wfile.write(b"retry: 2500\n\n")
            self.wfile.flush()
            if last_payload is None:
                last_payload = json.dumps(self.server.desk.snapshot, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            self.wfile.write(f"event: snapshot\ndata: {last_payload}\n\n".encode("utf-8"))
            self.wfile.flush()
            while not self.server.stopping.is_set():
                try:
                    message = sub.get(timeout=12.0)
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    continue
                if message is None:
                    break
                payload = json.dumps(message["data"], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                self.wfile.write(f"event: snapshot\ndata: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, OSError, ValueError):
            pass
        finally:
            hub.unsubscribe(sub)

    # ---- API: operator controls -------------------------------------------
    def _check_post_origin(self) -> bool:
        """Reject cross-site POSTs. Browsers always send Origin on cross-origin POSTs."""
        origin = self.headers.get("Origin")
        if origin is None:
            return True  # curl / non-browser clients on localhost
        host = (self.headers.get("Host") or "").strip().lower()
        parsed = urllib.parse.urlsplit(origin)
        origin_host = parsed.netloc.lower()
        if parsed.scheme not in ("http", "https") or not host or origin_host != host:
            self._send_error_json(403, "Cross-origin request rejected", "forbidden_origin")
            return False
        return True

    def _read_json_body(self) -> dict[str, Any] | None:
        content_type = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if content_type != "application/json":
            # Be forgiving for same-origin fetch with no body on simple actions? No: require JSON.
            self._send_error_json(415, "Content-Type must be application/json", "unsupported_media_type")
            return None
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length) if raw_length is not None else 0
        except ValueError:
            length = -1
        if length < 0 or length > MAX_BODY_BYTES:
            self.close_connection = True  # body is not consumed, so do not reuse the socket
            self._send_error_json(413 if length > MAX_BODY_BYTES else 400, "Invalid request body size", "bad_request")
            return None
        raw = self.rfile.read(length) if length else b"{}"
        if not raw.strip():
            return {}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_error_json(400, "Request body must be valid JSON", "invalid_json")
            return None
        if not isinstance(payload, dict):
            self._send_error_json(400, "Request body must be a JSON object", "invalid_json")
            return None
        return payload

    def _route_post(self) -> None:
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path not in ("/api/control", "/api/positions/close") and not path.startswith("/api/positions/"):
            self._not_found()
            return
        if not self._check_post_origin():
            return
        payload = self._read_json_body()
        if payload is None:
            return
        desk = self.server.desk
        if path == "/api/control":
            self._handle_control(payload)
            return
        if path == "/api/positions/close":
            position_id = str(payload.get("position_id") or payload.get("id") or "").strip()
            if not position_id:
                self._send_error_json(400, "Missing position_id", "bad_request")
                return
            ok = self._run_desk_action(lambda: desk.close_position(position_id))
            if ok:
                self._send_json(200, {"ok": True, "action": "close", "position_id": position_id, "state": desk.snapshot})
            return
        if path.startswith("/api/positions/") and path.endswith("/close"):
            position_id = urllib.parse.unquote(path[len("/api/positions/"):-len("/close")]).strip("/")
            if not position_id or "/" in position_id:
                self._send_error_json(400, "Missing position id", "bad_request")
                return
            ok = self._run_desk_action(lambda: desk.close_position(position_id))
            if ok:
                self._send_json(200, {"ok": True, "action": "close", "position_id": position_id, "state": desk.snapshot})
            return
        self._not_found()

    def _run_desk_action(self, action: Any) -> bool:
        try:
            action()
            return True
        except DeskError as exc:
            self._send_error_json(exc.status, str(exc), exc.code)
            return False

    def _handle_control(self, payload: dict[str, Any]) -> None:
        action = str(payload.get("action") or "").strip().lower()
        desk = self.server.desk
        if action == "pause":
            desk.pause()
            self._send_json(200, {"ok": True, "action": "pause", "state": desk.snapshot})
        elif action == "resume":
            desk.resume()
            self._send_json(200, {"ok": True, "action": "resume", "state": desk.snapshot})
        elif action == "run":
            if desk.snapshot.get("meta", {}).get("paused"):
                # A run request while paused executes one cycle only; the desk stays paused afterwards.
                desk.request_cycle()
                self._send_json(200, {"ok": True, "action": "run", "note": "One-shot cycle queued while paused.", "state": desk.snapshot})
            else:
                desk.request_cycle()
                self._send_json(200, {"ok": True, "action": "run", "state": desk.snapshot})
        elif action == "stop_session":
            if payload.get("confirm") is not True:
                self._send_error_json(
                    400, "Stopping the session requires explicit confirmation (confirm: true).", "confirm_required"
                )
                return
            desk.stop_session()
            self._send_json(200, {"ok": True, "action": "stop_session", "state": desk.snapshot})
        elif action == "start_session":
            stop_loss_pct = payload.get("stop_loss_pct")
            desk.start_session(stop_loss_pct=stop_loss_pct)
            self._send_json(200, {"ok": True, "action": "start_session", "state": desk.snapshot})
        elif action == "reset":
            if payload.get("confirm") is not True:
                self._send_error_json(400, "Reset requires explicit confirmation (confirm: true).", "confirm_required")
                return
            desk.reset()
            self._send_json(200, {"ok": True, "action": "reset", "state": desk.snapshot})
        else:
            self._send_error_json(
                400, "Unknown action. Use pause, resume, run, stop_session, start_session or reset.", "unknown_action"
            )


def create_server(
    host: str,
    port: int,
    desk: TradingDesk,
    hub: SSEHub,
    static_dir: Path | None = None,
) -> OctantHTTPServer:
    return OctantHTTPServer((host, port), desk, hub, static_dir or STATIC_DIR)
