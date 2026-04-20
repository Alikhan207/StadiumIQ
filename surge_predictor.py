from typing import Dict, Any, List

class SurgePredictor:
    """
    Event-driven engine that forecasts crowd surges (washroom, food, exit) 
    4-12 minutes before they occur based on match events.
    """
    def __init__(self):
        self.active_surges: List[Dict[str, Any]] = []

    def trigger_match_event(self, event_name: str, current_tick: int, current_minute: int) -> Dict[str, Any]:
        """Trigger an event that will cause a surge later."""
        # Baseline delays in minutes
        delays = {
            "Wicket": 4, 
            "Innings Break": 2, 
            "Strategic Timeout": 2,
            "Boundary Cluster": 6
        }
        
        delay = delays.get(event_name, 5)
        
        surge = {
            "event": event_name,
            "triggered_at": current_minute,
            "predicted_surge_time": current_minute + delay,
            "type": "Washroom/Food" if event_name != "Exit" else "Exit",
            "intensity": 0.8 if event_name == "Wicket" else 1.0,
            "resolved": False
        }
        
        self.active_surges.append(surge)
        return surge

    def get_forecasts(self, current_minute: int) -> List[Dict[str, Any]]:
        """Returns approaching surges."""
        forecasts = []
        for surge in self.active_surges:
            if not surge["resolved"] and surge["predicted_surge_time"] > current_minute:
                if surge["predicted_surge_time"] - current_minute <= 12:
                    forecasts.append({
                        "event": surge["event"],
                        "minutes_until_surge": surge["predicted_surge_time"] - current_minute,
                        "type": surge["type"]
                    })
            elif surge["predicted_surge_time"] <= current_minute:
                surge["resolved"] = True
        return forecasts
