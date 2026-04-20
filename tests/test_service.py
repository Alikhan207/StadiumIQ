from __future__ import annotations

import json
import threading
import time
import unittest
from urllib.request import Request, urlopen

from app import create_server
from stadiumiq import StadiumIQService


class StadiumIQServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = StadiumIQService(start_time=0, tick_seconds=20)

    def test_venues_return_distinct_capacity_scaled_state(self) -> None:
        venues = self.service.list_venues(now=1200)
        self.assertEqual(len(venues), 8)
        narendra = next(item for item in venues if item["id"] == "narendra-modi")
        dharamsala = next(item for item in venues if item["id"] == "hpca-dharamsala")
        self.assertGreater(narendra["capacity"], dharamsala["capacity"])
        narendra_state = self.service.get_venue_state("narendra-modi", now=1200)
        dharamsala_state = self.service.get_venue_state("hpca-dharamsala", now=1200)
        self.assertNotEqual(narendra_state["bleNodes"], dharamsala_state["bleNodes"])
        self.assertNotEqual(narendra_state["activeGates"], dharamsala_state["activeGates"])
        self.assertNotEqual(narendra_state["standDensity"], dharamsala_state["standDensity"])

    def test_gate_token_engine_balances_high_capacity_ingress(self) -> None:
        response = self.service.get_gate_tokens("narendra-modi", now=900)
        loads = [card["loadPct"] for card in response["cards"]]
        self.assertEqual(len(response["cards"]), 14)
        self.assertLessEqual(max(loads), 92.0)
        self.assertGreaterEqual(min(loads), 18.0)

    def test_gate_token_soft_overflow_handles_late_arrivals(self) -> None:
        response = self.service.get_gate_tokens("narendra-modi", now=900, late_arrival_boost=0.45)
        statuses = {card["status"] for card in response["cards"]}
        self.assertIn("Overflow Assist", statuses)
        self.assertTrue(all(card["softEnforcement"] for card in response["cards"]))

    def test_ble_spike_increases_density_but_is_bounded(self) -> None:
        baseline = self.service.get_venue_state("eden-gardens", now=2100)
        spiked = self.service.get_venue_state(
            "eden-gardens",
            now=2100,
            overrides={"ble_spike_zone": "C", "ble_spike": 0.65},
        )
        self.assertGreaterEqual(spiked["standDensity"]["C"], baseline["standDensity"]["C"])
        self.assertLessEqual(spiked["standDensity"]["C"], spiked["occupancyPct"] + 18)

    def test_match_event_creates_food_and_washroom_surge(self) -> None:
        middle_overs_food = self.service.get_food_courts("rajiv-gandhi", now=11760)
        innings_break_food = self.service.get_food_courts("rajiv-gandhi", now=12960)
        max_middle = max(item["waitMin"] for item in middle_overs_food["loads"])
        max_break = max(item["waitMin"] for item in innings_break_food["loads"])
        self.assertGreater(max_break, max_middle)
        routing = self.service.run_collective_routing("rajiv-gandhi", now=12960, request_count=3000)
        self.assertEqual(routing["concurrentRequests"], 3000)

    def test_collective_routing_beats_naive_max_wait(self) -> None:
        response = self.service.run_collective_routing("narendra-modi", now=2460, request_count=3000)
        max_wait = max(block["avgWaitMin"] for block in response["blocks"])
        naive_max = max(block["naiveWaitMin"] for block in response["blocks"])
        shares = [block["stadiumIqPct"] for block in response["blocks"]]
        self.assertLess(max_wait, naive_max)
        self.assertGreaterEqual(len([share for share in shares if share >= 14]), 4)

    def test_emergency_payload_is_toast_ready(self) -> None:
        response = self.service.trigger_emergency("wankhede", {"severity": "high"}, now=3000)
        self.assertEqual(response["venueId"], "wankhede")
        self.assertIn("toastMessage", response)
        self.assertIn("responder", response)
        self.assertIn("timestamp", response)


class StadiumIQHttpTests(unittest.TestCase):
    def test_http_contract_smoke(self) -> None:
        server, _service = create_server(host="127.0.0.1", port=0, service=StadiumIQService(start_time=0, tick_seconds=20))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}"
            with urlopen(f"{base}/venues") as response:
                venues = json.loads(response.read().decode("utf-8"))
            self.assertEqual(len(venues), 8)

            request = Request(
                f"{base}/venues/narendra-modi/routing/collective",
                data=json.dumps({"requestCount": 3000}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(request) as response:
                routing = json.loads(response.read().decode("utf-8"))
            self.assertEqual(routing["concurrentRequests"], 3000)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
