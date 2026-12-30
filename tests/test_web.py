"""HTTP/API/SSE tests against a real local server on an ephemeral port."""

from __future__ import annotations

import csv
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from octant import config
from octant.desk import TradingDesk
from octant.store import StateStore
from octant.web import SSEHub, create_server, ledger_to_csv
from tests.fakes import FakeClock, FakeProvider, meh


class WebTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.static_dir = self.root / "static"
        (self.static_dir / "fonts").mkdir(parents=True)
        (self.static_dir / "index.html").write_text("<!doctype html><html><head><title>Octant test</title></head><body><div id=\"app\"></div></body></html>", encoding="utf-8")
        (self.static_dir / "app.js").write_text("console.log('octant');\n", encoding="utf-8", newline="\n")
        (self.static_dir / "styles.css").write_text("body{color:#fff}\n", encoding="utf-8", newline="\n")
        (self.static_dir / "fonts" / "x.woff2").write_bytes(b"wOF2-test-font")
        (self.static_dir / "favicon.ico").write_bytes(b"\x00\x00\x01\x00icon")
        (self.root / "secret.txt").write_text("TOP SECRET", encoding="utf-8")

        self.clock = FakeClock()
        self.provider = FakeProvider(self.clock)
        self.store = StateStore(self.root / "data")
        self.hub = SSEHub()
        self.desk = TradingDesk(self.provider, self.store, clock=self.clock, on_update=self.hub.publish)
        self.server = create_server("127.0.0.1", 0, self.desk, self.hub, static_dir=self.static_dir)
        self.port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.addCleanup(self._shutdown)

    def _shutdown(self) -> None:
        self.server.stopping.set()
        self.hub.close()
        try:
            self.server.shutdown()
        except Exception:
            pass
        self.server.server_close()
        self.thread.join(timeout=3.0)
        self.desk.stop()

    # ---- helpers -----------------------------------------------------------
    def request(
        self,
        method: str,
        path: str,
        body: object | None = None,
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        hdrs = dict(headers or {})
        data: bytes | None = raw_body
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        request = urllib.request.Request(self.base + path, data=data, method=method, headers=hdrs)
        try:
            with self.opener.open(request, timeout=10) as response:
                return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
        except urllib.error.HTTPError as exc:
            try:
                payload = exc.read()
                return exc.code, {k.lower(): v for k, v in exc.headers.items()}, payload
            finally:
                exc.close()

    def get_json(self, path: str) -> tuple[int, dict]:
        status, headers, body = self.request("GET", path)
        self.assertIn("application/json", headers.get("content-type", ""))
        return status, json.loads(body.decode("utf-8"))

    def post_json(self, path: str, body: object, headers: dict[str, str] | None = None) -> tuple[int, dict]:
        status, resp_headers, payload = self.request("POST", path, body=body, headers=headers)
        self.assertIn("application/json", resp_headers.get("content-type", ""))
        return status, json.loads(payload.decode("utf-8"))


class StaticAndStateTests(WebTestBase):
    def test_index_and_static_assets_carry_security_headers(self) -> None:
        status, headers, body = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/html; charset=utf-8")
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertEqual(headers["x-content-type-options"], "nosniff")
        self.assertEqual(headers["x-frame-options"], "DENY")
        self.assertEqual(headers["referrer-policy"], "no-referrer")
        self.assertIn("default-src 'none'", headers["content-security-policy"])
        self.assertIn("script-src 'self'", headers["content-security-policy"])
        self.assertIn("frame-ancestors 'none'", headers["content-security-policy"])
        self.assertIn(b"Octant test", body)
        self.assertEqual(headers["content-length"], str(len(body)))

        status, headers, body = self.request("GET", "/index.html")
        self.assertEqual(status, 200)
        self.assertIn(b"Octant test", body)

        status, headers, body = self.request("GET", "/static/app.js")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/javascript; charset=utf-8")
        self.assertEqual(headers["cache-control"], "no-cache")
        self.assertEqual(body, b"console.log('octant');\n")

        status, headers, body = self.request("GET", "/static/styles.css")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/css; charset=utf-8")

        status, headers, body = self.request("GET", "/static/fonts/x.woff2")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "font/woff2")
        self.assertIn("immutable", headers["cache-control"])
        self.assertEqual(body, b"wOF2-test-font")

        status, headers, body = self.request("GET", "/favicon.ico")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "image/x-icon")

        # HEAD returns headers but no body.
        status, headers, body = self.request("HEAD", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertGreater(int(headers["content-length"]), 10)

    def test_missing_and_traversal_requests_are_rejected(self) -> None:
        status, headers, body = self.request("GET", "/nope")
        self.assertEqual(status, 404)
        self.assertIn("text/plain", headers["content-type"])
        self.assertNotIn(b"TOP SECRET", body)

        for path in ("/static/../secret.txt", "/static/%2e%2e/secret.txt", "/static/fonts/../../secret.txt", "/static/..%2fsecret.txt"):
            status, _, body = self.request("GET", path)
            self.assertEqual(status, 404, path)
            self.assertNotIn(b"TOP SECRET", body)

        status, headers, body = self.request("GET", "/static/missing.js")
        self.assertEqual(status, 404)
        self.assertIn("text/plain", headers["content-type"])

        status, payload = self.get_json("/api/does-not-exist")
        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "not_found")

    def test_state_rules_config_and_health_endpoints(self) -> None:
        status, headers, body = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(headers["cache-control"], "no-store")
        state = json.loads(body)
        for key in ("meta", "account", "positions", "tokens", "equity_curve", "ledger", "agents", "rules", "counters", "trade_history", "cooldowns", "config"):
            self.assertIn(key, state)
        self.assertEqual(state["account"]["cash"], 85.0)
        self.assertEqual(state["account"]["starting_balance"], 85.0)
        self.assertTrue(state["meta"]["paper_only"])
        self.assertEqual(state["meta"]["mode"], "paper")
        self.assertEqual(state["meta"]["status"], "starting")
        self.assertEqual(len(state["agents"]), 8)
        self.assertEqual(state["ledger"][0]["title"], "Paper desk armed")

        status, payload = self.get_json("/api/rules")
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["rules"]), len(config.RULES))
        self.assertEqual(len(payload["agents"]), 8)
        self.assertEqual(payload["agents"][0]["name"], "Scout")
        self.assertEqual(payload["agents"][7]["name"], "Guardian")

        status, payload = self.get_json("/api/config")
        self.assertEqual(status, 200)
        self.assertEqual(payload["max_positions"], 3)
        self.assertEqual(payload["max_position_pct"], 50.0)
        self.assertEqual(payload["stop_loss_pct"], 25.0)
        self.assertEqual(payload["fee_rate"], 0.0025)
        self.assertEqual(payload["starting_balance"], 85.0)

        status, payload = self.get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["status"], "starting")
        self.assertTrue(payload["paper_only"])
        self.assertEqual(payload["mode"], "paper")
        self.assertEqual(payload["cycle_number"], 0)
        self.assertEqual(payload["tokens"], 0)
        self.assertEqual(payload["open_positions"], 0)
        self.assertEqual(payload["equity"], 85.0)
        self.assertEqual(payload["sse_clients"], 0)
        self.assertEqual(payload["ledger_events_total"], 1)


class ControlTests(WebTestBase):
    def test_pause_resume_run_and_reset_controls(self) -> None:
        status, payload = self.post_json("/api/control", {"action": "pause"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "pause")
        self.assertTrue(payload["state"]["meta"]["paused"])
        self.assertEqual(payload["state"]["ledger"][0]["title"], "Desk paused")
        status, state = self.get_json("/api/state")
        self.assertTrue(state["meta"]["paused"])

        # A paused desk refuses to run a real cycle.
        self.assertFalse(self.desk.run_cycle())
        self.assertEqual(self.desk.snapshot["counters"]["entries"], 0)

        status, payload = self.post_json("/api/control", {"action": "resume"})
        self.assertEqual(status, 200)
        self.assertFalse(payload["state"]["meta"]["paused"])
        self.assertEqual(payload["state"]["ledger"][0]["title"], "Desk resumed")

        status, payload = self.post_json("/api/control", {"action": "run"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["action"], "run")
        self.assertFalse(payload["state"]["meta"]["paused"])

        # Reset needs an explicit boolean confirm.
        status, payload = self.post_json("/api/control", {"action": "reset"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "confirm_required")
        self.assertFalse(payload["ok"])
        status, payload = self.post_json("/api/control", {"action": "reset", "confirm": "yes"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "confirm_required")
        self.assertEqual(self.desk.snapshot["ledger"][0]["title"], "Desk resumed")

        status, payload = self.post_json("/api/control", {"action": "reset", "confirm": True})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "reset")
        state = payload["state"]
        self.assertEqual(state["account"]["cash"], 85.0)
        self.assertEqual(state["positions"], [])
        self.assertEqual(state["ledger"][0]["title"], "Paper account reset")
        self.assertEqual(state["counters"]["entries"], 0)
        self.assertEqual(state["counters"]["events_total"], 1)

        status, payload = self.post_json("/api/control", {"action": "explode"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "unknown_action")

    def test_control_input_validation_and_csrf_guard(self) -> None:
        # Wrong content type.
        status, payload = self.post_json("/api/control", {"action": "pause"}, headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        self.assertEqual(payload["code"], "unsupported_media_type")

        # Malformed JSON.
        status, headers, body = self.request("POST", "/api/control", raw_body=b"{not json", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["code"], "invalid_json")

        # JSON that is not an object.
        status, headers, body = self.request("POST", "/api/control", raw_body=b"[1,2,3]", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["code"], "invalid_json")

        # Oversized declared body is refused before reading.
        status, headers, body = self.request(
            "POST", "/api/control", raw_body=b"{}",
            headers={"Content-Type": "application/json", "Content-Length": "999999"},
        )
        self.assertEqual(status, 413)

        # Cross-origin POSTs are rejected, even with otherwise valid JSON.
        status, payload = self.post_json("/api/control", {"action": "pause"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        self.assertEqual(payload["code"], "forbidden_origin")
        self.assertFalse(self.desk.snapshot["meta"]["paused"])
        status, payload = self.post_json("/api/control", {"action": "pause"}, headers={"Origin": f"http://127.0.0.1:{self.port + 1}"})
        self.assertEqual(status, 403)

        # Same-origin POSTs are accepted.
        status, payload = self.post_json("/api/control", {"action": "pause"}, headers={"Origin": self.base})
        self.assertEqual(status, 200)
        self.assertTrue(payload["state"]["meta"]["paused"])

        # Unknown API path.
        status, payload = self.post_json("/api/unknown", {"action": "pause"})
        self.assertEqual(status, 404)
        self.assertEqual(payload["code"], "not_found")

    def test_position_close_endpoint(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.desk.run_cycle()
        state = self.desk.snapshot
        position_id = state["positions"][0]["id"]

        status, payload = self.post_json(f"/api/positions/{position_id}/close", {})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "close")
        self.assertEqual(payload["state"]["positions"], [])
        trade = payload["state"]["trade_history"][0]
        self.assertEqual(trade["reason_code"], "manual")
        self.assertEqual(trade["trigger_agent"], "Operator")
        self.assertEqual(payload["state"]["ledger"][0]["title"], "Exit fee · AAA")

        # Closing the same position again is a 404.
        status, payload = self.post_json(f"/api/positions/{position_id}/close", {})
        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "not_found")

        # Alias endpoint + input validation.
        status, payload = self.post_json("/api/positions/close", {"position_id": "pos_missing"})
        self.assertEqual(status, 404)
        status, payload = self.post_json("/api/positions/close", {})
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "bad_request")
        status, payload = self.post_json("/api/positions/close", {"position_id": "pos_missing"}, headers={"Origin": "http://evil.example"})
        self.assertEqual(status, 403)

        # Re-enter after cooldown, then let the quote go stale: closing must be refused with 409.
        self.clock.advance(config.COOLDOWN_SEC + 1)
        self.assertTrue(self.desk.run_cycle())
        state = self.desk.snapshot
        self.assertEqual(len(state["positions"]), 1)
        second_id = state["positions"][0]["id"]
        self.clock.advance(config.STALE_AFTER_SEC + 5)
        status, payload = self.post_json(f"/api/positions/{second_id}/close", {})
        self.assertEqual(status, 409)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["code"], "stale_quote")
        self.assertEqual(len(self.desk.snapshot["positions"]), 1)


class LedgerApiTests(WebTestBase):
    def _populate(self) -> dict:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.provider.add("solana:MEH", "solana", "MEH", **meh())
        self.desk.run_cycle()
        return self.desk.snapshot

    def test_ledger_endpoint_filters_and_limits(self) -> None:
        state = self._populate()
        total = state["counters"]["events_total"]
        self.assertEqual(total, 6)  # armed, scan, ENTER decision + entry + entry fee, WATCH decision
        status, payload = self.get_json("/api/ledger")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["total"], total)
        self.assertEqual(payload["returned"], total)
        self.assertEqual(payload["types"], None)
        events = payload["events"]
        self.assertEqual(len(events), total)
        self.assertEqual(events[0]["id"], state["ledger"][0]["id"])  # newest first
        self.assertEqual(events[-1]["title"], "Paper desk armed")

        status, payload = self.get_json("/api/ledger?limit=2")
        self.assertEqual(payload["returned"], 2)
        self.assertEqual([e["id"] for e in payload["events"]], [e["id"] for e in events[:2]])
        self.assertEqual(payload["total"], total)

        status, payload = self.get_json("/api/ledger?type=entry")
        self.assertEqual(payload["returned"], 1)
        self.assertTrue(all(e["type"] == "entry" for e in payload["events"]))
        self.assertEqual(payload["types"], ["entry"])

        status, payload = self.get_json("/api/ledger?type=decision,rejected")
        self.assertEqual(payload["types"], ["decision", "rejected"])
        self.assertTrue(all(e["type"] in ("decision", "rejected") for e in payload["events"]))
        self.assertEqual(payload["returned"], 2)  # ENTER for AAA, WATCH for MEH
        self.assertEqual(sorted(e["action"] for e in payload["events"] if e["type"] == "decision"), ["ENTER", "WATCH"])
        self.assertEqual([e["action"] for e in payload["events"]], ["WATCH", "ENTER"])  # newest first

        # Bad or huge limits never error.
        status, payload = self.get_json("/api/ledger?limit=not-a-number")
        self.assertEqual(status, 200)
        self.assertEqual(payload["returned"], total)
        status, payload = self.get_json("/api/ledger?limit=999999")
        self.assertEqual(status, 200)
        status, payload = self.get_json("/api/ledger?limit=0")
        self.assertEqual(payload["returned"], 0)
        self.assertEqual(payload["events"], [])

    def test_ledger_exports_as_csv_jsonl_json(self) -> None:
        state = self._populate()
        total = state["counters"]["events_total"]

        status, headers, body = self.request("GET", "/api/ledger/export?format=csv")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "text/csv; charset=utf-8")
        self.assertRegex(headers["content-disposition"], r'attachment; filename="octant-ledger-\d{8}-\d{6}\.csv"')
        self.assertEqual(headers["x-ledger-total"], str(total))
        self.assertEqual(headers["x-ledger-exported"], str(total))
        reader = list(csv.DictReader(io.StringIO(body.decode("utf-8"))))
        self.assertEqual(len(reader), total)
        self.assertEqual(reader[0]["title"], "Paper desk armed")
        self.assertEqual(reader[0]["type"], "system")
        self.assertEqual(reader[-1]["id"], state["ledger"][0]["id"])  # exports are chronological
        expected_fields = {"id", "ts", "iso", "type", "level", "action", "title", "message", "agent", "token_id", "symbol", "chain", "amount", "meta_json"}
        self.assertEqual(set(reader[0].keys()), expected_fields)
        entry_row = next(row for row in reader if row["type"] == "entry")
        self.assertEqual(entry_row["action"], "BUY")
        self.assertEqual(entry_row["symbol"], "AAA")
        self.assertEqual(entry_row["chain"], "solana")
        self.assertTrue(json.loads(entry_row["meta_json"])["position_id"].startswith("pos_"))
        fee_rows = [row for row in reader if row["type"] == "fee"]
        self.assertTrue(all(row["action"] == "ENTRY_FEE" for row in fee_rows))
        self.assertTrue(all(float(row["amount"]) < 0 for row in fee_rows))

        status, headers, body = self.request("GET", "/api/ledger/export?format=csv&type=entry,decision")
        rows = list(csv.DictReader(io.StringIO(body.decode("utf-8"))))
        self.assertTrue(all(row["type"] in ("entry", "decision") for row in rows))
        self.assertEqual(headers["x-ledger-total"], str(total))
        self.assertEqual(headers["x-ledger-exported"], str(len(rows)))
        self.assertEqual(len(rows), 3)  # 2 decisions + 1 entry

        status, headers, body = self.request("GET", "/api/ledger/export?format=jsonl")
        self.assertEqual(status, 200)
        self.assertIn("application/x-ndjson", headers["content-type"])
        self.assertIn(".jsonl", headers["content-disposition"])
        lines = [line for line in body.decode("utf-8").splitlines() if line.strip()]
        self.assertEqual(len(lines), total)
        parsed = [json.loads(line) for line in lines]
        self.assertEqual(parsed[0]["title"], "Paper desk armed")
        self.assertEqual(parsed[-1]["id"], state["ledger"][0]["id"])

        status, headers, body = self.request("GET", "/api/ledger/export?format=json")
        self.assertEqual(status, 200)
        self.assertEqual(headers["content-type"], "application/json; charset=utf-8")
        document = json.loads(body)
        self.assertEqual(len(document["events"]), total)
        self.assertIn("exported_at", document)

        status, headers, body = self.request("GET", "/api/ledger/export?format=xml")
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["code"], "bad_request")

    def test_ledger_csv_helper_is_pure(self) -> None:
        events = [
            {"id": "e1", "ts": 1.5, "iso": "2026-01-01T00:00:00Z", "type": "system", "level": "info", "title": "A, B", "message": "line \"quoted\"", "meta": {"k": 1}},
            {"id": "e2", "ts": 2.0, "iso": "2026-01-01T00:00:01Z", "type": "fee", "level": "info", "title": "Fee", "message": "m", "amount": -0.25, "agent": "Guardian"},
        ]
        text = ledger_to_csv(events)
        rows = list(csv.DictReader(io.StringIO(text)))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["title"], "A, B")
        self.assertEqual(rows[0]["message"], 'line "quoted"')
        self.assertEqual(json.loads(rows[0]["meta_json"]), {"k": 1})
        self.assertEqual(rows[1]["amount"], "-0.25")
        self.assertEqual(rows[1]["meta_json"], "")


class SessionApiTests(WebTestBase):
    def test_sessions_endpoint_stop_start_flow_and_health(self) -> None:
        status, payload = self.get_json("/api/sessions")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["sessions"], [])
        current = payload["current"]
        self.assertTrue(current["id"].startswith("ses_"))
        self.assertEqual(current["index"], 1)
        self.assertEqual(current["status"], "active")
        self.assertEqual(current["settled_count"], 0)
        self.assertNotIn("trades", current)
        sid1 = current["id"]

        status, health = self.get_json("/api/health")
        self.assertTrue(health["ok"])
        self.assertEqual(health["session_id"], sid1)
        self.assertEqual(health["session_index"], 1)
        self.assertEqual(health["session_status"], "active")
        self.assertEqual(health["sessions_recorded"], 0)

        # Stopping requires an explicit boolean confirm.
        for body in ({"action": "stop_session"}, {"action": "stop_session", "confirm": "yes"}, {"action": "stop_session", "confirm": 1}):
            status, payload = self.post_json("/api/control", body)
            self.assertEqual(status, 400)
            self.assertEqual(payload["code"], "confirm_required")
            self.assertFalse(payload["ok"])
        self.assertEqual(self.desk.snapshot["session"]["status"], "active")

        # Open a position, then stop the session through the API.
        self.provider.add("solana:AAA", "solana", "AAA")
        self.clock.advance(5)
        self.assertTrue(self.desk.run_cycle())
        status, state = self.get_json("/api/state")
        self.assertEqual(len(state["positions"]), 1)
        self.assertEqual(state["session"]["id"], sid1)

        self.clock.advance(5)
        status, payload = self.post_json("/api/control", {"action": "stop_session", "confirm": True})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "stop_session")
        stopped = payload["state"]
        self.assertEqual(stopped["positions"], [])
        self.assertEqual(stopped["session"]["status"], "stopped")
        self.assertEqual(stopped["meta"]["status"], "stopped")
        self.assertIsNone(stopped["meta"]["next_cycle_at"])
        self.assertEqual(stopped["ledger"][0]["title"], "Session stopped")
        self.assertEqual(stopped["trade_history"][0]["reason_code"], "session_stop")
        self.assertEqual(len(stopped["sessions"]), 1)
        self.assertEqual(stopped["sessions"][0]["settled_count"], 1)
        self.assertNotIn("trades", stopped["sessions"][0])

        status, state = self.get_json("/api/state")
        self.assertEqual(state["session"]["status"], "stopped")
        self.assertEqual(state["sessions"][0]["id"], sid1)
        self.assertNotIn("trades", state["sessions"][0])

        status, history = self.get_json("/api/sessions")
        self.assertEqual(status, 200)
        self.assertEqual(history["current"]["status"], "stopped")
        self.assertEqual(history["current"]["settled_count"], 1)
        self.assertEqual(len(history["sessions"]), 1)
        full = history["sessions"][0]
        self.assertEqual(full["id"], sid1)
        self.assertEqual(full["settled_count"], 1)
        self.assertEqual(len(full["trades"]), 1)
        self.assertEqual(full["trades"][0]["reason_code"], "session_stop")

        status, health = self.get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])
        self.assertEqual(health["status"], "stopped")
        self.assertEqual(health["session_id"], sid1)
        self.assertEqual(health["session_index"], 1)
        self.assertEqual(health["session_status"], "stopped")
        self.assertEqual(health["sessions_recorded"], 1)

        # Stopped sessions refuse every action that needs an active session.
        for body in ({"action": "pause"}, {"action": "resume"}, {"action": "run"}):
            status, payload = self.post_json("/api/control", body)
            self.assertEqual(status, 409, body)
            self.assertEqual(payload["code"], "session_stopped")
            self.assertFalse(payload["ok"])
        status, payload = self.post_json("/api/positions/pos_missing/close", {})
        self.assertEqual(status, 409)
        self.assertEqual(payload["code"], "session_stopped")
        status, payload = self.post_json("/api/positions/close", {"position_id": "pos_missing"})
        self.assertEqual(status, 409)
        self.assertEqual(payload["code"], "session_stopped")
        self.assertFalse(self.desk.run_cycle())

        # Stopping again is idempotent and does not duplicate the record.
        status, payload = self.post_json("/api/control", {"action": "stop_session", "confirm": True})
        self.assertEqual(status, 200)
        self.assertEqual(len(payload["state"]["sessions"]), 1)
        self.assertEqual(payload["state"]["session"]["stopped_at"], stopped["session"]["stopped_at"])
        self.assertEqual(payload["state"]["ledger"][0]["title"], "Session stopped")

        # Starting a fresh session restores trading at $85 while keeping session 1.
        self.clock.advance(10)
        status, payload = self.post_json("/api/control", {"action": "start_session"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "start_session")
        fresh = payload["state"]
        sid2 = fresh["session"]["id"]
        self.assertNotEqual(sid2, sid1)
        self.assertEqual(fresh["session"]["index"], 2)
        self.assertEqual(fresh["session"]["status"], "active")
        self.assertEqual(fresh["account"]["cash"], 85.0)
        self.assertEqual(fresh["positions"], [])
        self.assertEqual(fresh["trade_history"], [])
        self.assertEqual(fresh["counters"]["events_total"], 1)
        self.assertEqual(fresh["ledger"][0]["title"], "New session started")
        self.assertEqual(fresh["ledger"][0]["session_id"], sid2)
        self.assertEqual(len(fresh["sessions"]), 1)
        self.assertEqual(fresh["sessions"][0]["id"], sid1)

        status, health = self.get_json("/api/health")
        self.assertTrue(health["ok"])
        self.assertEqual(health["status"], "starting")
        self.assertEqual(health["session_id"], sid2)
        self.assertEqual(health["session_index"], 2)
        self.assertEqual(health["session_status"], "active")
        self.assertEqual(health["sessions_recorded"], 1)

        # Starting again while active is a 409 session_active.
        status, payload = self.post_json("/api/control", {"action": "start_session"})
        self.assertEqual(status, 409)
        self.assertEqual(payload["code"], "session_active")
        self.assertFalse(payload["ok"])

        # Session 1 events are still on disk and served by /api/sessions and /api/ledger.
        status, history = self.get_json("/api/sessions")
        self.assertEqual(history["current"]["id"], sid2)
        self.assertEqual(history["sessions"][0]["id"], sid1)
        status, ledger = self.get_json(f"/api/ledger?session_id={sid1}")
        self.assertEqual(ledger["events"][0]["title"], "Session stopped")
        self.assertTrue(all(ev["session_id"] == sid1 for ev in ledger["events"]))
        self.assertGreaterEqual(ledger["recorded_total"], ledger["total"] + 1)

    def test_start_session_stop_loss_validation_and_exposure(self) -> None:
        status, payload = self.post_json("/api/control", {"action": "stop_session", "confirm": True})
        self.assertEqual(status, 200)
        events_before = payload["state"]["counters"]["events_total"]

        for bad in (0, 0.5, 51, "abc", True, [12]):
            status, payload = self.post_json("/api/control", {"action": "start_session", "stop_loss_pct": bad})
            self.assertEqual(status, 400, bad)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["code"], "invalid_stop_loss")
            self.assertIn("between 1% and 50%", payload["error"])
            state = self.desk.snapshot
            self.assertEqual(state["session"]["status"], "stopped")
            self.assertEqual(state["session"]["index"], 1)
            self.assertEqual(state["counters"]["events_total"], events_before)

        status, payload = self.post_json("/api/control", {"action": "start_session", "stop_loss_pct": 12.5})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["action"], "start_session")
        state = payload["state"]
        self.assertEqual(state["session"]["index"], 2)
        self.assertEqual(state["session"]["stop_loss_pct"], 12.5)
        self.assertEqual(state["account"]["stop_loss_pct"], 12.5)
        self.assertEqual(state["sessions"][0]["stop_loss_pct"], 25.0)
        self.assertEqual(state["config"]["stop_loss_pct"], 25.0)
        self.assertEqual(state["config"]["stop_loss_min_pct"], 1.0)
        self.assertEqual(state["config"]["stop_loss_max_pct"], 50.0)
        self.assertIn("Hard stop-loss set at 12.5% below entry.", state["ledger"][0]["message"])

        status, health = self.get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(health["stop_loss_pct"], 12.5)
        status, sessions = self.get_json("/api/sessions")
        self.assertEqual(sessions["current"]["stop_loss_pct"], 12.5)
        self.assertEqual(sessions["sessions"][0]["stop_loss_pct"], 25.0)
        status, rules = self.get_json("/api/rules")
        stop_rule = next(rule for rule in rules["rules"] if rule["key"] == "stop")
        self.assertIn("1%", stop_rule["value"])
        self.assertIn("50%", stop_rule["value"])

        # Omitting stop_loss_pct keeps the 25% default for the next session.
        self.clock.advance(5)
        status, payload = self.post_json("/api/control", {"action": "stop_session", "confirm": True})
        self.assertEqual(status, 200)
        self.clock.advance(5)
        status, payload = self.post_json("/api/control", {"action": "start_session"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["state"]["session"]["stop_loss_pct"], 25.0)

    def test_ledger_and_exports_filter_by_session(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.provider.add("solana:MEH", "solana", "MEH", **meh())
        self.assertTrue(self.desk.run_cycle())
        sid1 = self.desk.snapshot["session"]["id"]
        self.clock.advance(10)
        self.desk.stop_session()
        s1_total = self.desk.snapshot["counters"]["events_total"]
        self.desk.start_session()
        sid2 = self.desk.snapshot["session"]["id"]
        self.clock.advance(1)
        self.assertTrue(self.desk.run_cycle())
        s2_total = self.desk.snapshot["counters"]["events_total"]
        all_total = s1_total + s2_total
        self.assertEqual(len(self.store.read_ledger()), all_total)

        status, payload = self.get_json(f"/api/ledger?session_id={sid1}")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["session_id"], sid1)
        self.assertEqual(payload["total"], s1_total)
        self.assertEqual(payload["recorded_total"], all_total)
        self.assertEqual(payload["returned"], s1_total)
        self.assertEqual(len(payload["events"]), s1_total)
        self.assertTrue(all(ev["session_id"] == sid1 and ev["session_index"] == 1 for ev in payload["events"]))
        self.assertEqual(payload["events"][0]["title"], "Session stopped")
        self.assertEqual(payload["events"][-1]["title"], "Paper desk armed")

        # The "session" alias and limit are accepted; totals describe the whole filtered session.
        status, payload = self.get_json(f"/api/ledger?session={sid2}&limit=2")
        self.assertEqual(status, 200)
        self.assertEqual(payload["session_id"], sid2)
        self.assertEqual(payload["total"], s2_total)
        self.assertEqual(payload["recorded_total"], all_total)
        self.assertEqual(payload["returned"], 2)
        self.assertEqual(len(payload["events"]), 2)
        self.assertTrue(all(ev["session_id"] == sid2 and ev["session_index"] == 2 for ev in payload["events"]))
        self.assertEqual(
            [ev["id"] for ev in payload["events"]],
            [ev["id"] for ev in self.desk.snapshot["ledger"][:2]],
        )
        self.assertGreater(s2_total, 2)

        # Combined with a type filter.
        status, payload = self.get_json(f"/api/ledger?session_id={sid1}&type=exit")
        self.assertEqual(status, 200)
        self.assertEqual(payload["returned"], 1)
        self.assertEqual(payload["total"], s1_total)  # session-wide total ignores the type filter
        self.assertEqual(payload["recorded_total"], all_total)
        self.assertEqual(payload["events"][0]["type"], "exit")
        self.assertEqual(payload["events"][0]["session_id"], sid1)

        # Unknown session ids yield an empty, honest result.
        status, payload = self.get_json("/api/ledger?session_id=ses_missing")
        self.assertEqual(status, 200)
        self.assertEqual(payload["total"], 0)
        self.assertEqual(payload["returned"], 0)
        self.assertEqual(payload["recorded_total"], all_total)
        self.assertEqual(payload["events"], [])

        # CSV export keeps the exact column set and carries session-filter headers.
        expected_fields = {"id", "ts", "iso", "type", "level", "action", "title", "message", "agent", "token_id", "symbol", "chain", "amount", "meta_json"}
        status, headers, body = self.request("GET", f"/api/ledger/export?format=csv&session_id={sid1}")
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-ledger-total"], str(all_total))
        self.assertEqual(headers["x-ledger-exported"], str(s1_total))
        rows = list(csv.DictReader(io.StringIO(body.decode("utf-8"))))
        self.assertEqual(len(rows), s1_total)
        self.assertEqual(set(rows[0].keys()), expected_fields)
        self.assertEqual(rows[0]["title"], "Paper desk armed")
        self.assertEqual(rows[-1]["title"], "Session stopped")
        self.assertTrue(all(row["title"] != "New session started" for row in rows))

        # Session + type filtering for JSONL keeps the session tags on each event.
        status, headers, body = self.request("GET", f"/api/ledger/export?format=jsonl&session_id={sid1}&type=exit,fee")
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-ledger-total"], str(all_total))
        lines = [json.loads(line) for line in body.decode("utf-8").splitlines() if line.strip()]
        self.assertGreater(len(lines), 0)
        self.assertTrue(all(ev["session_id"] == sid1 and ev["type"] in ("exit", "fee") for ev in lines))
        self.assertEqual(headers["x-ledger-exported"], str(len(lines)))
        self.assertLess(len(lines), s1_total)

        # The alias works for JSON exports too.
        status, headers, body = self.request("GET", f"/api/ledger/export?format=json&session={sid2}")
        self.assertEqual(status, 200)
        document = json.loads(body)
        self.assertEqual(len(document["events"]), s2_total)
        self.assertTrue(all(ev["session_id"] == sid2 for ev in document["events"]))
        self.assertEqual(headers["x-ledger-exported"], str(s2_total))
        self.assertEqual(headers["x-ledger-total"], str(all_total))

        # Filtering to an unknown session exports an empty CSV (header only) with zero exported.
        status, headers, body = self.request("GET", "/api/ledger/export?format=csv&session_id=ses_missing")
        self.assertEqual(status, 200)
        self.assertEqual(headers["x-ledger-total"], str(all_total))
        self.assertEqual(headers["x-ledger-exported"], "0")
        self.assertEqual(list(csv.DictReader(io.StringIO(body.decode("utf-8")))), [])

    def test_reset_via_api_clears_recorded_sessions_and_restarts_numbering(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.assertTrue(self.desk.run_cycle())
        sid1 = self.desk.snapshot["session"]["id"]
        self.desk.stop_session()
        self.desk.start_session()
        sid2 = self.desk.snapshot["session"]["id"]
        self.desk.stop_session()
        status, history = self.get_json("/api/sessions")
        self.assertEqual(len(history["sessions"]), 2)
        self.assertEqual(history["current"]["index"], 2)
        self.assertEqual(history["current"]["status"], "stopped")

        status, payload = self.post_json("/api/control", {"action": "reset"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["code"], "confirm_required")
        status, payload = self.post_json("/api/control", {"action": "reset", "confirm": True})
        self.assertEqual(status, 200)
        state = payload["state"]
        self.assertNotIn(state["session"]["id"], (sid1, sid2))
        self.assertEqual(state["session"]["index"], 1)
        self.assertEqual(state["session"]["status"], "active")
        self.assertEqual(state["sessions"], [])
        self.assertEqual(state["account"]["cash"], 85.0)
        self.assertEqual(state["counters"]["events_total"], 1)
        self.assertEqual(state["ledger"][0]["title"], "Paper account reset")
        self.assertEqual(state["ledger"][0]["session_id"], state["session"]["id"])

        status, history = self.get_json("/api/sessions")
        self.assertEqual(history["sessions"], [])
        self.assertEqual(history["current"]["index"], 1)
        self.assertEqual(history["current"]["status"], "active")
        self.assertFalse(history["current"]["id"] in (sid1, sid2))

        status, ledger = self.get_json("/api/ledger")
        self.assertEqual(ledger["total"], 1)
        self.assertEqual(ledger["recorded_total"], 1)
        self.assertEqual(ledger["events"][0]["title"], "Paper account reset")

        status, health = self.get_json("/api/health")
        self.assertTrue(health["ok"])
        self.assertEqual(health["session_index"], 1)
        self.assertEqual(health["session_status"], "active")
        self.assertEqual(health["sessions_recorded"], 0)
        self.assertEqual(health["ledger_events_total"], 1)


class SseTests(WebTestBase):
    def _read_event(self, response) -> tuple[str, dict]:
        deadline = time.monotonic() + 5.0
        event_name = ""
        data = None
        while time.monotonic() < deadline:
            raw = response.readline()
            if not raw:
                break
            line = raw.decode("utf-8").rstrip("\n")
            if line.startswith(":"):
                continue
            if line.startswith("event:"):
                event_name = line.split(":", 1)[1].strip()
            elif line.startswith("data:"):
                data = line.split(":", 1)[1].strip()
            elif line == "" and data is not None:
                return event_name, json.loads(data)
        self.fail("timed out waiting for an SSE snapshot event")

    def test_sse_stream_sends_initial_snapshot_and_updates(self) -> None:
        response = self.opener.open(self.base + "/api/stream", timeout=10)
        try:
            headers = {k.lower(): v for k, v in response.headers.items()}
            self.assertIn("text/event-stream", headers["content-type"])
            self.assertEqual(headers["cache-control"], "no-cache, no-store, no-transform")
            retry = response.readline().decode().strip()
            self.assertEqual(retry, "retry: 2500")
            self.assertEqual(response.readline(), b"\n")
            name, state = self._read_event(response)
            self.assertEqual(name, "snapshot")
            self.assertEqual(state["account"]["cash"], 85.0)
            self.assertEqual(state["meta"]["cycle_number"], 0)
            self.assertFalse(state["meta"]["paused"])

            # An operator action publishes a fresh snapshot to the open stream.
            status, payload = self.post_json("/api/control", {"action": "pause"})
            self.assertEqual(status, 200)
            name, state = self._read_event(response)
            self.assertEqual(name, "snapshot")
            self.assertTrue(state["meta"]["paused"])
            self.assertEqual(state["ledger"][0]["title"], "Desk paused")

            # A desk cycle also pushes an update (provider is fake, no network).
            self.post_json("/api/control", {"action": "resume"})
            name, state = self._read_event(response)
            self.assertFalse(state["meta"]["paused"])
            self.provider.add("solana:AAA", "solana", "AAA")
            self.desk.run_cycle()
            name, state = self._read_event(response)
            self.assertEqual(state["meta"]["cycle_number"], 1)
            self.assertEqual(len(state["positions"]), 1)
            self.assertEqual(state["positions"][0]["symbol"], "AAA")
        finally:
            response.close()
        # Give the handler a moment to notice the disconnect; it must not take the server down.
        time.sleep(0.1)
        status, health = self.get_json("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(health["ok"])

    def test_hub_drops_old_messages_for_slow_subscribers(self) -> None:
        hub = SSEHub()
        sub, last, seq = hub.subscribe()
        self.assertIsNone(last)
        self.assertEqual(seq, 0)
        for value in range(10):
            hub.publish({"n": value})
        self.assertEqual(sub.qsize(), 4)
        first = sub.get_nowait()
        self.assertEqual(first["type"], "snapshot")
        self.assertEqual(first["data"], {"n": 6})  # oldest frames were dropped; sequence keeps up
        hub.unsubscribe(sub)
        hub.publish({"n": 99})
        hub.close()
        hub.publish({"n": 100})  # ignored after close


if __name__ == "__main__":
    unittest.main()
