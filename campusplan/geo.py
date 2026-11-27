"""Coordinate conversion, geometry metrics, and room-code parsing helpers."""

from __future__ import annotations

import math
from typing import Any

WEB_MERCATOR_HALF_CIRCUMFERENCE = 20037508.342789244


def mercator_to_wgs84(x: float, y: float) -> tuple[float, float]:
    """Convert EPSG:3857 (Web Mercator) coordinates to WGS84 (lon, lat)."""
    lon = (x / WEB_MERCATOR_HALF_CIRCUMFERENCE) * 180.0
    lat_rad = 2.0 * math.atan(math.exp((y / WEB_MERCATOR_HALF_CIRCUMFERENCE) * math.pi)) - (
        math.pi / 2.0
    )
    lat = math.degrees(lat_rad)
    return lon, lat


def _transform_coord_sequence(coords: Any, precision: int | None) -> Any:
    """Recursively convert nested GeoJSON coordinate lists from EPSG:3857 to WGS84."""
    if not coords:
        return coords
    if isinstance(coords[0], (int, float)):
        lon, lat = mercator_to_wgs84(float(coords[0]), float(coords[1]))
        if precision is not None:
            return [round(lon, precision), round(lat, precision)]
        return [lon, lat]
    return [_transform_coord_sequence(item, precision) for item in coords]


def geometry_3857_to_wgs84(
    geometry: dict[str, Any] | None, precision: int | None = 7
) -> dict[str, Any] | None:
    """Convert a GeoJSON geometry dict from EPSG:3857 to WGS84."""
    if not geometry:
        return None
    geom_type = geometry.get("type")
    if geom_type == "GeometryCollection":
        return {
            "type": "GeometryCollection",
            "geometries": [
                geometry_3857_to_wgs84(g, precision=precision)
                for g in geometry.get("geometries", [])
            ],
        }
    return {
        "type": geom_type,
        "coordinates": _transform_coord_sequence(geometry.get("coordinates"), precision),
    }


def _ring_signed_area_and_centroid(ring: list[list[float]]) -> tuple[float, float, float]:
    """Compute signed area and centroid (cx, cy) using local origin shift to prevent float cancellation."""
    if len(ring) < 3:
        if not ring:
            return 0.0, 0.0, 0.0
        xs = [float(p[0]) for p in ring]
        ys = [float(p[1]) for p in ring]
        return 0.0, sum(xs) / len(xs), sum(ys) / len(ys)

    ox = float(ring[0][0])
    oy = float(ring[0][1])
    area2 = 0.0
    cx_acc = 0.0
    cy_acc = 0.0
    n = len(ring)
    for i in range(n):
        x0 = float(ring[i][0]) - ox
        y0 = float(ring[i][1]) - oy
        x1 = float(ring[(i + 1) % n][0]) - ox
        y1 = float(ring[(i + 1) % n][1]) - oy
        cross = x0 * y1 - x1 * y0
        area2 += cross
        cx_acc += (x0 + x1) * cross
        cy_acc += (y0 + y1) * cross

    area = 0.5 * area2
    if abs(area) < 1e-12:
        xs = [float(p[0]) for p in ring]
        ys = [float(p[1]) for p in ring]
        return 0.0, sum(xs) / len(xs), sum(ys) / len(ys)

    cx = ox + cx_acc / (3.0 * area2)
    cy = oy + cy_acc / (3.0 * area2)
    return area, cx, cy


def _polygon_area_and_centroid(rings: list[list[list[float]]]) -> tuple[float, float, float]:
    """Compute net area (outer minus holes) and area-weighted centroid for a polygon."""
    if not rings:
        return 0.0, 0.0, 0.0

    outer_area, outer_cx, outer_cy = _ring_signed_area_and_centroid(rings[0])
    total_abs = abs(outer_area)
    if total_abs < 1e-12:
        return 0.0, outer_cx, outer_cy

    net_area = total_abs
    # Shift weighted sums around outer_cx, outer_cy as well for numerical stability
    weighted_dx = 0.0
    weighted_dy = 0.0

    for hole in rings[1:]:
        h_area, h_cx, h_cy = _ring_signed_area_and_centroid(hole)
        h_abs = abs(h_area)
        net_area -= h_abs
        weighted_dx -= (h_cx - outer_cx) * h_abs
        weighted_dy -= (h_cy - outer_cy) * h_abs

    if net_area > 1e-12:
        return net_area, outer_cx + weighted_dx / net_area, outer_cy + weighted_dy / net_area
    return total_abs, outer_cx, outer_cy


def _point_in_ring(px: float, py: float, ring: list[list[float]]) -> bool:
    """Ray-casting point-in-ring test."""
    inside = False
    n = len(ring)
    if n < 3:
        return False
    j = n - 1
    for i in range(n):
        xi, yi = float(ring[i][0]), float(ring[i][1])
        xj, yj = float(ring[j][0]), float(ring[j][1])
        if ((yi > py) != (yj > py)) and (px < (xj - xi) * (py - yi) / (yj - yi) + xi):
            inside = not inside
        j = i
    return inside


def _point_in_polygon(px: float, py: float, rings: list[list[list[float]]]) -> bool:
    """Return True if (px, py) lies inside outer ring and outside all holes."""
    if not rings or not _point_in_ring(px, py, rings[0]):
        return False
    for hole in rings[1:]:
        if _point_in_ring(px, py, hole):
            return False
    return True


def _min_dist_sq_to_polygon_edges(px: float, py: float, rings: list[list[list[float]]]) -> float:
    """Minimum squared Euclidean distance from (px, py) to any edge of the polygon."""
    min_d2 = float("inf")
    for ring in rings:
        n = len(ring)
        for i in range(n):
            ax, ay = float(ring[i][0]), float(ring[i][1])
            bx, by = float(ring[(i + 1) % n][0]), float(ring[(i + 1) % n][1])
            dx = bx - ax
            dy = by - ay
            len2 = dx * dx + dy * dy
            if len2 <= 1e-18:
                d2 = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len2))
                proj_x = ax + t * dx
                proj_y = ay + t * dy
                d2 = (px - proj_x) ** 2 + (py - proj_y) ** 2
            if d2 < min_d2:
                min_d2 = d2
    return min_d2


def _interior_label_point(
    cx: float, cy: float, polygons: list[list[list[list[float]]]]
) -> tuple[float, float]:
    """Ensure the label point lies well inside a polygon (handles L/U-shaped rooms & corridors)."""
    if not polygons:
        return cx, cy

    # Check if geometric centroid is already comfortably inside one of the polygons
    for poly in polygons:
        if _point_in_polygon(cx, cy, poly):
            if _min_dist_sq_to_polygon_edges(cx, cy, poly) >= 0.16:  # >= 0.4m clearance
                return cx, cy

    # Otherwise search inside the largest polygon for the pole of inaccessibility (deepest interior point)
    best_poly = max(polygons, key=lambda p: _polygon_area_and_centroid(p)[0])
    outer = best_poly[0]
    if not outer:
        return cx, cy

    xs = [float(p[0]) for p in outer]
    ys = [float(p[1]) for p in outer]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)
    span_x = max_x - min_x
    span_y = max_y - min_y
    if span_x < 1e-9 or span_y < 1e-9:
        return (min_x + max_x) * 0.5, (min_y + max_y) * 0.5

    best_x, best_y = cx, cy
    best_d2 = _min_dist_sq_to_polygon_edges(cx, cy, best_poly) if _point_in_polygon(cx, cy, best_poly) else -1.0

    steps = 14
    for ix in range(1, steps):
        px = min_x + (ix / steps) * span_x
        for iy in range(1, steps):
            py = min_y + (iy / steps) * span_y
            if _point_in_polygon(px, py, best_poly):
                d2 = _min_dist_sq_to_polygon_edges(px, py, best_poly)
                if d2 > best_d2:
                    best_d2 = d2
                    best_x, best_y = px, py

    # Local refinement around best grid candidate
    if best_d2 >= 0.0:
        rx = span_x / steps
        ry = span_y / steps
        fine = 7
        for ix in range(-fine, fine + 1):
            px = best_x + (ix / fine) * rx
            for iy in range(-fine, fine + 1):
                py = best_y + (iy / fine) * ry
                if _point_in_polygon(px, py, best_poly):
                    d2 = _min_dist_sq_to_polygon_edges(px, py, best_poly)
                    if d2 > best_d2:
                        best_d2 = d2
                        best_x, best_y = px, py
        return best_x, best_y

    return (min_x + max_x) * 0.5, (min_y + max_y) * 0.5


def compute_geometry_metrics(
    geometry_3857: dict[str, Any] | None,
) -> dict[str, float | None]:
    """Compute true approximate area (m^2) and guaranteed-interior label centroid in EPSG:3857 & WGS84."""
    empty = {
        "area_m2": None,
        "centroid_x_3857": None,
        "centroid_y_3857": None,
        "centroid_lon": None,
        "centroid_lat": None,
    }
    if not geometry_3857:
        return empty

    gtype = geometry_3857.get("type")
    coords = geometry_3857.get("coordinates")
    if not coords:
        return empty

    if gtype == "Point":
        x, y = float(coords[0]), float(coords[1])
        lon, lat = mercator_to_wgs84(x, y)
        return {
            "area_m2": 0.0,
            "centroid_x_3857": x,
            "centroid_y_3857": y,
            "centroid_lon": lon,
            "centroid_lat": lat,
        }

    if gtype == "MultiPoint":
        xs = [float(p[0]) for p in coords]
        ys = [float(p[1]) for p in coords]
        x, y = sum(xs) / len(xs), sum(ys) / len(ys)
        lon, lat = mercator_to_wgs84(x, y)
        return {
            "area_m2": 0.0,
            "centroid_x_3857": x,
            "centroid_y_3857": y,
            "centroid_lon": lon,
            "centroid_lat": lat,
        }

    polygons = [coords] if gtype == "Polygon" else coords if gtype == "MultiPolygon" else []
    if not polygons:
        return empty

    total_area_3857 = 0.0
    ref_x: float | None = None
    ref_y: float | None = None
    weighted_dx = 0.0
    weighted_dy = 0.0

    for poly in polygons:
        area, pcx, pcy = _polygon_area_and_centroid(poly)
        if ref_x is None:
            ref_x, ref_y = pcx, pcy
        if area > 0:
            total_area_3857 += area
            weighted_dx += (pcx - ref_x) * area
            weighted_dy += (pcy - ref_y) * area

    if total_area_3857 > 1e-12 and ref_x is not None and ref_y is not None:
        cx = ref_x + weighted_dx / total_area_3857
        cy = ref_y + weighted_dy / total_area_3857
    else:
        cx = ref_x if ref_x is not None else 0.0
        cy = ref_y if ref_y is not None else 0.0

    cx, cy = _interior_label_point(cx, cy, polygons)

    lon, lat = mercator_to_wgs84(cx, cy)
    # Adjust Web Mercator planar area by cos^2(latitude) for true ground area in m^2.
    scale = math.cos(math.radians(lat))
    area_m2 = round(total_area_3857 * scale * scale, 2) if total_area_3857 > 0 else 0.0

    return {
        "area_m2": area_m2,
        "centroid_x_3857": round(cx, 4),
        "centroid_y_3857": round(cy, 4),
        "centroid_lon": round(lon, 7),
        "centroid_lat": round(lat, 7),
    }


def parse_building_part(
    room_code: str | None, raw_wing: str | None, building_name: str | None
) -> str:
    """Extract the clean building-part / wing code from room_code and API wing."""
    code = (room_code or "").strip()
    if "." in code:
        prefix = code.split(".", 1)[0].strip()
        if prefix:
            return prefix
    if code.lower().startswith("r-"):
        return "R"
    wing = (raw_wing or "").strip().rstrip(".")
    if wing:
        return wing
    return (building_name or "Unknown").strip() or "Unknown"
