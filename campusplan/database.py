"""Normalized SQLite database exporter for AAU Campusplan data."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .geo import (
    compute_geometry_metrics,
    geometry_3857_to_wgs84,
    mercator_to_wgs84,
    parse_building_part,
)

# Color mapping derived from GeoServer SLD rules on indrz:spaces_0_0
SPACE_TYPE_STYLES: dict[int, tuple[str, str, str]] = {
    6: ("Auditorium", "Hörsaal / Seminarraum", "#04799c"),
    33: ("Elevator Cab", "Lift / Stiegen / Rampe", "#fce5cd"),
    44: ("Hallway", "Flur / Gang", "#ffffff"),
    50: ("Office / Lab", "Werkstätten / Büro / Labor / Bibliothek", "#92aeb7"),
    63: ("Office", "Büro / Arbeitsraum", "#92aeb7"),
    79: ("Stairway", "Stiegen / Lift / Rampe", "#fce5cd"),
    89: ("Wall", "Wall / Wall Cavity", "#555555"),
    91: ("Toilet", "WC", "#cfe2f3"),
    94: ("Unknown", "Sonstiger Raum", "#dcdcdc"),
    103: ("Administration", "Sekretariat / Rektorat / Dekanat", "#04799c"),
    104: ("Toilet", "WC", "#cfe2f3"),
    105: ("Toilet", "WC", "#cfe2f3"),
    106: ("Toilet", "WC", "#cfe2f3"),
    108: ("Ramp", "Stiegen / Lift / Rampe", "#fce5cd"),
    109: ("First Aid", "Erste Hilfe", "#42A12B"),
}


def get_space_style(space_type_id: int | None, type_name: str | None) -> tuple[str, str, str]:
    """Return (type_name, sld_category, fill_color) for a given space_type_id."""
    if space_type_id in SPACE_TYPE_STYLES:
        default_name, cat, color = SPACE_TYPE_STYLES[space_type_id]
        return (type_name or default_name, cat, color)
    return (type_name or "Unknown", "Alle Räume", "#cccccc")


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE export_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE campuses (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT,
    centroid_lon REAL,
    centroid_lat REAL,
    centroid_x_3857 REAL,
    centroid_y_3857 REAL,
    geometry_wgs84_json TEXT,
    geometry_3857_json TEXT
);

CREATE TABLE buildings (
    id INTEGER PRIMARY KEY,
    campus_id INTEGER REFERENCES campuses(id),
    building_name TEXT NOT NULL,
    display_name TEXT,
    abbreviation TEXT,
    street TEXT,
    postal_code TEXT,
    city TEXT,
    floor_list_json TEXT,
    centroid_lon REAL,
    centroid_lat REAL,
    centroid_x_3857 REAL,
    centroid_y_3857 REAL
);

CREATE TABLE floors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    building_id INTEGER NOT NULL REFERENCES buildings(id),
    floor_num INTEGER NOT NULL,
    floor_name TEXT NOT NULL,
    external_floor_id INTEGER,
    UNIQUE(building_id, floor_num)
);

CREATE TABLE wings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    building_id INTEGER NOT NULL REFERENCES buildings(id),
    part_code TEXT NOT NULL,
    raw_wing TEXT,
    UNIQUE(building_id, part_code)
);

CREATE TABLE space_types (
    id INTEGER PRIMARY KEY,
    type_name TEXT NOT NULL,
    sld_category TEXT NOT NULL,
    fill_color TEXT NOT NULL
);

CREATE TABLE rooms (
    id INTEGER PRIMARY KEY,
    room_code TEXT,
    room_external_id TEXT,
    name TEXT,
    short_name TEXT,
    long_name TEXT,
    room_description TEXT,
    campus_id INTEGER REFERENCES campuses(id),
    building_id INTEGER REFERENCES buildings(id),
    wing_id INTEGER REFERENCES wings(id),
    floor_id INTEGER REFERENCES floors(id),
    building_name TEXT,
    building_part_code TEXT,
    raw_wing TEXT,
    floor_num INTEGER,
    floor_name TEXT,
    space_type_id INTEGER REFERENCES space_types(id),
    type_name TEXT,
    category_en TEXT,
    category_de TEXT,
    capacity INTEGER,
    area_m2 REAL,
    centroid_lon REAL,
    centroid_lat REAL,
    centroid_x_3857 REAL,
    centroid_y_3857 REAL,
    geometry_wgs84_json TEXT,
    geometry_3857_json TEXT,
    has_api_metadata INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE pois (
    id INTEGER PRIMARY KEY,
    campus_id INTEGER REFERENCES campuses(id),
    floor_num INTEGER,
    floor_name TEXT,
    name TEXT,
    name_en TEXT,
    name_de TEXT,
    description TEXT,
    category INTEGER,
    icon TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    lon REAL,
    lat REAL,
    x_3857 REAL,
    y_3857 REAL
);

CREATE INDEX idx_buildings_campus ON buildings(campus_id);
CREATE INDEX idx_floors_building ON floors(building_id, floor_num);
CREATE INDEX idx_wings_building ON wings(building_id, part_code);
CREATE INDEX idx_rooms_code ON rooms(room_code);
CREATE INDEX idx_rooms_name ON rooms(name);
CREATE INDEX idx_rooms_building_floor ON rooms(building_id, floor_num);
CREATE INDEX idx_rooms_wing ON rooms(wing_id);
CREATE INDEX idx_rooms_type ON rooms(space_type_id);
CREATE INDEX idx_pois_campus_floor ON pois(campus_id, floor_num);

CREATE VIEW v_rooms_full AS
SELECT
    r.id AS room_id,
    r.room_code,
    r.room_external_id,
    r.name AS room_name,
    r.short_name,
    r.long_name,
    r.room_description,
    c.id AS campus_id,
    c.name AS campus_name,
    b.id AS building_id,
    b.building_name,
    b.display_name AS building_display_name,
    b.abbreviation AS building_abbreviation,
    b.street AS building_street,
    b.postal_code AS building_postal_code,
    b.city AS building_city,
    w.part_code AS building_part_code,
    w.raw_wing,
    r.floor_num,
    COALESCE(f.floor_name, r.floor_name) AS floor_name,
    r.space_type_id,
    st.type_name,
    st.sld_category,
    r.category_en,
    r.category_de,
    r.capacity,
    r.area_m2,
    r.centroid_lon,
    r.centroid_lat,
    r.centroid_x_3857,
    r.centroid_y_3857,
    r.has_api_metadata
FROM rooms r
LEFT JOIN campuses c ON c.id = r.campus_id
LEFT JOIN buildings b ON b.id = r.building_id
LEFT JOIN wings w ON w.id = r.wing_id
LEFT JOIN floors f ON f.id = r.floor_id
LEFT JOIN space_types st ON st.id = r.space_type_id;
"""


def _default_floor_label(floor_num: int) -> str:
    return "EG" if floor_num == 0 else f"OG{floor_num:02d}"


def build_sqlite_database(
    db_path: Path,
    campuses: list[dict[str, Any]],
    buildings: list[dict[str, Any]],
    spaces: list[dict[str, Any]],
    pois: list[dict[str, Any]],
    stats: dict[str, int],
) -> None:
    """Create a fresh normalized SQLite database from fetched AAU Campusplan entities."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(SCHEMA_SQL)
        cur = conn.cursor()

        campus_ids: set[int] = set()
        for c in campuses:
            cid = int(c["id"])
            campus_ids.add(cid)
            geom_3857 = c.get("geometry_3857")
            geom_wgs84 = geometry_3857_to_wgs84(geom_3857, precision=7)
            api_cent = c.get("api_centroid_3857")
            if api_cent and api_cent.get("coordinates"):
                cx, cy = float(api_cent["coordinates"][0]), float(api_cent["coordinates"][1])
                clon, clat = mercator_to_wgs84(cx, cy)
            else:
                metrics = compute_geometry_metrics(geom_3857)
                cx = metrics["centroid_x_3857"]
                cy = metrics["centroid_y_3857"]
                clon = metrics["centroid_lon"]
                clat = metrics["centroid_lat"]

            cur.execute(
                """
                INSERT INTO campuses (
                    id, name, description, centroid_lon, centroid_lat,
                    centroid_x_3857, centroid_y_3857, geometry_wgs84_json, geometry_3857_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    c.get("name"),
                    c.get("description"),
                    round(clon, 7) if clon is not None else None,
                    round(clat, 7) if clat is not None else None,
                    round(cx, 4) if cx is not None else None,
                    round(cy, 4) if cy is not None else None,
                    json.dumps(geom_wgs84, ensure_ascii=False) if geom_wgs84 else None,
                    json.dumps(geom_3857, ensure_ascii=False) if geom_3857 else None,
                ),
            )

        building_by_id: dict[int, dict[str, Any]] = {}
        building_by_name: dict[str, dict[str, Any]] = {}
        floor_cache: dict[tuple[int, int], int] = {}

        for feat in buildings:
            bid = int(feat["id"])
            props = feat.get("properties", {})
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates") or [None, None]
            cx = float(coords[0]) if coords[0] is not None else None
            cy = float(coords[1]) if coords[1] is not None else None
            clon, clat = mercator_to_wgs84(cx, cy) if (cx is not None and cy is not None) else (None, None)
            fk_campus = props.get("fk_campus")
            campus_id = int(fk_campus) if fk_campus in campus_ids else None
            bname = props.get("building_name") or props.get("name") or f"Building {bid}"

            cur.execute(
                """
                INSERT INTO buildings (
                    id, campus_id, building_name, display_name, abbreviation,
                    street, postal_code, city, floor_list_json,
                    centroid_lon, centroid_lat, centroid_x_3857, centroid_y_3857
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    bid,
                    campus_id,
                    bname,
                    props.get("name"),
                    props.get("abbreviation"),
                    props.get("street"),
                    props.get("postal_code"),
                    props.get("city"),
                    json.dumps(props.get("floor_list") or []),
                    round(clon, 7) if clon is not None else None,
                    round(clat, 7) if clat is not None else None,
                    round(cx, 4) if cx is not None else None,
                    round(cy, 4) if cy is not None else None,
                ),
            )

            binfo = {"id": bid, "campus_id": campus_id, "building_name": bname}
            building_by_id[bid] = binfo
            building_by_name[bname] = binfo

            for fnum in props.get("floor_list") or []:
                f_int = int(fnum)
                cur.execute(
                    """
                    INSERT OR IGNORE INTO floors (building_id, floor_num, floor_name, external_floor_id)
                    VALUES (?, ?, ?, NULL)
                    """,
                    (bid, f_int, _default_floor_label(f_int)),
                )
                cur.execute(
                    "SELECT id FROM floors WHERE building_id = ? AND floor_num = ?",
                    (bid, f_int),
                )
                floor_cache[(bid, f_int)] = cur.fetchone()[0]

        wing_cache: dict[tuple[int, str], int] = {}
        seen_space_types: set[int] = set()

        for sp in spaces:
            sid = int(sp["id"])
            props = sp["properties"]
            geom_3857 = sp.get("geometry_3857")
            geom_wgs84 = geometry_3857_to_wgs84(geom_3857, precision=7)
            metrics = compute_geometry_metrics(geom_3857)

            fk_building = props.get("fk_building")
            bname = props.get("building_name")
            binfo = None
            if fk_building is not None and int(fk_building) in building_by_id:
                binfo = building_by_id[int(fk_building)]
            elif bname and bname in building_by_name:
                binfo = building_by_name[bname]

            building_id = binfo["id"] if binfo else None
            campus_id = binfo["campus_id"] if binfo else None
            resolved_bname = bname or (binfo["building_name"] if binfo else None)

            raw_fnum = props.get("floor_num")
            floor_num = int(round(float(raw_fnum))) if raw_fnum is not None else None
            floor_name = props.get("floor_name") or (
                _default_floor_label(floor_num) if floor_num is not None else None
            )
            ext_floor_id = props.get("fk_building_floor")

            floor_id = None
            if building_id is not None and floor_num is not None:
                key = (building_id, floor_num)
                if key not in floor_cache:
                    cur.execute(
                        """
                        INSERT INTO floors (building_id, floor_num, floor_name, external_floor_id)
                        VALUES (?, ?, ?, ?)
                        """,
                        (building_id, floor_num, floor_name or _default_floor_label(floor_num), ext_floor_id),
                    )
                    floor_cache[key] = cur.lastrowid
                else:
                    # Prefer explicit floor_name (e.g., EG/OG01) and external_floor_id from room metadata.
                    if floor_name or ext_floor_id is not None:
                        cur.execute(
                            """
                            UPDATE floors
                            SET floor_name = COALESCE(?, floor_name),
                                external_floor_id = COALESCE(external_floor_id, ?)
                            WHERE id = ?
                            """,
                            (floor_name, ext_floor_id, floor_cache[key]),
                        )
                floor_id = floor_cache[key]

            raw_wing = props.get("wing")
            part_code = parse_building_part(
                props.get("room_code") or props.get("room_external_id"),
                raw_wing,
                resolved_bname,
            )
            wing_id = None
            if building_id is not None:
                wkey = (building_id, part_code)
                if wkey not in wing_cache:
                    cur.execute(
                        """
                        INSERT INTO wings (building_id, part_code, raw_wing)
                        VALUES (?, ?, ?)
                        """,
                        (building_id, part_code, raw_wing),
                    )
                    wing_cache[wkey] = cur.lastrowid
                wing_id = wing_cache[wkey]

            st_id_raw = props.get("space_type_id") or props.get("space_type")
            st_id = int(st_id_raw) if st_id_raw is not None else None
            resolved_type_name, sld_cat, fill_color = get_space_style(
                st_id, props.get("type_name")
            )
            if st_id is not None and st_id not in seen_space_types:
                cur.execute(
                    """
                    INSERT OR IGNORE INTO space_types (id, type_name, sld_category, fill_color)
                    VALUES (?, ?, ?, ?)
                    """,
                    (st_id, resolved_type_name, sld_cat, fill_color),
                )
                seen_space_types.add(st_id)

            cur.execute(
                """
                INSERT INTO rooms (
                    id, room_code, room_external_id, name, short_name, long_name,
                    room_description, campus_id, building_id, wing_id, floor_id,
                    building_name, building_part_code, raw_wing, floor_num, floor_name,
                    space_type_id, type_name, category_en, category_de, capacity,
                    area_m2, centroid_lon, centroid_lat, centroid_x_3857, centroid_y_3857,
                    geometry_wgs84_json, geometry_3857_json, has_api_metadata
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid,
                    props.get("room_code"),
                    props.get("room_external_id"),
                    props.get("name"),
                    props.get("short_name"),
                    props.get("long_name"),
                    props.get("room_description"),
                    campus_id,
                    building_id,
                    wing_id,
                    floor_id,
                    resolved_bname,
                    part_code,
                    raw_wing,
                    floor_num,
                    floor_name,
                    st_id,
                    resolved_type_name,
                    props.get("category_en"),
                    props.get("category_de"),
                    props.get("capacity"),
                    metrics["area_m2"],
                    metrics["centroid_lon"],
                    metrics["centroid_lat"],
                    metrics["centroid_x_3857"],
                    metrics["centroid_y_3857"],
                    json.dumps(geom_wgs84, ensure_ascii=False) if geom_wgs84 else None,
                    json.dumps(geom_3857, ensure_ascii=False) if geom_3857 else None,
                    1 if sp.get("has_api_metadata") else 0,
                ),
            )

        for pfeat in pois:
            pid = int(pfeat["id"])
            props = pfeat.get("properties", {})
            metrics = compute_geometry_metrics(pfeat.get("geometry"))
            raw_cid = props.get("campus")
            poi_cid = int(raw_cid) if raw_cid in campus_ids else None
            raw_fnum = props.get("floor_num")
            poi_fnum = int(round(float(raw_fnum))) if raw_fnum is not None else None
            cur.execute(
                """
                INSERT INTO pois (
                    id, campus_id, floor_num, floor_name, name, name_en, name_de,
                    description, category, icon, enabled, lon, lat, x_3857, y_3857
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    poi_cid,
                    poi_fnum,
                    props.get("floor_name"),
                    props.get("name"),
                    props.get("name_en"),
                    props.get("name_de"),
                    props.get("description"),
                    props.get("category"),
                    props.get("icon"),
                    1 if props.get("enabled", True) else 0,
                    metrics["centroid_lon"],
                    metrics["centroid_lat"],
                    metrics["centroid_x_3857"],
                    metrics["centroid_y_3857"],
                ),
            )

        meta = {
            "source_url": "https://campusplan.aau.at/",
            "exported_at_utc": datetime.now(timezone.utc).isoformat(),
            "campuses_count": str(len(campuses)),
            "buildings_count": str(len(buildings)),
            "rooms_total": str(stats.get("total_spaces", len(spaces))),
            "rooms_with_api_metadata": str(stats.get("api_spaces", 0)),
            "rooms_wfs_only": str(stats.get("wfs_only_spaces", 0)),
            "pois_count": str(len(pois)),
        }
        cur.executemany(
            "INSERT INTO export_metadata (key, value) VALUES (?, ?)", meta.items()
        )
        conn.commit()
    finally:
        conn.close()
