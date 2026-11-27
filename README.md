# AAU Campusplan Exporter

Exports all room, building, wing/building-part, floor, campus, POI, and architectural floor-plan vector data from [https://campusplan.aau.at/](https://campusplan.aau.at/) into:

1. **Offline Interactive Map** (`output/map/index.html`) — Self-contained Leaflet map with floor switcher (`EG`, `1. OG`, `2. OG`, `3. OG`, `5. OG`), instant room search, building & type filters, campus quick-jump buttons, clickable room popups, architectural walls (`cartolines`), building footprints, and optional cached WMS tiles. Works offline even when opened directly via `file://`.
2. **Normalized SQLite Database** (`output/aau_campusplan.db`) — Relational database with `campuses`, `buildings`, `floors`, `wings`, `space_types`, `rooms`, `pois`, `export_metadata`, and a pre-joined `v_rooms_full` view. Includes both original `EPSG:3857` (Web Mercator) and converted `WGS84` (`EPSG:4326` lon/lat) geometries and centroids plus approximate area in `m²`.
3. **Optimized Rooms JSON** (`json/rooms.json`) — Minified single-file JSON with deduplicated `campuses` and `buildings` lookup maps and compact per-room records (null/redundant fields omitted).

## Requirements

- Python 3.10+ (uses only the Python standard library — no `pip install` needed).

## Usage

```powershell
python export_campusplan.py
```

### Optional flags

- `--output-dir <path>`: Custom output folder for DB and map (default: `./output`).
- `--json-dir <path>`: Custom folder for `rooms.json` (default: `./json`).
- `--db-only`: Only export `aau_campusplan.db`.
- `--map-only`: Only export `map/`.
- `--json-only`: Only export `json/rooms.json` (reuses `output/aau_campusplan.db` if present).
- `--download-tiles`: Also download GeoServer WMS floor-plan PNG tiles (zooms 17–19) for an offline raster overlay option.

## Useful SQLite Queries

```sql
-- Full room list with campus, building, building part/wing, floor, and coordinates
SELECT room_code, room_name, campus_name, building_name, building_part_code,
       floor_num, floor_name, type_name, capacity, area_m2, centroid_lat, centroid_lon
FROM v_rooms_full
ORDER BY building_name, floor_num, room_code;

-- Room counts per building and building part (wing)
SELECT building_name, building_part_code, COUNT(*) AS room_count
FROM v_rooms_full
GROUP BY building_name, building_part_code
ORDER BY building_name, building_part_code;
```
