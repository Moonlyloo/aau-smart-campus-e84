"""Optimized single-file JSON exporter for all AAU Campusplan rooms."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .database import get_space_style
from .geo import compute_geometry_metrics, mercator_to_wgs84, parse_building_part


def _compact_dict(d: dict[str, Any]) -> dict[str, Any]:
    """Drop None and empty-string fields to minimize JSON payload size."""
    return {k: v for k, v in d.items() if v is not None and v != ""}


def _round_opt(value: float | None, digits: int) -> float | None:
    return round(value, digits) if value is not None else None


def _build_room_entry(
    *,
    room_id: int,
    room_code: str | None,
    room_external_id: str | None,
    name: str | None,
    short_name: str | None,
    long_name: str | None,
    room_description: str | None,
    campus_id: int | None,
    building_id: int | None,
    building_name: str | None,
    part_code: str | None,
    raw_wing: str | None,
    floor_num: int | None,
    floor_name: str | None,
    space_type_id: int | None,
    type_name: str | None,
    category_en: str | None,
    category_de: str | None,
    capacity: int | None,
    area_m2: float | None,
    lat: float | None,
    lon: float | None,
    x_3857: float | None,
    y_3857: float | None,
    has_api_metadata: bool,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": room_id,
        "code": room_code,
        "external_id": room_external_id if room_external_id != room_code else None,
        "name": name,
        "short_name": short_name if short_name != name else None,
        "long_name": long_name,
        "description": room_description if room_description != name else None,
        "campus_id": campus_id,
        "building_id": building_id,
        "building": building_name,
        "part": part_code,
        "raw_wing": raw_wing,
        "floor": floor_num,
        "floor_name": floor_name,
        "type_id": space_type_id,
        "type": type_name,
        "category_en": category_en,
        "category_de": category_de,
        "capacity": capacity,
        "area_m2": area_m2,
        "lat": _round_opt(lat, 6),
        "lon": _round_opt(lon, 6),
        "x_3857": _round_opt(x_3857, 2),
        "y_3857": _round_opt(y_3857, 2),
    }
    if not has_api_metadata:
        entry["wfs_only"] = True
    return _compact_dict(entry)


def _write_rooms_json(
    json_path: Path,
    campuses: dict[str, dict[str, Any]],
    buildings: dict[str, dict[str, Any]],
    rooms: list[dict[str, Any]],
    exported_at_utc: str,
    api_rooms: int,
    wfs_only_rooms: int,
    source_url: str = "https://campusplan.aau.at/",
) -> dict[str, Any]:
    rooms.sort(
        key=lambda r: (
            r.get("building") or "",
            r.get("floor") if r.get("floor") is not None else 999,
            r.get("code") or "",
            r["id"],
        )
    )
    payload = {
        "meta": {
            "source": source_url,
            "exported_at_utc": exported_at_utc,
            "total_rooms": len(rooms),
            "api_rooms": api_rooms,
            "wfs_only_rooms": wfs_only_rooms,
            "campuses_count": len(campuses),
            "buildings_count": len(buildings),
        },
        "campuses": campuses,
        "buildings": buildings,
        "rooms": rooms,
    }
    json_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8",
    )
    return {
        "json_path": str(json_path),
        "bytes": json_path.stat().st_size,
        "total_rooms": len(rooms),
    }


def build_optimized_json_from_db(db_path: Path, json_path: Path) -> dict[str, Any]:
    """Build an optimized, deduplicated rooms.json from an existing SQLite DB."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        meta_rows = {
            r["key"]: r["value"]
            for r in conn.execute("SELECT key, value FROM export_metadata")
        }

        campuses = {
            str(r["id"]): _compact_dict(
                {
                    "id": r["id"],
                    "name": r["name"],
                    "description": r["description"],
                    "lat": _round_opt(r["centroid_lat"], 6),
                    "lon": _round_opt(r["centroid_lon"], 6),
                }
            )
            for r in conn.execute("SELECT * FROM campuses ORDER BY id")
        }

        buildings = {
            str(r["id"]): _compact_dict(
                {
                    "id": r["id"],
                    "campus_id": r["campus_id"],
                    "name": r["building_name"],
                    "display_name": r["display_name"],
                    "abbreviation": r["abbreviation"],
                    "street": r["street"],
                    "postal_code": r["postal_code"],
                    "city": r["city"],
                    "floors": json.loads(r["floor_list_json"]) if r["floor_list_json"] else [],
                    "lat": _round_opt(r["centroid_lat"], 6),
                    "lon": _round_opt(r["centroid_lon"], 6),
                }
            )
            for r in conn.execute("SELECT * FROM buildings ORDER BY id")
        }

        rooms = [
            _build_room_entry(
                room_id=r["id"],
                room_code=r["room_code"],
                room_external_id=r["room_external_id"],
                name=r["name"],
                short_name=r["short_name"],
                long_name=r["long_name"],
                room_description=r["room_description"],
                campus_id=r["campus_id"],
                building_id=r["building_id"],
                building_name=r["building_name"],
                part_code=r["building_part_code"],
                raw_wing=r["raw_wing"],
                floor_num=r["floor_num"],
                floor_name=r["floor_name"],
                space_type_id=r["space_type_id"],
                type_name=r["type_name"],
                category_en=r["category_en"],
                category_de=r["category_de"],
                capacity=r["capacity"],
                area_m2=r["area_m2"],
                lat=r["centroid_lat"],
                lon=r["centroid_lon"],
                x_3857=r["centroid_x_3857"],
                y_3857=r["centroid_y_3857"],
                has_api_metadata=bool(r["has_api_metadata"]),
            )
            for r in conn.execute(
                """
                SELECT
                    id, room_code, room_external_id, name, short_name,
                    long_name, room_description, campus_id, building_id,
                    building_name, building_part_code, raw_wing,
                    floor_num, floor_name, space_type_id, type_name,
                    category_en, category_de, capacity, area_m2,
                    centroid_lat, centroid_lon, centroid_x_3857, centroid_y_3857,
                    has_api_metadata
                FROM rooms
                """
            )
        ]
    finally:
        conn.close()

    return _write_rooms_json(
        json_path=json_path,
        campuses=campuses,
        buildings=buildings,
        rooms=rooms,
        exported_at_utc=meta_rows.get(
            "exported_at_utc", datetime.now(timezone.utc).isoformat()
        ),
        api_rooms=int(meta_rows.get("rooms_with_api_metadata", 0)),
        wfs_only_rooms=int(meta_rows.get("rooms_wfs_only", 0)),
        source_url=meta_rows.get("source_url", "https://campusplan.aau.at/"),
    )


def build_optimized_json(
    json_path: Path,
    campuses: list[dict[str, Any]],
    buildings: list[dict[str, Any]],
    spaces: list[dict[str, Any]],
    stats: dict[str, int],
) -> dict[str, Any]:
    """Build an optimized, deduplicated rooms.json directly from fetched API/WFS objects."""
    campus_dict: dict[str, dict[str, Any]] = {}
    campus_ids: set[int] = set()
    for c in campuses:
        cid = int(c["id"])
        campus_ids.add(cid)
        api_cent = c.get("api_centroid_3857")
        if api_cent and api_cent.get("coordinates"):
            clon, clat = mercator_to_wgs84(
                float(api_cent["coordinates"][0]), float(api_cent["coordinates"][1])
            )
        else:
            m = compute_geometry_metrics(c.get("geometry_3857"))
            clon, clat = m["centroid_lon"], m["centroid_lat"]
        campus_dict[str(cid)] = _compact_dict(
            {
                "id": cid,
                "name": c.get("name"),
                "description": c.get("description"),
                "lat": _round_opt(clat, 6),
                "lon": _round_opt(clon, 6),
            }
        )

    building_dict: dict[str, dict[str, Any]] = {}
    building_by_id: dict[int, dict[str, Any]] = {}
    building_by_name: dict[str, dict[str, Any]] = {}
    for feat in buildings:
        bid = int(feat["id"])
        props = feat.get("properties", {})
        coords = (feat.get("geometry") or {}).get("coordinates") or [None, None]
        clon, clat = (
            mercator_to_wgs84(float(coords[0]), float(coords[1]))
            if coords[0] is not None and coords[1] is not None
            else (None, None)
        )
        fk_campus = props.get("fk_campus")
        campus_id = int(fk_campus) if fk_campus in campus_ids else None
        bname = props.get("building_name") or props.get("name") or f"Building {bid}"
        building_dict[str(bid)] = _compact_dict(
            {
                "id": bid,
                "campus_id": campus_id,
                "name": bname,
                "display_name": props.get("name"),
                "abbreviation": props.get("abbreviation"),
                "street": props.get("street"),
                "postal_code": props.get("postal_code"),
                "city": props.get("city"),
                "floors": props.get("floor_list") or [],
                "lat": _round_opt(clat, 6),
                "lon": _round_opt(clon, 6),
            }
        )
        binfo = {"id": bid, "campus_id": campus_id, "building_name": bname}
        building_by_id[bid] = binfo
        building_by_name[bname] = binfo

    rooms: list[dict[str, Any]] = []
    for sp in spaces:
        props = sp["properties"]
        metrics = compute_geometry_metrics(sp.get("geometry_3857"))
        fk_building = props.get("fk_building")
        bname = props.get("building_name")
        binfo = (
            building_by_id.get(int(fk_building))
            if fk_building is not None and int(fk_building) in building_by_id
            else building_by_name.get(bname or "")
        )
        building_id = binfo["id"] if binfo else None
        campus_id = binfo["campus_id"] if binfo else None
        resolved_bname = bname or (binfo["building_name"] if binfo else None)
        raw_fnum = props.get("floor_num")
        floor_num = int(round(float(raw_fnum))) if raw_fnum is not None else None
        st_id_raw = props.get("space_type_id") or props.get("space_type")
        st_id = int(st_id_raw) if st_id_raw is not None else None
        type_name, _, _ = get_space_style(st_id, props.get("type_name"))
        raw_wing = props.get("wing")
        part_code = parse_building_part(
            props.get("room_code") or props.get("room_external_id"),
            raw_wing,
            resolved_bname,
        )
        rooms.append(
            _build_room_entry(
                room_id=int(sp["id"]),
                room_code=props.get("room_code"),
                room_external_id=props.get("room_external_id"),
                name=props.get("name"),
                short_name=props.get("short_name"),
                long_name=props.get("long_name"),
                room_description=props.get("room_description"),
                campus_id=campus_id,
                building_id=building_id,
                building_name=resolved_bname,
                part_code=part_code,
                raw_wing=raw_wing,
                floor_num=floor_num,
                floor_name=props.get("floor_name"),
                space_type_id=st_id,
                type_name=type_name,
                category_en=props.get("category_en"),
                category_de=props.get("category_de"),
                capacity=props.get("capacity"),
                area_m2=metrics["area_m2"],
                lat=metrics["centroid_lat"],
                lon=metrics["centroid_lon"],
                x_3857=metrics["centroid_x_3857"],
                y_3857=metrics["centroid_y_3857"],
                has_api_metadata=bool(sp.get("has_api_metadata")),
            )
        )

    return _write_rooms_json(
        json_path=json_path,
        campuses=campus_dict,
        buildings=building_dict,
        rooms=rooms,
        exported_at_utc=datetime.now(timezone.utc).isoformat(),
        api_rooms=stats.get("api_spaces", 0),
        wfs_only_rooms=stats.get("wfs_only_spaces", 0),
    )
