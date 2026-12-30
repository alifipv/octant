"""Unit tests for the eight deterministic desk agents."""

from __future__ import annotations

import copy
import unittest

from octant import config
from octant.agents import AGENTS, compute_conviction, evaluate_token, guardian_approved_opinion
from tests.fakes import FakeClock, MEH, STRONG, hype, meh, strong


def token_from(setup: dict, chain: str = "solana", symbol: str = "TEST") -> dict:
    clock = FakeClock()
    token = copy.deepcopy(setup)
    token.setdefault("txns", {})
    token.update({
        "id": f"{chain}:{symbol}",
        "chain": chain,
        "symbol": symbol,
        "name": f"{symbol} Token",
        "token_address": "So11111111111111111111111111111111111111112",
        "pool_address": "pool-" + symbol,
        "created_at": clock() - float(token.pop("age_hours", 48.0)) * 3600.0,
        "updated_at": clock(),
        "source": "dexscreener",
        "pair_url": "",
        "dex": "orca",
        "dex_name": "Orca",
        "market_cap_usd": None,
        "trending_rank": 1,
    })
    return token


class RosterTests(unittest.TestCase):
    def test_eight_distinct_roles(self) -> None:
        self.assertEqual(len(AGENTS), 8)
        ids = [agent["id"] for agent in AGENTS]
        self.assertEqual(ids, ["scout", "chartist", "flow", "sentinel", "advocate", "skeptic", "allocator", "guardian"])
        self.assertEqual([agent["index"] for agent in AGENTS], list(range(1, 9)))
        for agent in AGENTS:
            for key in ("name", "role", "icon", "score_type", "score_label", "tagline", "description"):
                self.assertTrue(agent.get(key), f"{agent['id']} missing {key}")


class StrongSetupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.token = token_from(STRONG, symbol="AAA")

    def test_strong_setup_is_an_entry_and_uses_all_eight_agents(self) -> None:
        result = evaluate_token(self.token, None, self.clock())
        self.assertEqual(set(result["opinions"]), {agent["id"] for agent in AGENTS})
        self.assertGreaterEqual(result["conviction"], config.ENTRY_THRESHOLD)
        self.assertGreaterEqual(result["momentum"], config.ENTRY_CHARTIST_MIN)
        self.assertGreaterEqual(result["flow"], config.ENTRY_FLOW_MIN)
        self.assertLessEqual(result["risk"], config.ENTRY_RISK_MAX)
        self.assertEqual(result["sentinel_stance"], "clear")
        self.assertEqual(result["allocator_stance"], "enter")
        self.assertEqual(result["opinions"]["allocator"]["label"], "Entry")
        self.assertEqual(result["opinions"]["guardian"]["stance"], "standby")
        for opinion in result["opinions"].values():
            self.assertTrue(opinion["summary"])
            self.assertIn(opinion["tone"], ("pos", "neg", "warn", "neutral"))

    def test_evaluation_is_deterministic(self) -> None:
        first = evaluate_token(copy.deepcopy(self.token), None, self.clock())
        second = evaluate_token(copy.deepcopy(self.token), None, self.clock())
        self.assertEqual(first, second)

    def test_chartist_scores_are_bounded_and_direction_aware(self) -> None:
        up = token_from(strong(changes={"m5": 50, "h1": 500, "h6": 5000, "h24": 999_999}), symbol="UP")
        down = token_from(strong(changes={"m5": -50, "h1": -500, "h6": -5000, "h24": -99}), symbol="DOWN")
        flat = token_from(strong(changes={"m5": 0, "h1": 0, "h6": 0, "h24": 0}), symbol="FLAT")
        up_eval = evaluate_token(up, None, self.clock())
        down_eval = evaluate_token(down, None, self.clock())
        flat_eval = evaluate_token(flat, None, self.clock())
        self.assertLessEqual(up_eval["momentum"], 100.0)
        self.assertGreaterEqual(down_eval["momentum"], -100.0)
        self.assertEqual(up_eval["momentum"], 100.0)
        # The 24h leg is log-compressed, so a −99% day lands near −90 rather than −100.
        self.assertLess(down_eval["momentum"], -85.0)
        self.assertGreaterEqual(down_eval["momentum"], -100.0)
        self.assertEqual(flat_eval["momentum"], 0.0)
        self.assertEqual(flat_eval["opinions"]["chartist"]["stance"], "neutral")

    def test_flow_rewards_buyers_and_punishes_sellers(self) -> None:
        buyers = token_from(strong(txns={tf: {"buys": 900, "sells": 100} for tf in ("m5", "h1", "h6", "h24")}), symbol="BUY")
        sellers = token_from(strong(txns={tf: {"buys": 100, "sells": 900} for tf in ("m5", "h1", "h6", "h24")}), symbol="SELL")
        buyer_flow = evaluate_token(buyers, None, self.clock())["flow"]
        seller_flow = evaluate_token(sellers, None, self.clock())["flow"]
        self.assertGreater(buyer_flow, 40)
        self.assertLess(seller_flow, -40)

    def test_sentinel_veto_on_thin_or_reckless_pools(self) -> None:
        thin = token_from(strong(liquidity_usd=5_000), symbol="THIN")
        young = token_from(strong(age_hours=0.2, liquidity_usd=30_000, fdv_usd=50_000_000), symbol="YOUNG")
        for setup in (thin, young):
            result = evaluate_token(setup, None, self.clock())
            self.assertEqual(result["sentinel_stance"], "veto")
            self.assertEqual(result["opinions"]["allocator"]["stance"], "reject")
            self.assertEqual(result["opinions"]["guardian"]["stance"], "blocked")
            self.assertNotEqual(result["allocator_stance"], "enter")

    def test_stale_quote_is_flagged_by_scout(self) -> None:
        token = copy.deepcopy(self.token)
        token["updated_at"] = self.clock() - config.STALE_AFTER_SEC - 5
        result = evaluate_token(token, None, self.clock())
        scout = result["opinions"]["scout"]
        self.assertEqual(scout["stance"], "caution")
        self.assertEqual(scout["label"], "Stale")
        self.assertLess(scout["score"], 50)

    def test_hype_setup_is_declined_for_negative_flow(self) -> None:
        result = evaluate_token(token_from(hype(), symbol="HYPE"), None, self.clock())
        self.assertLess(result["flow"], 0)
        self.assertGreaterEqual(result["momentum"], config.ENTRY_CHARTIST_MIN)
        self.assertEqual(result["allocator_stance"], "reject")
        self.assertEqual(result["opinions"]["allocator"]["label"], "Decline")
        self.assertIn("flow", result["opinions"]["allocator"]["summary"])

    def test_meh_setup_is_only_watched(self) -> None:
        result = evaluate_token(token_from(meh(), symbol="MEH"), None, self.clock())
        self.assertLess(result["conviction"], config.ENTRY_THRESHOLD)
        self.assertEqual(result["allocator_stance"], "watch")
        self.assertEqual(result["opinions"]["allocator"]["label"], "Watch")

    def test_skeptic_raises_risk_on_overextension_and_reversal(self) -> None:
        calm = token_from(strong(changes={"m5": 1, "h1": 2, "h6": 12, "h24": 18}), symbol="CALM")
        wild = token_from(
            strong(
                changes={"m5": 5, "h1": 95, "h6": -54, "h24": 358},
                txns={tf: {"buys": 300, "sells": 700} for tf in ("m5", "h1", "h6", "h24")},
            ),
            symbol="WILD",
        )
        calm_eval = evaluate_token(calm, None, self.clock())
        wild_eval = evaluate_token(wild, None, self.clock())
        self.assertGreater(wild_eval["risk"], calm_eval["risk"])
        self.assertGreaterEqual(wild_eval["risk"], config.ENTRY_RISK_MAX)
        self.assertNotEqual(wild_eval["allocator_stance"], "enter")
        self.assertEqual(wild_eval["opinions"]["skeptic"]["stance"], "high_risk")

    def test_conviction_formula(self) -> None:
        chartist = {"score": 40.0}
        flow = {"score": 20.0}
        advocate = {"score": 50.0}
        skeptic = {"score": 30.0}
        expected = round(0.38 * 40 + 0.30 * 20 + 0.20 * 50 + 0.12 * (100 - 60), 1)
        self.assertEqual(compute_conviction(chartist, flow, advocate, skeptic), expected)
        self.assertEqual(compute_conviction({"score": 0}, {"score": 0}, {"score": 0}, {"score": 0}), 12.0)
        self.assertEqual(compute_conviction({"score": 500}, {"score": 500}, {"score": 500}, {"score": 0}), 100.0)


class PositionOpinionTests(unittest.TestCase):
    def test_allocator_holds_a_healthy_thesis(self) -> None:
        clock = FakeClock()
        token = token_from(STRONG, symbol="AAA")
        position = {"entry_price": 1.0, "stop_price": 0.75, "mark_price": 1.0}
        result = evaluate_token(token, position, clock())
        self.assertEqual(result["allocator_stance"], "hold")
        self.assertEqual(result["opinions"]["guardian"]["stance"], "approved")
        self.assertIn("Hold", result["opinions"]["allocator"]["summary"])

    def test_allocator_exits_when_conviction_collapses(self) -> None:
        clock = FakeClock()
        collapsed = token_from(
            strong(
                changes={"m5": -8, "h1": -25, "h6": -30, "h24": -10},
                txns={tf: {"buys": 100, "sells": 900} for tf in ("m5", "h1", "h6", "h24")},
            ),
            symbol="DUMP",
        )
        position = {"entry_price": 1.0, "stop_price": 0.75, "mark_price": 0.9}
        result = evaluate_token(collapsed, position, clock())
        self.assertLessEqual(result["conviction"], config.EXIT_CONVICTION)
        self.assertEqual(result["allocator_stance"], "exit")
        self.assertIn("Thesis broken", result["opinions"]["allocator"]["summary"])

    def test_guardian_reports_stop_breach(self) -> None:
        clock = FakeClock()
        token = token_from(STRONG, symbol="AAA")
        token["price"] = 0.74
        position = {"entry_price": 1.0, "stop_price": 0.75, "mark_price": 1.0}
        result = evaluate_token(token, position, clock())
        guardian = result["opinions"]["guardian"]
        self.assertEqual(guardian["stance"], "approved")
        self.assertEqual(guardian["label"], "Stop hit")
        self.assertIn("Stop-loss breached", guardian["summary"])

    def test_position_opinions_use_the_entry_stop_percentage(self) -> None:
        clock = FakeClock()
        token = token_from(STRONG, symbol="AAA")
        position = {"entry_price": 1.0, "stop_price": 0.9, "stop_loss_pct": 10, "mark_price": 1.0}
        result = evaluate_token(token, position, clock())
        self.assertEqual(result["allocator_stance"], "hold")
        self.assertIn("Hold with the 10% stop at $0.9.", result["opinions"]["allocator"]["summary"])
        guardian = result["opinions"]["guardian"]
        self.assertEqual(guardian["label"], "Approved")
        self.assertIn("\u221210% from $1", guardian["summary"])

        # A breached custom stop names that same stop percentage.
        token["price"] = 0.89
        breached = evaluate_token(token, position, clock())
        guardian = breached["opinions"]["guardian"]
        self.assertEqual(guardian["label"], "Stop hit")
        self.assertIn("\u221210% from $1", guardian["summary"])

        # Without a stored percentage the agents derive it from entry and stop prices.
        legacy = {"entry_price": 1.0, "stop_price": 0.85, "mark_price": 1.0}
        derived = evaluate_token(token_from(STRONG, symbol="BBB"), legacy, clock())
        self.assertIn("15% stop", derived["opinions"]["allocator"]["summary"])
        self.assertIn("\u221215% from $1", derived["opinions"]["guardian"]["summary"])

    def test_guardian_approval_reports_chosen_stop(self) -> None:
        cleared = guardian_approved_opinion(42.5, stop_loss_pct=12.5, stop_price=0.875)
        self.assertEqual(cleared["stance"], "approved")
        self.assertIn("debit $42.50", cleared["summary"])
        self.assertIn("0.25% fee reserved", cleared["summary"])
        self.assertIn("12.5% stop registered at $0.875", cleared["summary"])
        default = guardian_approved_opinion(42.5)
        self.assertIn("25% stop registered.", default["summary"])


if __name__ == "__main__":
    unittest.main()
