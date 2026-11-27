"""CLI tool to export AAU Campusplan rooms database and offline interactive map."""

from __future__ import annotations

import argparse
from pathlib import Path

from campusplan.client import CampusplanClient
from campusplan.database import build_sqlite_database
from campusplan.json_builder import build_optimized_json, build_optimized_json_from_db
from campusplan.map_builder import build_offline_map


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Export all rooms, buildings, floors, wings, and an offline interactive map from campusplan.aau.at"
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "output",
        help="Output directory for SQLite DB and offline map (default: ./output)",
    )
    parser.add_argument(
        "--json-dir",
        type=Path,
        default=Path(__file__).resolve().parent / "json",
        help="Separate directory for the optimized rooms.json file (default: ./json)",
    )
    parser.add_argument(
        "--db-only",
        action="store_true",
        help="Only generate the SQLite database (skip interactive map and JSON export).",
    )
    parser.add_argument(
        "--map-only",
        action="store_true",
        help="Only generate the offline interactive map (skip SQLite DB and JSON export).",
    )
    parser.add_argument(
        "--json-only",
        action="store_true",
        help="Only generate the optimized rooms.json file (uses existing SQLite DB if present, or fetches live).",
    )
    parser.add_argument(
        "--download-tiles",
        action="store_true",
        help="Also download GeoServer WMS raster floor-plan tiles (zooms 17-19) for offline raster overlay.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    modes = sum([args.db_only, args.map_only, args.json_only])
    if modes > 1:
        raise SystemExit("Cannot combine --db-only, --map-only, and --json-only.")

    out_dir: Path = args.output_dir
    json_dir: Path = args.json_dir
    db_path = out_dir / "aau_campusplan.db"
    json_path = json_dir / "rooms.json"

    if args.json_only and db_path.exists():
        print(f"Building optimized JSON from existing database {db_path}...")
        info = build_optimized_json_from_db(db_path, json_path)
        print(
            f"JSON ready: {info['json_path']} "
            f"({info['bytes'] / 1024:.1f} KB, {info['total_rooms']} rooms)"
        )
        return 0

    out_dir.mkdir(parents=True, exist_ok=True)

    client = CampusplanClient()
    print("[1/7] Discovering live configuration from campusplan.aau.at...")
    client.discover_config()
    floors = client.discover_floors()
    print(f"      Floors discovered: {floors}")

    print("[2/7] Fetching campuses, buildings, and POIs...")
    campuses = client.fetch_campuses()
    buildings = client.fetch_buildings()
    pois = client.fetch_pois()
    print(f"      Campuses: {len(campuses)}, Buildings: {len(buildings)}, POIs: {len(pois)}")

    print("[3/7] Fetching rooms/spaces from REST API and GeoServer WFS...")
    spaces, stats = client.fetch_all_spaces(floors)
    print(
        f"      Total spaces: {stats['total_spaces']} "
        f"(REST API: {stats['api_spaces']}, WFS-only structural polygons: {stats['wfs_only_spaces']})"
    )

    if not args.map_only and not args.json_only:
        print(f"[4/7] Building normalized SQLite database at {db_path}...")
        build_sqlite_database(db_path, campuses, buildings, spaces, pois, stats)
        print(f"      Database size: {db_path.stat().st_size / (1024 * 1024):.2f} MB")
    else:
        print("[4/7] Skipping SQLite database.")

    if not args.db_only and not args.map_only:
        print(f"[5/7] Building optimized rooms JSON at {json_path}...")
        json_info = build_optimized_json(json_path, campuses, buildings, spaces, stats)
        print(
            f"      JSON ready: {json_info['json_path']} "
            f"({json_info['bytes'] / 1024:.1f} KB, {json_info['total_rooms']} rooms)"
        )
    else:
        print("[5/7] Skipping optimized JSON.")

    if not args.db_only and not args.json_only:
        print("[6/7] Fetching per-floor architectural footprints and wall cartolines...")
        floor_arch = client.fetch_floor_architecture(floors)

        map_dir = out_dir / "map"
        print(f"[7/7] Building offline interactive map in {map_dir}...")
        map_info = build_offline_map(
            client=client,
            map_dir=map_dir,
            campuses=campuses,
            buildings=buildings,
            spaces=spaces,
            pois=pois,
            floor_arch=floor_arch,
            floors=floors,
            download_tiles=args.download_tiles,
        )
        print(
            f"      Map ready: {map_info['html_path']} "
            f"(campus_data.js: {map_info['data_js_bytes'] / (1024 * 1024):.2f} MB, "
            f"cached WMS tiles: {map_info['wms_tiles']})"
        )
    else:
        print("[6/7] Skipping floor architecture.")
        print("[7/7] Skipping interactive map.")

    print("Done.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
