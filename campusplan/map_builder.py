"""Offline interactive Leaflet map builder for AAU Campusplan."""

from __future__ import annotations

import json
import math
import urllib.parse
from pathlib import Path
from typing import Any

from .client import CampusplanClient
from .database import get_space_style
from .geo import (
    WEB_MERCATOR_HALF_CIRCUMFERENCE,
    compute_geometry_metrics,
    geometry_3857_to_wgs84,
    mercator_to_wgs84,
    parse_building_part,
)

LEAFLET_JS_URL = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.js"
LEAFLET_CSS_URL = "https://unpkg.com/leaflet@1.9.4/dist/leaflet.css"

FLOOR_LABELS: dict[int, str] = {
    0: "EG (0)",
    1: "1. OG (1)",
    2: "2. OG (2)",
    3: "3. OG (3)",
    5: "5. OG (5)",
}


def _extract_polylines_latlon(
    features: list[dict[str, Any]], precision: int = 6
) -> list[list[list[float]]]:
    """Convert GeoJSON LineString/MultiLineString features from EPSG:3857 into compact [lat, lon] paths."""
    lines: list[list[list[float]]] = []
    for feat in features:
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        raw_lines = [coords] if gtype == "LineString" else coords if gtype == "MultiLineString" else []
        for line in raw_lines:
            if len(line) < 2:
                continue
            pts = []
            for pt in line:
                lon, lat = mercator_to_wgs84(float(pt[0]), float(pt[1]))
                pts.append([round(lat, precision), round(lon, precision)])
            lines.append(pts)
    return lines


def _extract_polygon_rings_latlon(
    geometry_3857: dict[str, Any] | None, precision: int = 6
) -> list[list[list[list[float]]]]:
    """Convert Polygon/MultiPolygon EPSG:3857 into compact MultiPolygon rings in [lat, lon] order."""
    if not geometry_3857:
        return []
    gtype = geometry_3857.get("type")
    coords = geometry_3857.get("coordinates") or []
    polygons = [coords] if gtype == "Polygon" else coords if gtype == "MultiPolygon" else []
    result: list[list[list[list[float]]]] = []
    for poly in polygons:
        rings_latlon: list[list[list[float]]] = []
        for ring in poly:
            pts = []
            for pt in ring:
                lon, lat = mercator_to_wgs84(float(pt[0]), float(pt[1]))
                pts.append([round(lat, precision), round(lon, precision)])
            if pts:
                rings_latlon.append(pts)
        if rings_latlon:
            result.append(rings_latlon)
    return result


def _lonlat_to_tile(lon: float, lat: float, zoom: int) -> tuple[int, int]:
    lat_rad = math.radians(lat)
    n = 2.0 ** zoom
    xtile = int((lon + 180.0) / 360.0 * n)
    ytile = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return xtile, ytile


def _tile_bounds_3857(x: int, y: int, z: int) -> tuple[float, float, float, float]:
    n = 2.0 ** z
    world = 2.0 * WEB_MERCATOR_HALF_CIRCUMFERENCE
    minx = -WEB_MERCATOR_HALF_CIRCUMFERENCE + (x / n) * world
    maxx = -WEB_MERCATOR_HALF_CIRCUMFERENCE + ((x + 1) / n) * world
    maxy = WEB_MERCATOR_HALF_CIRCUMFERENCE - (y / n) * world
    miny = WEB_MERCATOR_HALF_CIRCUMFERENCE - ((y + 1) / n) * world
    return minx, miny, maxx, maxy


def _download_wms_tiles(
    client: CampusplanClient,
    tiles_dir: Path,
    campuses: list[dict[str, Any]],
    floors: list[int],
    zooms: tuple[int, ...] = (17, 18, 19),
) -> int:
    """Download GeoServer WMS PNG tiles covering campus footprints for offline raster overlay."""
    tile_coords_by_zoom: dict[int, set[tuple[int, int]]] = {z: set() for z in zooms}
    for c in campuses:
        geom = geometry_3857_to_wgs84(c.get("geometry_3857"), precision=6)
        if not geom:
            continue
        lons: list[float] = []
        lats: list[float] = []

        def _collect(node: Any) -> None:
            if not node:
                return
            if isinstance(node[0], (int, float)):
                lons.append(float(node[0]))
                lats.append(float(node[1]))
            else:
                for child in node:
                    _collect(child)

        _collect(geom.get("coordinates"))
        if not lons or not lats:
            continue
        min_lon, max_lon = min(lons), max(lons)
        min_lat, max_lat = min(lats), max(lats)
        for z in zooms:
            x0, y1 = _lonlat_to_tile(min_lon, min_lat, z)
            x1, y0 = _lonlat_to_tile(max_lon, max_lat, z)
            for tx in range(min(x0, x1), max(x0, x1) + 1):
                for ty in range(min(y0, y1), max(y0, y1) + 1):
                    tile_coords_by_zoom[z].add((tx, ty))

    downloaded = 0
    for fl in floors:
        layer = f"indrz:floor_{fl}_0"
        for z, coords in tile_coords_by_zoom.items():
            for x, y in sorted(coords):
                dest = tiles_dir / "wms" / str(fl) / str(z) / str(x) / f"{y}.png"
                if dest.exists() and dest.stat().st_size > 0:
                    downloaded += 1
                    continue
                minx, miny, maxx, maxy = _tile_bounds_3857(x, y, z)
                params = urllib.parse.urlencode(
                    {
                        "service": "WMS",
                        "version": "1.1.1",
                        "request": "GetMap",
                        "layers": layer,
                        "styles": "",
                        "bbox": f"{minx},{miny},{maxx},{maxy}",
                        "width": "256",
                        "height": "256",
                        "srs": "EPSG:3857",
                        "format": "image/png",
                        "transparent": "true",
                    }
                )
                url = f"{client.wms_url}?{params}"
                try:
                    client.download_file(url, dest)
                    downloaded += 1
                except Exception:
                    continue
    return downloaded


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>AAU Campusplan — Offline Interactive Map</title>
  <link rel="stylesheet" href="assets/leaflet.css" />
  <style>
    :root {
      --aau-blue: #04799c;
      --aau-dark: #0e2433;
      --panel-bg: #ffffff;
      --panel-border: #dbe3ea;
      --text-main: #1b2a36;
      --text-muted: #5a6b7a;
      --accent: #f59e0b;
    }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      height: 100%;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif;
      color: var(--text-main);
      background: #eef2f5;
    }
    .app {
      display: flex;
      height: 100vh;
      width: 100vw;
      overflow: hidden;
    }
    .sidebar {
      width: 370px;
      max-width: 92vw;
      background: var(--panel-bg);
      border-right: 1px solid var(--panel-border);
      display: flex;
      flex-direction: column;
      z-index: 1000;
      box-shadow: 2px 0 12px rgba(0,0,0,0.08);
    }
    .sidebar-header {
      padding: 14px 16px;
      background: var(--aau-dark);
      color: #fff;
    }
    .sidebar-header h1 {
      margin: 0;
      font-size: 16px;
      font-weight: 600;
      letter-spacing: 0.2px;
    }
    .sidebar-header .subtitle {
      margin-top: 3px;
      font-size: 12px;
      color: #b7c8d6;
    }
    .search-box {
      padding: 12px 14px;
      border-bottom: 1px solid var(--panel-border);
      background: #f8fafc;
    }
    .search-input-wrap {
      display: flex;
      gap: 6px;
    }
    .search-input {
      flex: 1;
      padding: 9px 11px;
      border: 1px solid #c5d0da;
      border-radius: 6px;
      font-size: 13px;
      outline: none;
    }
    .search-input:focus {
      border-color: var(--aau-blue);
      box-shadow: 0 0 0 2px rgba(4, 121, 156, 0.16);
    }
    .btn-clear {
      padding: 0 10px;
      border: 1px solid #c5d0da;
      border-radius: 6px;
      background: #fff;
      cursor: pointer;
      color: var(--text-muted);
      font-size: 12px;
    }
    .filter-row {
      display: flex;
      gap: 6px;
      margin-top: 8px;
    }
    .filter-select {
      flex: 1;
      padding: 6px 8px;
      border: 1px solid #c5d0da;
      border-radius: 6px;
      font-size: 12px;
      background: #fff;
    }
    .campus-pills {
      padding: 8px 14px;
      border-bottom: 1px solid var(--panel-border);
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
    }
    .pill {
      border: 1px solid #cbd5e1;
      background: #fff;
      color: var(--text-main);
      border-radius: 999px;
      padding: 4px 9px;
      font-size: 11px;
      cursor: pointer;
      transition: all 0.15s;
    }
    .pill:hover {
      border-color: var(--aau-blue);
      color: var(--aau-blue);
    }
    .sidebar-body {
      flex: 1;
      overflow-y: auto;
      padding: 10px 14px;
    }
    .section-title {
      font-size: 11px;
      font-weight: 700;
      text-transform: uppercase;
      color: var(--text-muted);
      letter-spacing: 0.6px;
      margin: 6px 0 8px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .result-item {
      border: 1px solid var(--panel-border);
      border-radius: 7px;
      padding: 8px 10px;
      margin-bottom: 7px;
      cursor: pointer;
      transition: border-color 0.15s, background 0.15s;
      background: #fff;
    }
    .result-item:hover {
      border-color: var(--aau-blue);
      background: #f0f9fc;
    }
    .result-item.active {
      border-color: var(--accent);
      background: #fffbeb;
    }
    .result-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }
    .result-code {
      font-weight: 700;
      font-size: 13px;
      color: var(--aau-dark);
    }
    .result-badge {
      font-size: 10px;
      padding: 2px 6px;
      border-radius: 4px;
      background: #e2ecf2;
      color: #1f3b4d;
      white-space: nowrap;
    }
    .result-name {
      font-size: 12px;
      color: var(--text-main);
      margin-top: 2px;
    }
    .result-meta {
      font-size: 11px;
      color: var(--text-muted);
      margin-top: 3px;
    }
    .detail-card {
      border: 1px solid #bfd7e3;
      background: #f6fbfd;
      border-radius: 8px;
      padding: 11px 12px;
      margin-bottom: 12px;
    }
    .detail-card h3 {
      margin: 0 0 6px;
      font-size: 14px;
      color: var(--aau-dark);
    }
    .detail-grid {
      display: grid;
      grid-template-columns: 105px 1fr;
      gap: 4px 8px;
      font-size: 12px;
    }
    .detail-key { color: var(--text-muted); font-weight: 600; }
    .detail-val { color: var(--text-main); word-break: break-word; }
    .map-wrap {
      flex: 1;
      position: relative;
      height: 100%;
    }
    #map {
      width: 100%;
      height: 100%;
      background: #f1f4f7;
    }
    .floor-control {
      position: absolute;
      right: 14px;
      top: 14px;
      z-index: 900;
      background: rgba(255,255,255,0.96);
      border: 1px solid var(--panel-border);
      border-radius: 8px;
      padding: 6px;
      box-shadow: 0 2px 10px rgba(0,0,0,0.12);
      display: flex;
      flex-direction: column;
      gap: 4px;
      min-width: 118px;
    }
    .floor-control-title {
      font-size: 10px;
      font-weight: 700;
      text-transform: uppercase;
      color: var(--text-muted);
      text-align: center;
      padding-bottom: 2px;
    }
    .floor-btn {
      border: 1px solid #d5dfe7;
      background: #fff;
      border-radius: 5px;
      padding: 6px 8px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
    }
    .floor-btn.active {
      background: var(--aau-blue);
      color: #fff;
      border-color: var(--aau-blue);
    }
    .floor-count {
      font-size: 10px;
      opacity: 0.8;
      font-weight: 400;
    }
    .layer-panel {
      position: absolute;
      right: 14px;
      bottom: 24px;
      z-index: 900;
      background: rgba(255,255,255,0.96);
      border: 1px solid var(--panel-border);
      border-radius: 8px;
      padding: 10px 12px;
      box-shadow: 0 2px 10px rgba(0,0,0,0.12);
      font-size: 12px;
      max-width: 240px;
    }
    .layer-panel h4 {
      margin: 0 0 6px;
      font-size: 11px;
      text-transform: uppercase;
      color: var(--text-muted);
    }
    .layer-panel label {
      display: flex;
      align-items: center;
      gap: 6px;
      margin-bottom: 4px;
      cursor: pointer;
    }
    .legend {
      margin-top: 8px;
      padding-top: 8px;
      border-top: 1px solid var(--panel-border);
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 4px 8px;
      font-size: 11px;
    }
    .legend-item {
      display: flex;
      align-items: center;
      gap: 5px;
    }
    .swatch {
      width: 12px;
      height: 12px;
      border-radius: 2px;
      border: 1px solid #666;
      flex-shrink: 0;
    }
    .room-label {
      background: transparent;
      border: none;
      box-shadow: none;
      pointer-events: none;
    }
    .room-label-inner {
      display: inline-block;
      transform: translate(-50%, -50%);
      white-space: nowrap;
      color: #111827;
      font-size: 10px;
      font-weight: 700;
      line-height: 1.1;
      text-shadow: -1px -1px 0 rgba(255,255,255,0.92), 1px -1px 0 rgba(255,255,255,0.92), -1px 1px 0 rgba(255,255,255,0.92), 1px 1px 0 rgba(255,255,255,0.92), 0 0 3px #fff;
      pointer-events: none;
    }
    .building-label {
      background: transparent;
      border: none;
      box-shadow: none;
    }
    .building-label-inner {
      display: inline-block;
      transform: translate(-50%, -50%);
      background: rgba(14, 36, 51, 0.88);
      color: #fff;
      border: 1px solid #fff;
      border-radius: 4px;
      padding: 2px 6px;
      font-size: 11px;
      font-weight: 600;
      white-space: nowrap;
      box-shadow: 0 1px 4px rgba(0,0,0,0.25);
    }
    .occupancy-bar {
      position: absolute;
      left: 56px;
      top: 14px;
      z-index: 900;
      background: rgba(255, 255, 255, 0.97);
      border: 1px solid var(--panel-border);
      border-radius: 10px;
      padding: 9px 12px;
      box-shadow: 0 3px 14px rgba(0, 0, 0, 0.13);
      display: flex;
      flex-direction: column;
      gap: 7px;
      min-width: 340px;
      max-width: calc(100% - 190px);
    }
    .occ-row-top {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 7px;
    }
    .occ-toggle {
      display: flex;
      align-items: center;
      gap: 5px;
      font-size: 12px;
      font-weight: 700;
      color: var(--aau-dark);
      margin-right: 2px;
      user-select: none;
    }
    .occ-mode-select {
      padding: 4px 7px;
      border: 1px solid #c5d0da;
      border-radius: 6px;
      font-size: 12px;
      font-weight: 700;
      background: #f0f9fc;
      color: var(--aau-dark);
      cursor: pointer;
    }
    .occ-day-select {
      padding: 4px 7px;
      border: 1px solid #c5d0da;
      border-radius: 6px;
      font-size: 12px;
      font-weight: 600;
      background: #fff;
      color: var(--text-main);
      cursor: pointer;
    }
    .occ-time-input {
      padding: 3px 7px;
      border: 1px solid #c5d0da;
      border-radius: 6px;
      font-size: 12px;
      font-weight: 600;
      font-variant-numeric: tabular-nums;
      background: #fff;
      color: var(--text-main);
    }
    .occ-now-btn {
      padding: 4px 8px;
      border: 1px solid #cbd5e1;
      border-radius: 6px;
      background: #f8fafc;
      font-size: 11px;
      font-weight: 600;
      color: var(--aau-dark);
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      gap: 5px;
      transition: all 0.15s;
    }
    .occ-now-btn:hover {
      border-color: var(--aau-blue);
      color: var(--aau-blue);
      background: #f0f9fc;
    }
    .occ-now-btn.is-live {
      border-color: #16a34a;
      background: #f0fdf4;
      color: #15803d;
    }
    .live-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: #94a3b8;
      display: inline-block;
    }
    .occ-now-btn.is-live .live-dot {
      background: #16a34a;
      box-shadow: 0 0 0 2px rgba(22, 163, 74, 0.22);
    }
    .occ-slider-row {
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .occ-slider {
      flex: 1;
      accent-color: var(--aau-blue);
      cursor: pointer;
      height: 5px;
      margin: 0;
    }
    .occ-slider-label {
      font-size: 10px;
      color: var(--text-muted);
      font-variant-numeric: tabular-nums;
      min-width: 30px;
    }
    .occ-stats-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 6px;
      font-size: 11px;
      padding-top: 2px;
      border-top: 1px solid #edf2f7;
    }
    .occ-counts {
      display: flex;
      align-items: center;
      gap: 6px;
      flex-wrap: wrap;
    }
    .occ-chip {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      padding: 2px 8px;
      border-radius: 999px;
      font-size: 11px;
      font-weight: 600;
      cursor: pointer;
      border: 1px solid transparent;
      user-select: none;
    }
    .occ-chip-busy {
      background: #fef2f2;
      color: #b91c1c;
      border-color: #fecaca;
    }
    .occ-chip-free {
      background: #f0fdf4;
      color: #15803d;
      border-color: #bbf7d0;
    }
    .occ-chip.active-filter {
      box-shadow: 0 0 0 2px var(--aau-dark);
    }
    .occ-dot {
      width: 8px;
      height: 8px;
      border-radius: 50%;
      display: inline-block;
    }
    .occ-floor-summary {
      color: var(--text-muted);
      font-size: 11px;
    }
    .occ-pill {
      display: inline-block;
      margin-top: 4px;
      padding: 2px 7px;
      border-radius: 4px;
      font-size: 10.5px;
      font-weight: 600;
    }
    .occ-pill.occ-busy {
      background: #fee2e2;
      color: #991b1b;
    }
    .occ-pill.occ-free {
      background: #dcfce7;
      color: #166534;
    }
    .occ-banner {
      margin: 6px 0 8px;
      padding: 6px 8px;
      border-radius: 6px;
      font-size: 11.5px;
      line-height: 1.4;
    }
    .occ-banner.busy {
      background: #fef2f2;
      border: 1px solid #fecaca;
      color: #991b1b;
    }
    .occ-banner.free {
      background: #f0fdf4;
      border: 1px solid #bbf7d0;
      color: #166534;
    }
    .occ-schedule-list {
      margin: 4px 0 0;
      padding-left: 16px;
      font-size: 11px;
      color: var(--text-main);
    }
    .occ-schedule-list li.active-slot {
      font-weight: 700;
      color: #b91c1c;
    }
    .occ-chip-noise {
      background: #eff6ff;
      color: #1d4ed8;
      border-color: #bfdbfe;
      font-variant-numeric: tabular-nums;
    }
    .badge-row {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 5px;
      margin-top: 4px;
    }
    .occ-pill {
      margin-top: 0;
    }
    .noise-pill {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 7px;
      border-radius: 4px;
      font-size: 10.5px;
      font-weight: 600;
      font-variant-numeric: tabular-nums;
      transition: background-color 0.4s ease, color 0.4s ease;
    }
    .noise-meter-box {
      margin: 6px 0 8px;
      padding: 6px 8px;
      border-radius: 6px;
      border: 1px solid #dbe3ea;
      background: #f8fafc;
      font-size: 11.5px;
    }
    .noise-meter-top {
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      font-variant-numeric: tabular-nums;
    }
    .noise-meter-track {
      margin-top: 5px;
      height: 6px;
      border-radius: 999px;
      background: #e2e8f0;
      overflow: hidden;
    }
    .noise-meter-fill {
      height: 100%;
      border-radius: 999px;
      transition: width 0.85s ease, background-color 0.5s ease;
    }
    @media (max-width: 780px) {
      .app { flex-direction: column; }
      .sidebar { width: 100%; max-width: 100%; height: 42vh; }
      .map-wrap { height: 58vh; }
      .occupancy-bar {
        left: 10px;
        right: 10px;
        top: auto;
        bottom: 10px;
        min-width: 0;
        max-width: none;
      }
      .layer-panel { display: none; }
    }
  </style>
</head>
<body>
  <div class="app">
    <aside class="sidebar">
      <div class="sidebar-header">
        <h1>AAU Campusplan (Offline Mirror)</h1>
        <div class="subtitle" id="statsLine">Loading campus data...</div>
      </div>

      <div class="search-box">
        <div class="search-input-wrap">
          <input id="searchInput" class="search-input" type="text" placeholder="Search room, name, building, prof..." />
          <button id="clearBtn" class="btn-clear" title="Clear search">Clear</button>
        </div>
        <div class="filter-row">
          <select id="buildingFilter" class="filter-select">
            <option value="">All buildings</option>
          </select>
          <select id="typeFilter" class="filter-select">
            <option value="">All room types</option>
          </select>
        </div>
        <div class="filter-row">
          <select id="occupancyFilter" class="filter-select">
            <option value="">Occupancy: any</option>
            <option value="bookable">All bookable rooms</option>
            <option value="free">Available now</option>
            <option value="occupied">Occupied now</option>
          </select>
          <select id="noiseFilter" class="filter-select">
            <option value="">Noise: any dB</option>
            <option value="lt35">Quiet (&lt; 35 dB)</option>
            <option value="lt40">Quiet&ndash;Calm (&lt; 40 dB)</option>
            <option value="lt45">Calm (&lt; 45 dB)</option>
            <option value="lt50">Mild (&lt; 50 dB)</option>
            <option value="50_60">Moderate (50&ndash;60 dB)</option>
            <option value="ge60">Loud (&ge; 60 dB)</option>
          </select>
        </div>
      </div>

      <div class="campus-pills" id="campusPills"></div>

      <div class="sidebar-body">
        <div id="selectedCard"></div>
        <div class="section-title">
          <span id="resultsHeading">Rooms</span>
          <span id="resultsCount"></span>
        </div>
        <div id="resultsList"></div>
      </div>
    </aside>

    <main class="map-wrap">
      <div id="map"></div>
      <div class="occupancy-bar" id="occupancyBar">
        <div class="occ-row-top">
          <select id="colorModeSelect" class="occ-mode-select" aria-label="Map room coloring mode" title="Choose how rooms are colored on the map">
            <option value="noise">View: Noise (5 dB Hue)</option>
            <option value="occupancy">View: Occupancy</option>
            <option value="type">View: Room Type</option>
          </select>
          <select id="occDaySelect" class="occ-day-select" aria-label="Day of week">
            <option value="Monday">Monday</option>
            <option value="Tuesday">Tuesday</option>
            <option value="Wednesday">Wednesday</option>
            <option value="Thursday">Thursday</option>
            <option value="Friday">Friday</option>
            <option value="Saturday">Saturday</option>
            <option value="Sunday">Sunday</option>
          </select>
          <input id="occTimeInput" class="occ-time-input" type="time" step="60" aria-label="Time of day (HH:MM)" />
          <button id="occNowBtn" class="occ-now-btn is-live" type="button" title="Reset to current system day and time">
            <span class="live-dot"></span>
            <span id="occNowLabel">Live (Now)</span>
          </button>
        </div>
        <div class="occ-slider-row">
          <span class="occ-slider-label">00:00</span>
          <input id="occTimeSlider" class="occ-slider" type="range" min="0" max="1439" step="1" aria-label="Minute of day slider" />
          <span class="occ-slider-label">23:59</span>
        </div>
        <div class="occ-stats-row">
          <div class="occ-counts">
            <span id="chipOccupied" class="occ-chip occ-chip-busy" title="Click to filter occupied rooms">
              <span class="occ-dot" style="background:#ef4444"></span>
              <span id="occBusyCount">0</span> Occupied
            </span>
            <span id="chipFree" class="occ-chip occ-chip-free" title="Click to filter available rooms">
              <span class="occ-dot" style="background:#22c55e"></span>
              <span id="occFreeCount">0</span> Available
            </span>
            <span id="chipNoiseAvg" class="occ-chip occ-chip-noise" title="Click to toggle Noise (dB) heatmap on map">
              <span class="occ-dot" style="background:#3b82f6"></span>
              Floor Avg: <span id="occNoiseAvgVal">--</span> dB
            </span>
          </div>
          <span class="occ-floor-summary" id="occFloorSummary"></span>
        </div>
      </div>
      <div class="floor-control" id="floorControl">
        <div class="floor-control-title">Floor</div>
      </div>
      <div class="layer-panel">
        <h4>Layers & Basemap</h4>
        <label><input type="checkbox" id="chkOsm" /> Online OSM Basemap</label>
        <label id="lblLocalWms" style="display:none;"><input type="checkbox" id="chkLocalWms" /> Cached WMS Floor Tiles</label>
        <label><input type="checkbox" id="chkLiveWms" /> Live GeoServer WMS Overlay</label>
        <label><input type="checkbox" id="chkWalls" checked /> Architectural Walls</label>
        <label><input type="checkbox" id="chkBuildings" checked /> Building Markers</label>
        <label><input type="checkbox" id="chkPois" /> Points of Interest</label>
        <label><input type="checkbox" id="chkLabels" checked /> Room Labels (Zoom &ge; 19)</label>
        <div class="legend" id="mapLegend"></div>
      </div>
    </main>
  </div>

  <script src="assets/leaflet.js"></script>
  <script src="data/campus_data.js"></script>
  <script src="data/timetable_data.js"></script>
  <script>
    (function () {
      const DATA = window.AAU_MAP_DATA;
      if (!DATA) {
        document.getElementById('statsLine').textContent = 'Error: campus_data.js not loaded.';
        return;
      }

      const TIMETABLE_RAW = window.AAU_TIMETABLE_DATA || null;
      const JS_DAY_NAMES = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
      const timetableByDay = new Map();
      const bookableRoomCodes = new Set();

      function parseTimetableSlots(bookedByStr) {
        if (!bookedByStr) return [];
        const slots = [];
        const regex = /([^,;]+?)\s*\((\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\)/g;
        let m;
        while ((m = regex.exec(bookedByStr)) !== null) {
          const person = m[1].trim();
          const sh = Number(m[2]);
          const sm = Number(m[3]);
          const eh = Number(m[4]);
          const em = Number(m[5]);
          const startStr = String(sh).padStart(2, '0') + ':' + String(sm).padStart(2, '0');
          const endStr = String(eh).padStart(2, '0') + ':' + String(em).padStart(2, '0');
          slots.push({
            person,
            startMin: sh * 60 + sm,
            endMin: eh * 60 + em,
            startStr,
            endStr,
            raw: `${person} (${startStr}-${endStr})`
          });
        }
        slots.sort((a, b) => a.startMin - b.startMin);
        return slots;
      }

      if (TIMETABLE_RAW) {
        for (const [dayName, entries] of Object.entries(TIMETABLE_RAW)) {
          const dayMap = new Map();
          for (const entry of entries || []) {
            const code = (entry.room_id || '').trim();
            if (!code) continue;
            bookableRoomCodes.add(code);
            dayMap.set(code, {
              room_id: code,
              name: entry.name,
              booked_in_calendar: Boolean(entry.booked_in_calendar),
              booked_by: entry.booked_by || null,
              slots: entry.booked_in_calendar ? parseTimetableSlots(entry.booked_by) : []
            });
          }
          timetableByDay.set(dayName, dayMap);
        }
      }

      function getSystemDayAndMinutes() {
        const now = new Date();
        return {
          dayName: JS_DAY_NAMES[now.getDay()],
          minutes: now.getHours() * 60 + now.getMinutes()
        };
      }

      function formatMinutes(totalMins) {
        const clamped = Math.max(0, Math.min(1439, Math.floor(totalMins)));
        const h = Math.floor(clamped / 60);
        const m = clamped % 60;
        return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0');
      }

      function parseTimeInputToMinutes(val) {
        if (!val || !val.includes(':')) return null;
        const parts = val.split(':');
        const h = Number(parts[0]);
        const m = Number(parts[1]);
        if (Number.isNaN(h) || Number.isNaN(m) || h < 0 || h > 23 || m < 0 || m > 59) return null;
        return h * 60 + m;
      }

      const initSys = getSystemDayAndMinutes();
      let selectedDay = initSys.dayName;
      let selectedMinutes = initSys.minutes;
      let isLiveSystemTime = true;
      const hasTimetable = Boolean(TIMETABLE_RAW && bookableRoomCodes.size > 0);
      let colorMode = 'noise';

      const colorModeSelect = document.getElementById('colorModeSelect');
      const occDaySelect = document.getElementById('occDaySelect');
      const occTimeInput = document.getElementById('occTimeInput');
      const occTimeSlider = document.getElementById('occTimeSlider');
      const occNowBtn = document.getElementById('occNowBtn');
      const occNowLabel = document.getElementById('occNowLabel');
      const occFilterSelect = document.getElementById('occupancyFilter');
      const noiseFilterSelect = document.getElementById('noiseFilter');
      const chipOccupied = document.getElementById('chipOccupied');
      const chipFree = document.getElementById('chipFree');
      const chipNoiseAvg = document.getElementById('chipNoiseAvg');
      const occNoiseAvgVal = document.getElementById('occNoiseAvgVal');

      if (!hasTimetable) {
        chipOccupied.style.display = 'none';
        chipFree.style.display = 'none';
      }
      colorModeSelect.value = colorMode;
      occDaySelect.value = selectedDay;
      occTimeInput.value = formatMinutes(selectedMinutes);
      occTimeSlider.value = String(selectedMinutes);

      function getCodeOccupancy(code, dayName = selectedDay, mins = selectedMinutes) {
        const clean = (code || '').trim();
        if (!clean || !bookableRoomCodes.has(clean)) {
          return { isBookable: false, isOccupied: false, activeSlot: null, nextSlot: null, slots: [], entry: null };
        }
        const dayMap = timetableByDay.get(dayName);
        const entry = dayMap ? dayMap.get(clean) : null;
        const slots = entry ? entry.slots : [];
        const activeSlot = slots.find(s => mins >= s.startMin && mins < s.endMin) || null;
        const nextSlot = !activeSlot ? (slots.find(s => s.startMin > mins) || null) : null;
        return {
          isBookable: true,
          isOccupied: Boolean(activeSlot),
          activeSlot,
          nextSlot,
          slots,
          entry
        };
      }

      function getRoomOccupancy(room) {
        return getCodeOccupancy(room ? room.room_code : '');
      }

      function getDisplayRoomName(r) {
        const occ = getRoomOccupancy(r);
        if (occ.entry && occ.entry.name && (!r.name || r.name === r.room_code)) {
          return occ.entry.name;
        }
        return r.name || r.room_code || ('Space #' + r.id);
      }

      // --- Per-room non-drastic acoustic noise simulation (dBA) ---
      const noiseStateByKey = new Map();

      function getNoiseKey(room) {
        const code = (room.room_code || '').trim();
        return code ? ('code:' + code) : ('id:' + room.id);
      }

      function hashNoiseTrait(key) {
        let h = 2166136261;
        for (let i = 0; i < key.length; i++) {
          h ^= key.charCodeAt(i);
          h = Math.imul(h, 16777619);
        }
        // Deterministic room acoustic offset in [-1.8, +1.8] dB
        return (((h >>> 0) % 361) - 180) / 100.0;
      }

      function computeTargetNoiseProfile(room) {
        const key = getNoiseKey(room);
        const trait = hashNoiseTrait(key);
        const isWeekend = selectedDay === 'Saturday' || selectedDay === 'Sunday';
        const isDaytime = (!isWeekend && selectedMinutes >= 465 && selectedMinutes < 1110) ||
          (selectedDay === 'Saturday' && selectedMinutes >= 510 && selectedMinutes < 1020);
        const isEvening = !isWeekend && selectedMinutes >= 1110 && selectedMinutes < 1290;
        const isLunchPeak = !isWeekend && selectedMinutes >= 690 && selectedMinutes < 840;
        const minInHour = selectedMinutes % 60;
        const isChangeover = isDaytime && (minInHour >= 55 || minInHour <= 5 || (minInHour >= 25 && minInHour <= 35));

        const disp = getDisplayRoomName(room).toLowerCase();
        const occ = getRoomOccupancy(room);

        // 1. Technical / HVAC / server rooms: steady 24/7 mechanical hum
        if (
          disp.includes('lüftung') || disp.includes('technik') || disp.includes('serverraum') ||
          disp.includes('traforaum') || disp.includes('kühl') || disp.includes('heizung') ||
          disp.includes('triebwerk') || disp.includes('umformer') || disp.includes('kaltwasser') ||
          disp.includes('usv') || disp.includes('uvs') || disp.includes('verteiler')
        ) {
          return { baseDb: 53.5 + trait, maxSwing: 1.3 };
        }

        // 2. Cafeteria / Mensa / Buffet
        if (disp.includes('mensa') || disp.includes('buffet') || disp.includes('selbstbedienung')) {
          if (isLunchPeak) return { baseDb: 62.5 + trait, maxSwing: 2.8 };
          if (isDaytime) return { baseDb: 50.5 + trait, maxSwing: 2.4 };
          return { baseDb: 32.0 + trait, maxSwing: 1.2 };
        }

        // 3. Bookable rooms when currently occupied
        if (occ.isBookable && occ.isOccupied) {
          if (disp.includes('turnhalle') || disp.includes('gymnastik') || disp.includes('krafttraining') || disp.includes('drohnenhalle')) {
            return { baseDb: 65.5 + trait, maxSwing: 2.9 };
          }
          if (disp.startsWith('hörsaal') || disp.startsWith('hs ') || disp.includes('omansaal') || disp.includes('veranstaltungssaal') || disp.includes('atrium') || disp.includes('vorführraum')) {
            const capBump = Math.min(3.0, (room.capacity || 60) / 180.0);
            return { baseDb: 56.8 + capBump + trait, maxSwing: 2.4 };
          }
          if (disp.includes('labor') || disp.includes('werkst') || disp.includes('computerraum') || disp.includes('lab') || disp.includes('diagnostik') || disp.includes('schnitt') || disp.includes('studio')) {
            return { baseDb: 53.2 + trait, maxSwing: 2.2 };
          }
          return { baseDb: 51.2 + trait, maxSwing: 2.3 };
        }

        // 4. Bookable rooms when currently unoccupied / open access
        if (occ.isBookable) {
          if (disp.includes('lesesaal') || disp.includes('leseraum') || disp.includes('bibliothek') || disp.includes('karl-popper') || disp.includes('katalograum') || disp.includes('mediathek') || disp.includes('reflektorium')) {
            return isDaytime
              ? { baseDb: 34.2 + trait, maxSwing: 1.5 }
              : { baseDb: 30.2 + trait, maxSwing: 0.9 };
          }
          if (disp.includes('aufenthaltsraum') || disp.includes('wohnzimmer') || disp.includes('familienzimmer') || disp.includes('aula') || disp.includes('foyer') || disp.includes('studierendenarbeitsraum') || disp.includes('gruppenarbeitsraum') || disp.includes('self access')) {
            if (isDaytime) return { baseDb: 45.2 + (isLunchPeak ? 2.8 : 0) + trait, maxSwing: 2.4 };
            if (isEvening) return { baseDb: 37.5 + trait, maxSwing: 1.7 };
            return { baseDb: 31.2 + trait, maxSwing: 1.0 };
          }
          if (occ.nextSlot && (occ.nextSlot.startMin - selectedMinutes) > 0 && (occ.nextSlot.startMin - selectedMinutes) <= 10) {
            return { baseDb: 41.5 + trait, maxSwing: 2.0 };
          }
          return isDaytime
            ? { baseDb: 32.8 + trait, maxSwing: 1.3 }
            : { baseDb: 29.8 + trait, maxSwing: 0.9 };
        }

        // 5. Non-bookable campus spaces (hallways, offices, stairs, restrooms)
        const rType = room.type_name || '';
        if (rType === 'Hallway' || rType === 'Stairway' || rType === 'Elevator Cab') {
          if (isDaytime) return { baseDb: 43.8 + (isChangeover ? 3.2 : 0) + trait, maxSwing: 2.2 };
          if (isEvening) return { baseDb: 36.2 + trait, maxSwing: 1.5 };
          return { baseDb: 30.8 + trait, maxSwing: 0.9 };
        }
        if (rType === 'Office') {
          if (!isWeekend && selectedMinutes >= 480 && selectedMinutes < 1050) {
            const officeBase = disp.includes('küche') ? 44.0 : disp.includes('großraumbüro') ? 43.2 : 39.2;
            return { baseDb: officeBase + trait, maxSwing: 1.7 };
          }
          if (isEvening) return { baseDb: 33.8 + trait, maxSwing: 1.2 };
          return { baseDb: 30.4 + trait, maxSwing: 0.9 };
        }
        return isDaytime
          ? { baseDb: 33.8 + trait, maxSwing: 1.4 }
          : { baseDb: 29.8 + trait, maxSwing: 0.9 };
      }

      // Stepped 5 dB hue palette from Quiet (<30 dB, cool blue/teal/green) to Loud (>=65 dB, orange/red)
      const NOISE_5DB_BANDS = [
        { min: -Infinity, max: 30, hue: 200, s: 78, l: 54, range: '<30 dB',     label: 'Very Quiet' },
        { min: 30,        max: 35, hue: 175, s: 72, l: 44, range: '30–35 dB',   label: 'Quiet' },
        { min: 35,        max: 40, hue: 150, s: 68, l: 45, range: '35–40 dB',   label: 'Quiet–Calm' },
        { min: 40,        max: 45, hue: 125, s: 62, l: 46, range: '40–45 dB',   label: 'Calm' },
        { min: 45,        max: 50, hue: 95,  s: 64, l: 46, range: '45–50 dB',   label: 'Mild' },
        { min: 50,        max: 55, hue: 56,  s: 88, l: 48, range: '50–55 dB',   label: 'Moderate' },
        { min: 55,        max: 60, hue: 36,  s: 90, l: 50, range: '55–60 dB',   label: 'Elevated' },
        { min: 60,        max: 65, hue: 18,  s: 88, l: 52, range: '60–65 dB',   label: 'Loud' },
        { min: 65,        max: 70, hue: 0,   s: 84, l: 52, range: '65–70 dB',   label: 'Very Loud' },
        { min: 70,        max: Infinity, hue: 338, s: 82, l: 46, range: '≥70 dB', label: 'Very Loud+' }
      ];

      function buildBandStyle(b) {
        return {
          key: b.range,
          range: b.range,
          label: b.label,
          hue: b.hue,
          fill: `hsl(${b.hue}, ${b.s}%, ${b.l}%)`,
          selFill: `hsl(${b.hue}, ${Math.min(95, b.s + 6)}%, ${Math.min(72, b.l + 13)}%)`,
          border: `hsl(${b.hue}, ${b.s}%, ${Math.max(22, b.l - 18)}%)`,
          badgeBg: `hsl(${b.hue}, 82%, 91%)`,
          badgeFg: `hsl(${b.hue}, 82%, 22%)`,
          barColor: `hsl(${b.hue}, ${b.s}%, ${Math.max(36, b.l - 3)}%)`
        };
      }

      function getNoiseCategory(db) {
        let idx;
        if (db < 30.0) idx = 0;
        else if (db >= 70.0) idx = NOISE_5DB_BANDS.length - 1;
        else idx = Math.floor((db - 25.0) / 5.0);
        return buildBandStyle(NOISE_5DB_BANDS[idx]);
      }

      function getRoomNoiseDb(room) {
        const key = getNoiseKey(room);
        const prof = computeTargetNoiseProfile(room);
        let st = noiseStateByKey.get(key);
        if (!st) {
          const initJitter = (Math.random() - Math.random()) * 0.65 * prof.maxSwing;
          st = { db: Math.max(27.5, Math.min(76.0, prof.baseDb + initJitter)), baseDb: prof.baseDb, maxSwing: prof.maxSwing };
          noiseStateByKey.set(key, st);
        }
        return st.db;
      }

      function reanchorAllNoiseToCurrentTime() {
        const seen = new Set();
        for (const r of DATA.rooms) {
          const key = getNoiseKey(r);
          if (seen.has(key)) continue;
          seen.add(key);
          const prof = computeTargetNoiseProfile(r);
          const prev = noiseStateByKey.get(key);
          if (!prev) {
            const initJitter = (Math.random() - Math.random()) * 0.65 * prof.maxSwing;
            noiseStateByKey.set(key, { db: Math.max(27.5, Math.min(76.0, prof.baseDb + initJitter)), baseDb: prof.baseDb, maxSwing: prof.maxSwing });
          } else {
            const prevOffset = prev.db - prev.baseDb;
            const clampedOffset = Math.max(-prof.maxSwing, Math.min(prof.maxSwing, prevOffset));
            prev.baseDb = prof.baseDb;
            prev.maxSwing = prof.maxSwing;
            prev.db = Math.max(27.5, Math.min(76.0, prof.baseDb + clampedOffset));
          }
        }
      }

      function stepNonDrasticNoiseFluctuations() {
        const seen = new Set();
        for (const r of DATA.rooms) {
          const key = getNoiseKey(r);
          if (seen.has(key)) continue;
          seen.add(key);
          const prof = computeTargetNoiseProfile(r);
          let st = noiseStateByKey.get(key);
          if (!st) {
            st = { db: prof.baseDb, baseDb: prof.baseDb, maxSwing: prof.maxSwing };
            noiseStateByKey.set(key, st);
          }
          st.baseDb = prof.baseDb;
          st.maxSwing = prof.maxSwing;
          // Damped Ornstein-Uhlenbeck step: gentle centered drift (typically +/- 0.1 to 0.9 dB), strictly bounded
          const meanPull = 0.28 * (prof.baseDb - st.db);
          const gentleStep = (Math.random() - Math.random()) * (0.45 * prof.maxSwing);
          const rawNext = st.db + meanPull + gentleStep;
          const minAllowed = Math.max(27.5, prof.baseDb - prof.maxSwing);
          const maxAllowed = Math.min(76.0, prof.baseDb + prof.maxSwing);
          st.db = Math.max(minAllowed, Math.min(maxAllowed, rawNext));
        }
      }

      reanchorAllNoiseToCurrentTime();

      function getRoomPolygonStyle(room, isSelected) {
        if (colorMode === 'type') {
          return {
            color: isSelected ? '#d97706' : '#5c5c5c',
            weight: isSelected ? 2.5 : 0.7,
            fillColor: isSelected ? '#fde68a' : room.fill_color,
            fillOpacity: isSelected ? 0.92 : 0.84
          };
        }
        if (colorMode === 'noise') {
          const db = getRoomNoiseDb(room);
          const cat = getNoiseCategory(db);
          const isHall = room.type_name === 'Hallway';
          return {
            color: isSelected ? '#111827' : cat.border,
            weight: isSelected ? 3.0 : 0.9,
            fillColor: isSelected ? cat.selFill : cat.fill,
            fillOpacity: isSelected ? 0.95 : (isHall ? 0.55 : 0.82)
          };
        }
        const occ = getRoomOccupancy(room);
        if (occ.isBookable) {
          if (occ.isOccupied) {
            return {
              color: isSelected ? '#f59e0b' : '#991b1b',
              weight: isSelected ? 3.0 : 1.1,
              fillColor: isSelected ? '#f87171' : '#ef4444',
              fillOpacity: isSelected ? 0.95 : 0.85
            };
          }
          return {
            color: isSelected ? '#f59e0b' : '#15803d',
            weight: isSelected ? 3.0 : 1.1,
            fillColor: isSelected ? '#4ade80' : '#22c55e',
            fillOpacity: isSelected ? 0.95 : 0.82
          };
        }
        const neutralFill = room.type_name === 'Hallway' ? '#ffffff' : '#e2e8f0';
        return {
          color: isSelected ? '#d97706' : '#94a3b8',
          weight: isSelected ? 2.5 : 0.6,
          fillColor: isSelected ? '#fde68a' : neutralFill,
          fillOpacity: isSelected ? 0.92 : 0.55
        };
      }

      function updateLegend() {
        const leg = document.getElementById('mapLegend');
        if (colorMode === 'occupancy') {
          leg.innerHTML =
            '<div class="legend-item"><span class="swatch" style="background:#ef4444;border-color:#991b1b"></span>Occupied</div>' +
            '<div class="legend-item"><span class="swatch" style="background:#22c55e;border-color:#15803d"></span>Available</div>' +
            '<div class="legend-item"><span class="swatch" style="background:#e2e8f0;border-color:#94a3b8"></span>Non-bookable</div>' +
            '<div class="legend-item"><span class="swatch" style="background:#ffffff;border-color:#94a3b8"></span>Hallway</div>';
        } else if (colorMode === 'noise') {
          leg.innerHTML = NOISE_5DB_BANDS.slice(0, 9).map(b => {
            const st = buildBandStyle(b);
            return `<div class="legend-item"><span class="swatch" style="background:${st.fill};border-color:${st.border}"></span>${escapeHtml(b.range)}</div>`;
          }).join('');
        } else {
          leg.innerHTML =
            '<div class="legend-item"><span class="swatch" style="background:#04799c"></span>Lecture / Admin</div>' +
            '<div class="legend-item"><span class="swatch" style="background:#92aeb7"></span>Office / Lab</div>' +
            '<div class="legend-item"><span class="swatch" style="background:#ffffff"></span>Hallway</div>' +
            '<div class="legend-item"><span class="swatch" style="background:#fce5cd"></span>Stairs / Lift</div>' +
            '<div class="legend-item"><span class="swatch" style="background:#cfe2f3"></span>Restroom</div>' +
            '<div class="legend-item"><span class="swatch" style="background:#dcdcdc"></span>Other</div>';
        }
      }

      const canvasRenderer = L.canvas({ padding: 0.5 });
      const map = L.map('map', {
        center: [46.6161, 14.2651],
        zoom: 17,
        maxZoom: 22,
        minZoom: 13,
        preferCanvas: true
      });

      const osmLayer = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
        maxZoom: 22,
        maxNativeZoom: 19,
        attribution: '&copy; OpenStreetMap contributors'
      });

      const campusLayer = L.layerGroup().addTo(map);
      const footprintLayer = L.layerGroup().addTo(map);
      const roomLayer = L.layerGroup().addTo(map);
      const wallLayer = L.layerGroup().addTo(map);
      const labelLayer = L.layerGroup().addTo(map);
      const buildingLayer = L.layerGroup().addTo(map);
      const poiLayer = L.layerGroup();

      let currentFloor = DATA.floors.includes(1) ? 1 : DATA.floors[0];
      let selectedRoomId = null;
      let roomPolyById = new Map();
      let liveWmsLayer = null;
      let localWmsLayer = null;

      document.getElementById('statsLine').textContent =
        `${DATA.rooms.length} spaces · ${DATA.buildings.length} buildings · ${DATA.campuses.length} campuses`;

      if (DATA.hasLocalWmsTiles) {
        document.getElementById('lblLocalWms').style.display = 'flex';
      }

      // Render campus boundary outlines
      for (const c of DATA.campuses) {
        if (!c.rings || !c.rings.length) continue;
        L.polygon(c.rings, {
          renderer: canvasRenderer,
          color: '#64748b',
          weight: 1.5,
          dashArray: '5,4',
          fillColor: '#e2e8f0',
          fillOpacity: 0.25,
          interactive: false
        }).addTo(campusLayer);
      }

      // Render building markers
      for (const b of DATA.buildings) {
        if (b.lat == null || b.lon == null) continue;
        const marker = L.marker([b.lat, b.lon], {
          icon: L.divIcon({
            className: 'building-label',
            html: `<span class="building-label-inner">${escapeHtml(b.building_name)}</span>`,
            iconSize: [0, 0],
            iconAnchor: [0, 0]
          })
        });
        marker.bindPopup(
          `<b>${escapeHtml(b.display_name || b.building_name)}</b><br/>` +
          `Campus: ${escapeHtml(b.campus_name || 'N/A')}<br/>` +
          `Address: ${escapeHtml([b.street, b.postal_code, b.city].filter(Boolean).join(', ') || 'N/A')}<br/>` +
          `Floors: ${escapeHtml((b.floors || []).join(', ') || 'N/A')}`
        );
        marker.addTo(buildingLayer);
      }

      // Populate campus quick-jump pills
      const campusPillsEl = document.getElementById('campusPills');
      for (const c of DATA.campuses) {
        const btn = document.createElement('button');
        btn.className = 'pill';
        btn.textContent = c.name;
        btn.onclick = () => {
          if (c.lat != null && c.lon != null) {
            map.setView([c.lat, c.lon], 17);
          }
        };
        campusPillsEl.appendChild(btn);
      }

      // Populate building and type filters
      const bSelect = document.getElementById('buildingFilter');
      const uniqueBuildings = [...new Set(DATA.rooms.map(r => r.building_name).filter(Boolean))].sort();
      for (const b of uniqueBuildings) {
        const opt = document.createElement('option');
        opt.value = b;
        opt.textContent = b;
        bSelect.appendChild(opt);
      }

      const tSelect = document.getElementById('typeFilter');
      const uniqueTypes = [...new Set(DATA.rooms.map(r => r.type_name).filter(Boolean))].sort();
      for (const t of uniqueTypes) {
        const opt = document.createElement('option');
        opt.value = t;
        opt.textContent = t;
        tSelect.appendChild(opt);
      }

      // Floor switcher buttons (highest floor at top)
      const floorCtrl = document.getElementById('floorControl');
      const sortedFloorsDesc = [...DATA.floors].sort((a, b) => b - a);
      const floorCounts = {};
      for (const r of DATA.rooms) {
        floorCounts[r.floor_num] = (floorCounts[r.floor_num] || 0) + 1;
      }
      for (const fl of sortedFloorsDesc) {
        const btn = document.createElement('button');
        btn.className = 'floor-btn' + (fl === currentFloor ? ' active' : '');
        btn.dataset.floor = String(fl);
        btn.innerHTML = `<span>${escapeHtml(DATA.floorLabels[fl] || ('Floor ' + fl))}</span>` +
          `<span class="floor-count">${floorCounts[fl] || 0}</span>`;
        btn.onclick = () => switchFloor(fl);
        floorCtrl.appendChild(btn);
      }

      function escapeHtml(str) {
        if (str == null) return '';
        return String(str)
          .replace(/&/g, '&amp;')
          .replace(/</g, '&lt;')
          .replace(/>/g, '&gt;')
          .replace(/"/g, '&quot;');
      }

      function renderFloor(fl) {
        footprintLayer.clearLayers();
        roomLayer.clearLayers();
        wallLayer.clearLayers();
        labelLayer.clearLayers();
        poiLayer.clearLayers();
        roomPolyById.clear();

        const arch = DATA.floorArch[String(fl)] || { footprints: [], cartolines: [] };

        for (const rings of arch.footprints) {
          L.polygon(rings, {
            renderer: canvasRenderer,
            color: '#555555',
            weight: 1,
            fillColor: '#555555',
            fillOpacity: 0.14,
            interactive: false
          }).addTo(footprintLayer);
        }

        const floorRooms = DATA.rooms.filter(r => r.floor_num === fl);
        for (const room of floorRooms) {
          if (!room.rings || !room.rings.length) continue;
          const isSel = room.id === selectedRoomId;
          const style = getRoomPolygonStyle(room, isSel);
          const poly = L.polygon(room.rings, Object.assign({ renderer: canvasRenderer }, style));
          poly.on('click', () => selectRoom(room, false));
          poly.bindPopup(() => buildPopupHtml(room), { maxWidth: 340 });
          poly.addTo(roomLayer);
          roomPolyById.set(room.id, { poly, room });
        }

        if (arch.cartolines && arch.cartolines.length) {
          L.polyline(arch.cartolines, {
            renderer: canvasRenderer,
            color: '#797979',
            weight: 0.9,
            opacity: 0.85,
            interactive: false
          }).addTo(wallLayer);
        }

        // POIs for this floor
        for (const p of DATA.pois) {
          if (p.floor_num !== fl || p.lat == null || p.lon == null) continue;
          const m = L.circleMarker([p.lat, p.lon], {
            renderer: canvasRenderer,
            radius: 4.5,
            color: '#fff',
            weight: 1.5,
            fillColor: '#dc2626',
            fillOpacity: 0.95
          });
          m.bindPopup(`<b>${escapeHtml(p.name || 'POI')}</b><br/>Floor: ${escapeHtml(fl)}<br/>${escapeHtml(p.description || '')}`);
          m.addTo(poiLayer);
        }

        updateWmsOverlays(fl);
        refreshLabels();
        updateOccupancyStats();
      }

      function updateWmsOverlays(fl) {
        if (liveWmsLayer) {
          map.removeLayer(liveWmsLayer);
          liveWmsLayer = null;
        }
        if (localWmsLayer) {
          map.removeLayer(localWmsLayer);
          localWmsLayer = null;
        }
        if (document.getElementById('chkLiveWms').checked) {
          liveWmsLayer = L.tileLayer.wms(DATA.wmsUrl, {
            layers: `indrz:floor_${fl}_0`,
            format: 'image/png',
            transparent: true,
            maxZoom: 22
          }).addTo(map);
        }
        if (DATA.hasLocalWmsTiles && document.getElementById('chkLocalWms').checked) {
          localWmsLayer = L.tileLayer(`tiles/wms/${fl}/{z}/{x}/{y}.png`, {
            minZoom: 17,
            maxZoom: 22,
            maxNativeZoom: 19
          }).addTo(map);
        }
      }

      function refreshLabels() {
        labelLayer.clearLayers();
        if (!document.getElementById('chkLabels').checked) return;
        const zoom = map.getZoom();
        if (zoom < 19) return;
        const bounds = map.getBounds();

        // Prioritize larger & bookable rooms first so tiny closets don't crowd out main room numbers
        const entries = Array.from(roomPolyById.values()).sort((a, b) => {
          const oa = getRoomOccupancy(a.room).isBookable ? 1 : 0;
          const ob = getRoomOccupancy(b.room).isBookable ? 1 : 0;
          if (oa !== ob) return ob - oa;
          return (b.room.area_m2 || 0) - (a.room.area_m2 || 0);
        });

        const seenFloorCodes = new Set();
        const placedBoxes = [];

        for (const entry of entries) {
          const r = entry.room;
          if (r.lat == null || r.lon == null) continue;
          if (!bounds.contains([r.lat, r.lon])) continue;
          // Hide tiny <2.5 m^2 shafts/closets until zoomed in very close
          if (zoom < 21 && (r.area_m2 != null && r.area_m2 < 2.5)) continue;

          const baseLabel = (r.room_code || r.short_name || r.name || '').trim();
          if (!baseLabel) continue;

          const codeKey = r.room_code ? r.room_code.trim() : null;
          if (codeKey) {
            if (seenFloorCodes.has(codeKey)) continue;
            seenFloorCodes.add(codeKey);
          }

          const showDb = zoom >= 20 || (colorMode === 'noise' && (r.area_m2 || 0) >= 35);
          const nKey = getNoiseKey(r);
          const fullText = showDb ? `${baseLabel} · ${Math.round(getRoomNoiseDb(r))} dB` : baseLabel;

          // Prevent overlapping text soup at intermediate zooms (19-20)
          if (zoom < 21) {
            const pt = map.latLngToContainerPoint([r.lat, r.lon]);
            const halfW = (fullText.length * 3.1) + 3;
            const halfH = 6.5;
            const box = { x0: pt.x - halfW, x1: pt.x + halfW, y0: pt.y - halfH, y1: pt.y + halfH };
            let collides = false;
            for (const b of placedBoxes) {
              if (box.x0 < b.x1 && box.x1 > b.x0 && box.y0 < b.y1 && box.y1 > b.y0) {
                collides = true;
                break;
              }
            }
            if (collides) continue;
            placedBoxes.push(box);
          }

          L.marker([r.lat, r.lon], {
            interactive: false,
            icon: L.divIcon({
              className: 'room-label',
              html: `<span class="room-label-inner" data-label-nkey="${escapeHtml(nKey)}" data-label-base="${escapeHtml(baseLabel)}" data-label-showdb="${showDb ? '1' : '0'}">${escapeHtml(fullText)}</span>`,
              iconSize: [0, 0],
              iconAnchor: [0, 0]
            })
          }).addTo(labelLayer);
        }
      }

      function buildNoiseMeterHtml(r) {
        const nKey = getNoiseKey(r);
        const db = getRoomNoiseDb(r);
        const cat = getNoiseCategory(db);
        const pct = Math.max(4, Math.min(100, ((db - 25.0) / 50.0) * 100.0));
        return (
          `<div class="noise-meter-box" data-noise-box="${escapeHtml(nKey)}">` +
          `<div class="noise-meter-top">` +
          `<span><b>Simulated Noise:</b> <span data-noise-box-val="${escapeHtml(nKey)}">${db.toFixed(1)}</span> dB</span>` +
          `<span class="noise-pill" data-noise-box-cat="${escapeHtml(nKey)}" style="background:${cat.badgeBg};color:${cat.badgeFg};">${escapeHtml(cat.label)}</span>` +
          `</div>` +
          `<div class="noise-meter-track">` +
          `<div class="noise-meter-fill" data-noise-box-bar="${escapeHtml(nKey)}" style="width:${pct.toFixed(1)}%;background:${cat.barColor};"></div>` +
          `</div>` +
          `</div>`
        );
      }

      function buildOccupancyHtmlBlock(r) {
        const occ = getRoomOccupancy(r);
        if (!occ.isBookable) return '';
        const timeStr = formatMinutes(selectedMinutes);
        let bannerHtml = '';
        if (occ.isOccupied && occ.activeSlot) {
          bannerHtml =
            `<div class="occ-banner busy">` +
            `<b>Occupied (${escapeHtml(selectedDay)} ${escapeHtml(timeStr)})</b><br/>` +
            `Booked by: ${escapeHtml(occ.activeSlot.person)} (${escapeHtml(occ.activeSlot.startStr)}&ndash;${escapeHtml(occ.activeSlot.endStr)})` +
            `</div>`;
        } else {
          const nextInfo = occ.nextSlot
            ? `<br/>Next today: ${escapeHtml(occ.nextSlot.person)} (${escapeHtml(occ.nextSlot.startStr)}&ndash;${escapeHtml(occ.nextSlot.endStr)})`
            : `<br/>No further bookings on ${escapeHtml(selectedDay)}`;
          bannerHtml =
            `<div class="occ-banner free">` +
            `<b>Available (${escapeHtml(selectedDay)} ${escapeHtml(timeStr)})</b>` +
            nextInfo +
            `</div>`;
        }

        let schedHtml = '';
        if (occ.slots.length > 0) {
          const items = occ.slots.map(s => {
            const isAct = occ.activeSlot && s.startMin === occ.activeSlot.startMin && s.endMin === occ.activeSlot.endMin;
            return `<li class="${isAct ? 'active-slot' : ''}">${escapeHtml(s.startStr)}&ndash;${escapeHtml(s.endStr)}: ${escapeHtml(s.person)}</li>`;
          }).join('');
          schedHtml = `<div style="margin-top:5px;"><b>${escapeHtml(selectedDay)} Timetable:</b><ul class="occ-schedule-list">${items}</ul></div>`;
        } else {
          schedHtml = `<div style="margin-top:4px;color:#5a6b7a;font-size:11px;"><b>${escapeHtml(selectedDay)} Timetable:</b> Open / unbooked all day</div>`;
        }
        return bannerHtml + schedHtml;
      }

      function buildPopupHtml(r) {
        const title = getDisplayRoomName(r);
        return (
          `<div style="font-size:12px;line-height:1.45;">` +
          `<div style="font-weight:700;font-size:13px;margin-bottom:4px;">${escapeHtml(title)}</div>` +
          buildNoiseMeterHtml(r) +
          buildOccupancyHtmlBlock(r) +
          `<div style="margin-top:5px;"><b>Code:</b> ${escapeHtml(r.room_code || '—')}</div>` +
          `<div><b>Building:</b> ${escapeHtml(r.building_name || '—')} (${escapeHtml(r.campus_name || '—')})</div>` +
          `<div><b>Part / Wing:</b> ${escapeHtml(r.building_part_code || '—')}</div>` +
          `<div><b>Floor:</b> ${escapeHtml(r.floor_name || r.floor_num)}</div>` +
          `<div><b>Type:</b> ${escapeHtml(r.type_name || 'Unknown')}</div>` +
          (r.capacity != null ? `<div><b>Capacity:</b> ${escapeHtml(r.capacity)}</div>` : '') +
          (r.area_m2 != null ? `<div><b>Area:</b> ~${escapeHtml(r.area_m2)} m&sup2;</div>` : '') +
          (r.room_description ? `<div><b>Description:</b> ${escapeHtml(r.room_description)}</div>` : '') +
          `</div>`
        );
      }

      function showDetailCard(r) {
        const el = document.getElementById('selectedCard');
        if (!r) {
          el.innerHTML = '';
          return;
        }
        el.innerHTML = `
          <div class="detail-card">
            <h3>${escapeHtml(getDisplayRoomName(r))}</h3>
            ${buildNoiseMeterHtml(r)}
            ${buildOccupancyHtmlBlock(r)}
            <div class="detail-grid" style="margin-top:8px;">
              <div class="detail-key">Room Code</div><div class="detail-val">${escapeHtml(r.room_code || '—')}</div>
              <div class="detail-key">External ID</div><div class="detail-val">${escapeHtml(r.room_external_id || '—')}</div>
              <div class="detail-key">Campus</div><div class="detail-val">${escapeHtml(r.campus_name || '—')}</div>
              <div class="detail-key">Building</div><div class="detail-val">${escapeHtml(r.building_name || '—')}</div>
              <div class="detail-key">Part / Wing</div><div class="detail-val">${escapeHtml(r.building_part_code || '—')} (raw: ${escapeHtml(r.raw_wing || '—')})</div>
              <div class="detail-key">Floor</div><div class="detail-val">${escapeHtml(r.floor_name || '')} (num ${escapeHtml(r.floor_num)})</div>
              <div class="detail-key">Type</div><div class="detail-val">${escapeHtml(r.type_name || 'Unknown')}</div>
              <div class="detail-key">Capacity</div><div class="detail-val">${r.capacity != null ? escapeHtml(r.capacity) : '—'}</div>
              <div class="detail-key">Area (approx)</div><div class="detail-val">${r.area_m2 != null ? escapeHtml(r.area_m2) + ' m&sup2;' : '—'}</div>
              <div class="detail-key">WGS84</div><div class="detail-val">${r.lat != null ? r.lat.toFixed(6) + ', ' + r.lon.toFixed(6) : '—'}</div>
              <div class="detail-key">Description</div><div class="detail-val">${escapeHtml(r.room_description || '—')}</div>
            </div>
          </div>`;
      }

      function updateFloorNoiseAverage() {
        let sum = 0;
        let count = 0;
        const seenKeys = new Set();
        for (const [, entry] of roomPolyById) {
          const nKey = getNoiseKey(entry.room);
          if (seenKeys.has(nKey)) continue;
          seenKeys.add(nKey);
          sum += getRoomNoiseDb(entry.room);
          count++;
        }
        if (count > 0) {
          const avg = sum / count;
          const avgCat = getNoiseCategory(avg);
          occNoiseAvgVal.textContent = avg.toFixed(1);
          const dotEl = chipNoiseAvg.querySelector('.occ-dot');
          if (dotEl) dotEl.style.background = avgCat.fill;
        } else {
          occNoiseAvgVal.textContent = '--';
        }
        chipNoiseAvg.classList.toggle('active-filter', colorMode === 'noise');
      }

      function updateLiveNoiseDomInPlace() {
        updateFloorNoiseAverage();

        if (colorMode === 'noise') {
          for (const [rid, entry] of roomPolyById) {
            entry.poly.setStyle(getRoomPolygonStyle(entry.room, rid === selectedRoomId));
          }
        }

        // Update sidebar noise pills in place without rebuilding DOM
        for (const pill of document.querySelectorAll('[data-noise-pill]')) {
          const nKey = pill.getAttribute('data-noise-pill');
          const st = noiseStateByKey.get(nKey);
          if (!st) continue;
          const cat = getNoiseCategory(st.db);
          pill.style.backgroundColor = cat.badgeBg;
          pill.style.color = cat.badgeFg;
          pill.textContent = `${st.db.toFixed(1)} dB · ${cat.label}`;
        }

        // Update detail card & open popup noise meters in place
        for (const box of document.querySelectorAll('[data-noise-box]')) {
          const nKey = box.getAttribute('data-noise-box');
          const st = noiseStateByKey.get(nKey);
          if (!st) continue;
          const cat = getNoiseCategory(st.db);
          const pct = Math.max(4, Math.min(100, ((st.db - 25.0) / 50.0) * 100.0));
          const valEl = box.querySelector('[data-noise-box-val]');
          const catEl = box.querySelector('[data-noise-box-cat]');
          const barEl = box.querySelector('[data-noise-box-bar]');
          if (valEl) valEl.textContent = st.db.toFixed(1);
          if (catEl) {
            catEl.textContent = cat.label;
            catEl.style.backgroundColor = cat.badgeBg;
            catEl.style.color = cat.badgeFg;
          }
          if (barEl) {
            barEl.style.width = pct.toFixed(1) + '%';
            barEl.style.backgroundColor = cat.barColor;
          }
        }

        // Update zoomed-in map labels that display dB
        for (const lbl of document.querySelectorAll('[data-label-nkey]')) {
          if (lbl.getAttribute('data-label-showdb') !== '1') continue;
          const nKey = lbl.getAttribute('data-label-nkey');
          const base = lbl.getAttribute('data-label-base') || '';
          const st = noiseStateByKey.get(nKey);
          if (st && base) {
            lbl.textContent = `${base} · ${Math.round(st.db)} dB`;
          }
        }
      }

      function updateOccupancyStats() {
        updateFloorNoiseAverage();
        if (!hasTimetable) return;
        let totalBusy = 0;
        let totalFree = 0;
        for (const code of bookableRoomCodes) {
          const occ = getCodeOccupancy(code);
          if (occ.isOccupied) totalBusy++;
          else totalFree++;
        }
        document.getElementById('occBusyCount').textContent = String(totalBusy);
        document.getElementById('occFreeCount').textContent = String(totalFree);

        const seenFloorCodes = new Set();
        let floorBusy = 0;
        let floorFree = 0;
        for (const [, entry] of roomPolyById) {
          const code = (entry.room.room_code || '').trim();
          if (!code || seenFloorCodes.has(code) || !bookableRoomCodes.has(code)) continue;
          seenFloorCodes.add(code);
          const occ = getCodeOccupancy(code);
          if (occ.isOccupied) floorBusy++;
          else floorFree++;
        }
        const flLabel = DATA.floorLabels[currentFloor] || ('Floor ' + currentFloor);
        document.getElementById('occFloorSummary').textContent =
          `${flLabel}: ${floorBusy} busy · ${floorFree} free`;

        chipOccupied.classList.toggle('active-filter', occFilterSelect.value === 'occupied');
        chipFree.classList.toggle('active-filter', occFilterSelect.value === 'free');
      }

      function refreshOccupancyView(timeChanged = false) {
        if (timeChanged) {
          reanchorAllNoiseToCurrentTime();
        }
        occNowBtn.classList.toggle('is-live', isLiveSystemTime);
        occNowLabel.textContent = isLiveSystemTime ? 'Live (Now)' : 'Reset to Now';
        updateLegend();

        for (const [rid, entry] of roomPolyById) {
          const isSel = rid === selectedRoomId;
          entry.poly.setStyle(getRoomPolygonStyle(entry.room, isSel));
          if (entry.poly.isPopupOpen()) {
            entry.poly.setPopupContent(buildPopupHtml(entry.room));
          }
        }
        if (selectedRoomId != null) {
          const selRoom = DATA.rooms.find(r => r.id === selectedRoomId);
          if (selRoom) showDetailCard(selRoom);
        }
        refreshLabels();
        updateOccupancyStats();
        updateSidebarResults();
      }

      function switchFloor(fl) {
        if (currentFloor === fl && roomPolyById.size > 0) return;
        currentFloor = fl;
        for (const btn of floorCtrl.querySelectorAll('.floor-btn')) {
          btn.classList.toggle('active', Number(btn.dataset.floor) === fl);
        }
        renderFloor(fl);
      }

      function selectRoom(room, zoomTo) {
        selectedRoomId = room.id;
        if (room.floor_num !== currentFloor) {
          switchFloor(room.floor_num);
        } else {
          for (const [rid, entry] of roomPolyById) {
            const isSel = rid === selectedRoomId;
            entry.poly.setStyle(getRoomPolygonStyle(entry.room, isSel));
          }
        }
        showDetailCard(room);
        const entry = roomPolyById.get(room.id);
        if (entry) {
          if (zoomTo && room.lat != null && room.lon != null) {
            map.setView([room.lat, room.lon], Math.max(map.getZoom(), 20));
          }
          entry.poly.setPopupContent(buildPopupHtml(room));
          entry.poly.openPopup();
        }
        updateSidebarResults();
      }

      function matchesNoiseFilter(room, nVal) {
        if (!nVal) return true;
        const db = getRoomNoiseDb(room);
        if (nVal === 'lt35') return db < 35.0;
        if (nVal === 'lt40') return db < 40.0;
        if (nVal === 'lt45') return db < 45.0;
        if (nVal === 'lt50') return db < 50.0;
        if (nVal === '50_60') return db >= 50.0 && db < 60.0;
        if (nVal === 'ge60') return db >= 60.0;
        return true;
      }

      function updateSidebarResults() {
        const q = document.getElementById('searchInput').value.trim().toLowerCase();
        const bVal = bSelect.value;
        const tVal = tSelect.value;
        const occVal = occFilterSelect.value;
        const nVal = noiseFilterSelect.value;
        const seenCodesForOcc = new Set();

        const filtered = DATA.rooms.filter(r => {
          if (bVal && r.building_name !== bVal) return false;
          if (tVal && r.type_name !== tVal) return false;
          if (!matchesNoiseFilter(r, nVal)) return false;

          const occ = getRoomOccupancy(r);
          if (occVal === 'bookable' && !occ.isBookable) return false;
          if (occVal === 'free' && (!occ.isBookable || occ.isOccupied)) return false;
          if (occVal === 'occupied' && (!occ.isBookable || !occ.isOccupied)) return false;

          if ((occVal || nVal) && r.room_code) {
            const c = r.room_code.trim();
            if (!r.has_api_metadata && DATA.rooms.some(o => o.has_api_metadata && o.room_code === c)) {
              return false;
            }
            if (seenCodesForOcc.has(c)) return false;
            seenCodesForOcc.add(c);
          }

          if (!q) return r.has_api_metadata || Boolean(occVal && occ.isBookable);
          const bookedByText = occ.entry && occ.entry.booked_by ? occ.entry.booked_by : '';
          const hay = [
            r.room_code, r.room_external_id, r.name, getDisplayRoomName(r), r.short_name, r.long_name,
            r.building_name, r.building_part_code, r.campus_name, r.type_name, r.room_description,
            bookedByText
          ].filter(Boolean).join(' ').toLowerCase();
          return hay.includes(q);
        });

        document.getElementById('resultsCount').textContent = `${filtered.length} found`;
        const listEl = document.getElementById('resultsList');
        listEl.innerHTML = '';

        const maxShown = 120;
        const slice = filtered.slice(0, maxShown);
        for (const r of slice) {
          const item = document.createElement('div');
          item.className = 'result-item' + (r.id === selectedRoomId ? ' active' : '');
          const title = r.room_code || r.name || ('Space #' + r.id);
          const dispName = getDisplayRoomName(r);
          const sub = (dispName && dispName !== r.room_code) ? dispName : (r.room_description || r.type_name || '');
          const occ = getRoomOccupancy(r);
          let occBadgeHtml = '';
          if (occ.isBookable) {
            if (occ.isOccupied && occ.activeSlot) {
              occBadgeHtml = `<span class="occ-pill occ-busy">Occupied &middot; ${escapeHtml(occ.activeSlot.person)} (${escapeHtml(occ.activeSlot.startStr)}&ndash;${escapeHtml(occ.activeSlot.endStr)})</span>`;
            } else if (occ.nextSlot) {
              occBadgeHtml = `<span class="occ-pill occ-free">Available &middot; Next ${escapeHtml(occ.nextSlot.startStr)}</span>`;
            } else {
              occBadgeHtml = `<span class="occ-pill occ-free">Available</span>`;
            }
          }
          const nKey = getNoiseKey(r);
          const db = getRoomNoiseDb(r);
          const nCat = getNoiseCategory(db);
          const noiseBadgeHtml =
            `<span class="noise-pill" data-noise-pill="${escapeHtml(nKey)}" style="background:${nCat.badgeBg};color:${nCat.badgeFg};">` +
            `${db.toFixed(1)} dB &middot; ${escapeHtml(nCat.label)}` +
            `</span>`;

          item.innerHTML = `
            <div class="result-top">
              <span class="result-code">${escapeHtml(title)}</span>
              <span class="result-badge">${escapeHtml(r.building_name || '?')} · ${escapeHtml(r.floor_name || r.floor_num)}</span>
            </div>
            ${sub ? `<div class="result-name">${escapeHtml(sub)}</div>` : ''}
            <div class="result-meta">Part: ${escapeHtml(r.building_part_code || '—')} · ${escapeHtml(r.type_name || 'Unknown')}${r.capacity ? ' · Cap ' + r.capacity : ''}</div>
            <div class="badge-row">${occBadgeHtml}${noiseBadgeHtml}</div>
          `;
          item.onclick = () => selectRoom(r, true);
          listEl.appendChild(item);
        }
        if (filtered.length > maxShown) {
          const note = document.createElement('div');
          note.className = 'result-meta';
          note.style.textAlign = 'center';
          note.style.padding = '8px 0';
          note.textContent = `Showing first ${maxShown} of ${filtered.length} matches. Narrow your search to see more.`;
          listEl.appendChild(note);
        }
      }

      // Wire occupancy & noise controls (day, any minute 00-59, live system time sync, gentle dB fluctuations)
      colorModeSelect.onchange = (e) => {
        colorMode = e.target.value;
        refreshOccupancyView(false);
      };
      occDaySelect.onchange = (e) => {
        isLiveSystemTime = false;
        selectedDay = e.target.value;
        refreshOccupancyView(true);
      };
      occTimeInput.addEventListener('input', (e) => {
        const parsed = parseTimeInputToMinutes(e.target.value);
        if (parsed == null) return;
        isLiveSystemTime = false;
        selectedMinutes = parsed;
        occTimeSlider.value = String(selectedMinutes);
        refreshOccupancyView(true);
      });
      occTimeSlider.addEventListener('input', (e) => {
        isLiveSystemTime = false;
        selectedMinutes = Number(e.target.value);
        occTimeInput.value = formatMinutes(selectedMinutes);
        refreshOccupancyView(true);
      });
      occNowBtn.onclick = () => {
        isLiveSystemTime = true;
        const sys = getSystemDayAndMinutes();
        selectedDay = sys.dayName;
        selectedMinutes = sys.minutes;
        occDaySelect.value = selectedDay;
        occTimeInput.value = formatMinutes(selectedMinutes);
        occTimeSlider.value = String(selectedMinutes);
        refreshOccupancyView(true);
      };
      chipOccupied.onclick = () => {
        occFilterSelect.value = occFilterSelect.value === 'occupied' ? '' : 'occupied';
        updateOccupancyStats();
        updateSidebarResults();
      };
      chipFree.onclick = () => {
        occFilterSelect.value = occFilterSelect.value === 'free' ? '' : 'free';
        updateOccupancyStats();
        updateSidebarResults();
      };
      chipNoiseAvg.onclick = () => {
        colorMode = colorMode === 'noise' ? (hasTimetable ? 'occupancy' : 'type') : 'noise';
        colorModeSelect.value = colorMode;
        refreshOccupancyView(false);
      };

      // Keep synced with system clock automatically as minutes advance while in Live mode
      setInterval(() => {
        if (!isLiveSystemTime) return;
        const sys = getSystemDayAndMinutes();
        if (sys.dayName !== selectedDay || sys.minutes !== selectedMinutes) {
          selectedDay = sys.dayName;
          selectedMinutes = sys.minutes;
          occDaySelect.value = selectedDay;
          occTimeInput.value = formatMinutes(selectedMinutes);
          occTimeSlider.value = String(selectedMinutes);
          refreshOccupancyView(true);
        }
      }, 1000);

      // Gentle non-drastic room noise fluctuations every 2.2 seconds
      setInterval(() => {
        stepNonDrasticNoiseFluctuations();
        updateLiveNoiseDomInPlace();
      }, 2200);

      // Wire layer toggles & search events
      document.getElementById('chkOsm').onchange = (e) => {
        if (e.target.checked) osmLayer.addTo(map);
        else map.removeLayer(osmLayer);
      };
      document.getElementById('chkLiveWms').onchange = () => updateWmsOverlays(currentFloor);
      document.getElementById('chkLocalWms').onchange = () => updateWmsOverlays(currentFloor);
      document.getElementById('chkWalls').onchange = (e) => {
        if (e.target.checked) wallLayer.addTo(map);
        else map.removeLayer(wallLayer);
      };
      document.getElementById('chkBuildings').onchange = (e) => {
        if (e.target.checked) buildingLayer.addTo(map);
        else map.removeLayer(buildingLayer);
      };
      document.getElementById('chkPois').onchange = (e) => {
        if (e.target.checked) poiLayer.addTo(map);
        else map.removeLayer(poiLayer);
      };
      document.getElementById('chkLabels').onchange = refreshLabels;
      map.on('zoomend moveend', refreshLabels);

      document.getElementById('searchInput').addEventListener('input', updateSidebarResults);
      bSelect.addEventListener('change', updateSidebarResults);
      tSelect.addEventListener('change', updateSidebarResults);
      occFilterSelect.addEventListener('change', () => {
        updateOccupancyStats();
        updateSidebarResults();
      });
      noiseFilterSelect.addEventListener('change', updateSidebarResults);
      document.getElementById('clearBtn').onclick = () => {
        document.getElementById('searchInput').value = '';
        bSelect.value = '';
        tSelect.value = '';
        occFilterSelect.value = '';
        noiseFilterSelect.value = '';
        updateOccupancyStats();
        updateSidebarResults();
      };

      // Initial render
      updateLegend();
      renderFloor(currentFloor);
      updateSidebarResults();
    })();
  </script>
</body>
</html>
"""


def build_offline_map(
    client: CampusplanClient,
    map_dir: Path,
    campuses: list[dict[str, Any]],
    buildings: list[dict[str, Any]],
    spaces: list[dict[str, Any]],
    pois: list[dict[str, Any]],
    floor_arch: dict[int, dict[str, list[dict[str, Any]]]],
    floors: list[int],
    download_tiles: bool = False,
) -> dict[str, Any]:
    """Generate the self-contained offline interactive Leaflet map."""
    assets_dir = map_dir / "assets"
    data_dir = map_dir / "data"
    tiles_dir = map_dir / "tiles"
    assets_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)

    # Download Leaflet JS/CSS locally so the HTML map has zero online runtime dependencies.
    client.download_file(LEAFLET_JS_URL, assets_dir / "leaflet.js")
    client.download_file(LEAFLET_CSS_URL, assets_dir / "leaflet.css")

    tiles_downloaded = 0
    if download_tiles:
        tiles_downloaded = _download_wms_tiles(client, tiles_dir, campuses, floors)

    campus_lookup: dict[int, str] = {int(c["id"]): c["name"] for c in campuses if c.get("id") is not None}
    building_by_id: dict[int, dict[str, Any]] = {}
    building_by_name: dict[str, dict[str, Any]] = {}

    compact_campuses: list[dict[str, Any]] = []
    for c in campuses:
        cid = int(c["id"])
        api_cent = c.get("api_centroid_3857")
        if api_cent and api_cent.get("coordinates"):
            lon, lat = mercator_to_wgs84(
                float(api_cent["coordinates"][0]), float(api_cent["coordinates"][1])
            )
        else:
            m = compute_geometry_metrics(c.get("geometry_3857"))
            lon, lat = m["centroid_lon"], m["centroid_lat"]
        compact_campuses.append(
            {
                "id": cid,
                "name": c.get("name"),
                "description": c.get("description"),
                "lon": round(lon, 6) if lon is not None else None,
                "lat": round(lat, 6) if lat is not None else None,
                "rings": _extract_polygon_rings_latlon(c.get("geometry_3857"), precision=6),
            }
        )

    compact_buildings: list[dict[str, Any]] = []
    for feat in buildings:
        bid = int(feat["id"])
        props = feat.get("properties", {})
        coords = (feat.get("geometry") or {}).get("coordinates") or [None, None]
        lon, lat = (
            mercator_to_wgs84(float(coords[0]), float(coords[1]))
            if coords[0] is not None and coords[1] is not None
            else (None, None)
        )
        fk_campus = props.get("fk_campus")
        cname = campus_lookup.get(int(fk_campus)) if fk_campus is not None else None
        bname = props.get("building_name") or props.get("name") or f"Building {bid}"
        entry = {
            "id": bid,
            "building_name": bname,
            "display_name": props.get("name"),
            "campus_id": fk_campus,
            "campus_name": cname,
            "street": props.get("street"),
            "postal_code": props.get("postal_code"),
            "city": props.get("city"),
            "floors": props.get("floor_list") or [],
            "lon": round(lon, 6) if lon is not None else None,
            "lat": round(lat, 6) if lat is not None else None,
        }
        compact_buildings.append(entry)
        building_by_id[bid] = entry
        building_by_name[bname] = entry

    compact_rooms: list[dict[str, Any]] = []
    for sp in spaces:
        props = sp["properties"]
        geom = sp.get("geometry_3857")
        metrics = compute_geometry_metrics(geom)
        fk_building = props.get("fk_building")
        bname = props.get("building_name")
        binfo = (
            building_by_id.get(int(fk_building))
            if fk_building is not None
            else building_by_name.get(bname or "")
        )
        resolved_bname = bname or (binfo["building_name"] if binfo else None)
        cname = binfo["campus_name"] if binfo else None
        raw_fnum = props.get("floor_num")
        floor_num = int(round(float(raw_fnum))) if raw_fnum is not None else 0
        st_id_raw = props.get("space_type_id") or props.get("space_type")
        st_id = int(st_id_raw) if st_id_raw is not None else None
        type_name, _, fill_color = get_space_style(st_id, props.get("type_name"))
        raw_wing = props.get("wing")
        part_code = parse_building_part(
            props.get("room_code") or props.get("room_external_id"), raw_wing, resolved_bname
        )

        compact_rooms.append(
            {
                "id": int(sp["id"]),
                "room_code": props.get("room_code"),
                "room_external_id": props.get("room_external_id"),
                "name": props.get("name"),
                "short_name": props.get("short_name"),
                "long_name": props.get("long_name"),
                "room_description": props.get("room_description"),
                "campus_name": cname,
                "building_name": resolved_bname,
                "building_part_code": part_code,
                "raw_wing": raw_wing,
                "floor_num": floor_num,
                "floor_name": props.get("floor_name"),
                "type_name": type_name,
                "fill_color": fill_color,
                "capacity": props.get("capacity"),
                "area_m2": metrics["area_m2"],
                "lon": round(metrics["centroid_lon"], 6) if metrics["centroid_lon"] is not None else None,
                "lat": round(metrics["centroid_lat"], 6) if metrics["centroid_lat"] is not None else None,
                "rings": _extract_polygon_rings_latlon(geom, precision=6),
                "has_api_metadata": bool(sp.get("has_api_metadata")),
            }
        )

    compact_pois: list[dict[str, Any]] = []
    for pfeat in pois:
        props = pfeat.get("properties", {})
        metrics = compute_geometry_metrics(pfeat.get("geometry"))
        raw_fnum = props.get("floor_num")
        compact_pois.append(
            {
                "id": int(pfeat["id"]),
                "name": props.get("name"),
                "description": props.get("description"),
                "floor_num": int(round(float(raw_fnum))) if raw_fnum is not None else 0,
                "lon": round(metrics["centroid_lon"], 6) if metrics["centroid_lon"] is not None else None,
                "lat": round(metrics["centroid_lat"], 6) if metrics["centroid_lat"] is not None else None,
            }
        )

    compact_arch: dict[str, dict[str, Any]] = {}
    for fl in floors:
        fl_data = floor_arch.get(fl, {})
        fp_rings = [
            _extract_polygon_rings_latlon(f.get("geometry"), precision=6)
            for f in fl_data.get("footprints", [])
        ]
        fp_rings = [r for r in fp_rings if r]
        cartolines = _extract_polylines_latlon(fl_data.get("cartolines", []), precision=6)
        compact_arch[str(fl)] = {
            "footprints": fp_rings,
            "cartolines": cartolines,
        }

    payload = {
        "wmsUrl": client.wms_url,
        "hasLocalWmsTiles": tiles_downloaded > 0,
        "floors": floors,
        "floorLabels": {str(fl): FLOOR_LABELS.get(fl, f"Floor {fl}") for fl in floors},
        "campuses": compact_campuses,
        "buildings": compact_buildings,
        "rooms": compact_rooms,
        "pois": compact_pois,
        "floorArch": compact_arch,
    }

    js_path = data_dir / "campus_data.js"
    js_path.write_text(
        "window.AAU_MAP_DATA = " + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ";\n",
        encoding="utf-8",
    )

    timetable_json_path = Path(__file__).resolve().parent.parent / "timetable" / "weekly_timetable.json"
    timetable_js_path = data_dir / "timetable_data.js"
    if timetable_json_path.exists():
        tt_obj = json.loads(timetable_json_path.read_text(encoding="utf-8"))
        timetable_js_path.write_text(
            "window.AAU_TIMETABLE_DATA = " + json.dumps(tt_obj, ensure_ascii=False, separators=(",", ":")) + ";\n",
            encoding="utf-8",
        )
    elif not timetable_js_path.exists():
        timetable_js_path.write_text("window.AAU_TIMETABLE_DATA = null;\n", encoding="utf-8")

    html_path = map_dir / "index.html"
    html_path.write_text(HTML_TEMPLATE, encoding="utf-8")

    return {
        "html_path": str(html_path),
        "data_js_bytes": js_path.stat().st_size,
        "wms_tiles": tiles_downloaded,
    }
