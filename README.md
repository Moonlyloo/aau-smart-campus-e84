# AAU Smart Campus Room Assistant (Infineon PSOC™ Edge E84)

> **AAU Campus Compile Hackathon — Infineon Challenge: "Smart Campus Room Assistant"**  
> Real-time, cryptographically verified classroom occupancy, ghost-booking soft release, HVAC energy optimization, and privacy-preserving lost-item detection overlaid onto an offline interactive Leaflet map of the University of Klagenfurt (AAU).

- **Live Web Demo (Vercel):** https://aau-smart-campus-e84.vercel.app
- **Demo Auditorium (`DEMO_ROOM_ID`):** `Z.1.17` — **Hörsaal 1** (`Zentraltrakt`, floor `1. OG`, capacity 174, ~203 m²)

---

## Architecture Overview

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ Edge Telemetry Sources                                                  │
│  • Infineon PSOC™ Edge E84 (Ethos-U55 NPU) over USB-UART (115200 baud) │
│  • Velxio Simulator (xiao_s3_edge) via Serial Monitor / Browser Bridge  │
│  • Built-in Async Mock Generator (SERIAL_PORT=MOCK, 1 signed pkt/sec)   │
└───────────────┬───────────────────────────────────┬─────────────────────┘
                │ JSON lines over UART / Queue      │ POST /api/ingest-packet
                ▼ (non-blocking thread)             ▼ (CORS + Chrome PNA)
┌─────────────────────────────────────────────────────────────────────────┐
│ FastAPI Backend (server.py)                                             │
│  1. security.py       -> Strict HMAC-SHA256 on raw CSV + per-dev_id     │
│                          monotonic uptime_ms Anti-Replay protection     │
│  2. RoomStateMachine  -> OCCUPIED / GHOST_BOOKING / PENDING_RELEASE /   │
│                          SOFT_RELEASE / FREE / HVAC ECO / LOST_ITEM     │
│  3. WebSocket /ws     -> Real-time broadcast + SECURITY_ALERT feed      │
│  4. Telegram (opt.)   -> Offline-safe async alerts (2s timeout)         │
└───────────────────────────────────┬─────────────────────────────────────┘
                                    │ ws://localhost:8000/ws
                                    ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ Offline Interactive AAU Campusplan (output/map/index.html, 0 CDN)       │
│  • 2,559 campus spaces, 32 buildings, 5 campuses, 5 floors (EG..5. OG)  │
│  • Collapsible left sidebar + live priority overlay for Z.1.17          │
│  • PSOC™ Edge E84 Live Deck (Student View vs Facility & Security View)  │
│  • Automatic WebCrypto HMAC-SHA256 fallback on static cloud deployments │
└─────────────────────────────────────────────────────────────────────────┘
```

---

## Key Features

### 1. Cryptographic Integrity & Anti-Replay (`security.py`)
- Verifies **HMAC-SHA256** strictly over the exact raw telemetry string **before** parsing integers or floats, using constant-time `hmac.compare_digest`.
- Enforces strict per-device monotonic `uptime_ms` tracking (`uptime_ms > last_uptime_ms[dev_id]`).
- Any forged signature (`TAMPER_INVALID_SIG`) or replayed packet (`REPLAY_BLOCKED`) is dropped without altering room state, increments `blocked_packets`, and broadcasts a real-time `SECURITY_ALERT` (`TAMPER BLOCKED` / `Replay Attack Blocked`) to the UI.

### 2. Non-Blocking USB-UART & Simulator Bridge (`hardware_bridge.py`)
- **Live Hardware Mode (`SERIAL_PORT=COMx`):** Reads `pyserial` at `115200` baud inside a dedicated background `threading.Thread` and delivers JSON lines to FastAPI via `loop.call_soon_threadsafe(queue.put_nowait, line)` so the asyncio event loop never blocks. Non-JSON lines (firmware `printf` logs) are printed to console as `[E84 DEBUG] ...`. Control commands (`CMD:SIM_...\n`) are written back over serial.
- **Simulator Mode (`SERIAL_PORT=MOCK`):** Emits cryptographically signed packets once per second and supports interactive demo triggers (`Occupied`, `Ghost Booking`, `Lost Item`, `Free`, and alternating Tamper/Replay `Simulate HMAC Attack`).

### 3. Smart Campus Business Logic (`server.py`)
- **OCCUPIED:** Resets ghost/free timers and sets `hvac_mode = "NORMAL"`.
- **Ghost Booking & Soft Release (Quiet-Exam Protection):**
  - If `is_booked == True` and `EMPTY` telemetry persists continuously for `> 8s`, the room transitions to `PENDING_RELEASE` with a **10-second countdown** and sends an actionable notification (UI Feed + optional Telegram).
  - Clicking **Confirm Booking** immediately cancels release, resets the timer, and preserves the reservation.
  - If unconfirmed after 10 seconds, **Soft Release** sets `is_booked = False` and releases `Z.1.17` to `FREE`.
- **HVAC Eco-Trigger:** If `Z.1.17` remains `FREE` for `> 10s`, `hvac_mode` switches to `ECO` and a live energy-savings counter (`saved_kwh`) ticks up in Facility View.
- **Privacy-Preserving Lost Item Detection:**
  - **Student View:** `LOST_ITEM` is strictly hidden to prevent opportunistic theft — students only see `FREE` or `OCCUPIED`.
  - **Facility & Security View:** Displays a purple Portier/Security alert banner on the map and Live Deck with a **Mark Item Collected** action, alongside HVAC mode, saved kWh, and raw Ethos-U55 NPU class/confidence telemetry.
- **Offline-Resilient Telegram Alerts:** Sent via `httpx.AsyncClient(timeout=2.0)` inside `try/except`, ensuring the backend never crashes or stalls in offline/firewalled demo labs.

### 4. Interactive Offline Campus Map & Live Deck (`output/map/index.html`)
- **100% Offline:** Zero external CDN dependencies (bundled Leaflet CSS/JS and local GeoJSON/timetable data).
- **Live Status Priority:** `Z.1.17` live telemetry always takes priority over local map coloring modes (`Noise`, `Occupancy`, `Room Type`), timetable time slider, floor switching, and acoustic fluctuations.
- **Collapsible Sidebar:** Toggle button (`◀` / `▶`) cleanly collapses the left `AAU Campusplan` panel to expand the Leaflet map to 100% viewport width with automatic `map.invalidateSize()`.
- **Velxio Board Packet Ingest:** Built-in **Ingest Board Packet (Velxio)** input (`Verify & Apply`) inside the Live Deck, plus CORS & Chrome Private Network Access (`Access-Control-Allow-Private-Network: true`) so browser scripts on `https://velxio.dev` can push live packets directly to `POST http://localhost:8000/api/ingest-packet`.
- **Cloud Demo Fallback (Vercel):** When hosted statically without a local WebSocket server (e.g. `*.vercel.app`), the frontend automatically runs a client-side **WebCrypto HMAC-SHA256** simulator implementing the exact same verification, anti-replay, and state-machine flows.

---

## Telemetry Protocol Contract

Each UART/Velxio frame is a single newline-terminated JSON object:

```json
{
  "raw": "23810,xiao_s3_edge,Z.1.17,2,LOST_ITEM,0.95",
  "sig": "<64-char hex HMAC-SHA256 of exact raw string>"
}
```

**CSV fields inside `raw`:**
`uptime_ms,dev_id,room_id,class_id,status,confidence`

| `class_id` | `status` | Meaning (Ethos-U55 NPU) |
|---|---|---|
| `0` | `EMPTY` | Room empty (`FREE` or `GHOST_BOOKING` / `PENDING_RELEASE` if booked) |
| `1` | `OCCUPIED` | People detected in room |
| `2` | `LOST_ITEM` | Unattended object detected (Facility & Security View only) |

**Supported control commands (`POST /api/command` or UART TX):**
- `CMD:SIM_OCCUPIED` — Emits `1,OCCUPIED`
- `CMD:SIM_FREE` — Clears booking (`is_booked = False`) and emits `0,EMPTY`
- `CMD:SIM_GHOST` — Sets `is_booked = True` and emits `0,EMPTY`
- `CMD:SIM_LOST_ITEM` — Emits `2,LOST_ITEM`
- `CMD:SIM_TAMPER` — Injects an alternating forged-HMAC / stale-`uptime_ms` replay attack packet

---

## Quick Start

### 1. Install Dependencies

Requires **Python 3.10+**.

```powershell
pip install -r requirements.txt
```

### 2. Configure Environment (Optional)

Copy `.env.example` to `.env` and adjust settings if needed:

```env
SHARED_SECRET=infineon-e84-hackathon-secret
DEMO_ROOM_ID=Z.1.17
DEMO_DEVICE_ID=pse84_eval
SERIAL_PORT=MOCK        # Set to COM5 (or /dev/ttyACM0) for real PSOC™ Edge E84 UART
SERIAL_BAUD=115200
TELEGRAM_BOT_TOKEN=     # Optional
TELEGRAM_CHAT_ID=       # Optional
```

### 3. Run the Server

```powershell
python -m uvicorn server:app --host 0.0.0.0 --port 8000
```

Open **http://localhost:8000/** in your browser.

---

## API & WebSocket Reference

| Method / Route | Description |
|---|---|
| `GET /` | Serves the offline AAU Campusplan Leaflet UI (`output/map/index.html`) |
| `WS /ws` | Real-time telemetry stream (`STATE_SNAPSHOT`, `STATE_UPDATE`, `NOTIFICATION`, `SECURITY_ALERT`) and client actions |
| `GET /api/health` | Health check with hardware mode and verified/blocked packet counters |
| `GET /api/state` | Current room state machine snapshot and recent event feed |
| `POST /api/command` | Send simulator or UART board command (`{"cmd": "CMD:SIM_GHOST"}`) |
| `POST /api/confirm-booking` | Confirm booking during `PENDING_RELEASE` / `GHOST_BOOKING` |
| `POST /api/collect-item` | Mark unattended item collected (Facility / Portier action) |
| `POST /api/ingest-packet` | Verify and ingest a signed JSON packet (`{"raw": "...", "sig": "..."}`) from Velxio or external hardware |
| `POST /api/telemetry` | Inject a raw signed telemetry envelope into the verification pipeline |

---

## Project Structure

```text
AAU Map/
├── server.py                  # FastAPI app, RoomStateMachine, WebSocket hub, CORS/PNA, Telegram
├── security.py                # HMAC-SHA256 raw-string verifier & per-device Anti-Replay
├── hardware_bridge.py         # Non-blocking pyserial USB-UART thread & async Mock generator
├── requirements.txt           # Python dependencies
├── .env.example               # Environment configuration template
├── vercel.json                # Static deployment config serving output/map/
├── output/
│   ├── map/
│   │   ├── index.html         # Offline Leaflet map + PSOC™ Edge E84 Live Deck + sidebar toggle
│   │   ├── assets/            # Bundled Leaflet CSS & JS (100% offline)
│   │   └── data/              # Exported campus_data.js & timetable_data.js
│   └── aau_campusplan.db      # Normalized SQLite database of AAU rooms & geometries
├── campusplan/                # Original AAU Campusplan exporter modules (unmodified)
├── json/rooms.json            # Optimized AAU room metadata JSON
├── timetable/                 # Synthetic weekly timetable generator & data
└── export_campusplan.py       # CLI exporter for regenerating campus data from campusplan.aau.at
```

---

## Campusplan Data Exporter (Reference)

The underlying offline campus dataset (`output/aau_campusplan.db`, `json/rooms.json`, and base map assets) was exported from [https://campusplan.aau.at/](https://campusplan.aau.at/) using `export_campusplan.py` (Python standard library only):

```powershell
python export_campusplan.py [--output-dir ./output] [--json-dir ./json] [--db-only | --map-only | --json-only] [--download-tiles]
```

> **Note:** Running `--map-only` regenerates `output/map/index.html` from `campusplan/map_builder.py` and will overwrite the Live Deck integration in `output/map/index.html`.

### Example SQLite Queries (`output/aau_campusplan.db`)

```sql
-- List all rooms with campus, building, wing, floor, capacity, and WGS84 coordinates
SELECT room_code, room_name, campus_name, building_name, building_part_code,
       floor_num, floor_name, type_name, capacity, area_m2, centroid_lat, centroid_lon
FROM v_rooms_full
ORDER BY building_name, floor_num, room_code;

-- Room counts per building and wing
SELECT building_name, building_part_code, COUNT(*) AS room_count
FROM v_rooms_full
GROUP BY building_name, building_part_code
ORDER BY building_name, building_part_code;
```
