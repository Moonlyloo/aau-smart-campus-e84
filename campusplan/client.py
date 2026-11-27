"""HTTP client for AAU Campusplan REST API and GeoServer WFS/WMS services."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BASE_SITE_URL = "https://campusplan.aau.at"
DEFAULT_API_URL = "https://campusplan.aau.at/api/v1/"
DEFAULT_WMS_URL = "https://campusplan.aau.at/geoserver/wms"
DEFAULT_WFS_URL = "https://campusplan.aau.at/geoserver/wfs"
DEFAULT_TOKEN = "Token a6e744b52ce4515e30602ac8de7337ee36262ea7"
USER_AGENT = "AAU-Campusplan-Exporter/1.0"


class CampusplanClient:
    """Fetches campus, building, floor, room, POI, and vector map data."""

    def __init__(self, timeout: int = 30, retries: int = 3) -> None:
        self.timeout = timeout
        self.retries = retries
        self.base_url = BASE_SITE_URL
        self.api_url = DEFAULT_API_URL
        self.wms_url = DEFAULT_WMS_URL
        self.wfs_url = DEFAULT_WFS_URL
        self.token = DEFAULT_TOKEN

    def _request(self, url: str, use_auth: bool = False) -> bytes:
        headers = {"User-Agent": USER_AGENT}
        if use_auth and self.token:
            headers["Authorization"] = self.token
        last_err: Exception | None = None
        for attempt in range(1, self.retries + 1):
            try:
                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    return resp.read()
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_err = exc
                if attempt < self.retries:
                    time.sleep(0.75 * attempt)
        raise RuntimeError(f"Failed to fetch {url}: {last_err}") from last_err

    def _get_json(self, url: str, use_auth: bool = True) -> Any:
        raw = self._request(url, use_auth=use_auth)
        return json.loads(raw.decode("utf-8"))

    def discover_config(self) -> None:
        """Read live Nuxt config from the homepage to pick up current API URLs and token."""
        try:
            html = self._request(f"{self.base_url}/", use_auth=False).decode(
                "utf-8", errors="replace"
            )
        except Exception:
            return

        token_match = re.search(r'TOKEN:"(Token [^"]+)"', html)
        if token_match:
            self.token = token_match.group(1)

        api_match = re.search(r'BASE_API_URL:"([^"]+)"', html)
        if api_match:
            self.api_url = api_match.group(1).rstrip("/") + "/"

        wms_match = re.search(r'BASE_WMS_URL:"([^"]+)"', html)
        if wms_match:
            self.wms_url = wms_match.group(1)
            self.wfs_url = re.sub(r"/wms$", "/wfs", self.wms_url)

    def fetch_paginated_features(self, endpoint: str, limit: int = 500) -> list[dict[str, Any]]:
        """Fetch all GeoJSON features or list items from a paginated DRF endpoint."""
        url: str | None = f"{self.api_url}{endpoint.lstrip('/')}?limit={limit}"
        collected: list[dict[str, Any]] = []
        while url:
            if url.startswith("http://"):
                url = "https://" + url[len("http://") :]
            payload = self._get_json(url, use_auth=True)
            results = payload.get("results")
            if isinstance(results, dict) and "features" in results:
                collected.extend(results["features"])
            elif isinstance(results, list):
                collected.extend(results)
            url = payload.get("next")
        return collected

    def fetch_wfs_geojson(self, type_name: str) -> list[dict[str, Any]]:
        """Fetch all GeoJSON features for a GeoServer WFS layer."""
        params = urllib.parse.urlencode(
            {
                "service": "WFS",
                "version": "2.0.0",
                "request": "GetFeature",
                "typeName": type_name,
                "outputFormat": "application/json",
            }
        )
        data = self._get_json(f"{self.wfs_url}?{params}", use_auth=False)
        return data.get("features", [])

    def discover_floors(self) -> list[int]:
        """Discover available integer floor numbers from GeoServer WFS GetCapabilities."""
        try:
            params = urllib.parse.urlencode(
                {"service": "WFS", "version": "2.0.0", "request": "GetCapabilities"}
            )
            xml_text = self._request(f"{self.wfs_url}?{params}", use_auth=False).decode(
                "utf-8", errors="replace"
            )
            nums = sorted(
                {int(m) for m in re.findall(r"indrz:spaces_(-?\d+)_0", xml_text)}
            )
            if nums:
                return nums
        except Exception:
            pass
        return [0, 1, 2, 3, 5]

    def fetch_campuses(self) -> list[dict[str, Any]]:
        """Fetch campuses, combining WFS primary IDs & polygons with API centroids."""
        wfs_campuses = self.fetch_wfs_geojson("indrz:campuses")
        api_campuses = self.fetch_paginated_features("campus/", limit=100)
        api_by_name = {c.get("name"): c for c in api_campuses if c.get("name")}

        merged: list[dict[str, Any]] = []
        for feat in wfs_campuses:
            props = feat.get("properties", {})
            name = props.get("name")
            api_item = api_by_name.get(name, {})
            merged.append(
                {
                    "id": props.get("id"),
                    "name": name,
                    "description": props.get("description") or api_item.get("description"),
                    "geometry_3857": feat.get("geometry"),
                    "api_centroid_3857": api_item.get("centroid"),
                }
            )
        merged.sort(key=lambda c: c["id"] or 0)
        return merged

    def fetch_buildings(self) -> list[dict[str, Any]]:
        """Fetch all buildings from the REST API."""
        return self.fetch_paginated_features("buildings/", limit=200)

    def fetch_pois(self) -> list[dict[str, Any]]:
        """Fetch all Points of Interest from the REST API."""
        return self.fetch_paginated_features("poi/", limit=500)

    def fetch_all_spaces(
        self, floors: list[int]
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        """Fetch rooms from REST API and WFS floor layers, merging both datasets."""
        api_features = self.fetch_paginated_features("space/", limit=500)
        api_by_id: dict[int, dict[str, Any]] = {
            int(f["id"]): f for f in api_features if f.get("id") is not None
        }

        wfs_by_id: dict[int, dict[str, Any]] = {}
        for fl in floors:
            for feat in self.fetch_wfs_geojson(f"indrz:spaces_{fl}_0"):
                props = feat.get("properties", {})
                sid = props.get("id")
                if sid is not None:
                    wfs_by_id[int(sid)] = feat

        all_ids = sorted(set(api_by_id.keys()) | set(wfs_by_id.keys()))
        merged: list[dict[str, Any]] = []
        wfs_only_count = 0

        for sid in all_ids:
            api_feat = api_by_id.get(sid)
            wfs_feat = wfs_by_id.get(sid)
            if api_feat is not None:
                props = dict(api_feat.get("properties", {}))
                geom = api_feat.get("geometry") or (wfs_feat.get("geometry") if wfs_feat else None)
                has_api = True
            else:
                assert wfs_feat is not None
                props = dict(wfs_feat.get("properties", {}))
                geom = wfs_feat.get("geometry")
                has_api = False
                wfs_only_count += 1

            merged.append(
                {
                    "id": sid,
                    "geometry_3857": geom,
                    "properties": props,
                    "has_api_metadata": has_api,
                }
            )

        stats = {
            "total_spaces": len(merged),
            "api_spaces": len(api_by_id),
            "wfs_only_spaces": wfs_only_count,
        }
        return merged, stats

    def fetch_floor_architecture(
        self, floors: list[int]
    ) -> dict[int, dict[str, list[dict[str, Any]]]]:
        """Fetch architectural footprints and cartolines (walls/doors/stairs) per floor."""
        arch: dict[int, dict[str, list[dict[str, Any]]]] = {}
        for fl in floors:
            footprints = self.fetch_wfs_geojson(f"indrz:footprint_{fl}_0")
            cartolines = self.fetch_wfs_geojson(f"indrz:cartolines_{fl}_0")
            arch[fl] = {
                "footprints": footprints,
                "cartolines": cartolines,
            }
        return arch

    def download_file(self, url: str, dest: Path, force: bool = False) -> Path:
        """Download a static asset (e.g. Leaflet JS/CSS) if missing or forced."""
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists() and not force and dest.stat().st_size > 0:
            return dest
        data = self._request(url, use_auth=False)
        dest.write_bytes(data)
        return dest
