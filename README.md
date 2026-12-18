# Autonomous AI Property Surveillance & Drone Patrol System

An extensible, safety-bounded, skills-first multi-agent surveillance and drone patrol platform
built with **DeepAgents**, **LangChain/LangGraph**, **OpenCV/YOLO**, **SQLite**, and an
optional **ChromaDB** vector store.

## Development Phases

| Phase | Scope | Status |
| --- | --- | --- |
| 1 | Requirement analysis & architecture | Done |
| 2 | Core backend & data infrastructure | Done |
| 3 | Video & visual intelligence | Done |
| 4 | Behavioral analysis & anomaly detection | Done |
| 5 | DeepAgents multi-agent & skills integration | Done |
| 6 | Drone simulation, patrol planning & telemetry | **Done (simulated drones only)** |
| 7 | Alerts & operations dashboard | Next |
| 8 | Natural-language querying & reporting | Planned |
| 9 | Evaluation & safety testing | Planned |

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev,vision,agents]"     # add ,chroma for the ChromaDB vector store
copy .env.example .env                     # then edit secrets
pytest
python examples/simulated_patrol.py        # end-to-end simulated patrol
```

Relative paths in `.env` (database, media, skills) resolve against the project root, so the
app behaves the same from any working directory. With `APP_ENV=production` the app refuses to
start without a strong `JWT_SECRET_KEY`.

## Package Layout

```
src/surveillance/
  config.py            Environment settings (paths, JWT, flight limits, LLM)
  core/                Security (JWT, RBAC, property isolation), audit, geometry, time helpers
  db/                  SQLite connection, versioned migrations (db/migrations/NNNN_*.sql), repositories
  schemas/             Pydantic domain models
  storage/             Media store (property-isolated) and vector stores
  vision/              Ingest -> privacy mask -> detect -> track -> activity events, HUD OCR
  analytics/           Local-time baselines and 5-class anomaly classifier
  drones/              Patrol planner, safety validator, drone adapter + simulator, mission service
  agents/              DeepAgents orchestrator, specialists, tenant-scoped tools
skills/                SKILL.md playbooks loaded by the agents
examples/              Runnable end-to-end demos
```

## Key Design Rules

- **Property isolation is enforced in code.** Agent tools are bound to the caller's token and
  check access on every call; prompts are never the security boundary.
- **Flight decisions are deterministic.** `SafetyValidator` rules (battery reserve, link/GPS
  loss, camera faults, geofence, energy to reach home) trigger return-to-home or landing.
  Agents can only *propose* plans; a human operator/admin must approve every mission.
- **Classifications follow the spec's definitions.** Findings are grouped into independent
  categories (location, time, duration, history). SUSPICIOUS needs two or more categories.
  DANGEROUS needs three or more, plus high detection confidence. Low-confidence detections
  are UNKNOWN.
- **Time rules use the property's timezone.** Timestamps are stored in UTC; quiet hours
  and baselines use local time.

## Phase 6: Drone Operations

| Component | Responsibility |
| --- | --- |
| `PatrolPlanner` | Zone selection by trigger (scheduled/event/manual), risk-tier ordering, area/perimeter/centroid coverage from camera footprint, de-duplication, geofence clipping, battery budgeting with deferral of zones that do not fit |
| `SafetyValidator` | Pre-flight checks (altitude/speed limits, geofence, health, battery) and per-sample in-flight assessment answering: how long it can continue, whether battery suffices, when to return, whether another drone is needed |
| `DroneAdapter` | High-level command interface (upload, start, RTH, land). Only `SimulatedDroneAdapter` exists |
| `PatrolMissionService` | Plan -> human approval -> supervised flight with 1 Hz telemetry recording, progress tracking, audit log, interruption handling, recovery missions for unvisited waypoints |

### Known Limitations
- **No real drone integration.** The simulator uses constant speed, instant climb and landing,
  and linear battery drain. A real adapter (MAVSDK or a manufacturer SDK) still has to be
  written and validated.
- Mission supervision is a synchronous loop. Running it for live drones needs a background
  worker (planned with the Phase 7 API).
- Geometry uses a local flat-earth approximation that is accurate for property-sized areas.
  Polygons with holes aren't supported.
- No-fly zones inside a property aren't modelled yet; the property boundary is the only
  geofence.
- Weather and wind only show up through the flight controller's remaining-time estimate.
