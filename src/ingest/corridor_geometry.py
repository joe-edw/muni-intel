"""Build meter-accurate multi-era highway alignment GeoJSON polylines from `config/highway_evolutions.yaml`.

Uses the open, zero-key OSRM OpenStreetMap routing engine to snap historic downtown street
waypoints, bypasses, and widening segments to the actual pavement, caching compact Leaflet
`[lat, lon]` polylines into `docs/data/corridors.js` and `docs/data/corridors.json`.

Usage:
    python -m src.ingest.corridor_geometry
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any

import httpx
import yaml

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("corridor-geo")

OSRM_BASE = "https://router.project-osrm.org/route/v1"
USER_AGENT = "CivilAtlas/3.0 (https://github.com/joe-edw/muni-intel)"


def _route_waypoints_osrm(
    client: httpx.Client,
    waypoints: list[list[float]],
    profile: str = "driving",
) -> tuple[list[list[float]], float | None]:
    """Snap [lat, lon] waypoints onto real OpenStreetMap roads via OSRM, returning ([[lat, lon], ...], miles)."""
    if len(waypoints) < 2:
        return (waypoints, None)

    # OSRM expects lon,lat semicolon-separated
    coord_str = ";".join(f"{pt[1]:.5f},{pt[0]:.5f}" for pt in waypoints)
    osrm_profile = "foot" if profile == "foot" else "driving"
    try:
        resp = client.get(
            f"{OSRM_BASE}/{osrm_profile}/{coord_str}",
            params={"overview": "full", "geometries": "geojson"},
            timeout=15.0,
        )
        if resp.status_code == 200:
            data = resp.json()
            routes = data.get("routes") or []
            if routes:
                raw_coords = routes[0]["geometry"]["coordinates"]  # [lon, lat]
                dist_mi = round(float(routes[0].get("distance") or 0) / 1609.344, 2)
                # Convert to Leaflet [lat, lon] and thin only if > 260 points
                latlons = [[round(c[1], 5), round(c[0], 5)] for c in raw_coords]
                if len(latlons) > 260:
                    step = max(1, len(latlons) // 220)
                    latlons = latlons[::step] + [latlons[-1]]
                return (latlons, dist_mi)
    except Exception as exc:
        logger.warning("OSRM routing fallback for profile=%s: %s", osrm_profile, exc)

    return ([[round(p[0], 5), round(p[1], 5)] for p in waypoints], None)


def build_corridor_evolutions(
    config_path: Path = Path("config/highway_evolutions.yaml"),
    out_dir: Path = Path("docs/data"),
) -> list[dict[str, Any]]:
    """Build `docs/data/corridors.json` and `docs/data/corridors.js` with road-hugging multi-era polylines."""
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    corridors_cfg = cfg.get("corridors") or []

    built: list[dict[str, Any]] = []
    with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        for corr in corridors_cfg:
            stages_out: list[dict[str, Any]] = []
            for st in corr.get("stages") or []:
                wps = st.get("waypoints") or []
                profile = str(st.get("profile") or "driving")
                latlons, dist_mi = _route_waypoints_osrm(client, wps, profile=profile)
                time.sleep(0.25)
                stage_rec = {
                    "id": st["id"],
                    "stage_type": st["stage_type"],
                    "era": st["era"],
                    "year_start": st["year_start"],
                    "year_end": st["year_end"],
                    "title": st["title"],
                    "lanes": st.get("lanes") or "",
                    "relinquished_streets": st.get("relinquished_streets") or "",
                    "cost_or_scale": st.get("cost_or_scale") or "",
                    "description": str(st.get("description") or "").strip(),
                    "sources": st.get("sources") or [],
                    "distance_mi": dist_mi,
                    "polyline": latlons,
                }
                stages_out.append(stage_rec)
                logger.info(
                    "  Routed %-26s | %-18s | %3d pts | %s mi",
                    st["id"],
                    st["stage_type"],
                    len(latlons),
                    dist_mi if dist_mi is not None else "n/a",
                )

            built.append(
                {
                    "id": corr["id"],
                    "route": corr["route"],
                    "title": corr["title"],
                    "counties": corr.get("counties") or [],
                    "county_slugs": corr.get("county_slugs") or [],
                    "span": corr.get("span") or "",
                    "center": corr.get("center") or [36.85, -121.47],
                    "zoom": int(corr.get("zoom") or 12),
                    "summary": str(corr.get("summary") or "").strip(),
                    "stages": stages_out,
                }
            )

    out_dir.mkdir(parents=True, exist_ok=True)
    json_text = json.dumps(built, ensure_ascii=True, separators=(",", ":"))
    (out_dir / "corridors.json").write_text(json_text, encoding="utf-8")
    (out_dir / "corridors.js").write_text(
        f"window.__CA_CORRIDORS__ = {json_text};\n",
        encoding="utf-8",
    )
    logger.info("Wrote %d interactive highway corridor evolutions to %s/corridors.js (%.1f KB)", len(built), out_dir, len(json_text) / 1024)
    return built


if __name__ == "__main__":
    build_corridor_evolutions()
