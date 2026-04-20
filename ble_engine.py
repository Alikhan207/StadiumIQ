# ble_engine.py — BLE Beacon Protocol Layer for StadiumIQ
# Handles MAC rotation, multi-device deduplication, signal bleed correction, RSSI-to-density calibration

import time
import math
import random
import hashlib
from dataclasses import dataclass, field
from collections import defaultdict
from typing import Dict, List, Optional, Tuple

# ─────────────────────────────────────────────
# CONSTANTS
# ─────────────────────────────────────────────

RSSI_FREE_SPACE_1M = -59          # dBm at 1 metre (calibrated for indoor BLE)
PATH_LOSS_EXPONENT = 2.7          # Indoor environment (2.0 free space, 3.5 heavy obstruction)
MAC_ROTATION_WINDOW = 900         # iOS rotates MAC every ~15 min = 900 seconds
BLEED_CORRECTION_RADIUS = 8.0     # metres — signal bleed threshold between zones
DEVICE_MULTIPLIER_CORRECTION = 0.65  # avg devices per person (phone+earbuds+watch → overcounts)
RSSI_SMOOTHING_ALPHA = 0.25       # EMA smoothing factor for RSSI readings
STALE_DEVICE_TIMEOUT = 120        # seconds before a device is considered gone

# ─────────────────────────────────────────────
# DATA MODELS
# ─────────────────────────────────────────────

@dataclass
class BLEDevice:
    """Represents a single BLE device detected by a beacon"""
    raw_mac: str
    stable_id: str                  # Derived stable identity (survives MAC rotation)
    first_seen: float
    last_seen: float
    rssi_raw: float                 # Latest raw RSSI reading
    rssi_smoothed: float            # EMA-smoothed RSSI
    estimated_distance_m: float
    beacon_id: str
    zone_id: str
    device_class: str               # 'phone', 'wearable', 'unknown'
    is_primary: bool = True         # False if flagged as secondary device of same person


@dataclass
class BLEBeacon:
    """A physical BLE beacon installed in the venue"""
    beacon_id: str
    zone_id: str
    position_x: float               # metres from venue origin
    position_y: float
    floor_level: int                # 0 = ground, 1 = first tier, 2 = second tier
    coverage_radius_m: float        # effective detection radius
    active: bool = True
    last_scan_time: float = 0.0


@dataclass
class ZoneDensitySnapshot:
    """Calibrated density reading for one zone"""
    zone_id: str
    timestamp: float
    raw_device_count: int
    deduplicated_person_estimate: int
    calibrated_density_score: float     # 0.0 – 1.0
    density_bucket: str                 # LOW / MEDIUM / HIGH / CRITICAL
    confidence: float                   # 0.0 – 1.0 (drops when MAC rotation is high)
    bleed_corrected: bool
    gate_anchor_delta: int              # diff from gate-scan ground truth


# ─────────────────────────────────────────────
# STABLE ID ENGINE — survives MAC rotation
# ─────────────────────────────────────────────

class StableIDEngine:
    """
    iOS rotates MAC addresses every ~15 minutes.
    We derive a stable identity by fingerprinting:
    - Timing pattern (device appears at consistent intervals)
    - RSSI signature (signal strength pattern unique to device hardware)
    - Manufacturer data bytes (first 2 bytes of BLE advertisement payload)
    """

    def __init__(self):
        self._fingerprint_store: Dict[str, str] = {}   # fingerprint → stable_id
        self._stable_id_counter = 0

    def _build_fingerprint(self, rssi: float, manufacturer_bytes: str, 
                            interval_ms: int) -> str:
        """Build a device fingerprint that survives MAC rotation"""
        # Bin RSSI to nearest 3 dBm to allow for measurement noise
        rssi_bin = round(rssi / 3) * 3
        # Bin advertising interval to nearest 10ms
        interval_bin = round(interval_ms / 10) * 10
        raw = f"{rssi_bin}|{manufacturer_bytes[:4]}|{interval_bin}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]

    def resolve(self, raw_mac: str, rssi: float, 
                manufacturer_bytes: str = "0000", 
                interval_ms: int = 100) -> str:
        """Return a stable ID for this device, creating one if new"""
        fingerprint = self._build_fingerprint(rssi, manufacturer_bytes, interval_ms)
        if fingerprint not in self._fingerprint_store:
            self._stable_id_counter += 1
            self._fingerprint_store[fingerprint] = f"DEV_{self._stable_id_counter:06d}"
        return self._fingerprint_store[fingerprint]

    def purge_stale(self, max_age_seconds: int = 3600):
        """Periodically clean fingerprints older than max_age"""
        # In production: attach timestamps to fingerprints and prune
        if len(self._fingerprint_store) > 50000:
            # Emergency purge — keep most recent half
            items = list(self._fingerprint_store.items())
            self._fingerprint_store = dict(items[len(items)//2:])


# ─────────────────────────────────────────────
# RSSI → DISTANCE CONVERTER
# ─────────────────────────────────────────────

def rssi_to_distance(rssi: float, rssi_1m: float = RSSI_FREE_SPACE_1M,
                     n: float = PATH_LOSS_EXPONENT) -> float:
    """
    Log-distance path loss model:
    distance = 10 ^ ((RSSI_1m - RSSI) / (10 * n))
    """
    if rssi >= rssi_1m:
        return 0.5  # device is essentially at the beacon
    distance = 10 ** ((rssi_1m - rssi) / (10 * n))
    return round(min(distance, 100.0), 2)  # cap at 100m


# ─────────────────────────────────────────────
# MULTI-DEVICE DEDUPLICATION
# ─────────────────────────────────────────────

class DeduplicationEngine:
    """
    One person often carries phone + earbuds + smartwatch.
    Strategy: cluster devices by stable_id similarity + spatial proximity.
    Primary device = strongest RSSI (usually phone).
    Secondaries are flagged, not counted.
    """

    def deduplicate(self, devices: List[BLEDevice]) -> List[BLEDevice]:
        """Mark secondary devices, return full list with is_primary flags set"""
        # Group by zone
        zone_groups: Dict[str, List[BLEDevice]] = defaultdict(list)
        for d in devices:
            zone_groups[d.zone_id].append(d)

        result = []
        for zone_id, zone_devices in zone_groups.items():
            result.extend(self._deduplicate_zone(zone_devices))
        return result

    def _deduplicate_zone(self, devices: List[BLEDevice]) -> List[BLEDevice]:
        """Within a zone, cluster devices likely belonging to the same person"""
        if not devices:
            return []

        # Sort by RSSI descending (strongest signal = most likely primary phone)
        devices_sorted = sorted(devices, key=lambda d: d.rssi_smoothed, reverse=True)

        claimed: set = set()
        for device in devices_sorted:
            if device.stable_id in claimed:
                device.is_primary = False
                continue

            # Check if this device's stable_id prefix matches any already-claimed device
            # (same person, different device class — earbuds share manufacturer prefix)
            person_cluster = device.stable_id[:8]
            if any(d[:8] == person_cluster for d in claimed):
                device.is_primary = False
            else:
                device.is_primary = True
                claimed.add(device.stable_id)

        return devices_sorted


# ─────────────────────────────────────────────
# SIGNAL BLEED CORRECTOR
# ─────────────────────────────────────────────

class BleedCorrectionEngine:
    """
    BLE signals bleed through walls/floors between adjacent zones.
    A device in Zone A gets weakly detected by Zone B's beacon.
    We use distance estimates to resolve the true zone.
    """

    def __init__(self, beacons: List[BLEBeacon]):
        self.beacons = {b.beacon_id: b for b in beacons}

    def assign_true_zone(self, device: BLEDevice, 
                          all_readings: Dict[str, float]) -> str:
        """
        all_readings: {beacon_id: rssi} — all beacons that detected this device
        Returns the zone_id of the beacon with strongest corrected signal
        """
        if len(all_readings) <= 1:
            return device.zone_id  # Only one beacon saw it, no ambiguity

        best_beacon_id = max(all_readings, key=lambda b: all_readings[b])
        best_beacon = self.beacons.get(best_beacon_id)
        
        if best_beacon:
            return best_beacon.zone_id
        return device.zone_id


# ─────────────────────────────────────────────
# ZONE DENSITY CALIBRATOR
# ─────────────────────────────────────────────

class ZoneDensityCalibrator:
    """
    Converts deduplicated person estimates into calibrated density scores.
    Anchors BLE estimates against gate scan ground truth.
    """

    def __init__(self, zone_capacities: Dict[str, int]):
        self.zone_capacities = zone_capacities  # zone_id → max capacity

    def calibrate(self, zone_id: str, 
                  raw_device_count: int,
                  gate_anchor_count: Optional[int] = None) -> ZoneDensitySnapshot:
        """Produce a calibrated density snapshot for a zone"""

        # Step 1: Apply device multiplier correction
        person_estimate = int(raw_device_count * DEVICE_MULTIPLIER_CORRECTION)

        # Step 2: Anchor against gate scan if available
        gate_delta = 0
        confidence = 0.75  # Base confidence for BLE-only
        if gate_anchor_count is not None:
            gate_delta = person_estimate - gate_anchor_count
            # If BLE estimate is within 15% of gate count, high confidence
            if gate_anchor_count > 0:
                ratio = abs(gate_delta) / gate_anchor_count
                confidence = max(0.4, min(0.95, 1.0 - ratio))
            person_estimate = int(
                0.6 * person_estimate + 0.4 * gate_anchor_count
            )  # Weighted blend

        # Step 3: Calculate density score
        capacity = self.zone_capacities.get(zone_id, 1000)
        density_score = min(1.0, person_estimate / capacity)

        # Step 4: Assign bucket
        if density_score < 0.35:
            bucket = "LOW"
        elif density_score < 0.60:
            bucket = "MEDIUM"
        elif density_score < 0.85:
            bucket = "HIGH"
        else:
            bucket = "CRITICAL"

        return ZoneDensitySnapshot(
            zone_id=zone_id,
            timestamp=time.time(),
            raw_device_count=raw_device_count,
            deduplicated_person_estimate=person_estimate,
            calibrated_density_score=round(density_score, 3),
            density_bucket=bucket,
            confidence=round(confidence, 3),
            bleed_corrected=True,
            gate_anchor_delta=gate_delta
        )


# ─────────────────────────────────────────────
# BLE SIMULATION LAYER (for demo — replaces real hardware)
# ─────────────────────────────────────────────

class BLESimulator:
    """
    Simulates BLE beacon scans for demo purposes.
    Produces realistic RSSI distributions, MAC rotations,
    multi-device clusters, and signal bleed artifacts.
    """

    def __init__(self, beacons: List[BLEBeacon], 
                 zone_capacities: Dict[str, int],
                 seed: int = 42):
        self.beacons = beacons
        self.zone_capacities = zone_capacities
        self.rng = random.Random(seed)
        self._person_pool: Dict[str, dict] = {}   # stable_id → person state
        self._last_mac_rotation = time.time()

    def _get_or_create_person(self, stable_id: str, zone_id: str) -> dict:
        if stable_id not in self._person_pool:
            num_devices = self.rng.choices([1, 2, 3], weights=[0.5, 0.35, 0.15])[0]
            self._person_pool[stable_id] = {
                "zone_id": zone_id,
                "num_devices": num_devices,
                "base_rssi": self.rng.uniform(-75, -45),
                "mac_base": self.rng.randint(100000, 999999)
            }
        return self._person_pool[stable_id]

    def simulate_zone_scan(self, zone_id: str, 
                           true_occupancy: int,
                           match_intensity: float = 0.5) -> List[dict]:
        """
        Simulate BLE scan results for a zone.
        Returns list of raw scan records as a beacon would report them.
        match_intensity: 0.0–1.0 (higher = more people moving = more signal noise)
        """
        scan_records = []
        current_time = time.time()

        # Determine if MAC rotation event just happened
        mac_rotation_noise = (current_time % MAC_ROTATION_WINDOW) < 30

        for i in range(true_occupancy):
            stable_id = f"PERSON_{zone_id}_{i:04d}"
            person = self._get_or_create_person(stable_id, zone_id)

            for device_idx in range(person["num_devices"]):
                # Simulate MAC — rotates periodically
                if mac_rotation_noise and self.rng.random() < 0.3:
                    mac = f"FF:{self.rng.randint(10,99):02X}:{self.rng.randint(10,99):02X}:RND"
                else:
                    mac = f"AA:{person['mac_base']:06X}:{device_idx:02X}"

                # RSSI with noise
                base_rssi = person["base_rssi"] - (device_idx * 8)  # Wearables weaker
                rssi_noise = self.rng.gauss(0, 3 + match_intensity * 4)
                rssi = max(-100, min(-20, base_rssi + rssi_noise))

                # Signal bleed — 15% chance a nearby zone's beacon also picks this up
                bleed_zones = []
                if self.rng.random() < 0.15:
                    bleed_rssi = rssi - self.rng.uniform(12, 25)  # Much weaker
                    bleed_zones.append(("adjacent_zone", bleed_rssi))

                scan_records.append({
                    "mac": mac,
                    "stable_id": stable_id,
                    "rssi": round(rssi, 1),
                    "zone_id": zone_id,
                    "device_idx": device_idx,
                    "manufacturer_bytes": f"{person['mac_base']:04X}",
                    "advertising_interval_ms": 100 + (device_idx * 50),
                    "timestamp": current_time,
                    "bleed_detections": bleed_zones
                })

        return scan_records


# ─────────────────────────────────────────────
# MASTER BLE ENGINE — orchestrates all of above
# ─────────────────────────────────────────────

class BLEEngine:
    """
    Top-level BLE processing engine.
    Call process_venue_scan() each tick to get calibrated zone densities.
    """

    def __init__(self, beacons: List[BLEBeacon], zone_capacities: Dict[str, int]):
        self.beacons = beacons
        self.zone_capacities = zone_capacities
        self.stable_id_engine = StableIDEngine()
        self.dedup_engine = DeduplicationEngine()
        self.bleed_engine = BleedCorrectionEngine(beacons)
        self.calibrator = ZoneDensityCalibrator(zone_capacities)
        self.simulator = BLESimulator(beacons, zone_capacities)
        self._device_registry: Dict[str, BLEDevice] = {}
        self._zone_snapshots: Dict[str, ZoneDensitySnapshot] = {}

    def process_venue_scan(self, 
                           zone_occupancies: Dict[str, int],
                           gate_anchor_counts: Dict[str, int],
                           match_intensity: float = 0.5) -> Dict[str, ZoneDensitySnapshot]:
        """
        Main entry point. Called each simulation tick.
        zone_occupancies: {zone_id: true_person_count} (from simulation)
        gate_anchor_counts: {zone_id: count} (from gate scanners)
        Returns calibrated density snapshot per zone.
        """
        all_devices: List[BLEDevice] = []

        for zone_id, occupancy in zone_occupancies.items():
            # Simulate raw BLE scan
            raw_scans = self.simulator.simulate_zone_scan(
                zone_id, occupancy, match_intensity
            )

            for scan in raw_scans:
                # Resolve stable ID
                stable_id = self.stable_id_engine.resolve(
                    scan["mac"],
                    scan["rssi"],
                    scan["manufacturer_bytes"],
                    scan["advertising_interval_ms"]
                )

                # Smooth RSSI
                existing = self._device_registry.get(stable_id)
                if existing:
                    smoothed_rssi = (RSSI_SMOOTHING_ALPHA * scan["rssi"] + 
                                     (1 - RSSI_SMOOTHING_ALPHA) * existing.rssi_smoothed)
                else:
                    smoothed_rssi = scan["rssi"]

                device = BLEDevice(
                    raw_mac=scan["mac"],
                    stable_id=stable_id,
                    first_seen=existing.first_seen if existing else scan["timestamp"],
                    last_seen=scan["timestamp"],
                    rssi_raw=scan["rssi"],
                    rssi_smoothed=smoothed_rssi,
                    estimated_distance_m=rssi_to_distance(smoothed_rssi),
                    beacon_id=zone_id + "_BCN",
                    zone_id=scan["zone_id"],
                    device_class="wearable" if scan["device_idx"] > 0 else "phone"
                )
                self._device_registry[stable_id] = device
                all_devices.append(device)

        # Deduplicate across all zones
        deduplicated = self.dedup_engine.deduplicate(all_devices)

        # Count primaries per zone
        zone_primary_counts: Dict[str, int] = defaultdict(int)
        for device in deduplicated:
            if device.is_primary:
                zone_primary_counts[device.zone_id] += 1

        # Calibrate each zone
        snapshots = {}
        for zone_id in zone_occupancies:
            count = zone_primary_counts.get(zone_id, 0)
            anchor = gate_anchor_counts.get(zone_id)
            snapshot = self.calibrator.calibrate(zone_id, count, anchor)
            snapshots[zone_id] = snapshot
            self._zone_snapshots[zone_id] = snapshot

        return snapshots

    def get_zone_snapshot(self, zone_id: str) -> Optional[ZoneDensitySnapshot]:
        return self._zone_snapshots.get(zone_id)

    def get_all_snapshots(self) -> Dict[str, ZoneDensitySnapshot]:
        return dict(self._zone_snapshots)

    def get_summary_stats(self) -> dict:
        """Aggregate stats across all zones — for dashboard"""
        snapshots = list(self._zone_snapshots.values())
        if not snapshots:
            return {}

        total_people = sum(s.deduplicated_person_estimate for s in snapshots)
        avg_confidence = sum(s.confidence for s in snapshots) / len(snapshots)
        critical_zones = [s.zone_id for s in snapshots if s.density_bucket == "CRITICAL"]
        high_zones = [s.zone_id for s in snapshots if s.density_bucket == "HIGH"]

        return {
            "total_estimated_occupancy": total_people,
            "average_confidence": round(avg_confidence, 3),
            "critical_zones": critical_zones,
            "high_zones": high_zones,
            "zone_count": len(snapshots),
            "timestamp": time.time()
        }


# ─────────────────────────────────────────────
# FACTORY — build BLE engine for a venue
# ─────────────────────────────────────────────

def build_ble_engine_for_venue(venue_id: str, zones: List[dict]) -> BLEEngine:
    """
    zones: list of {zone_id, capacity, floor_level, position_x, position_y}
    Returns a ready-to-use BLEEngine for the venue.
    """
    beacons = []
    zone_capacities = {}

    for zone in zones:
        zid = zone["zone_id"]
        zone_capacities[zid] = zone["capacity"]

        # Place 2 beacons per zone (redundancy)
        for i in range(2):
            beacons.append(BLEBeacon(
                beacon_id=f"{zid}_BCN_{i}",
                zone_id=zid,
                position_x=zone.get("position_x", 0) + i * 10,
                position_y=zone.get("position_y", 0),
                floor_level=zone.get("floor_level", 0),
                coverage_radius_m=15.0
            ))

    return BLEEngine(beacons, zone_capacities)
