from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class GateProfile:
    gate_id: str
    side: str
    throughput_per_window: int
    priority_zone: str


@dataclass(frozen=True)
class FacilityProfile:
    name: str
    stand: str
    side: str
    service_rate: int
    base_load: float


@dataclass(frozen=True)
class ResponderProfile:
    name: str
    base_side: str
    specialty: str
    readiness: float


@dataclass(frozen=True)
class VenueProfile:
    venue_id: str
    name: str
    city: str
    capacity: int
    lat: float
    lon: float
    accent_color: str
    ble_nodes: int
    gates: tuple[GateProfile, ...]
    stands: dict[str, dict[str, Any]]
    washroom_blocks: tuple[FacilityProfile, ...]
    concessions: tuple[FacilityProfile, ...]
    parking_zones: dict[str, float]
    responders: tuple[ResponderProfile, ...]
    scenario_offset_min: int
    venue_bias: float
    model_profile: dict[str, Any]


@dataclass
class CrowdState:
    venue_id: str
    tick: int
    last_updated: str
    occupancy_pct: int
    occupancy_count: int
    active_gates: int
    ble_nodes: int
    match_status: str
    match_substatus: str
    stand_density: dict[str, int]
    surge_risk: str
    surge_score: int
    ticker_items: list[str]
    gate_cards: list[dict[str, Any]]
    food_courts: list[dict[str, Any]]
    washroom_pressure: dict[str, float]
    parking_load: dict[str, int]
    responders_ready: list[dict[str, Any]]
    ble_relative: dict[str, float]
    gate_wait_avg: float
    hottest_zone: str
    current_phase: str
    current_event: str
    scenario_minute: int

    def to_state_payload(self) -> dict[str, Any]:
        return {
            "venueId": self.venue_id,
            "occupancyPct": self.occupancy_pct,
            "occupancyCount": self.occupancy_count,
            "activeGates": self.active_gates,
            "bleNodes": self.ble_nodes,
            "matchStatus": self.match_status,
            "matchSubstatus": self.match_substatus,
            "standDensity": self.stand_density,
            "surgeRisk": self.surge_risk,
            "surgeScore": self.surge_score,
            "tickerItems": self.ticker_items,
            "gateWaitAvgMin": self.gate_wait_avg,
            "hottestZone": self.hottest_zone,
            "parkingLoad": self.parking_load,
            "timelineEvent": self.current_event,
            "currentPhase": self.current_phase,
            "scenarioMinute": self.scenario_minute,
            "lastUpdated": self.last_updated,
        }

    def to_model_payload(self, venue: VenueProfile) -> dict[str, Any]:
        density_buckets = {}
        for stand, density in self.stand_density.items():
            if density >= 88:
                density_buckets[stand] = "critical"
            elif density >= 74:
                density_buckets[stand] = "high"
            elif density >= 58:
                density_buckets[stand] = "medium"
            else:
                density_buckets[stand] = "low"

        parking = [
            {"name": zone.title(), "loadPct": load, "active": load >= 55}
            for zone, load in self.parking_load.items()
        ]

        return {
            "venueId": self.venue_id,
            "capacityClass": venue.model_profile["capacityClass"],
            "standDensityBuckets": density_buckets,
            "parkingIndicators": parking,
            "activeGateCount": self.active_gates,
            "geometry": venue.model_profile["geometry"],
            "signatureFeatures": venue.model_profile["signatureFeatures"],
            "lightingMode": venue.model_profile["lightingMode"],
            "crowdGlow": self.occupancy_pct,
            "eventFocus": self.hottest_zone,
        }

    def to_summary(self, venue: VenueProfile) -> dict[str, Any]:
        return {
            "id": venue.venue_id,
            "name": venue.name,
            "city": venue.city,
            "capacity": venue.capacity,
            "lat": venue.lat,
            "lon": venue.lon,
            "statusColor": _status_color(self.surge_risk, self.occupancy_pct),
            "accentColor": venue.accent_color,
            "occupancyPct": self.occupancy_pct,
            "matchStatus": self.match_status,
            "surgeRisk": self.surge_risk,
            "currentPhase": self.current_phase,
            "hottestZone": self.hottest_zone,
        }


def _status_color(surge_risk: str, occupancy_pct: int) -> str:
    if surge_risk == "Critical" or occupancy_pct >= 92:
        return "#ff5d52"
    if surge_risk == "Elevated" or occupancy_pct >= 82:
        return "#ffb347"
    return "#3cff8f"


def dataclass_to_dict(value: Any) -> Any:
    if hasattr(value, "__dataclass_fields__"):
        return asdict(value)
    return value
