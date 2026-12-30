"""Behavioural tests for the paper-trading engine (no network, manual clock)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from octant import config
from octant.desk import DeskError, TradingDesk
from octant.store import StateStore
from tests.fakes import FakeClock, FakeProvider, hype, meh, strong


def events(snapshot: dict, etype: str | None = None, **match) -> list[dict]:
    out = []
    for event in snapshot["ledger"]:
        if etype is not None and event.get("type") != etype:
            continue
        if all(event.get(key) == value for key, value in match.items()):
            out.append(event)
    return out


class DeskTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.clock = FakeClock()
        self.provider = FakeProvider(self.clock)
        self.store = StateStore(self.data_dir)
        self.updates: list[dict] = []
        self.desk = TradingDesk(self.provider, self.store, clock=self.clock, on_update=self.updates.append)

    def make_desk(self, store: StateStore | None = None) -> TradingDesk:
        desk = TradingDesk(self.provider, store or self.store, clock=self.clock, on_update=self.updates.append)
        self.desk = desk  # make sure cleanup / later code uses this instance
        return desk

    def run_cycle(self, desk: TradingDesk | None = None) -> dict:
        desk = desk or self.desk
        committed = desk.run_cycle()
        self.assertTrue(committed, "cycle should have been committed")
        return desk.snapshot

    def new_events(self, before_ids: set[str], snapshot: dict) -> list[dict]:
        return [event for event in snapshot["ledger"] if event["id"] not in before_ids]

    def assertLedgerMatchesFile(self, snapshot: dict) -> None:
        file_events = self.store.read_ledger()
        self.assertEqual(len(file_events), snapshot["counters"]["events_total"])
        in_memory = list(reversed(snapshot["ledger"]))
        self.assertEqual([e["id"] for e in file_events[-len(in_memory):]], [e["id"] for e in in_memory])


class ArmingTests(DeskTestBase):
    def test_desk_starts_flat_with_85_virtual_dollars(self) -> None:
        snap = self.desk.snapshot
        self.assertEqual(snap["account"]["starting_balance"], 85.0)
        self.assertEqual(snap["account"]["cash"], 85.0)
        self.assertEqual(snap["account"]["equity"], 85.0)
        self.assertEqual(snap["account"]["open_positions"], 0)
        self.assertEqual(snap["account"]["next_allocation_cap"], 42.5)
        self.assertTrue(snap["meta"]["paper_only"])
        self.assertEqual(snap["meta"]["mode"], "paper")
        self.assertEqual(snap["meta"]["status"], "starting")
        self.assertFalse(snap["meta"]["paused"])
        self.assertEqual(len(snap["agents"]), 8)
        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["tokens"], [])
        armed = events(snap, "system", title="Paper desk armed")
        self.assertEqual(len(armed), 1)
        self.assertIn("$85.00 virtual balance", armed[0]["message"])
        self.assertIn("PAPER ONLY", armed[0]["message"])
        self.assertEqual(snap["counters"]["events_total"], 1)
        # Checkpoint + append-only ledger are on disk immediately.
        self.assertTrue(self.store.state_path.is_file())
        self.assertEqual(len(self.store.read_ledger()), 1)
        self.assertEqual(len(self.updates), 1)
        self.assertIn("equity_curve", self.updates[0])


class EntryTests(DeskTestBase):
    def test_three_entries_are_half_of_remaining_cash_with_fees_and_logs(self) -> None:
        for symbol, liq in (("AAA", 400_000), ("BBB", 500_000), ("CCC", 600_000)):
            self.provider.add(f"solana:{symbol}", "solana", symbol, liquidity_usd=liq)

        snap = self.run_cycle()

        self.assertEqual(snap["meta"]["cycle_number"], 1)
        self.assertEqual(snap["meta"]["status"], "live")
        self.assertEqual(snap["meta"]["last_error"], None)
        self.assertEqual(snap["meta"]["last_market_at"], self.clock.now)
        self.assertEqual(len(snap["tokens"]), 3)
        self.assertEqual(len(snap["positions"]), 3)
        self.assertEqual(snap["account"]["open_positions"], 3)

        # 50% of cash available at the moment of each entry: 42.50 -> 21.25 -> 10.625.
        spends = sorted(pos["entry_spend"] for pos in snap["positions"])
        self.assertAlmostEqual(spends[0], 10.625, places=9)
        self.assertAlmostEqual(spends[1], 21.25, places=9)
        self.assertAlmostEqual(spends[2], 42.5, places=9)
        cash_before = [spend / 0.5 for spend in spends]
        self.assertEqual([round(x, 6) for x in cash_before], [21.25, 42.5, 85.0])
        for before, spend in zip(cash_before, spends):
            self.assertAlmostEqual(spend, before * 0.5, places=9)

        for pos in snap["positions"]:
            self.assertEqual(pos["entry_price"], 1.0)
            self.assertAlmostEqual(pos["stop_price"], 0.75, places=12)
            self.assertEqual(pos["stop_pct"], 25.0)
            self.assertAlmostEqual(pos["entry_fee"], pos["entry_notional"] * config.FEE_RATE, places=12)
            self.assertAlmostEqual(pos["entry_spend"], pos["entry_notional"] + pos["entry_fee"], places=12)
            self.assertAlmostEqual(pos["quantity"], pos["entry_notional"], places=12)
            self.assertAlmostEqual(pos["unrealized_pnl"], -pos["entry_fee"], places=12)
            self.assertAlmostEqual(pos["distance_to_stop_pct"], 33.333333, places=4)
            self.assertFalse(pos["mark_stale"])
            self.assertIn("conviction", pos["entry_reason"].lower())

        self.assertAlmostEqual(snap["account"]["cash"], 10.625, places=9)
        fees_paid = snap["account"]["fees_paid"]
        self.assertAlmostEqual(fees_paid, sum(pos["entry_fee"] for pos in snap["positions"]), places=9)
        self.assertAlmostEqual(fees_paid, 74.375 * config.FEE_RATE / (1 + config.FEE_RATE), places=9)
        self.assertAlmostEqual(snap["account"]["equity"], 85.0 - fees_paid, places=9)
        self.assertAlmostEqual(snap["account"]["total_pnl"], -fees_paid, places=9)
        self.assertAlmostEqual(snap["account"]["next_allocation_cap"], 5.3125, places=9)

        # Logs: one decision, one entry and one fee event per position, plus one scan summary.
        entry_events = events(snap, "entry")
        fee_events = events(snap, "fee")
        decision_events = events(snap, "decision")
        self.assertEqual(len(entry_events), 3)
        self.assertEqual(len(fee_events), 3)
        self.assertEqual(len(decision_events), 3)
        self.assertEqual(events(snap, "exit"), [])
        self.assertEqual(events(snap, "rejected"), [])
        for decision in decision_events:
            self.assertEqual(decision["action"], "ENTER")
            self.assertTrue(decision["executed"])
            self.assertEqual(decision["agent"], "Allocator")
            self.assertIn("≤50% of the", decision["message"])
        for event in entry_events:
            self.assertEqual(event["action"], "BUY")
            self.assertEqual(event["level"], "positive")
            self.assertLess(event["amount"], 0)
            self.assertAlmostEqual(event["meta"]["fee"], event["meta"]["notional"] * config.FEE_RATE, places=12)
            self.assertAlmostEqual(event["meta"]["price"] * 0.75, event["meta"]["stop_price"], places=12)
            self.assertIn("Hard stop registered", event["message"])
        for event in fee_events:
            self.assertEqual(event["action"], "ENTRY_FEE")
            self.assertEqual(event["meta"]["fee_kind"], "entry")
            self.assertEqual(event["meta"]["rate"], config.FEE_RATE)
            self.assertEqual(event["agent"], "Guardian")
            self.assertLess(event["amount"], 0)
            self.assertAlmostEqual(-event["amount"], event["meta"]["fee"], places=9)

        self.assertEqual(snap["counters"]["entries"], 3)
        self.assertEqual(snap["counters"]["fees"], 3)
        self.assertEqual(snap["counters"]["decisions"], 3)
        self.assertEqual(snap["counters"]["rejections"], 0)
        self.assertEqual(events(snap, "system", title="Watchlist refreshed"), [])
        self.assertEqual(len(events(snap, "system", title="Market scan complete")), 1)

        # Every token carries all eight opinions and an executed decision.
        for token in snap["tokens"]:
            self.assertEqual(set(token["opinions"]), {a["id"] for a in snap["agents"]})
            self.assertTrue(token["held"])
            self.assertEqual(token["decision"]["action"], "ENTER")
            self.assertTrue(token["decision"]["executed"])
            self.assertEqual(token["decision"]["reason_code"], "entry")
            self.assertEqual(token["opinions"]["guardian"]["stance"], "approved")
            self.assertIn("Cleared: paper-only", token["opinions"]["guardian"]["summary"])

        # Persistence + audit trail agree with the snapshot.
        ledger = self.store.read_ledger()
        self.assertEqual(len(ledger), snap["counters"]["events_total"])
        self.assertEqual(snap["counters"]["events_total"], 11)  # armed + scan + 3 decisions + 3 entries + 3 fees
        self.assertEqual(json.loads(self.store.state_path.read_text(encoding="utf-8"))["account"]["cash"], snap["account"]["cash"])
        for event in ledger:
            for key in ("id", "ts", "iso", "type", "title", "message"):
                self.assertIn(key, event)
        self.assertEqual(len(self.updates), 2)
        self.assertEqual(self.updates[-1]["meta"]["cycle_number"], 1)

    def test_fifth_and_fourth_candidates_are_blocked_by_position_limit(self) -> None:
        for index in range(5):
            symbol = f"T{index}"
            self.provider.add(f"solana:{symbol}", "solana", symbol, liquidity_usd=400_000 + index * 10_000)

        snap = self.run_cycle()

        self.assertEqual(len(snap["positions"]), 3)
        self.assertEqual(snap["meta"]["status"], "live")
        held = {pos["symbol"] for pos in snap["positions"]}
        # Highest liquidity wins the tie-break for the last slots.
        self.assertEqual(held, {"T4", "T3", "T2"})

        blocked = [token for token in snap["tokens"] if token["symbol"] in ("T0", "T1")]
        self.assertEqual(len(blocked), 2)
        for token in blocked:
            self.assertFalse(token["held"])
            self.assertEqual(token["opinions"]["allocator"]["stance"], "enter")
            self.assertEqual(token["opinions"]["guardian"]["stance"], "blocked")
            self.assertEqual(token["opinions"]["guardian"]["code"], "position_limit")
            self.assertEqual(token["decision"]["action"], "REJECT")
            self.assertEqual(token["decision"]["label"], "Risk blocked")
            self.assertFalse(token["decision"]["executed"])
            self.assertEqual(token["decision"]["reason_code"], "position_limit")
            self.assertIn("Portfolio full", token["decision"]["reason"])

        risk_rejections = events(snap, "rejected", agent="Guardian")
        self.assertEqual(len(risk_rejections), 2)
        for event in risk_rejections:
            self.assertEqual(event["meta"]["stage"], "risk_gate")
            self.assertEqual(event["meta"]["code"], "position_limit")
        proposal_rejects = events(snap, "decision", action="REJECT", agent="Allocator")
        self.assertEqual(len(proposal_rejects), 2)
        self.assertTrue(all(not event["meta"]["executed"] for event in proposal_rejects))
        self.assertEqual(snap["counters"]["rejections"], 2)
        self.assertEqual(snap["counters"]["entries"], 3)
        self.assertEqual(len(events(snap, "entry")), 3)

    def test_entry_requires_fresh_marks_and_all_holdings_get_a_decision(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.provider.add("bsc:BBB", "bsc", "BBB")
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 2)
        chains = {pos["chain"] for pos in snap["positions"]}
        self.assertEqual(chains, {"solana", "bsc"})
        # Same-cycle entries: first debit 42.50 dwarfs the second debit 21.25.
        self.assertEqual(sorted(pos["symbol"] for pos in snap["positions"]), ["AAA", "BBB"])
        self.assertAlmostEqual(sorted(p["entry_spend"] for p in snap["positions"])[1], 42.5, places=9)
        self.assertAlmostEqual(sorted(p["entry_spend"] for p in snap["positions"])[0], 21.25, places=9)


class ExitTests(DeskTestBase):
    def _open_one(self) -> tuple[dict, str]:
        self.provider.add("solana:AAA", "solana", "AAA")
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 1)
        return snap, snap["positions"][0]["id"]

    def test_hard_stop_loss_fires_below_75_percent_and_logs_everything(self) -> None:
        snap, _ = self._open_one()
        token_id = "solana:AAA"
        before_ids = {event["id"] for event in snap["ledger"]}

        # A 20% drawdown is inside the stop: hold, with the loss visible but unrealized.
        self.provider.set_price(token_id, 0.80)
        self.clock.advance(10)
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 1)
        position = snap["positions"][0]
        self.assertAlmostEqual(position["price_return_pct"], -20.0, places=9)
        self.assertAlmostEqual(position["unrealized_pnl"], position["market_value"] - position["entry_spend"], places=9)
        self.assertAlmostEqual(position["distance_to_stop_pct"], (0.80 / 0.75 - 1) * 100, places=9)
        self.assertEqual(snap["trade_history"], [])
        token = snap["tokens"][0]
        self.assertEqual(token["decision"]["action"], "HOLD")
        self.assertFalse(token["decision"]["executed"])
        self.assertEqual(token["opinions"]["guardian"]["stance"], "approved")
        self.assertEqual(token["opinions"]["guardian"]["label"], "Approved")
        self.assertEqual(events(snap, "exit"), [])

        # Mark at 0.749 breaches the stop at 0.75: fill at the observed mark, not at the stop.
        self.provider.set_price(token_id, 0.749)
        self.clock.advance(10)
        before_cycle = snap
        snap = self.run_cycle()

        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["account"]["open_positions"], 0)
        new = self.new_events(before_ids | {e["id"] for e in before_cycle["ledger"]}, snap)
        self.assertEqual(sorted(event["type"] for event in new), ["decision", "exit", "fee"])

        entry = events(before_cycle, "entry")[0]
        allocation = entry["meta"]["allocation"]
        quantity = entry["meta"]["quantity"]
        entry_fee = entry["meta"]["fee"]
        gross = quantity * 0.749
        exit_fee = gross * config.FEE_RATE
        net = gross - exit_fee
        pnl = net - allocation

        trade = snap["trade_history"][0]
        self.assertEqual(trade["reason_code"], "stop_loss")
        self.assertEqual(trade["trigger_agent"], "Guardian")
        self.assertEqual(trade["symbol"], "AAA")
        self.assertAlmostEqual(trade["entry_price"], 1.0, places=12)
        self.assertAlmostEqual(trade["exit_price"], 0.749, places=12)
        self.assertAlmostEqual(trade["exit_gross"], gross, places=9)
        self.assertAlmostEqual(trade["exit_fee"], exit_fee, places=9)
        self.assertAlmostEqual(trade["exit_net"], net, places=9)
        self.assertAlmostEqual(trade["realized_pnl"], pnl, places=9)
        self.assertAlmostEqual(trade["realized_pct"], pnl / allocation * 100, places=7)
        self.assertAlmostEqual(trade["price_return_pct"], -25.1, places=9)
        self.assertAlmostEqual(trade["duration_sec"], 20.0, places=9)
        self.assertEqual(trade["entry_fee"], entry_fee)

        self.assertAlmostEqual(snap["account"]["cash"], 85.0 - allocation + net, places=9)
        self.assertAlmostEqual(snap["account"]["realized_pnl"], pnl, places=9)
        self.assertAlmostEqual(snap["account"]["fees_paid"], entry_fee + exit_fee, places=9)
        self.assertAlmostEqual(snap["account"]["equity"], snap["account"]["cash"], places=9)
        self.assertAlmostEqual(snap["account"]["total_pnl"], pnl, places=9)
        self.assertEqual(snap["account"]["losses"], 1)
        self.assertEqual(snap["account"]["wins"], 0)
        self.assertEqual(snap["account"]["closed_trades"], 1)
        self.assertEqual(snap["account"]["win_rate"], 0.0)
        # 42.50 debit, exit 25.1% below entry, both fees charged -> about −$10.83 (−25.47% on the debit).
        self.assertAlmostEqual(pnl, -10.83, places=2)
        self.assertLess(pnl / allocation, -0.25)

        decision = events(snap, "decision", action="EXIT")[0]
        self.assertEqual(decision["agent"], "Guardian")
        self.assertEqual(decision["meta"]["reason_code"], "stop_loss")
        self.assertEqual(decision["title"], "Exit · AAA")
        self.assertIn("Hard stop-loss triggered", decision["message"])
        self.assertIn("−25.1%", decision["message"])

        exit_event = events(snap, "exit")[0]
        self.assertEqual(exit_event["agent"], "Guardian")
        self.assertEqual(exit_event["meta"]["reason_code"], "stop_loss")
        self.assertAlmostEqual(exit_event["meta"]["pnl"], pnl, places=9)
        self.assertAlmostEqual(exit_event["meta"]["exit_fee"], exit_fee, places=9)
        self.assertIn("Trigger: Hard stop-loss", exit_event["message"])
        self.assertIn("−$10.83", exit_event["message"])

        exit_fee_events = [e for e in events(snap, "fee") if e["meta"].get("fee_kind") == "exit"]
        self.assertEqual(len(exit_fee_events), 1)
        self.assertEqual(exit_fee_events[0]["action"], "EXIT_FEE")
        self.assertAlmostEqual(-exit_fee_events[0]["amount"], exit_fee, places=9)
        self.assertEqual(exit_fee_events[0]["meta"]["trade_id"], trade["id"])

        # Cooldown registered; the token shows the stop-hit state from the council review.
        self.assertAlmostEqual(snap["cooldowns"][token_id], self.clock.now + config.COOLDOWN_SEC, places=9)
        token = snap["tokens"][0]
        self.assertFalse(token["held"])
        self.assertEqual(token["decision"]["action"], "EXIT")
        self.assertEqual(token["decision"]["label"], "Stopped out")
        self.assertEqual(token["opinions"]["guardian"]["label"], "Stop hit")
        self.assertAlmostEqual(token["cooldown_remaining_sec"], config.COOLDOWN_SEC, places=9)

        # Equity curve records the post-exit equity.
        self.assertAlmostEqual(snap["equity_curve"][-1]["equity"], snap["account"]["equity"], places=9)
        self.assertEqual(snap["equity_curve"][-1]["t"], self.clock.now)
        self.assertEqual(snap["counters"]["exits"], 1)
        self.assertEqual(snap["counters"]["fees"], 2)
        self.assertLedgerMatchesFile(snap)

    def test_exact_stop_boundary_also_triggers(self) -> None:
        self._open_one()
        self.provider.set_price("solana:AAA", 0.75)
        self.clock.advance(10)
        snap = self.run_cycle()
        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["trade_history"][0]["reason_code"], "stop_loss")
        self.assertAlmostEqual(snap["trade_history"][0]["exit_price"], 0.75, places=12)

    def test_cooldown_blocks_immediate_reentry_then_allows_it(self) -> None:
        self._open_one()
        token_id = "solana:AAA"
        self.provider.set_price(token_id, 0.70)
        self.clock.advance(10)
        snap = self.run_cycle()
        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["trade_history"][0]["reason_code"], "stop_loss")
        cooldown_until = self.clock.now + config.COOLDOWN_SEC
        before_ids = {event["id"] for event in snap["ledger"]}

        # 10 seconds later the setup is still strong, but Guardian remembers the exit.
        self.clock.advance(10)
        snap = self.run_cycle()
        self.assertEqual(snap["positions"], [])
        token = snap["tokens"][0]
        self.assertEqual(token["opinions"]["allocator"]["stance"], "enter")
        self.assertEqual(token["opinions"]["guardian"]["stance"], "blocked")
        self.assertEqual(token["opinions"]["guardian"]["code"], "cooldown")
        self.assertEqual(token["decision"]["action"], "REJECT")
        self.assertEqual(token["decision"]["reason_code"], "cooldown")
        self.assertIn("Cooldown active", token["decision"]["reason"])
        new = self.new_events(before_ids, snap)
        self.assertEqual(sorted(event["type"] for event in new), ["decision", "rejected"])
        rejected = [event for event in new if event["type"] == "rejected"][0]
        self.assertEqual(rejected["meta"]["stage"], "risk_gate")
        self.assertEqual(rejected["meta"]["code"], "cooldown")
        self.assertEqual(len(events(snap, "entry")), 1)  # only the first, now-closed entry
        self.assertEqual(snap["counters"]["entries"], 1)

        # After the 90s cooldown the same setup can be entered again, sized off current cash.
        self.clock.advance(81)
        self.assertGreater(self.clock.now, cooldown_until)
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 1)
        position = snap["positions"][0]
        self.assertEqual(position["symbol"], "AAA")
        self.assertAlmostEqual(position["entry_price"], 0.70, places=12)
        self.assertAlmostEqual(position["stop_price"], 0.525, places=12)
        cash_before = 42.5 + snap["trade_history"][0]["exit_net"]
        self.assertAlmostEqual(position["entry_spend"], cash_before * 0.5, places=9)
        self.assertEqual(snap["tokens"][0]["decision"]["action"], "ENTER")
        self.assertEqual(snap["cooldowns"], {})
        self.assertEqual(snap["counters"]["entries"], 2)
        self.assertEqual(snap["account"]["losses"], 1)

    def test_thesis_exit_fires_before_the_stop_is_hit(self) -> None:
        snap, _ = self._open_one()
        before_ids = {event["id"] for event in snap["ledger"]}
        self.provider.set_price("solana:AAA", 0.90)
        self.provider.update(
            "solana:AAA",
            changes={"m5": -8.0, "h1": -25.0, "h6": -30.0, "h24": -10.0},
            txns={tf: {"buys": 100, "sells": 900} for tf in ("m5", "h1", "h6", "h24")},
        )
        self.clock.advance(10)
        snap = self.run_cycle()

        self.assertEqual(snap["positions"], [])
        trade = snap["trade_history"][0]
        self.assertEqual(trade["reason_code"], "thesis_exit")
        self.assertEqual(trade["trigger_agent"], "Allocator")
        self.assertAlmostEqual(trade["exit_price"], 0.90, places=12)
        decision = events(snap, "decision", action="EXIT")[0]
        self.assertEqual(decision["agent"], "Allocator")
        self.assertEqual(decision["meta"]["reason_code"], "thesis_exit")
        self.assertIn("Thesis broken", decision["message"])
        fee_events = [e for e in events(snap, "fee") if e["meta"].get("fee_kind") == "exit"]
        self.assertEqual(len(fee_events), 1)
        new = self.new_events(before_ids, snap)
        self.assertEqual(sorted(event["type"] for event in new), ["decision", "exit", "fee"])
        self.assertAlmostEqual(snap["account"]["realized_pnl"], trade["realized_pnl"], places=9)
        self.assertEqual(snap["account"]["losses"], 1)
        token = snap["tokens"][0]
        self.assertEqual(token["decision"]["label"], "Thesis exit")
        self.assertEqual(token["opinions"]["guardian"]["stance"], "approved")  # price above the stop

    def test_manual_close_and_unknown_position_errors(self) -> None:
        snap, position_id = self._open_one()
        self.provider.set_price("solana:AAA", 1.05)
        self.clock.advance(10)
        snap = self.run_cycle()
        self.assertEqual(snap["positions"][0]["decision"]["action"], "HOLD")

        snap = self.desk.close_position(position_id)
        self.assertEqual(snap["positions"], [])
        trade = snap["trade_history"][0]
        self.assertEqual(trade["reason_code"], "manual")
        self.assertEqual(trade["trigger_agent"], "Operator")
        self.assertAlmostEqual(trade["exit_price"], 1.05, places=12)
        self.assertGreater(trade["realized_pnl"], 0)
        self.assertEqual(snap["account"]["wins"], 1)
        decision = events(snap, "decision", action="EXIT")[0]
        self.assertEqual(decision["agent"], "Operator")
        self.assertIn("Manual exit chosen by operator", decision["message"])
        self.assertEqual(snap["tokens"][0]["decision"]["label"], "Manual exit")
        self.assertTrue(snap["tokens"][0]["decision"]["executed"])
        self.assertAlmostEqual(snap["cooldowns"]["solana:AAA"], self.clock.now + config.COOLDOWN_SEC, places=9)
        self.assertEqual(snap["counters"]["exits"], 1)
        self.assertEqual(snap["counters"]["fees"], 2)
        # 1.05 exit clears the stop, so no thesis/stop exit was proposed by the council.
        self.assertEqual(events(snap, "decision", action="HOLD")[0]["meta"]["conviction"] is not None, True)

        with self.assertRaises(DeskError) as caught:
            self.desk.close_position(position_id)
        self.assertEqual(caught.exception.status, 404)
        self.assertEqual(caught.exception.code, "not_found")

        with self.assertRaises(DeskError) as caught:
            self.desk.close_position("pos_does_not_exist")
        self.assertEqual(caught.exception.status, 404)

    def test_manual_close_refuses_stale_quotes(self) -> None:
        snap, position_id = self._open_one()
        self.clock.advance(config.STALE_AFTER_SEC + 1)
        with self.assertRaises(DeskError) as caught:
            self.desk.close_position(position_id)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "stale_quote")
        self.assertEqual(len(self.desk.snapshot["positions"]), 1)


class StaleFeedTests(DeskTestBase):
    def test_stale_marks_freeze_trading_and_recovery_resumes_safely(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 1)
        position_id = snap["positions"][0]["id"]
        before_ids = {event["id"] for event in snap["ledger"]}

        # The mark feed goes dark. Even though the last known mark is well above the stop,
        # nothing may be traded on a quote older than the freshness limit.
        self.provider.fail_refresh = True
        self.clock.advance(50)
        snap = self.run_cycle()
        self.assertNotEqual(snap["meta"]["status"], "live")
        self.assertEqual(snap["meta"]["status"], "degraded")
        self.assertIn("DEX feed unreachable", snap["meta"]["last_error"])
        self.assertEqual(len(snap["positions"]), 1)
        self.assertEqual(snap["tokens"][0]["decision"]["action"], "STALE")
        self.assertFalse(snap["tokens"][0]["decision"]["executed"])
        self.assertTrue(snap["tokens"][0]["stale"])
        self.assertGreater(snap["tokens"][0]["quote_age_sec"], config.STALE_AFTER_SEC)
        self.assertEqual(snap["counters"]["entries"], 1)
        self.assertEqual(snap["counters"]["exits"], 0)
        new = self.new_events(before_ids, snap)
        self.assertEqual([event["title"] for event in new], ["Trading paused — stale marks"])
        self.assertIn("no entries, exits or fees are simulated until data returns", new[0]["message"])
        self.assertIn("DEX feed unreachable", new[0]["message"])

        # Manual closes are refused while the quote is stale.
        with self.assertRaises(DeskError) as caught:
            self.desk.close_position(position_id)
        self.assertEqual(caught.exception.code, "stale_quote")

        # Submitting a second stale cycle must not spam the pause log.
        self.clock.advance(10)
        snap = self.run_cycle()
        self.assertEqual(len(events(snap, "system", title="Trading paused — stale marks")), 1)

        # Data returns below the stop: the backlog is not replayed, but this cycle's stop does fire.
        before_recovery = {event["id"] for event in snap["ledger"]}
        self.provider.fail_refresh = False
        self.provider.set_price("solana:AAA", 0.74)
        self.clock.advance(10)
        snap = self.run_cycle()
        self.assertEqual(snap["meta"]["status"], "live")
        self.assertIsNone(snap["meta"]["last_error"])
        self.assertEqual(snap["positions"], [])
        trade = snap["trade_history"][0]
        self.assertEqual(trade["reason_code"], "stop_loss")
        self.assertAlmostEqual(trade["exit_price"], 0.74, places=12)
        new = self.new_events(before_recovery, snap)
        self.assertEqual(sorted(event["title"] for event in new), ["Exit fee · AAA", "Exit filled · AAA", "Exit · AAA", "Market feed restored"])
        restored = next(event for event in new if event["title"] == "Market feed restored")
        self.assertIn("Fresh marks are back", restored["message"])
        self.assertEqual(snap["tokens"][0]["decision"]["action"], "EXIT")
        self.assertTrue(snap["tokens"][0]["decision"]["executed"])
        self.assertFalse(snap["tokens"][0]["held"])

    def test_watchlist_tokens_missing_from_refresh_are_frozen_individually(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.provider.add("solana:BBB", "solana", "BBB")
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 2)

        # BBB disappears from DexScreener; AAA keeps updating. Advance past the freshness limit.
        self.provider.omit.add("solana:BBB")
        self.clock.advance(config.STALE_AFTER_SEC + 5)
        snap = self.run_cycle()
        by_symbol = {token["symbol"]: token for token in snap["tokens"]}
        self.assertFalse(by_symbol["AAA"]["stale"])
        self.assertIn(by_symbol["AAA"]["decision"]["action"], ("HOLD",))
        self.assertEqual(by_symbol["BBB"]["decision"]["action"], "STALE")
        self.assertTrue(by_symbol["BBB"]["stale"])
        self.assertEqual(snap["meta"]["status"], "degraded")
        self.assertIn("1 token(s) had no fresh quote", snap["meta"]["last_error"])
        self.assertEqual(len(snap["positions"]), 2)
        self.assertEqual(events(snap, "system", title="Trading paused — stale marks"), [])
        self.assertEqual(len(events(snap, "decision", action="HOLD")), 1)

    def test_cold_start_without_discovery_waits_without_trading(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.provider.fail_discover = True
        snap = self.run_cycle()
        self.assertEqual(snap["tokens"], [])
        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["meta"]["status"], "degraded")
        self.assertEqual(snap["meta"]["cycle_number"], 1)
        self.assertAlmostEqual(snap["meta"]["next_discovery_at"], self.clock.now + config.DISCOVERY_RETRY_SEC, places=6)
        self.assertEqual(snap["counters"]["entries"], 0)
        self.assertEqual(snap["counters"]["decisions"], 0)
        titles = [event["title"] for event in snap["ledger"]]
        self.assertEqual(titles[:2], ["Waiting for market data", "Market scan failed"])
        self.assertIn("no simulated trades are made without live prices", snap["ledger"][0]["message"])
        self.assertIn("retrying in 25s", snap["ledger"][1]["message"])
        self.assertEqual(snap["ledger"][0]["agent"], "Scout")

        # Recovery after the retry window: discovery marks are fresh and usable immediately.
        self.provider.fail_discover = False
        self.clock.advance(config.DISCOVERY_RETRY_SEC + 1)
        snap = self.run_cycle()
        self.assertEqual(len(snap["tokens"]), 1)
        self.assertEqual(len(snap["positions"]), 1)
        self.assertEqual(snap["meta"]["status"], "live")
        self.assertEqual(snap["meta"]["cycle_number"], 2)
        self.assertEqual(snap["tokens"][0]["symbol"], "AAA")
        self.assertAlmostEqual(snap["positions"][0]["entry_spend"], 42.5, places=9)
        self.assertEqual(self.provider.refresh_calls, 0)  # first admitted tokens already carry a discovery mark
        self.assertEqual(events(snap, "system", title="Market scan complete")[0]["agent"], "Scout")

    def test_partial_discovery_failure_keeps_healthy_chain(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.provider.add("bsc:BBB", "bsc", "BBB")
        self.provider.discover_errors = {"bsc": "rate limited by market-data API (HTTP 429)"}
        snap = self.run_cycle()
        self.assertEqual([token["symbol"] for token in snap["tokens"]], ["AAA"])
        self.assertEqual(len(snap["positions"]), 1)
        self.assertEqual(snap["meta"]["status"], "degraded")
        self.assertIn("BSC: rate limited", snap["meta"]["last_error"])
        self.assertAlmostEqual(snap["meta"]["next_discovery_at"], self.clock.now + config.DISCOVERY_RETRY_SEC, places=6)
        scan = events(snap, "system", title="Market scan complete")[0]
        self.assertIn("Partial discovery failure", scan["message"])
        self.assertTrue(scan["meta"]["partial"])
        # Mark refresh errors are tolerated as long as discovery marks are fresh.
        self.assertEqual(len(events(snap, "entry")), 1)


class DiscoveryRotationTests(DeskTestBase):
    def test_held_tokens_survive_discovery_rotation_while_unheld_ones_drop(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.provider.add("solana:WEAK", "solana", "WEAK", **meh())
        snap = self.run_cycle()
        self.assertEqual([pos["symbol"] for pos in snap["positions"]], ["AAA"])
        self.assertEqual(snap["tokens"][1]["symbol"], "WEAK")
        self.assertEqual(snap["tokens"][1]["decision"]["action"], "WATCH")

        # GeckoTerminal rotates: AAA and WEAK are no longer trending, NEW is.
        self.provider.unlist("solana:AAA", "solana")
        self.provider.unlist("solana:WEAK", "solana")
        self.provider.add("solana:NEW", "solana", "NEW", liquidity_usd=450_000)
        self.clock.advance(config.DISCOVERY_INTERVAL_SEC)
        before_ids = {event["id"] for event in snap["ledger"]}
        snap = self.run_cycle()

        symbols = [token["symbol"] for token in snap["tokens"]]
        self.assertEqual(sorted(symbols), ["AAA", "NEW"])
        self.assertNotIn("WEAK", symbols)
        by_symbol = {token["symbol"]: token for token in snap["tokens"]}
        self.assertTrue(by_symbol["AAA"]["held"])
        self.assertTrue(by_symbol["NEW"]["held"])  # NEW took the second slot
        self.assertAlmostEqual(by_symbol["AAA"]["price"], 1.0, places=12)
        self.assertFalse(by_symbol["AAA"]["stale"])
        self.assertEqual(snap["positions"][0]["symbol"], "AAA")
        self.assertEqual(len(snap["positions"]), 2)
        self.assertEqual(snap["positions"][1]["symbol"], "NEW")
        # Second entry is sized off the cash remaining after the carried position.
        self.assertAlmostEqual(sorted(p["entry_spend"] for p in snap["positions"])[0], 21.25, places=9)
        self.assertAlmostEqual(sorted(p["entry_spend"] for p in snap["positions"])[1], 42.5, places=9)
        self.assertEqual(snap["tokens"][0]["opinions"]["guardian"]["stance"], "approved")
        new = self.new_events(before_ids, snap)
        titles = {event["title"] for event in new}
        self.assertIn("Market scan complete", titles)
        self.assertIn("Entry filled · NEW", titles)
        self.assertEqual(sum(1 for event in new if event["type"] == "system" and event["title"] == "Market scan complete"), 1)
        self.assertEqual(len(events(snap, "system", title="Market scan complete")), 2)  # one per discovery so far

    def test_scout_logs_screened_out_pools(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.provider.rejected["solana"] = [
            {
                "token_id": "solana:THIN", "chain": "solana", "symbol": "THIN", "name": "Thin Pool",
                "pool_address": "pool-thin", "token_address": "thin",
                "reason": "pool depth $5,000 is below the $25,000 floor", "code": "liquidity",
                "metrics": {"liquidity_usd": 5_000.0, "volume_24h_usd": 50_000.0, "trending_rank": 7},
            },
            {
                "token_id": "solana:QUIET", "chain": "solana", "symbol": "QUIET", "name": "Quiet Pool",
                "pool_address": "pool-quiet", "token_address": "quiet",
                "reason": "24h volume $10,000 is below the $100,000 floor", "code": "volume",
                "metrics": {"liquidity_usd": 80_000.0, "volume_24h_usd": 10_000.0, "trending_rank": 8},
            },
        ]
        snap = self.run_cycle()
        rejected = events(snap, "rejected", agent="Scout")
        self.assertEqual(len(rejected), 2)
        self.assertEqual({event["symbol"] for event in rejected}, {"THIN", "QUIET"})
        for event in rejected:
            self.assertEqual(event["action"], "SCREENED_OUT")
            self.assertEqual(event["meta"]["stage"], "discovery")
            self.assertEqual(event["token_id"].split(":")[1], event["symbol"])
        scan = events(snap, "system", title="Market scan complete")[0]
        self.assertEqual(scan["meta"]["screened_out"], 2)
        self.assertIn("2 trending pools screened out", scan["message"])
        self.assertEqual(snap["counters"]["rejections"], 2)


class DecisionLoggingTests(DeskTestBase):
    def test_declined_setup_is_logged_as_rejection_but_not_as_a_trade(self) -> None:
        self.provider.add("solana:HYPE", "solana", "HYPE", **hype())
        snap = self.run_cycle()
        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["counters"]["entries"], 0)
        self.assertEqual(snap["meta"]["status"], "live")
        token = snap["tokens"][0]
        self.assertEqual(token["opinions"]["allocator"]["stance"], "reject")
        self.assertEqual(token["opinions"]["allocator"]["label"], "Decline")
        self.assertEqual(token["opinions"]["guardian"]["stance"], "standby")
        self.assertEqual(token["decision"]["action"], "REJECT")
        self.assertEqual(token["decision"]["label"], "Declined")
        self.assertFalse(token["decision"]["executed"])
        self.assertEqual(token["decision"]["reason_code"], "council")
        self.assertIn("Declined:", token["decision"]["reason"])
        self.assertEqual(len(events(snap, "decision", action="REJECT", agent="Allocator")), 1)
        rejected = events(snap, "rejected")
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["meta"]["stage"], "council")
        self.assertEqual(rejected[0]["meta"]["code"], "council")
        self.assertEqual(rejected[0]["agent"], "Allocator")
        self.assertEqual(rejected[0]["symbol"], "HYPE")
        self.assertEqual(snap["counters"]["rejections"], 1)
        self.assertEqual(snap["counters"]["entries"], 0)
        self.assertEqual(snap["counters"]["fees"], 0)
        self.assertEqual(snap["positions"], [])

    def test_unremarkable_setup_is_only_watched(self) -> None:
        self.provider.add("solana:MEH", "solana", "MEH", **meh())
        snap = self.run_cycle()
        token = snap["tokens"][0]
        self.assertEqual(token["opinions"]["allocator"]["stance"], "watch")
        self.assertEqual(token["decision"]["action"], "WATCH")
        self.assertEqual(token["decision"]["label"], "Watch")
        self.assertFalse(token["decision"]["executed"])
        self.assertEqual(events(snap, "rejected"), [])
        self.assertEqual(len(events(snap, "decision", action="WATCH", agent="Allocator")), 1)
        self.assertEqual(snap["counters"]["rejections"], 0)
        self.assertEqual(snap["counters"]["decisions"], 1)
        self.assertEqual(snap["positions"], [])

    def test_every_fresh_cycle_writes_one_decision_per_token(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.provider.add("solana:MEH", "solana", "MEH", **meh())
        self.provider.add("solana:HYPE", "solana", "HYPE", **hype())
        snap = self.run_cycle()
        self.assertEqual(snap["counters"]["decisions"], 3)
        self.assertEqual(len(events(snap, "decision")), 3)
        self.assertEqual(len(events(snap, "entry")), 1)
        self.assertEqual(snap["counters"]["rejections"], 1)

        # Next cycle: one HOLD for AAA, one WATCH for MEH, one REJECT for HYPE.
        self.clock.advance(config.CYCLE_INTERVAL_SEC)
        before_ids = {event["id"] for event in snap["ledger"]}
        snap = self.run_cycle()
        new = self.new_events(before_ids, snap)
        decisions = sorted(event["action"] for event in new if event["type"] == "decision")
        self.assertEqual(decisions, ["HOLD", "REJECT", "WATCH"])
        token_actions = {token["symbol"]: token["decision"]["action"] for token in snap["tokens"]}
        self.assertEqual(token_actions, {"AAA": "HOLD", "MEH": "WATCH", "HYPE": "REJECT"})
        hold = events(snap, "decision", action="HOLD")[0]
        self.assertEqual(hold["agent"], "Allocator")
        self.assertIn("Thesis intact", hold["message"])
        self.assertEqual(snap["counters"]["entries"], 1)
        self.assertEqual(snap["counters"]["exits"], 0)
        self.assertEqual(len(snap["positions"]), 1)
        self.assertEqual(snap["meta"]["cycle_number"], 2)
        self.assertEqual(len(snap["equity_curve"]), 2)
        self.assertAlmostEqual(snap["equity_curve"][-1]["equity"], snap["account"]["equity"], places=9)
        self.assertLedgerMatchesFile(snap)


class ControlAndPersistenceTests(DeskTestBase):
    def test_pause_freezes_the_cycle_until_resumed(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.desk.pause()
        snap = self.desk.snapshot
        self.assertTrue(snap["meta"]["paused"])
        self.assertEqual(snap["ledger"][0]["title"], "Desk paused")
        self.assertFalse(self.desk.run_cycle())
        self.assertEqual(self.desk.snapshot["counters"]["events_total"], snap["counters"]["events_total"])
        self.assertEqual(self.desk.snapshot["tokens"], [])
        # Pausing twice is a no-op.
        self.desk.pause()
        self.assertEqual(len(events(self.desk.snapshot, "system", title="Desk paused")), 1)

        # Forced cycles still refuse to run while paused unless explicitly forced by the scheduler.
        self.provider.fail_refresh = False
        self.assertFalse(self.desk.run_cycle())
        self.assertEqual(self.desk.snapshot["counters"]["entries"], 0)

        self.desk.resume()
        snap = self.desk.snapshot
        self.assertFalse(snap["meta"]["paused"])
        self.assertEqual(snap["meta"]["next_cycle_at"], self.clock.now)
        self.assertEqual(snap["ledger"][0]["title"], "Desk resumed")
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 1)

    def test_state_is_restored_from_checkpoint_on_restart(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA", liquidity_usd=400_000)
        self.provider.add("solana:BBB", "solana", "BBB", liquidity_usd=500_000)
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 2)
        self.clock.advance(10)
        self.provider.set_price("solana:AAA", 1.04)
        snap = self.run_cycle()
        old_ids = sorted(pos["id"] for pos in snap["positions"])
        old_cash = snap["account"]["cash"]
        old_cycle = snap["meta"]["cycle_number"]
        old_trade_count = len(snap["trade_history"])
        self.assertEqual(old_cycle, 2)

        restored = self.make_desk(StateStore(self.data_dir))
        snap2 = restored.snapshot
        self.assertEqual(sorted(pos["id"] for pos in snap2["positions"]), old_ids)
        self.assertAlmostEqual(snap2["account"]["cash"], old_cash, places=9)
        self.assertEqual(snap2["meta"]["cycle_number"], old_cycle)
        self.assertEqual(len(snap2["trade_history"]), old_trade_count)
        self.assertEqual(snap2["meta"]["status"], "starting")
        self.assertEqual(snap2["meta"]["paused"], False)
        self.assertEqual(snap2["ledger"][0]["title"], "Desk restored")
        self.assertIn("Mode remains PAPER ONLY", snap2["ledger"][0]["message"])
        self.assertEqual(snap2["ledger"][0]["agent"], "Guardian")
        # Restart sets next events immediately and keeps the same paper account.
        self.assertEqual(snap2["meta"]["next_cycle_at"], self.clock.now)
        self.assertEqual(snap2["meta"]["next_discovery_at"], self.clock.now)
        self.assertEqual(snap2["account"]["starting_balance"], 85.0)
        self.assertEqual(len(self.store.read_ledger()), snap2["counters"]["events_total"])

        # A cycle on the restored desk resumes from the same positions and cash.
        self.clock.advance(1)
        snap3 = self.run_cycle(restored)
        self.assertEqual(sorted(pos["id"] for pos in snap3["positions"]), old_ids)
        self.assertEqual(len(snap3["positions"]), 2)
        self.assertEqual(snap3["meta"]["cycle_number"], old_cycle + 1)
        self.assertEqual(snap3["meta"]["status"], "live")
        self.assertAlmostEqual(snap3["account"]["cash"], old_cash, places=9)

    def test_reset_archives_prior_ledger_and_restores_the_mandate(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 1)
        self.clock.advance(10)
        self.desk.pause()
        old_events_total = self.desk.snapshot["counters"]["events_total"]
        self.assertEqual(old_events_total, 6)  # armed, scan, decision, entry, fee, paused

        snap = self.desk.reset()
        self.assertEqual(snap["account"]["cash"], 85.0)
        self.assertEqual(snap["account"]["realized_pnl"], 0.0)
        self.assertEqual(snap["account"]["fees_paid"], 0.0)
        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["tokens"], [])
        self.assertEqual(snap["trade_history"], [])
        self.assertEqual(snap["counters"]["entries"], 0)
        self.assertEqual(snap["counters"]["exits"], 0)
        self.assertEqual(snap["counters"]["fees"], 0)
        self.assertEqual(snap["counters"]["events_total"], 1)
        self.assertEqual(snap["meta"]["cycle_number"], 0)
        self.assertFalse(snap["meta"]["paused"])
        self.assertEqual(snap["meta"]["status"], "starting")
        self.assertEqual(snap["equity_curve"], [{"t": self.clock.now, "equity": 85.0}])
        self.assertEqual(len(snap["ledger"]), 1)
        self.assertEqual(snap["ledger"][0]["title"], "Paper account reset")
        self.assertIn("PAPER ONLY", snap["ledger"][0]["message"])
        self.assertIn("Prior ledger archived", snap["ledger"][0]["message"])

        archive = sorted((self.data_dir / "archive").iterdir())
        self.assertEqual(len(archive), 2)
        ledger_archives = [path for path in archive if path.suffix == ".jsonl"]
        state_archives = [path for path in archive if path.suffix == ".json"]
        self.assertEqual(len(ledger_archives), 1)
        self.assertEqual(len(state_archives), 1)
        archived_events = [json.loads(line) for line in ledger_archives[0].read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len(archived_events), old_events_total)
        self.assertEqual(archived_events[0]["title"], "Paper desk armed")
        archived_state = json.loads(state_archives[0].read_text(encoding="utf-8"))
        self.assertEqual(len(archived_state["positions"]), 1)

        # The fresh active ledger only contains the reset and whatever happens next.
        active = self.store.read_ledger()
        self.assertEqual([event["title"] for event in active], ["Paper account reset"])
        self.assertEqual(snap["ledger"][-1]["title"], "Paper account reset")

        self.clock.advance(1)
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 1)
        self.assertAlmostEqual(snap["positions"][0]["entry_spend"], 42.5, places=9)
        self.assertEqual(snap["account"]["fees_paid"], 42.5 * config.FEE_RATE / (1 + config.FEE_RATE))
        self.assertEqual(len(self.store.read_ledger()), 5)  # reset, scan, decision, entry, fee

    def test_scheduler_thread_runs_cycles_and_pause_holds_it(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.desk.start()
        try:
            # The scheduler uses real time for wakeups; give it a moment to run the first cycle.
            import time as real_time

            end = real_time.monotonic() + 4.0
            while real_time.monotonic() < end:
                snap = self.desk.snapshot
                if snap["meta"]["cycle_number"] >= 1:
                    break
                real_time.sleep(0.05)
            snap = self.desk.snapshot
            self.assertGreaterEqual(snap["meta"]["cycle_number"], 1)
            self.assertEqual(len(snap["positions"]), 1)

            self.desk.pause()
            self.assertTrue(self.desk.snapshot["meta"]["paused"])
            # A forced one-shot run while paused executes a single cycle and stays paused.
            self.desk.request_cycle()
            end = real_time.monotonic() + 4.0
            while real_time.monotonic() < end:
                snap = self.desk.snapshot
                if snap["meta"]["cycle_number"] >= 2:
                    break
                real_time.sleep(0.05)
            self.assertGreaterEqual(self.desk.snapshot["meta"]["cycle_number"], 2)
            self.assertTrue(self.desk.snapshot["meta"]["paused"])
        finally:
            self.desk.stop()
        self.assertFalse(self.desk._thread.is_alive())


class SessionLifecycleTests(DeskTestBase):
    def _open(self, *symbols: str) -> dict:
        for symbol in symbols:
            self.provider.add(f"solana:{symbol}", "solana", symbol)
        return self.run_cycle()

    def test_initial_session_is_active_and_every_event_is_tagged(self) -> None:
        snap = self.desk.snapshot
        sess = snap["session"]
        self.assertTrue(sess["id"].startswith("ses_"))
        self.assertEqual(sess["index"], 1)
        self.assertEqual(sess["status"], "active")
        self.assertIsNone(sess["stopped_at"])
        self.assertEqual(sess["started_at"], self.clock.now)
        self.assertEqual(snap["sessions"], [])
        for event in snap["ledger"]:
            self.assertEqual(event["session_id"], sess["id"])
            self.assertEqual(event["session_index"], 1)

        self.provider.add("solana:AAA", "solana", "AAA")
        self.clock.advance(5)
        snap = self.run_cycle()
        for event in snap["ledger"]:
            self.assertEqual(event["session_id"], sess["id"])
            self.assertEqual(event["session_index"], 1)
        self.assertEqual(len(events(snap, "entry")), 1)

    def test_stop_session_settles_open_positions_at_last_marks_and_records_history(self) -> None:
        snap = self._open("AAA", "BBB")
        self.assertEqual(len(snap["positions"]), 2)
        sid = snap["session"]["id"]
        self.clock.advance(10)
        self.provider.set_price("solana:AAA", 1.10)
        self.provider.set_price("solana:BBB", 0.90)
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 2)  # 0.90 is above the 0.75 stop: both hold

        # Stopping while paused is allowed and clears the pause; quotes are stale by now,
        # so settlement must use the last observed marks.
        self.desk.pause()
        self.assertTrue(self.desk.snapshot["meta"]["paused"])
        self.clock.advance(config.STALE_AFTER_SEC + 5)
        stopped_at = self.clock.now
        before_stop_ids = {event["id"] for event in self.desk.snapshot["ledger"]}

        snap = self.desk.stop_session()

        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["account"]["open_positions"], 0)
        self.assertAlmostEqual(snap["account"]["cash"], snap["account"]["equity"], places=9)
        self.assertFalse(snap["meta"]["paused"])
        self.assertEqual(snap["meta"]["status"], "stopped")
        self.assertIsNone(snap["meta"]["next_cycle_at"])
        self.assertIsNone(snap["meta"]["next_discovery_at"])
        self.assertIsNone(snap["meta"]["last_error"])
        self.assertEqual(snap["cooldowns"], {})
        sess = snap["session"]
        self.assertEqual(sess["id"], sid)
        self.assertEqual(sess["status"], "stopped")
        self.assertEqual(sess["stopped_at"], stopped_at)

        # Open positions are settled at the last observed token marks with the standard exit fee.
        trades = snap["trade_history"]
        self.assertEqual(len(trades), 2)
        by_symbol = {trade["symbol"]: trade for trade in trades}
        self.assertEqual(by_symbol["AAA"]["reason_code"], "session_stop")
        self.assertEqual(by_symbol["BBB"]["reason_code"], "session_stop")
        self.assertEqual(by_symbol["AAA"]["trigger_agent"], "Operator")
        self.assertEqual(by_symbol["BBB"]["trigger_agent"], "Operator")
        self.assertAlmostEqual(by_symbol["AAA"]["exit_price"], 1.10, places=12)
        self.assertAlmostEqual(by_symbol["BBB"]["exit_price"], 0.90, places=12)
        for trade in trades:
            self.assertGreater(trade["exit_fee"], 0)
            self.assertAlmostEqual(trade["exit_fee"], trade["exit_gross"] * config.FEE_RATE, places=12)
            self.assertAlmostEqual(trade["exit_net"], trade["exit_gross"] - trade["exit_fee"], places=12)
            self.assertAlmostEqual(trade["realized_pnl"], trade["exit_net"] - trade["entry_spend"], places=9)
        self.assertEqual(snap["counters"]["exits"], 2)
        self.assertEqual(snap["counters"]["fees"], 4)  # two entry fees + two exit fees

        # Ledger: session-stop decisions, exit fills, exit fees and the final summary.
        new_events = self.new_events(before_stop_ids, snap)
        stop_decisions = [ev for ev in new_events if ev["type"] == "decision" and ev.get("action") == "EXIT"]
        self.assertEqual(len(stop_decisions), 2)
        for ev in stop_decisions:
            self.assertEqual(ev["agent"], "Operator")
            self.assertEqual(ev["meta"]["reason_code"], "session_stop")
            self.assertTrue(ev["meta"]["executed"])
            self.assertIn("Session stop chosen by operator", ev["message"])
        exit_events = [ev for ev in new_events if ev["type"] == "exit"]
        self.assertEqual(len(exit_events), 2)
        for ev in exit_events:
            self.assertEqual(ev["meta"]["reason_code"], "session_stop")
            self.assertIn("Trigger: Session stop.", ev["message"])
        exit_fees = [ev for ev in new_events if ev["type"] == "fee" and ev["action"] == "EXIT_FEE"]
        self.assertEqual(len(exit_fees), 2)
        self.assertEqual(snap["ledger"][0]["type"], "system")
        self.assertEqual(snap["ledger"][0]["title"], "Session stopped")
        self.assertIn("Session #1 stopped by operator", snap["ledger"][0]["message"])
        self.assertIn("2 open position(s) settled at their last observed marks", snap["ledger"][0]["message"])
        self.assertIn("All prior logs and session history are kept", snap["ledger"][0]["message"])
        for ev in snap["ledger"]:
            self.assertEqual(ev["session_id"], sid)
            self.assertEqual(ev["session_index"], 1)
        for token in snap["tokens"]:
            self.assertEqual(token["decision"]["reason_code"], "session_stop")
            self.assertEqual(token["decision"]["label"], "Session stop")
            self.assertFalse(token["held"])

        # Recorded summary + full session history.
        self.assertEqual(len(snap["sessions"]), 1)
        rec = snap["sessions"][0]
        self.assertEqual(rec["id"], sid)
        self.assertEqual(rec["index"], 1)
        self.assertEqual(rec["status"], "stopped")
        self.assertEqual(rec["stopped_at"], stopped_at)
        self.assertEqual(rec["settled_count"], 2)
        self.assertEqual(rec["closed_trades"], 2)
        self.assertEqual(rec["open_positions"], 0)
        self.assertEqual(rec["cycles"], 2)
        self.assertEqual(rec["events_total"], snap["counters"]["events_total"])
        self.assertAlmostEqual(rec["equity"], snap["account"]["equity"], places=9)
        self.assertAlmostEqual(rec["total_pnl"], snap["account"]["total_pnl"], places=9)
        self.assertAlmostEqual(rec["fees_paid"], snap["account"]["fees_paid"], places=9)
        self.assertNotIn("trades", rec)

        history = self.desk.session_history()
        self.assertEqual(history["current"]["id"], sid)
        self.assertEqual(history["current"]["settled_count"], 2)
        self.assertEqual(len(history["sessions"]), 1)
        full = history["sessions"][0]
        self.assertEqual(len(full["trades"]), 2)
        self.assertEqual({trade["reason_code"] for trade in full["trades"]}, {"session_stop"})

        # Ledger file holds the same events; stopping again is a no-op.
        file_events = self.store.read_ledger()
        self.assertEqual(len(file_events), snap["counters"]["events_total"])
        self.assertEqual(file_events[-1]["title"], "Session stopped")
        again = self.desk.stop_session()
        self.assertEqual(again["session"]["stopped_at"], stopped_at)
        self.assertEqual(again["counters"]["events_total"], snap["counters"]["events_total"])
        self.assertEqual(len(again["sessions"]), 1)
        self.assertEqual(len(self.store.read_ledger()), len(file_events))

    def test_stop_session_with_no_open_positions_and_entry_price_fallback(self) -> None:
        self.provider.add("solana:MEH", "solana", "MEH", **meh())
        snap = self.run_cycle()
        self.assertEqual(snap["positions"], [])
        snap = self.desk.stop_session()
        self.assertEqual(snap["trade_history"], [])
        self.assertEqual(snap["positions"], [])
        self.assertIn("no open positions to settle", snap["ledger"][0]["message"])
        self.assertEqual(events(snap, "exit"), [])
        self.assertEqual(len(snap["sessions"]), 1)
        self.assertEqual(snap["sessions"][0]["settled_count"], 0)
        self.assertEqual(snap["sessions"][0]["closed_trades"], 0)
        self.assertNotIn("trades", snap["sessions"][0])
        self.assertEqual(self.desk.session_history()["sessions"][0]["trades"], [])
        self.assertEqual(snap["sessions"][0]["equity"], 85.0)
        self.assertAlmostEqual(snap["account"]["cash"], 85.0, places=9)

        # A missing token mark falls back to the position's entry price.
        restarted_dir = self.root / "fallback"
        store = StateStore(restarted_dir)
        desk = TradingDesk(self.provider, store, clock=self.clock, on_update=self.updates.append)
        self.desk = desk
        self.store = store
        self.provider.add("solana:ZZZ", "solana", "ZZZ")
        self.clock.advance(1)
        snap = self.run_cycle()
        self.assertEqual(len(snap["positions"]), 1)
        token_id = snap["positions"][0]["token_id"]
        desk.tokens[token_id]["price"] = 0.0
        snap = desk.stop_session()
        trade = snap["trade_history"][0]
        self.assertEqual(trade["symbol"], "ZZZ")
        self.assertEqual(trade["reason_code"], "session_stop")
        self.assertAlmostEqual(trade["exit_price"], 1.0, places=12)
        self.assertEqual(snap["sessions"][0]["settled_count"], 1)

    def test_stop_session_counts_manual_closes_separately_from_settled_positions(self) -> None:
        snap = self._open("AAA", "BBB")
        self.assertEqual(len(snap["positions"]), 2)
        self.clock.advance(5)
        snap = self.desk.close_position(snap["positions"][0]["id"])
        self.assertTrue(snap["cooldowns"])
        snapped = self.desk.stop_session()
        self.assertEqual(snapped["cooldowns"], {})
        self.assertEqual(snapped["positions"], [])
        rec = snapped["sessions"][0]
        self.assertEqual(rec["settled_count"], 1)
        self.assertEqual(rec["closed_trades"], 2)
        full_rec = self.desk.session_history()["sessions"][0]
        self.assertEqual(len(full_rec["trades"]), 2)
        self.assertEqual({trade["reason_code"] for trade in full_rec["trades"]}, {"manual", "session_stop"})
        self.assertEqual(len([ev for ev in snapped["ledger"] if ev["type"] == "exit" and ev["meta"]["reason_code"] == "manual"]), 1)
        self.assertEqual(len([ev for ev in snapped["ledger"] if ev["type"] == "exit" and ev["meta"]["reason_code"] == "session_stop"]), 1)

    def test_start_session_requires_stopped_session_and_keeps_prior_history_and_logs(self) -> None:
        snap = self._open("AAA")
        sid1 = snap["session"]["id"]
        with self.assertRaises(DeskError) as caught:
            self.desk.start_session()
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "session_active")
        self.assertEqual(len(self.desk.snapshot["positions"]), 1)

        self.clock.advance(5)
        snap1 = self.desk.stop_session()
        record1 = snap1["sessions"][0]
        n1 = len(self.store.read_ledger())
        self.assertEqual(n1, snap1["counters"]["events_total"])
        self.desk._closed_ids.add("solana:AAA")

        self.clock.advance(10)
        started_at = self.clock.now
        snap2 = self.desk.start_session()

        sess2 = snap2["session"]
        sid2 = sess2["id"]
        self.assertNotEqual(sid2, sid1)
        self.assertTrue(sid2.startswith("ses_"))
        self.assertEqual(sess2["index"], 2)
        self.assertEqual(sess2["status"], "active")
        self.assertEqual(sess2["started_at"], started_at)
        self.assertIsNone(sess2["stopped_at"])
        self.assertEqual(self.desk._closed_ids, set())

        # Fresh $85 paper account, clean book and counters for the new session.
        self.assertEqual(snap2["positions"], [])
        self.assertEqual(snap2["trade_history"], [])
        self.assertEqual(snap2["tokens"], [])
        self.assertEqual(snap2["cooldowns"], {})
        self.assertEqual(snap2["account"]["cash"], 85.0)
        self.assertEqual(snap2["account"]["starting_balance"], 85.0)
        self.assertEqual(snap2["account"]["realized_pnl"], 0.0)
        self.assertEqual(snap2["account"]["fees_paid"], 0.0)
        self.assertEqual(snap2["counters"]["entries"], 0)
        self.assertEqual(snap2["counters"]["exits"], 0)
        self.assertEqual(snap2["counters"]["fees"], 0)
        self.assertEqual(snap2["counters"]["events_total"], 1)
        self.assertEqual(snap2["meta"]["cycle_number"], 0)
        self.assertEqual(snap2["meta"]["status"], "starting")
        self.assertEqual(snap2["meta"]["next_cycle_at"], started_at)
        self.assertEqual(snap2["meta"]["next_discovery_at"], started_at)
        self.assertFalse(snap2["meta"]["paused"])
        self.assertEqual(snap2["equity_curve"], [{"t": started_at, "equity": 85.0}])

        # Prior session summary is kept; prior ledger lines stay untouched on disk.
        self.assertEqual(len(snap2["sessions"]), 1)
        self.assertEqual(snap2["sessions"][0], record1)
        self.assertEqual(len(snap2["ledger"]), 1)
        started_event = snap2["ledger"][0]
        self.assertEqual(started_event["type"], "system")
        self.assertEqual(started_event["title"], "New session started")
        self.assertEqual(started_event["session_id"], sid2)
        self.assertEqual(started_event["session_index"], 2)
        self.assertIn("Session #2 started with $85.00 virtual balance.", started_event["message"])
        self.assertIn("Session #1 closed at", started_event["message"])
        self.assertIn("1 session(s) kept in history and all prior logs are preserved", started_event["message"])
        self.assertIn("PAPER ONLY", started_event["message"])

        file_events = self.store.read_ledger()
        self.assertEqual(len(file_events), n1 + 1)
        self.assertTrue(all(ev["session_id"] == sid1 and ev["session_index"] == 1 for ev in file_events[:n1]))
        self.assertEqual(file_events[n1]["session_id"], sid2)
        self.assertEqual(file_events[n1]["session_index"], 2)
        self.assertEqual(file_events[n1]["title"], "New session started")

        # Trading resumes cleanly in session 2 and all new events are tagged with it.
        self.clock.advance(1)
        snap3 = self.run_cycle()
        self.assertEqual(snap3["session"]["index"], 2)
        self.assertEqual(len(snap3["positions"]), 1)
        self.assertEqual(snap3["meta"]["status"], "live")
        self.assertTrue(all(ev["session_id"] == sid2 and ev["session_index"] == 2 for ev in snap3["ledger"]))
        self.assertEqual(len(self.store.read_ledger()), n1 + snap3["counters"]["events_total"])
        self.assertEqual(snap3["counters"]["events_total"], 5)  # started + scan + decision + entry + entry fee

        # Second stop records session 2 newest-first and keeps session 1 intact.
        self.clock.advance(5)
        snap4 = self.desk.stop_session()
        self.assertEqual([rec["index"] for rec in snap4["sessions"]], [2, 1])
        self.assertEqual(len(snap4["sessions"]), 2)
        self.assertTrue(all("trades" not in rec for rec in snap4["sessions"]))
        history = self.desk.session_history()
        self.assertEqual([rec["index"] for rec in history["sessions"]], [2, 1])
        self.assertEqual(history["sessions"][1]["id"], sid1)
        self.assertEqual(history["sessions"][1]["equity"], record1["equity"])
        self.assertEqual(len(history["sessions"][0]["trades"]), 1)
        self.assertEqual(history["sessions"][0]["trades"][0]["reason_code"], "session_stop")

        snap5 = self.desk.start_session()
        self.assertEqual(snap5["session"]["index"], 3)
        self.assertEqual(sorted(rec["index"] for rec in snap5["sessions"]), [1, 2])
        self.assertEqual(snap5["counters"]["events_total"], 1)

    def test_start_session_uses_custom_stop_loss_for_new_entries_and_history(self) -> None:
        snap1 = self._open("AAA")
        self.assertEqual(snap1["session"]["stop_loss_pct"], 25.0)
        self.assertEqual(snap1["account"]["stop_loss_pct"], 25.0)
        pos1 = snap1["positions"][0]
        self.assertEqual(pos1["stop_pct"], 25.0)
        self.assertAlmostEqual(pos1["stop_price"], 0.75, places=12)
        self.assertEqual(snap1["config"]["stop_loss_pct"], 25.0)
        self.assertEqual(snap1["config"]["stop_loss_min_pct"], 1.0)
        self.assertEqual(snap1["config"]["stop_loss_max_pct"], 50.0)

        self.clock.advance(5)
        stopped1 = self.desk.stop_session()
        self.assertEqual(stopped1["sessions"][0]["stop_loss_pct"], 25.0)
        self.assertEqual(stopped1["session"]["stop_loss_pct"], 25.0)
        full1 = self.desk.session_history()["sessions"][0]
        self.assertEqual(full1["stop_loss_pct"], 25.0)
        self.assertEqual(full1["trades"][0]["stop_loss_pct"], 25.0)

        # Session 2 chooses a tighter 12.5% stop; session 1 keeps its 25% record.
        self.clock.advance(10)
        snap2 = self.desk.start_session(stop_loss_pct=12.5)
        self.assertEqual(snap2["session"]["index"], 2)
        self.assertEqual(snap2["session"]["stop_loss_pct"], 12.5)
        self.assertEqual(snap2["account"]["stop_loss_pct"], 12.5)
        self.assertEqual(snap2["sessions"][0]["stop_loss_pct"], 25.0)
        self.assertEqual(snap2["config"]["stop_loss_pct"], 25.0)  # default unchanged
        self.assertIn("Hard stop-loss set at 12.5% below entry.", snap2["ledger"][0]["message"])

        # Entries in session 2 register a 12.5% hard stop, not the old 25% stop.
        self.clock.advance(1)
        snap3 = self.run_cycle()
        pos = snap3["positions"][0]
        self.assertEqual(pos["stop_pct"], 12.5)
        self.assertAlmostEqual(pos["stop_price"], 0.875, places=12)
        entry = events(snap3, "entry")[0]
        self.assertAlmostEqual(entry["meta"]["stop_price"], 0.875, places=12)
        self.assertEqual(entry["meta"]["stop_loss_pct"], 12.5)
        self.assertIn("Hard stop registered at $0.875 (\u221212.5%)", entry["message"])
        token = snap3["tokens"][0]
        self.assertIn("12.5% stop registered at $0.875", token["opinions"]["guardian"]["summary"])

        # While the position is held, the council quotes its entry-time 12.5% stop.
        self.clock.advance(10)
        snap_hold = self.run_cycle()
        self.assertEqual(len(snap_hold["positions"]), 1)
        token = snap_hold["tokens"][0]
        self.assertIn("Stop active at $0.875 (\u221212.5% from $1)", token["opinions"]["guardian"]["summary"])
        self.assertIn("Hold with the 12.5% stop at $0.875", token["opinions"]["allocator"]["summary"])

        # A mark still above the old 25% stop (0.86 > 0.75) now triggers the 12.5% stop.
        self.provider.set_price("solana:AAA", 0.86)
        self.clock.advance(10)
        snap4 = self.run_cycle()
        self.assertEqual(snap4["positions"], [])
        trade = snap4["trade_history"][0]
        self.assertEqual(trade["reason_code"], "stop_loss")
        self.assertEqual(trade["stop_loss_pct"], 12.5)
        self.assertAlmostEqual(trade["exit_price"], 0.86, places=12)
        decision = events(snap4, "decision", action="EXIT")[0]
        self.assertIn("\u221212.5% stop at $0.875", decision["message"])
        token = snap4["tokens"][0]
        self.assertEqual(token["opinions"]["guardian"]["label"], "Stop hit")
        self.assertIn("\u221212.5%", token["opinions"]["guardian"]["summary"])

        # The chosen stop-loss survives a restart and is stored with the stopped session.
        self.clock.advance(5)
        stopped2 = self.desk.stop_session()
        self.assertEqual(stopped2["sessions"][0]["stop_loss_pct"], 12.5)
        restored = self.make_desk(StateStore(self.data_dir))
        snap5 = restored.snapshot
        self.assertEqual(snap5["session"]["stop_loss_pct"], 12.5)
        self.assertEqual(snap5["session"]["status"], "stopped")
        self.assertEqual(snap5["sessions"][0]["stop_loss_pct"], 12.5)
        self.assertEqual(snap5["account"]["stop_loss_pct"], 12.5)

        # Start session 3 with the custom stop, then restart while active.
        self.clock.advance(10)
        snap6 = restored.start_session(stop_loss_pct=12.5)
        self.assertEqual(snap6["session"]["index"], 3)
        self.assertEqual(snap6["session"]["stop_loss_pct"], 12.5)
        again = self.make_desk(StateStore(self.data_dir))
        snap7 = again.snapshot
        self.assertEqual(snap7["session"]["index"], 3)
        self.assertEqual(snap7["session"]["status"], "active")
        self.assertEqual(snap7["session"]["stop_loss_pct"], 12.5)
        self.assertEqual(snap7["ledger"][0]["title"], "Desk restored")
        self.assertIn("stop-loss 12.5%", snap7["ledger"][0]["message"])

        # Starting the next session without a value falls back to the 25% default.
        self.clock.advance(5)
        again.stop_session()
        self.clock.advance(10)
        snap8 = again.start_session()
        self.assertEqual(snap8["session"]["index"], 4)
        self.assertEqual(snap8["session"]["stop_loss_pct"], 25.0)
        self.assertEqual([rec["stop_loss_pct"] for rec in snap8["sessions"]], [12.5, 12.5, 25.0])

    def test_start_session_rejects_invalid_stop_loss_and_accepts_bounds(self) -> None:
        self._open("AAA")
        self.clock.advance(5)
        stopped = self.desk.stop_session()
        events_before = stopped["counters"]["events_total"]
        ledger_len = len(self.store.read_ledger())

        bad_values = (0, 0.5, 50.5, -5, 101, "abc", "", True, False, [10], {"pct": 10}, float("nan"), float("inf"))
        for bad in bad_values:
            with self.assertRaises(DeskError) as caught:
                self.desk.start_session(stop_loss_pct=bad)
            self.assertEqual(caught.exception.status, 400, bad)
            self.assertEqual(caught.exception.code, "invalid_stop_loss", bad)
            self.assertIn("between 1% and 50%", str(caught.exception))
            snap = self.desk.snapshot
            self.assertEqual(snap["session"]["status"], "stopped")
            self.assertEqual(snap["session"]["index"], 1)
            self.assertEqual(len(snap["sessions"]), 1)
            self.assertEqual(snap["counters"]["events_total"], events_before)
        self.assertEqual(len(self.store.read_ledger()), ledger_len)

        # Both ends of the allowed range are accepted, as is the default.
        self.clock.advance(10)
        snap1 = self.desk.start_session(stop_loss_pct=1)
        self.assertEqual(snap1["session"]["stop_loss_pct"], 1.0)
        self.clock.advance(1)
        self.desk.stop_session()
        snap2 = self.desk.start_session(stop_loss_pct=50)
        self.assertEqual(snap2["session"]["stop_loss_pct"], 50.0)
        self.clock.advance(1)
        self.desk.stop_session()
        snap3 = self.desk.start_session(stop_loss_pct=None)
        self.assertEqual(snap3["session"]["stop_loss_pct"], 25.0)

    def test_legacy_checkpoint_without_stop_loss_uses_default_and_derives_position_stop(self) -> None:
        self._open("AAA")
        payload = json.loads(self.store.state_path.read_text(encoding="utf-8"))
        payload["session"].pop("stop_loss_pct", None)
        for pos in payload["positions"].values():
            pos.pop("stop_loss_pct", None)
        self.store.save_state(payload)

        desk = self.make_desk(StateStore(self.data_dir))
        snap = desk.snapshot
        self.assertEqual(snap["session"]["stop_loss_pct"], 25.0)
        self.assertEqual(snap["account"]["stop_loss_pct"], 25.0)
        self.assertEqual(snap["positions"][0]["stop_pct"], 25.0)
        self.assertAlmostEqual(snap["positions"][0]["stop_price"], 0.75, places=12)

    def test_stopped_session_persists_across_restart_and_guards_refuse_actions(self) -> None:
        snap = self._open("AAA")
        self.assertEqual(len(snap["positions"]), 1)
        self.clock.advance(5)
        stopped = self.desk.stop_session()
        stopped_at = stopped["session"]["stopped_at"]
        file_before = self.store.read_ledger()
        total_before = stopped["counters"]["events_total"]
        self.assertEqual(len(file_before), total_before)

        restored = self.make_desk(StateStore(self.data_dir))
        snap = restored.snapshot
        self.assertEqual(snap["session"]["id"], stopped["session"]["id"])
        self.assertEqual(snap["session"]["status"], "stopped")
        self.assertEqual(snap["session"]["stopped_at"], stopped_at)
        self.assertEqual(len(snap["sessions"]), 1)
        self.assertEqual(snap["meta"]["status"], "stopped")
        self.assertIsNone(snap["meta"]["next_cycle_at"])
        self.assertIsNone(snap["meta"]["next_discovery_at"])
        self.assertEqual(snap["ledger"][0]["title"], "Session stopped")
        self.assertEqual(snap["counters"]["events_total"], total_before)
        self.assertEqual(len(self.store.read_ledger()), total_before)

        # Every action that needs an active session is refused with 409 session_stopped.
        for action in (restored.pause, restored.resume, restored.request_cycle):
            with self.assertRaises(DeskError) as caught:
                action()
            self.assertEqual(caught.exception.status, 409)
            self.assertEqual(caught.exception.code, "session_stopped")
        with self.assertRaises(DeskError) as caught:
            restored.close_position("pos_missing")
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(caught.exception.code, "session_stopped")
        self.assertFalse(restored.run_cycle())
        self.assertFalse(restored.run_cycle(ignore_paused=True))
        still = restored.snapshot
        self.assertEqual(still["counters"]["events_total"], total_before)
        self.assertEqual(len(self.store.read_ledger()), total_before)

        # A scheduler crash keeps the stopped state instead of scheduling another cycle.
        restored._handle_crash(RuntimeError("boom"))
        crashed = restored.snapshot
        self.assertEqual(crashed["meta"]["status"], "stopped")
        self.assertIsNone(crashed["meta"]["next_cycle_at"])
        self.assertEqual(crashed["session"]["status"], "stopped")
        self.assertEqual(crashed["session"]["stopped_at"], stopped_at)
        self.assertEqual(crashed["ledger"][0]["title"], "Cycle error")
        self.assertEqual(crashed["counters"]["events_total"], total_before + 1)

        # Starting a new session works after the restart and keeps session 1 in history.
        self.clock.advance(10)
        fresh = restored.start_session()
        self.assertEqual(fresh["session"]["index"], 2)
        self.assertEqual(fresh["session"]["status"], "active")
        self.assertEqual([rec["index"] for rec in fresh["sessions"]], [1])
        self.assertEqual(fresh["counters"]["events_total"], 1)
        restored.pause()
        self.assertTrue(restored.snapshot["meta"]["paused"])
        restored.resume()
        self.assertFalse(restored.snapshot["meta"]["paused"])

        # An active session also survives a restart with the same id/index and session list.
        again = self.make_desk(StateStore(self.data_dir))
        snap = again.snapshot
        self.assertEqual(snap["session"]["id"], fresh["session"]["id"])
        self.assertEqual(snap["session"]["index"], 2)
        self.assertEqual(snap["session"]["status"], "active")
        self.assertEqual([rec["index"] for rec in snap["sessions"]], [1])
        self.assertEqual(snap["meta"]["status"], "starting")
        self.assertEqual(snap["meta"]["next_cycle_at"], self.clock.now)
        restored_event = snap["ledger"][0]
        self.assertEqual(restored_event["title"], "Desk restored")
        self.assertEqual(restored_event["session_id"], fresh["session"]["id"])
        self.assertEqual(restored_event["session_index"], 2)
        self.assertIn("session #2", restored_event["message"])

    def test_reset_clears_sessions_and_restarts_session_numbering(self) -> None:
        snap = self._open("AAA")
        sid1 = snap["session"]["id"]
        self.desk.stop_session()
        snap = self.desk.start_session()
        sid2 = snap["session"]["id"]
        self.clock.advance(1)
        self.run_cycle()
        self.clock.advance(5)
        stopped2 = self.desk.stop_session()
        self.assertEqual(len(stopped2["sessions"]), 2)
        self.assertEqual(stopped2["session"]["index"], 2)
        self.desk._closed_ids.add("solana:AAA")

        snap = self.desk.reset()

        self.assertNotIn(snap["session"]["id"], (sid1, sid2))
        self.assertEqual(snap["session"]["index"], 1)
        self.assertEqual(snap["session"]["status"], "active")
        self.assertIsNone(snap["session"]["stopped_at"])
        self.assertEqual(snap["sessions"], [])
        self.assertEqual(snap["positions"], [])
        self.assertEqual(snap["trade_history"], [])
        self.assertEqual(snap["account"]["cash"], 85.0)
        self.assertEqual(snap["counters"]["events_total"], 1)
        self.assertEqual(self.desk._closed_ids, set())
        self.assertEqual(snap["ledger"][0]["title"], "Paper account reset")
        self.assertIn("recorded sessions", snap["ledger"][0]["message"])
        self.assertIn("Prior ledger archived", snap["ledger"][0]["message"])
        self.assertEqual(self.desk.session_history()["sessions"], [])

        active = self.store.read_ledger()
        self.assertEqual(len(active), 1)
        self.assertEqual(active[0]["session_id"], snap["session"]["id"])
        self.assertEqual(active[0]["session_index"], 1)

        archive = sorted((self.data_dir / "archive").iterdir())
        self.assertEqual(len(archive), 2)
        state_archives = [path for path in archive if path.suffix == ".json"]
        ledger_archives = [path for path in archive if path.suffix == ".jsonl"]
        self.assertEqual(len(state_archives), 1)
        self.assertEqual(len(ledger_archives), 1)
        archived_state = json.loads(state_archives[0].read_text(encoding="utf-8"))
        self.assertEqual(len(archived_state["sessions"]), 2)
        self.assertEqual(archived_state["session"]["status"], "stopped")
        self.assertGreater(len(ledger_archives[0].read_text(encoding="utf-8").splitlines()), 2)

        # Numbering restarts at #1 after reset; the next stop/start becomes #2 with no old records.
        self.clock.advance(1)
        self.desk.stop_session()
        nxt = self.desk.start_session()
        self.assertEqual(nxt["session"]["index"], 2)
        self.assertEqual([rec["index"] for rec in nxt["sessions"]], [1])
        self.assertNotEqual(nxt["sessions"][0]["id"], sid1)
        self.assertNotEqual(nxt["sessions"][0]["id"], sid2)

    def test_legacy_checkpoint_becomes_session_one_and_ledger_is_backfilled(self) -> None:
        self._open("AAA")
        legacy_dir = self.root / "legacy-data"
        legacy_store = StateStore(legacy_dir)
        payload = json.loads(self.store.state_path.read_text(encoding="utf-8"))
        payload.pop("session", None)
        payload.pop("sessions", None)
        payload.pop("_closed_ids", None)
        for ev in payload["ledger"]:
            ev.pop("session_id", None)
            ev.pop("session_index", None)
        legacy_store.save_state(payload)

        legacy_events = []
        for ev in self.store.read_ledger():
            ev = dict(ev)
            ev.pop("session_id", None)
            ev.pop("session_index", None)
            legacy_events.append(json.dumps(ev, separators=(",", ":")))
        raw_lines = legacy_events[:1] + ["{not-json-line"] + legacy_events[1:]
        legacy_store.ledger_path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")
        old_total = len(legacy_events)

        legacy_desk = self.make_desk(legacy_store)
        snap = legacy_desk.snapshot
        sess = snap["session"]
        sid = sess["id"]
        self.assertTrue(sid.startswith("ses_"))
        self.assertEqual(sess["index"], 1)
        self.assertEqual(sess["status"], "active")
        self.assertIsNone(sess["stopped_at"])
        self.assertEqual(snap["sessions"], [])
        self.assertTrue(all(ev["session_id"] == sid and ev["session_index"] == 1 for ev in snap["ledger"]))
        self.assertEqual(snap["ledger"][0]["title"], "Desk restored")
        self.assertEqual(snap["ledger"][0]["session_id"], sid)
        self.assertIn("session #1", snap["ledger"][0]["message"])
        self.assertEqual(snap["counters"]["events_total"], old_total + 1)

        # The ledger file was rewritten atomically: malformed lines stay, every JSON line is tagged.
        lines = legacy_store.ledger_path.read_text(encoding="utf-8").splitlines()
        self.assertIn("{not-json-line", lines)
        json_lines = [line for line in lines if line.startswith("{") and line != "{not-json-line"]
        self.assertEqual(len(json_lines), old_total + 1)
        parsed = legacy_store.read_ledger()
        self.assertEqual(len(parsed), old_total + 1)
        self.assertTrue(all(ev["session_id"] == sid and ev["session_index"] == 1 for ev in parsed))
        self.assertEqual(parsed[0]["title"], "Paper desk armed")
        self.assertEqual(parsed[-1]["title"], "Desk restored")
        self.assertEqual(legacy_store.tag_ledger_session(sid, 1), 0)

        # A second restart keeps the migrated session id instead of minting another one.
        again = self.make_desk(StateStore(legacy_dir))
        self.assertEqual(again.snapshot["session"]["id"], sid)
        self.assertEqual(again.snapshot["session"]["index"], 1)
        self.assertTrue(all(ev["session_id"] == sid for ev in again.snapshot["ledger"]))

    def test_scheduler_stays_idle_when_session_is_stopped(self) -> None:
        self.provider.add("solana:AAA", "solana", "AAA")
        self.desk.start()
        try:
            import time as real_time

            end = real_time.monotonic() + 4.0
            while real_time.monotonic() < end:
                if self.desk.snapshot["meta"]["cycle_number"] >= 1:
                    break
                real_time.sleep(0.05)
            self.assertGreaterEqual(self.desk.snapshot["meta"]["cycle_number"], 1)
            self.assertEqual(len(self.desk.snapshot["positions"]), 1)

            stopped = self.desk.stop_session()
            frozen_events = stopped["counters"]["events_total"]
            frozen_stopped_at = stopped["session"]["stopped_at"]
            with self.desk._state_lock:
                self.desk._force_once = True
            real_time.sleep(0.9)
            after = self.desk.snapshot
            self.assertEqual(after["session"]["status"], "stopped")
            self.assertEqual(after["meta"]["status"], "stopped")
            self.assertIsNone(after["meta"]["next_cycle_at"])
            self.assertEqual(after["session"]["stopped_at"], frozen_stopped_at)
            self.assertEqual(after["counters"]["events_total"], frozen_events)
            self.assertFalse(self.desk._force_once)

            # Starting a new session wakes the scheduler again.
            self.desk.start_session()
            end = real_time.monotonic() + 4.0
            while real_time.monotonic() < end:
                snap = self.desk.snapshot
                if snap["session"]["index"] == 2 and snap["meta"]["cycle_number"] >= 1:
                    break
                real_time.sleep(0.05)
            snap = self.desk.snapshot
            self.assertEqual(snap["session"]["index"], 2)
            self.assertEqual(snap["session"]["status"], "active")
            self.assertGreaterEqual(snap["meta"]["cycle_number"], 1)
            self.assertEqual(len(snap["positions"]), 1)
        finally:
            self.desk.stop()
        self.assertFalse(self.desk._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
