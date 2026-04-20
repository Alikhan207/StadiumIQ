# StadiumIQ

StadiumIQ is a single-deployable simulation platform for Indian cricket venues. One Python service serves the dashboard and a live venue-intelligence API backed by deterministic crowd-state simulation, gate-token allocation, collective routing, food-court demand, and emergency orchestration.

## Run

```bash
python app.py
```

Then open [http://localhost:8080](http://localhost:8080).

## Test

```bash
python -m unittest discover -s tests
```

## Deployment shape

- One process serves both the HTML client and the JSON APIs.
- In-memory state is seeded and deterministic, which keeps demos stable.
- The domain is already split logically into venue profiles, shared crowd-state simulation, and orchestration APIs, so later extraction into separate services stays straightforward.
