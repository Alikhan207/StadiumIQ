import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Dict

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, BackgroundTasks
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn

from stadiumiq import StadiumIQService
from ble_engine import build_ble_engine_for_venue
from surge_predictor import SurgePredictor
from token_engine import TokenEngine
from gemini_service import GeminiService

from contextlib import asynccontextmanager

@asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(simulation_tick_loop())
    yield
    task.cancel()

app = FastAPI(title="StadiumIQ", version="2.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

ROOT = Path(__file__).resolve().parent

# Global Services
service = StadiumIQService()
surge_predictor = SurgePredictor()
token_engine = TokenEngine()
gemini_service = GeminiService()

# In-memory storage for active websockets
active_connections: list[WebSocket] = []

# Mock basic zones for BLE based on typical stadium
MOCK_ZONES = [
    {"zone_id": "A", "capacity": 25000, "floor_level": 1, "position_x": 0, "position_y": 100},
    {"zone_id": "B", "capacity": 20000, "floor_level": 1, "position_x": 100, "position_y": 0},
    {"zone_id": "C", "capacity": 25000, "floor_level": 1, "position_x": 0, "position_y": -100},
    {"zone_id": "D", "capacity": 20000, "floor_level": 1, "position_x": -100, "position_y": 0},
    {"zone_id": "E", "capacity": 15000, "floor_level": 2, "position_x": 0, "position_y": 100},
    {"zone_id": "F", "capacity": 15000, "floor_level": 2, "position_x": 0, "position_y": -100},
]
ble_engines = {}

# No startup event here, moved to lifespan

async def simulation_tick_loop():
    """Background loop that updates the venue state and broadcasts to WebSockets."""
    while True:
        try:
            now = time.time()
            all_venues = service.list_venues()
            
            for v in all_venues:
                venue_id = v["id"]
                
                # Setup BLE engine locally if not exists
                if venue_id not in ble_engines:
                    ble_engines[venue_id] = build_ble_engine_for_venue(venue_id, MOCK_ZONES)
                
                # 1. Update core state
                state = service.get_venue_state(venue_id, now=now)
                model = service.get_model(venue_id, now=now)
                ticker = service.get_ticker(venue_id, now=now)

                # 2. Update ble
                # For demo, map state stand_density to zone_occupancies
                zone_occ = {}
                stand_density = state.get("standDensity", {})
                for z in MOCK_ZONES:
                    zid = z["zone_id"]
                    # estimate absolute occupancy directly based on density% * capacity
                    density = stand_density.get(zid, 50) / 100.0
                    zone_occ[zid] = int(z["capacity"] * density)
                
                gate_anchors = {} # Mock anchors
                ble_snapshots = ble_engines[venue_id].process_venue_scan(zone_occ, gate_anchors)
                ble_summary = ble_engines[venue_id].get_summary_stats()
                
                # 3. Handle surges
                tick = service._tick_for(now)
                cycle_min = int(((tick * service.tick_seconds) / 60) % 240)
                forecasts = surge_predictor.get_forecasts(cycle_min)
                
                payload = {
                    "type": "tick_update", 
                    "venueId": venue_id,
                    "state": state,
                    "model": model,
                    "ticker": ticker,
                    "ble": ble_summary,
                    "surges": forecasts
                }
                
                # Broadcast to all connected clients
                for connection in active_connections.copy():
                    try:
                        await connection.send_json(payload)
                    except Exception:
                        active_connections.remove(connection)
                        
        except Exception as e:
            print(f"Simulation loop error: {e}")
            
        await asyncio.sleep(service.tick_seconds)

@app.websocket("/ws/live")
async def websocket_live(websocket: WebSocket):
    await websocket.accept()
    active_connections.append(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            # Handle incoming commands if necessary
    except WebSocketDisconnect:
        if websocket in active_connections:
            active_connections.remove(websocket)

@app.get("/")
@app.get("/index.html")
async def serve_index():
    path = ROOT / "index.html"
    if path.exists():
        return HTMLResponse(content=path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store, no-cache, must-revalidate, max-age=0"})
    return JSONResponse({"error": "Not found"}, status_code=404)

@app.get("/stadiumiq_main.html")
async def serve_stadiumiq_main():
    path = ROOT / "stadiumiq_main.html"
    if path.exists():
        return HTMLResponse(content=path.read_text(encoding="utf-8"))
    return JSONResponse({"error": "Not found"}, status_code=404)

@app.get("/health")
def health_check():
    return service.health()

@app.get("/venues")
def list_venues():
    return service.list_venues()

@app.get("/venues/{venue_id}/state")
def get_venue_state(venue_id: str):
    return service.get_venue_state(venue_id)

@app.get("/venues/{venue_id}/model")
def get_model(venue_id: str):
    return service.get_model(venue_id)

@app.get("/venues/{venue_id}/ticker")
def get_ticker(venue_id: str):
    return service.get_ticker(venue_id)

@app.get("/venues/{venue_id}/gate-tokens")
def get_gate_tokens(venue_id: str, lateSpike: float = 0.0):
    # Base tokens
    tokens = service.get_gate_tokens(venue_id, late_arrival_boost=lateSpike)
    
    # Run through the token engine with failure simulation support
    token_engine.rebalance_cards(tokens["cards"], 92.0)
    
    return tokens

@app.get("/venues/{venue_id}/food-courts")
def get_food_courts(venue_id: str):
    return service.get_food_courts(venue_id)

@app.post("/venues/{venue_id}/routing/collective")
async def run_collective_routing(venue_id: str, request: Request):
    payload = await request.json()
    return service.run_collective_routing(
        venue_id,
        request_count=payload.get("requestCount"),
        mode=payload.get("mode", "washroom"),
    )

@app.post("/venues/{venue_id}/emergency")
async def trigger_emergency(venue_id: str, request: Request):
    payload = await request.json()
    return service.trigger_emergency(venue_id, payload=payload)

@app.post("/match/event")
async def match_event(request: Request):
    """POST endpoint to trigger match events and generate surge predictions."""
    payload = await request.json()
    event_name = payload.get("event", "Wicket")
    now = time.time()
    tick = service._tick_for(now)
    cycle_min = int(((tick * service.tick_seconds) / 60) % 240)
    
    surge = surge_predictor.trigger_match_event(event_name, tick, cycle_min)
    return {"status": "event_registered", "surge_forecast": surge}

@app.get("/ai/narrate")
def ai_narrate(venue_id: str = "narendra-modi"):
    """Endpoints for AI-generated operational briefings."""
    state = service.get_venue_state(venue_id)
    narration = gemini_service.narrate_crowd_state(state)
    return {"narration": narration}

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    print(f"StadiumIQ listening on http://127.0.0.1:{port}")
    uvicorn.run("app:app", host="0.0.0.0", port=port, log_level="info")
