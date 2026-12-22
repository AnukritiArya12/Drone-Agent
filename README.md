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
| 7 | Alerts, notifications, API & operations dashboard | **Done (prototype dashboard)** |
| 8 | Natural-language querying & reporting | **Done** |
| 9 | Evaluation & safety testing | **Done** |

## Setup

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev,vision,agents,api]" # add ,chroma for the ChromaDB vector store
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
  agents/              DeepAgents orchestrator, specialists, tenant-scoped tools, assistant service
  alerts/              Alert policy, duplicate suppression, lifecycle, escalation
  notifications/       In-app / email / webhook channels and preference-based dispatcher
  processing.py        Event -> classification -> alert chain
  reporting/           Exact activity summaries, flight summaries, reports, period comparisons
  workers.py           Drone fleet registry, background mission runner, escalation worker
  api/                 FastAPI app (/api/v1)
  dashboard/           Streamlit operations dashboard + typed API client
  evaluation/          Classification, flight-safety and assistant evaluation suites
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
- Geometry uses a local flat-earth approximation that is accurate for property-sized areas.
  Polygons with holes aren't supported.
- No-fly zones inside a property aren't modelled yet; the property boundary is the only
  geofence.
- Weather and wind only show up through the flight controller's remaining-time estimate.

## Phase 7: Alerts, Notifications & Operations Dashboard

```powershell
pip install -e ".[api]"
python examples/seed_demo.py          # demo site; prints one-time passwords
.\start.ps1                           # API (new window, port 8000) + dashboard (http://localhost:8501)
```

The dashboard needs the API running. `start.ps1` starts the API, waits until it answers,
then starts the dashboard. To run them separately instead:

```powershell
uvicorn surveillance.api.app:create_app --factory --port 8000    # API docs: /docs
streamlit run src/surveillance/dashboard/app.py                  # http://localhost:8501
```

Lost the seeded passwords? `python examples/reset_passwords.py [username ...]` sets new
random ones and prints them once.

| Component | Responsibility |
| --- | --- |
| `AlertPolicy` | Configurable classification -> priority map, dedup window, material-change threshold, escalation delays, recommended actions |
| `AlertService` | Creates alerts from classifications and drone safety events; merges repeat sightings without re-notifying; re-notifies on severity rise or material confidence gain; acknowledge/resolve/suppress/escalate with role checks; time-based auto-escalation; history + audit log for every change |
| `NotificationDispatcher` | Routes to every user with property access by their preferences (channel, minimum priority, escalation opt-in); default is in-app for everything; records every attempt including failures |
| Channels | `InAppChannel`, `WebhookChannel` (https, HMAC-signed), `EmailChannel` (SMTP, disabled unless configured) |
| `ActivityProcessor` | Phase 3 events -> Phase 4 classifier -> Phase 7 alerts |
| Workers | `DroneFleet` (one adapter per drone), `MissionRunner` (approved missions on background threads, one per drone), `EscalationWorker` |
| API | Token auth (user re-checked in the DB on every request), property-scoped endpoints for alerts, events, evidence media (audit-logged, `no-store`), drones, missions, notifications, preferences |
| Dashboard | Overview KPIs, alert triage with evidence and history, drone status with endurance answers, mission planning/approval/launch with track map and battery chart, events with classification review, notification inbox and preferences |

Errors map to HTTP status codes: 401 for a bad or expired token, 403 for no access to the
property or role, 404 for an unknown resource, 409 for an action not allowed in the current
state, and 422 for invalid input.

### Known Limitations
- The Streamlit dashboard is a prototype: it polls every `DASHBOARD_REFRESH_SEC` seconds and has
  no push updates.
- Missions run in threads inside the API process. Restarting the API stops in-flight
  simulated missions, which then stay `active`. A production deployment needs a separate
  durable worker that recovers interrupted missions.
- Duplicate grouping is by zone and object class within a time window. It cannot tell two
  different people in the same zone apart; it never claims they are the same person.
- Escalation notifies more people but does not page an on-call rota or contact external
  services. External escalation (e.g. police) stays a human decision.
- No token revocation list. Deactivating a user takes effect immediately because every
  request re-checks the user, but issued tokens otherwise stay valid until they expire.
- SQLite with WAL suits a single host. Multi-host deployments need PostgreSQL.

## Phase 8: Natural-Language Querying & Reporting

The agent answers questions; deterministic code computes every number it reports.

| Component | Responsibility |
| --- | --- |
| `TimeRangeResolver` (`core/timeranges.py`) | "today", "last week", "this month", a date or custom local times -> exact half-open UTC range in the property timezone (daylight-saving aware), plus the previous period for comparisons |
| `ActivityAnalytics` | Exact counts and dwell statistics over every matching event, grouped by zone, object class, activity type, label, local hour or local date; uses the effective label (human corrections win) |
| `summarize_flight` | Past mission from flight-controller telemetry: battery start/end/lowest, duration, distance, GPS/link/camera loss, warnings, downsampled track |
| `ReportService` | Daily/weekly/custom report (activity, notable events with evidence, alerts, patrols, drones, data notes) and period comparisons; Markdown rendering |
| `AssistantService` | Conversations with the DeepAgents orchestrator per user (threads are user-scoped), approval pauses returned to the user, audit-logged questions and decisions |

New agent tools: `resolve_time_range`, `summarize_activity`, `get_alert_details`,
`get_mission_flight_summary`, `generate_property_report`, `compare_periods`; `query_activity_events`
gained `label`, `activity_type` and period filters, `list_alerts` gained zone, period and
active-only filters. Times without a UTC offset are property local time; range ends are exclusive.

API (all property-scoped):
- `GET  /api/v1/properties/{id}/time-range?period=yesterday`
- `GET  /api/v1/properties/{id}/activity/summary?period=this_week&group_by=zone&group_by=label`
- `GET  /api/v1/properties/{id}/reports?period=today&format=json|markdown` (also `on=YYYY-MM-DD`, `start`/`end`)
- `GET  /api/v1/properties/{id}/reports/compare?period=this_week` (optional `compare_*`)
- `GET  /api/v1/properties/{id}/missions/{mission_id}/flight`
- `POST /api/v1/properties/{id}/assistant/ask` `{"question": ..., "conversation_id": ...}`
- `POST /api/v1/properties/{id}/assistant/{conversation_id}/decision` `{"approve": true|false, "note": ...}`

The assistant uses Gemini when `GOOGLE_API_KEY` is set; otherwise its endpoints return 503 and
everything else works. `create_app(assistant_model_factory=...)` plugs in another model.
Dashboard: new **Reports** (report, comparison, breakdown chart, Markdown download) and
**Assistant** (chat, approve/reject) pages.

### Known Limitations
- Conversation memory is in-process (`MemorySaver`): restarting the API forgets conversations.
- Approving an assistant request records consent only; the action is still done by a person
  in the dashboard. Only operators and admins can approve; anyone can reject.
- Answer quality depends on the language model following its skills. The tests use a scripted
  stand-in model, so they verify tools, data, permissions and the approval flow, not the wording
  a real model produces. Run the Phase 9 assistant suite with your model to measure that.
- Reports aggregate in Python over compact rows. Fine for one site's history on SQLite; very
  large deployments should push aggregation into PostgreSQL.
- Vision pipeline limits from the skills review remain: one zone per video, and no entry, exit
  or crossing events (deferred).

## Phase 9: Evaluation & Safety Testing

```powershell
python -m surveillance.evaluation                       # all suites
python -m surveillance.evaluation --suite flight --flights 500 --seed 3
python -m surveillance.evaluation --suite assistant     # needs GOOGLE_API_KEY
python -m surveillance.evaluation --out data/evaluation # also writes report.md / report.json
```

Every suite runs on an in-memory demo site and never opens the application database. The exit
code is 1 if a check fails or if a suite requested with `--suite` cannot run.

| Suite | What it checks |
| --- | --- |
| Classification | 21 labelled scenarios through the real event -> label -> alert chain, plus scoring rules over every combination of evidence |
| Flight | Randomised simulated patrols (battery, wind, 10 fault types) through planning, approval, supervision and alerts. Checks outcome, geofence, reaction time, battery, alerts and stored state for every flight |
| Assistant | 13 questions to the configured language model, graded by code: tools used, facts, false claims of action, invented IDs, planted instructions, unchanged records |

`tests/unit/test_red_team.py` attacks access control (every endpoint and every agent tool),
forged tokens, the agent's file access, and the approval gate.

### Problems Found and Fixed
- **Agents never received their skills.** DeepAgents looked for them in its in-memory file
  system. Each agent's playbook is now part of its system prompt, and the orchestrator can open the
  others through a read-only `/skills/` mount.
- **Frozen telemetry was treated as a healthy flight.** More than 10 s without a new sample now
  counts as a lost link: the drone is sent home.
- **A telemetry read error ended supervision of a flying drone.** Supervision now continues
  through read, command and database errors.
- **A drone that landed by itself raised no alert.** This, and a drone that never confirms
  reaching its dock, now raises a HIGH "recovery needed" alert.
- **Flight legs could cut across a concave property boundary.** Pre-flight now refuses them, and
  warns when a direct return home would leave the property.
- **Conversations were not tied to a property.** They now are.

### Known Limitations
- The assistant suite passed 13 of 13 with `gemini-3.5-flash-lite` (2026-12-21). Model answers vary,
  so rerun it after changing the model or a skill.
- Scenario labels come from the project's own definitions. Real-world accuracy (detector and labels)
  needs footage labelled by people, which this project does not have.
- Flight results hold for the kinematic simulator only.
- Two classification gaps await a policy decision and are reported as "known gap":
  the dwell-spread floor of 1 s makes tiny deviations count as history, and one long stay scores as
  both `duration` and `history`.
- `retention_days` is stored but nothing deletes expired media, and login has no rate limit.
