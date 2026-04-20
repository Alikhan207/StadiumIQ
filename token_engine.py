import math
from typing import Dict, List, Any

class TokenEngine:
    """
    Token Assignment Engine
    Implemented multi-constraint solver for gate slot allocation, balancing 
    load across gates while respecting parking affinity and arrival time patterns.
    Supports simulating gate failures and dynamically rebalancing load.
    """
    def __init__(self):
        self.failed_gates = set()

    def simulate_gate_failure(self, gate_id: str):
        self.failed_gates.add(gate_id)

    def resolve_gate_failure(self, gate_id: str):
        self.failed_gates.discard(gate_id)

    def rebalance_cards(self, cards: List[Dict[str, Any]], saturation: float) -> None:
        """Shifts load from overloaded gates (or failed gates) to underloaded ones."""
        
        # If any gates failed, force their slots to 0 and shift load out
        failed_cards = [c for c in cards if c["gateId"] in self.failed_gates]
        active_cards = [c for c in cards if c["gateId"] not in self.failed_gates]

        # Shift all load from failed gates to active gates
        for failed in failed_cards:
            load_to_shift = failed.get("loadBalanceRaw", failed.get("loadPct", 0) * failed["slotsPerWindow"] / 100)
            failed["loadPct"] = 0.0
            failed["slotsPerWindow"] = 0
            failed["status"] = "Failed"
            
            if active_cards and load_to_shift > 0:
                # Distribute evenly among active
                share = load_to_shift / len(active_cards)
                for ac in active_cards:
                    current_raw = ac.get("loadBalanceRaw", ac.get("loadPct", 0) * ac["slotsPerWindow"] / 100)
                    ac["loadBalanceRaw"] = current_raw + share
                    
        # Recalculate percent for actives
        for ac in active_cards:
            if ac["slotsPerWindow"] > 0:
                ac["loadPct"] = (ac.get("loadBalanceRaw", 0) / ac["slotsPerWindow"]) * 100

        # Normal standard saturation rebalancing pass
        for _ in range(12):
            overloaded = sorted((c for c in active_cards if c["loadPct"] > saturation), 
                              key=lambda item: item["loadPct"], reverse=True)
            underloaded = sorted((c for c in active_cards if c["loadPct"] < 72), 
                               key=lambda item: item["loadPct"])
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
