from __future__ import annotations

import math
import time
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any

from .models import CrowdState, FacilityProfile, VenueProfile
from .seed import load_venue_profiles


class StadiumIQService:
    def __init__(self, tick_seconds: int = 20, start_time: float | None = None) -> None:
        self.tick_seconds = tick_seconds
        self.start_time = start_time if start_time is not None else time.time()
        self.profiles = {venue.venue_id: venue for venue in load_venue_profiles()}
        self._cache: dict[tuple[str, int], CrowdState] = {}
        self._incidents: list[dict[str, Any]] = []

    def list_venues(self, now: float | None = None) -> list[dict[str, Any]]:
        tick = self._tick_for(now)
        return [self._snapshot(venue.venue_id, tick).to_summary(venue) for venue in self.profiles.values()]

    def get_venue_state(
        self, venue_id: str, now: float | None = None, overrides: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        tick = self._tick_for(now)
        state = self._snapshot(venue_id, tick, overrides=overrides)
        return state.to_state_payload()

    def get_model(
        self, venue_id: str, now: float | None = None, overrides: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        venue = self._profile(venue_id)
        tick = self._tick_for(now)
        state = self._snapshot(venue_id, tick, overrides=overrides)
        return state.to_model_payload(venue)

    def get_ticker(self, venue_id: str, now: float | None = None) -> dict[str, Any]:
        state = self._snapshot(venue_id, self._tick_for(now))
        return {
            "venueId": venue_id,
            "items": state.ticker_items,
            "headline": f"{state.match_status} | {state.current_event} | surge {state.surge_score}/100",
        }

    def get_gate_tokens(
        self,
        venue_id: str,
        now: float | None = None,
        late_arrival_boost: float = 0.0,
    ) -> dict[str, Any]:
        state = self._snapshot(
            venue_id,
            self._tick_for(now),
            overrides={"late_arrival_boost": late_arrival_boost} if late_arrival_boost else None,
        )
        return {
            "venueId": venue_id,
            "currentPhase": state.current_phase,
            "window": "15-minute service priority window",
            "cards": state.gate_cards,
            "softEnforcement": True,
            "note": "In-slot arrivals receive priority, late arrivals are rebalanced to underloaded gates instead of rejected.",
        }

    def get_food_courts(self, venue_id: str, now: float | None = None) -> dict[str, Any]:
        state = self._snapshot(venue_id, self._tick_for(now))
        return {
            "venueId": venue_id,
            "currentPhase": state.current_phase,
            "loads": state.food_courts,
            "note": f"Demand is anchored to {state.hottest_zone} density, BLE pressure, and {state.current_event.lower()}.",
        }

    def run_collective_routing(
        self,
        venue_id: str,
        now: float | None = None,
        request_count: int | None = None,
        mode: str = "washroom",
    ) -> dict[str, Any]:
        state = self._snapshot(venue_id, self._tick_for(now))
        blocks = self._collective_routing(self._profile(venue_id), state, request_count, mode)
        max_naive_wait = max(block["naiveWaitMin"] for block in blocks)
        max_siq_wait = max(block["avgWaitMin"] for block in blocks)
        reduction = round(((max_naive_wait - max_siq_wait) / max_naive_wait) * 100, 1) if max_naive_wait else 0
        public_blocks = []
        for block in blocks:
            public_blocks.append(
                {
                    "name": block["name"],
                    "avgWaitMin": block["avgWaitMin"],
                    "walkDistanceM": block["walkDistanceM"],
                    "stadiumIqPct": block["stadiumIqPct"],
                    "naivePct": block["naivePct"],
                    "loadBarPct": block["loadBarPct"],
                    "naiveWaitMin": block["naiveWaitMin"],
                }
            )
        return {
            "warning": f"{state.current_event.upper()} | collective routing active for {blocks[0]['concurrentRequests']:,} concurrent {mode} requests",
            "concurrentRequests": blocks[0]["concurrentRequests"],
            "blocks": public_blocks,
            "algorithmNote": f"StadiumIQ caps concentration, shifts spillover to low-delay blocks, and reduces max projected wait by {reduction:.1f}%.",
            "mode": mode,
        }

    def trigger_emergency(
        self, venue_id: str, payload: dict[str, Any] | None = None, now: float | None = None
    ) -> dict[str, Any]:
        payload = payload or {}
        state = self._snapshot(venue_id, self._tick_for(now))
        venue = self._profile(venue_id)
        zone = payload.get("zone") or f"{state.hottest_zone} Concourse"
        severity = str(payload.get("severity") or ("high" if state.surge_score >= 75 else "medium")).lower()
        side = self._zone_side(zone)
        responder = self._best_responder(venue, side)
        timestamp = (
            datetime.fromtimestamp(now or time.time(), tz=timezone.utc)
            .astimezone()
            .isoformat(timespec="seconds")
        )
        incident_id = f"{venue_id.upper()}-{len(self._incidents) + 1:04d}"
        alert = {
            "incidentId": incident_id,
            "venueId": venue_id,
            "zone": zone,
            "responder": responder["name"],
            "timestamp": timestamp,
            "severity": severity,
            "toastMessage": f"{severity.upper()} MEDICAL ALERT | {zone} | {responder['name']} dispatched at {timestamp[-8:]}",
            "specialty": responder["specialty"],
        }
        self._incidents.append(alert)
        return alert

    def health(self) -> dict[str, Any]:
        return {
            "service": "stadiumiq",
            "venues": len(self.profiles),
            "uptimeSeconds": round(time.time() - self.start_time, 1),
        }

    def _profile(self, venue_id: str) -> VenueProfile:
        if venue_id not in self.profiles:
            raise KeyError(f"Unknown venue: {venue_id}")
        return self.profiles[venue_id]

    def _tick_for(self, now: float | None = None) -> int:
        current = now if now is not None else time.time()
        return max(0, int((current - self.start_time) // self.tick_seconds))

    def _snapshot(
        self, venue_id: str, tick: int, overrides: dict[str, Any] | None = None
    ) -> CrowdState:
        cache_key = (venue_id, tick)
        if overrides is None and cache_key in self._cache:
            return self._cache[cache_key]
        venue = self._profile(venue_id)
        state = self._build_snapshot(venue, tick, overrides or {})
        if overrides is None:
            self._cache[cache_key] = state
        return state

    def _build_snapshot(self, venue: VenueProfile, tick: int, overrides: dict[str, Any]) -> CrowdState:
        cycle_min = int(((tick * self.tick_seconds) / 60 + venue.scenario_offset_min) % 240)
        phase = self._phase_profile(cycle_min)
        progress = (cycle_min - phase["start"]) / max(1, phase["end"] - phase["start"])
        phase_wave = self._wave(tick + int(venue.capacity / 1000), 4.2, venue.venue_bias)
        occupancy_factor = phase["occupancyStart"] + (phase["occupancyEnd"] - phase["occupancyStart"]) * progress
        occupancy_factor += (phase_wave - 0.5) * 0.06 + venue.venue_bias
        occupancy_factor = self._clamp(occupancy_factor, 0.08, 0.985)
        occupancy_count = int(venue.capacity * occupancy_factor)
        occupancy_pct = int(round((occupancy_count / venue.capacity) * 100))

        event = self._event_signal(venue, tick, cycle_min, phase["label"])
        parking_load = self._parking_load(venue, tick, occupancy_factor, event["intensity"])
        gate_cards, gate_wait_avg = self._gate_token_cards(
            venue,
            tick,
            occupancy_factor,
            phase,
            parking_load,
            late_arrival_boost=float(overrides.get("late_arrival_boost", 0.0)),
        )
        ble_relative = self._ble_density(venue, tick, phase, event, overrides)
        stand_density = self._fuse_density(venue, occupancy_pct, ble_relative, phase, event)
        surge_score = self._surge_score(occupancy_pct, stand_density, phase, event)
        surge_risk = "Critical" if surge_score >= 85 else "Elevated" if surge_score >= 68 else "Stable"
        gate_count_active = sum(1 for card in gate_cards if card["loadPct"] >= 18)
        gate_count_active = max(min(gate_count_active, len(venue.gates)), max(2, len(venue.gates) // 2))
        food_courts = self._food_loads(venue, tick, stand_density, phase, event)
        washroom_pressure = self._washroom_pressure(venue, stand_density, phase, event)
        hottest_zone = max(stand_density, key=stand_density.get)
        ticker_items = self._ticker(venue, phase, event, gate_cards, food_courts, hottest_zone, surge_score)
        responders_ready = [{"name": r.name, "specialty": r.specialty, "readiness": round(r.readiness, 2)} for r in venue.responders]
        return CrowdState(
            venue_id=venue.venue_id,
            tick=tick,
            last_updated=datetime.fromtimestamp(self.start_time + tick * self.tick_seconds, tz=timezone.utc)
            .astimezone()
            .isoformat(timespec="seconds"),
            occupancy_pct=occupancy_pct,
            occupancy_count=occupancy_count,
            active_gates=gate_count_active,
            ble_nodes=venue.ble_nodes,
            match_status=phase["label"],
            match_substatus=event["name"],
            stand_density=stand_density,
            surge_risk=surge_risk,
            surge_score=surge_score,
            ticker_items=ticker_items,
            gate_cards=gate_cards,
            food_courts=food_courts,
            washroom_pressure=washroom_pressure,
            parking_load=parking_load,
            responders_ready=responders_ready,
            ble_relative=ble_relative,
            gate_wait_avg=gate_wait_avg,
            hottest_zone=hottest_zone,
            current_phase=phase["key"],
            current_event=event["name"],
            scenario_minute=cycle_min,
        )

    def _phase_profile(self, cycle_min: int) -> dict[str, Any]:
        phases = (
            {"key": "warmup", "label": "Warmup", "start": 0, "end": 20, "occupancyStart": 0.1, "occupancyEnd": 0.24, "arrival": 0.22, "food": 0.28, "washroom": 0.18},
            {"key": "ingress", "label": "Pre-Match Ingress", "start": 20, "end": 58, "occupancyStart": 0.24, "occupancyEnd": 0.84, "arrival": 1.0, "food": 0.36, "washroom": 0.26},
            {"key": "powerplay", "label": "Powerplay", "start": 58, "end": 95, "occupancyStart": 0.84, "occupancyEnd": 0.93, "arrival": 0.18, "food": 0.48, "washroom": 0.41},
            {"key": "middle-overs", "label": "Middle Overs", "start": 95, "end": 108, "occupancyStart": 0.88, "occupancyEnd": 0.95, "arrival": 0.1, "food": 0.56, "washroom": 0.48},
            {"key": "strategic-timeout", "label": "Strategic Timeout", "start": 108, "end": 116, "occupancyStart": 0.92, "occupancyEnd": 0.96, "arrival": 0.08, "food": 0.82, "washroom": 0.88},
            {"key": "innings-break", "label": "Innings Break", "start": 116, "end": 132, "occupancyStart": 0.92, "occupancyEnd": 0.98, "arrival": 0.04, "food": 1.0, "washroom": 1.0},
            {"key": "chase", "label": "Chase Flow", "start": 132, "end": 166, "occupancyStart": 0.86, "occupancyEnd": 0.95, "arrival": 0.06, "food": 0.62, "washroom": 0.54},
            {"key": "death-overs", "label": "Death Overs", "start": 166, "end": 188, "occupancyStart": 0.9, "occupancyEnd": 0.97, "arrival": 0.03, "food": 0.72, "washroom": 0.66},
            {"key": "egress", "label": "Exit Wave", "start": 188, "end": 226, "occupancyStart": 0.72, "occupancyEnd": 0.18, "arrival": 0.0, "food": 0.22, "washroom": 0.24},
            {"key": "turnaround", "label": "Turnaround", "start": 226, "end": 240, "occupancyStart": 0.14, "occupancyEnd": 0.12, "arrival": 0.04, "food": 0.16, "washroom": 0.12},
        )
        for phase in phases:
            if phase["start"] <= cycle_min < phase["end"]:
                return phase
        return phases[-1]

    def _event_signal(self, venue: VenueProfile, tick: int, cycle_min: int, phase_label: str) -> dict[str, Any]:
        stands = tuple(venue.stands.keys())
        focus = stands[(tick + venue.scenario_offset_min) % len(stands)]
        if phase_label == "Innings Break":
            return {"name": "Innings break rush", "focusStand": focus, "intensity": 1.0, "foodBoost": 1.1, "washroomBoost": 1.25}
        if phase_label == "Strategic Timeout":
            return {"name": "Strategic timeout spike", "focusStand": focus, "intensity": 0.92, "foodBoost": 0.88, "washroomBoost": 0.9}
        if phase_label == "Exit Wave":
            return {"name": "Post-match exit wave", "focusStand": focus, "intensity": 0.78, "foodBoost": 0.2, "washroomBoost": 0.22}
        marker = int(cycle_min + venue.scenario_offset_min + tick) % 41
        if marker in {5, 6, 7}:
            return {"name": "Wicket burst response", "focusStand": focus, "intensity": 0.74, "foodBoost": 0.38, "washroomBoost": 0.34}
        if marker in {18, 19}:
            return {"name": "Boundary cluster wave", "focusStand": focus, "intensity": 0.67, "foodBoost": 0.44, "washroomBoost": 0.22}
        return {"name": "Steady spectator flow", "focusStand": focus, "intensity": 0.42, "foodBoost": 0.18, "washroomBoost": 0.18}

    def _parking_load(
        self, venue: VenueProfile, tick: int, occupancy_factor: float, event_intensity: float
    ) -> dict[str, int]:
        loads = {}
        for side, bias in venue.parking_zones.items():
            wave = self._wave(tick + len(side), 5.7, bias)
            load = 28 + occupancy_factor * 46 + bias * 18 + event_intensity * 8 + wave * 10
            loads[side] = int(round(self._clamp(load, 12, 98)))
        return loads

    def _gate_token_cards(
        self,
        venue: VenueProfile,
        tick: int,
        occupancy_factor: float,
        phase: dict[str, Any],
        parking_load: dict[str, int],
        late_arrival_boost: float,
    ) -> tuple[list[dict[str, Any]], float]:
        expected_arrivals = venue.capacity * phase["arrival"] * (0.036 + occupancy_factor * 0.011)
        expected_arrivals *= 1 + late_arrival_boost * 2.35
        average_throughput = sum(g.throughput_per_window for g in venue.gates) / len(venue.gates)
        allocations = {gate.gate_id: 0.0 for gate in venue.gates}

        for stand_name, meta in venue.stands.items():
            stand_demand = expected_arrivals * meta["share"] * meta["bias"]
            weights = {}
            for gate in venue.gates:
                side_score = self._side_affinity(meta["side"], gate.side)
                throughput_score = gate.throughput_per_window / average_throughput
                parking_bonus = 1 + parking_load[gate.side] / 190
                zone_bonus = 1.18 if gate.priority_zone == stand_name else 1.0
                weights[gate.gate_id] = side_score * throughput_score * parking_bonus * zone_bonus
            total_weight = sum(weights.values())
            for gate_id, weight in weights.items():
                allocations[gate_id] += stand_demand * (weight / total_weight)

        saturation = 92.0
        cards = []
        for gate in venue.gates:
            slots = int(round(gate.throughput_per_window * (1.08 + late_arrival_boost * 0.14)))
            load_pct = (allocations[gate.gate_id] / max(1, slots)) * 100
            cards.append(
                {
                    "gateId": gate.gate_id,
                    "gateSide": gate.side,
                    "slotsPerWindow": slots,
                    "loadPct": round(load_pct, 1),
                    "status": "Provisioning",
                    "priorityZone": gate.priority_zone,
                }
            )

        self._rebalance_gate_cards(cards, saturation)
        total_wait = 0.0
        for card in cards:
            load = card["loadPct"]
            if load < 34:
                status = "Open"
            elif load < 60:
                status = "Balanced"
            elif load < 78:
                status = "Busy"
            elif load < 92:
                status = "Priority Window"
            else:
                status = "Overflow Assist"
            card["status"] = status
            card["windowLoad"] = f"{card['loadPct']:.0f}% of 15-min capacity"
            card["softEnforcement"] = True
            wait = round(1.2 + max(0.0, load - 24) / 12.5, 1)
            total_wait += wait
        cards.sort(key=lambda item: int(item["gateId"][1:]))
        return cards, round(total_wait / len(cards), 1)

    def _rebalance_gate_cards(self, cards: list[dict[str, Any]], saturation: float) -> None:
        for _ in range(12):
            overloaded = sorted((card for card in cards if card["loadPct"] > saturation), key=lambda item: item["loadPct"], reverse=True)
            underloaded = sorted((card for card in cards if card["loadPct"] < 72), key=lambda item: item["loadPct"])
            if not overloaded or not underloaded:
                break
            donor = overloaded[0]
            receiver = underloaded[0]
            donor_slots = donor["slotsPerWindow"]
            receiver_slots = receiver["slotsPerWindow"]
            donor_excess = max(0.0, donor["loadPct"] - saturation) * donor_slots / 100
            receiver_room = max(0.0, 72 - receiver["loadPct"]) * receiver_slots / 100
            shift = min(donor_excess, receiver_room, donor_slots * 0.18)
            if shift <= 0:
                break
            donor["loadPct"] = max(0.0, donor["loadPct"] - (shift / donor_slots) * 100)
            receiver["loadPct"] = receiver["loadPct"] + (shift / receiver_slots) * 100

    def _ble_density(
        self,
        venue: VenueProfile,
        tick: int,
        phase: dict[str, Any],
        event: dict[str, Any],
        overrides: dict[str, Any],
    ) -> dict[str, float]:
        spike_zone = overrides.get("ble_spike_zone")
        spike_amount = float(overrides.get("ble_spike", 0.0))
        values = {}
        for index, (stand, meta) in enumerate(venue.stands.items()):
            wave = self._wave(tick + index * 3, 3.4, meta["bias"])
            baseline = 0.34 + meta["bias"] * 0.17 + phase["food"] * 0.08 + wave * 0.22
            if stand == event["focusStand"]:
                baseline += event["intensity"] * 0.2
            if spike_zone and stand == spike_zone:
                baseline += spike_amount
            values[stand] = self._clamp(baseline, 0.12, 1.0)
        max_value = max(values.values())
        return {stand: round(value / max_value, 3) for stand, value in values.items()}

    def _fuse_density(
        self,
        venue: VenueProfile,
        occupancy_pct: int,
        ble_relative: dict[str, float],
        phase: dict[str, Any],
        event: dict[str, Any],
    ) -> dict[str, int]:
        cap = min(99, occupancy_pct + 18)
        fused = {}
        for stand, meta in venue.stands.items():
            entry_prior = occupancy_pct / 100 * meta["share"] * len(venue.stands) * 0.86
            event_prior = event["intensity"] * (0.25 if stand == event["focusStand"] else 0.08)
            score = 0.54 * ble_relative[stand] + 0.31 * entry_prior + 0.15 * event_prior + phase["washroom"] * 0.05
            density = int(round(self._clamp(score * 100, 18, cap)))
            fused[stand] = density
        return fused

    def _surge_score(
        self, occupancy_pct: int, stand_density: dict[str, int], phase: dict[str, Any], event: dict[str, Any]
    ) -> int:
        spread = max(stand_density.values()) - min(stand_density.values())
        score = occupancy_pct * 0.46 + max(stand_density.values()) * 0.34 + spread * 0.08 + phase["washroom"] * 12 + event["intensity"] * 16
        return int(round(self._clamp(score, 18, 98)))

    def _food_loads(
        self, venue: VenueProfile, tick: int, stand_density: dict[str, int], phase: dict[str, Any], event: dict[str, Any]
    ) -> list[dict[str, Any]]:
        loads = []
        for index, concession in enumerate(venue.concessions):
            stand_pressure = stand_density.get(concession.stand, 58) / 100
            wave = self._wave(tick + index * 5, 4.0, concession.base_load)
            demand = 22 + stand_pressure * 48 + phase["food"] * 22 + event["foodBoost"] * 18 + wave * 10
            demand_pct = int(round(self._clamp(demand, 12, 98)))
            wait = round(1.8 + demand_pct / 8.6 + (0.7 if phase["key"] == "innings-break" else 0), 1)
            trend_score = phase["food"] + event["foodBoost"] + wave - concession.base_load
            trend = "Rising" if trend_score > 0.55 else "Stable" if trend_score > 0.22 else "Cooling"
            loads.append(
                {
                    "name": concession.name,
                    "stand": concession.stand,
                    "waitMin": wait,
                    "demandPct": demand_pct,
                    "trend": trend,
                }
            )
        loads.sort(key=lambda item: item["waitMin"], reverse=True)
        return loads

    def _washroom_pressure(
        self, venue: VenueProfile, stand_density: dict[str, int], phase: dict[str, Any], event: dict[str, Any]
    ) -> dict[str, float]:
        pressure = {}
        for block in venue.washroom_blocks:
            block_density = stand_density.get(block.stand, 60) / 100
            load = 1.1 + block.base_load * 2.4 + phase["washroom"] * 2.1 + event["washroomBoost"] * 1.4 + block_density * 1.8
            pressure[block.name] = round(load, 2)
        return pressure

    def _collective_routing(
        self,
        venue: VenueProfile,
        state: CrowdState,
        request_count: int | None,
        mode: str,
    ) -> list[dict[str, Any]]:
        concurrent_requests = request_count or max(850, int(venue.capacity * (0.018 if mode == "food" else 0.026)))
        hot_stand = state.hottest_zone
        blocks = []
        naive_scores = {}
        smart_scores = {}
        distance_index = {"A": 280, "B": 220, "C": 80, "D": 340, "E": 260, "F": 190}
        for block in venue.washroom_blocks:
            walk_distance = distance_index.get(block.stand, 220)
            current_wait = state.washroom_pressure[block.name]
            naive_score = 1 / max(70, walk_distance) ** 1.28
            smart_score = 1 / (current_wait * 18 + walk_distance / 26 + block.base_load * 20)
            blocks.append(
                {
                    "name": f"{block.name} ({block.side.title()})",
                    "rawName": block.name,
                    "walkDistanceM": walk_distance,
                    "serviceRate": block.service_rate,
                    "currentWait": current_wait,
                }
            )
            naive_scores[block.name] = naive_score
            smart_scores[block.name] = smart_score

        naive_shares = self._normalize(naive_scores)
        smart_shares = self._bounded_distribution(smart_scores, floor=0.14, cap=0.34)
        max_wait = 0.0
        for block in blocks:
            base_name = block["rawName"]
            smart_pct = round(smart_shares[base_name] * 100, 1)
            naive_pct = round(naive_shares[base_name] * 100, 1)
            allocated = concurrent_requests * smart_shares[base_name]
            naive_allocated = concurrent_requests * naive_shares[base_name]
            avg_wait = round(block["currentWait"] + allocated / (block["serviceRate"] * 5.4), 1)
            naive_wait = round(block["currentWait"] + naive_allocated / (block["serviceRate"] * 4.2), 1)
            max_wait = max(max_wait, avg_wait)
            block.update(
                {
                    "avgWaitMin": avg_wait,
                    "naiveWaitMin": naive_wait,
                    "stadiumIqPct": smart_pct,
                    "naivePct": naive_pct,
                    "concurrentRequests": concurrent_requests,
                }
            )
        for block in blocks:
            block["loadBarPct"] = int(round(self._clamp((block["avgWaitMin"] / max_wait) * 100 if max_wait else 0, 18, 100)))
        return blocks

    def _ticker(
        self,
        venue: VenueProfile,
        phase: dict[str, Any],
        event: dict[str, Any],
        gate_cards: list[dict[str, Any]],
        food_courts: list[dict[str, Any]],
        hottest_zone: str,
        surge_score: int,
    ) -> list[str]:
        busiest_gate = max(gate_cards, key=lambda item: item["loadPct"])
        slowest_food = max(food_courts, key=lambda item: item["waitMin"])
        return [
            f"{venue.name.upper()} | {phase['label'].upper()}",
            f"{event['name'].upper()} centered on stand {hottest_zone}",
            f"{busiest_gate['gateId']} {busiest_gate['status'].upper()} | {busiest_gate['loadPct']:.0f}% window load",
            f"{slowest_food['name'].upper()} wait {slowest_food['waitMin']:.1f} min | {slowest_food['trend'].upper()}",
            f"BLE mesh active across {venue.ble_nodes} nodes",
            f"Surge score {surge_score}/100",
        ]

    def _best_responder(self, venue: VenueProfile, side: str) -> dict[str, Any]:
        ranked = []
        for responder in venue.responders:
            affinity = 1.0 if responder.base_side == side else 0.72 if self._side_affinity(responder.base_side, side) > 1 else 0.54
            ranked.append(
                {
                    "name": responder.name,
                    "specialty": responder.specialty,
                    "score": responder.readiness * affinity,
                }
            )
        ranked.sort(key=lambda item: item["score"], reverse=True)
        return ranked[0]

    def _zone_side(self, zone: str) -> str:
        normalized = zone.lower()
        for side in ("north", "east", "south", "west"):
            if side in normalized:
                return side
        if "a" in normalized:
            return "north"
        if "b" in normalized:
            return "east"
        if "c" in normalized:
            return "south"
        return "west"

    def _wave(self, tick: int, divisor: float, bias: float) -> float:
        return (math.sin((tick / divisor) + bias * math.pi) + 1) / 2

    def _side_affinity(self, stand_side: str, gate_side: str) -> float:
        if stand_side == gate_side:
            return 1.38
        adjacency = {
            "north": {"east", "west"},
            "east": {"north", "south"},
            "south": {"east", "west"},
            "west": {"north", "south"},
        }
        if gate_side in adjacency[stand_side]:
            return 1.08
        return 0.72

    def _normalize(self, values: dict[str, float]) -> dict[str, float]:
        total = sum(values.values()) or 1.0
        return {name: value / total for name, value in values.items()}

    def _bounded_distribution(self, raw_scores: dict[str, float], floor: float, cap: float) -> dict[str, float]:
        shares = self._normalize(raw_scores)
        result = {name: floor for name in raw_scores}
        remaining = max(0.0, 1 - floor * len(raw_scores))
        eligible = set(raw_scores)
        while remaining > 1e-6 and eligible:
            total = sum(shares[name] for name in eligible) or 1.0
            moved = 0.0
            saturated = set()
            for name in eligible:
                proposed = remaining * (shares[name] / total)
                room = cap - result[name]
                addition = min(room, proposed)
                result[name] += addition
                moved += addition
                if result[name] >= cap - 1e-6:
                    saturated.add(name)
            remaining = max(0.0, remaining - moved)
            eligible -= saturated
            if moved <= 1e-6:
                break
        if remaining > 1e-6:
            top = max(result, key=result.get)
            result[top] += remaining
        return result

    def _clamp(self, value: float, low: float, high: float) -> float:
        return max(low, min(high, value))
