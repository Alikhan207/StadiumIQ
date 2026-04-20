from token_engine import TokenEngine

def test_failure_rebalancing():
    engine = TokenEngine()
    
    # Mock gate cards
    cards = [
        {"gateId": "G1", "slotsPerWindow": 100, "loadPct": 80.0, "status": "Busy"},
        {"gateId": "G2", "slotsPerWindow": 150, "loadPct": 90.0, "status": "Priority Window"},
        {"gateId": "G3", "slotsPerWindow": 120, "loadPct": 50.0, "status": "Balanced"}
    ]
    
    # Calculate initial total load
    initial_total_load = sum(c["loadPct"] * c["slotsPerWindow"] / 100 for c in cards)
    print(f"Initial total slots demanded: {initial_total_load}")
    
    print("\n--- Simulating failure on Gate G2 ---")
    engine.simulate_gate_failure("G2")
    engine.rebalance_cards(cards, 92.0)
    
    for c in cards:
        print(f"Gate {c['gateId']}: load {c['loadPct']:.1f}% ({c['status']})")
        
    final_total_load = sum(c["loadPct"] * c["slotsPerWindow"] / 100 for c in cards)
    print(f"Total slots demanded after failure rebalance: {final_total_load}")

if __name__ == '__main__':
    test_failure_rebalancing()
