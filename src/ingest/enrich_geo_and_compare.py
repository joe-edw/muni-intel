"""Enrich signals with exact GPS coordinates and Before/After Wikimedia archival comparisons.

1. Extracts exact (lat, lon) from Caltrans bridge OpenStreetMap reference URLs in SQLite.
2. Batch-fetches exact GPS coordinates from Wikipedia's MediaWiki `prop=coordinates` API
   for all Wikipedia-sourced landmarks & NRHP sites.
3. Fetches curated Before/After archival vs. modern Wikimedia Commons photograph pairs
   for marquee civil engineering transformations across Monterey and San Mateo counties.

Usage:
    python -m src.ingest.enrich_geo_and_compare
"""

from __future__ import annotations

import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import httpx

from src.db.store import SignalStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("enrich-geo")

USER_AGENT = "CaliforniaCountyChronicle/2.0 (https://github.com/joe-edw/muni-intel)"
WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"

OSM_COORD_RE = re.compile(r"mlat=([+-]?\d+(?:\.\d+)?)&mlon=([+-]?\d+(?:\.\d+)?)")
WIKI_TITLE_RE = re.compile(r"https?://en\.wikipedia\.org/wiki/([^#?]+)")
HTML_TAG_RE = re.compile(r"<[^>]+>")

# Curated Before/After Civil Engineering Transformations to search on Wikimedia Commons
COMPARISON_SPECS: list[dict[str, Any]] = [
    {
        "slug": "01-bixby-creek-bridge",
        "title": "Bixby Creek Bridge — 1932 Falsework Arch vs. Modern Highway 1 Span",
        "county_name": "Monterey County",
        "corridor": "Big Sur / Coast",
        "lat": 36.3714,
        "lon": -121.9017,
        "before_year": "1932",
        "before_label": "Original 1932 Construction / Historic Span",
        "before_queries": [
            "Bixby Creek Bridge construction 1932",
            "Bixby Creek Bridge HABS HAER",
            "Bixby Bridge historic 1932",
        ],
        "after_year": "Modern",
        "after_label": "Modern Highway 1 Reinforced Concrete Arch",
        "after_queries": [
            "Bixby Creek Bridge Big Sur California",
            "Bixby Bridge Highway 1",
        ],
        "story": (
            "Completed in November 1932 for $199,861 using 45,000 sacks of cement and 300,000 board feet of "
            "Douglas fir falsework, Bixby Creek Bridge connected Big Sur to Monterey by year-round highway. "
            "A $20 million seismic retrofit in 1996 preserved its iconic 320-foot open-spandrel concrete arch."
        ),
    },
    {
        "slug": "02-san-mateo-hayward-bridge",
        "title": "San Mateo–Hayward Bridge — 1929 Lift Span vs. Modern 7-Mile Crossing",
        "county_name": "San Mateo County",
        "corridor": "San Mateo / North County",
        "lat": 37.5844,
        "lon": -122.2519,
        "before_year": "1929–1967",
        "before_label": "1929 Original Two-Lane Lift-Span Bridge",
        "before_queries": [
            "San Mateo-Hayward Bridge 1929",
            "San Mateo Hayward Bridge historic lift span",
            "San Mateo Bridge old",
        ],
        "after_year": "Modern",
        "after_label": "1967 Orthotropic Steel Girder & 2002 Widened Trestle",
        "after_queries": [
            "San Mateo-Hayward Bridge aerial",
            "San Mateo-Hayward Bridge California",
        ],
        "story": (
            "Opened in 1929 as the world's longest bridge (7.1 miles) with a two-lane concrete trestle and "
            "vertical-lift drawbridge, the crossing was replaced in 1967 by a high-level orthotropic steel box "
            "girder span and widened to six lanes across the eastern flat trestle in 2002."
        ),
    },
    {
        "slug": "03-devils-slide-tom-lantos",
        "title": "Devil's Slide — Cliffside Highway 1 vs. 2013 Tom Lantos Tunnels",
        "county_name": "San Mateo County",
        "corridor": "Half Moon Bay / Coastside",
        "lat": 37.5754,
        "lon": -122.5152,
        "before_year": "1937–2006",
        "before_label": "Slide-Prone Cliffside Highway 1 Alignment",
        "before_queries": [
            "Devil's Slide Highway 1 landslide",
            "Devils Slide California Highway 1",
        ],
        "after_year": "2013–Present",
        "after_label": "Twin-Bore Tom Lantos Tunnels & Coastal Trail",
        "after_queries": [
            "Tom Lantos Tunnels Highway 1",
            "Tom Lantos Tunnels Pacifica",
        ],
        "story": (
            "For 76 years, winter landslides repeatedly severed Highway 1 along the crumbling cliffs of Devil's Slide. "
            "In March 2013, Caltrans opened the 4,200-foot twin-bore Tom Lantos Tunnels through San Pedro Mountain, "
            "converting the old coastal highway into the public Devil's Slide Trail."
        ),
    },
    {
        "slug": "04-monterey-fishermans-wharf",
        "title": "Monterey Fisherman's Wharf — Working Sardine Pier vs. Waterfront Landmark",
        "county_name": "Monterey County",
        "corridor": "Monterey / Pacific Grove",
        "lat": 36.6033,
        "lon": -121.8936,
        "before_year": "Historic",
        "before_label": "Historic Monterey Waterfront & Fishing Fleet",
        "before_queries": [
            "Monterey Fisherman's Wharf historic",
            "Monterey wharf postcard 1930",
            "Cannery Row Monterey historic",
        ],
        "after_year": "Modern",
        "after_label": "Preserved Municipal Wharf & Monterey Bay Waterfront",
        "after_queries": [
            "Old Fisherman's Wharf Monterey",
            "Fisherman's Wharf Monterey California",
        ],
        "story": (
            "Expanded in 1870 by the Pacific Coast Steamship Company and rebuilt by the City of Monterey in 1926 "
            "during the peak of the sardine canning era, Old Fisherman's Wharf transitioned after the 1950s fishery "
            "collapse into a preserved maritime landmark alongside Municipal Wharf No. 2."
        ),
    },
    {
        "slug": "05-crystal-springs-dam",
        "title": "Lower Crystal Springs Dam — 1888 Interlocking Concrete Blocks vs. Modern Retrofit",
        "county_name": "San Mateo County",
        "corridor": "San Mateo / North County",
        "lat": 37.5293,
        "lon": -122.3612,
        "before_year": "1888–1890",
        "before_label": "1888–1890 Interlocking Concrete Block Construction",
        "before_queries": [
            "Crystal Springs Dam construction",
            "Lower Crystal Springs Dam historic",
            "Crystal Springs Dam 1906",
        ],
        "after_year": "Modern",
        "after_label": "Modern Crystal Springs Dam & Skyline Bridge",
        "after_queries": [
            "Lower Crystal Springs Dam",
            "Crystal Springs Reservoir Dam",
        ],
        "story": (
            "Engineered by Hermann Schussler between 1887 and 1890 using interlocking cast-in-place concrete blocks, "
            "Lower Crystal Springs Dam survived the 1906 San Francisco earthquake just 1,000 feet from the San Andreas "
            "Fault without a single crack. A major spillway & bridge upgrade completed in 2018 raised its capacity."
        ),
    },
]


def _clean_html(raw: str | None) -> str:
    if not raw:
        return ""
    return re.sub(r"\s+", " ", HTML_TAG_RE.sub("", str(raw))).strip()


def enrich_bridge_osm_coords(store: SignalStore) -> int:
    """Parse exact lat/lon from Caltrans OpenStreetMap URLs already in SQLite."""
    rows = store._conn.execute(
        "SELECT id, reference_url FROM signals WHERE (lat IS NULL OR lon IS NULL) AND reference_url LIKE '%openstreetmap.org%'"
    ).fetchall()
    updates: list[tuple[float, float, int]] = []
    for row in rows:
        m = OSM_COORD_RE.search(str(row["reference_url"] or ""))
        if not m:
            continue
        lat, lon = float(m.group(1)), float(m.group(2))
        if 35.0 <= lat <= 39.0 and -124.0 <= lon <= -120.0:
            updates.append((lat, lon, int(row["id"])))
    count = store.update_signal_coords(updates)
    logger.info("Populated exact GPS coordinates for %d Caltrans bridges from OpenStreetMap pins", count)
    return count


def enrich_wikipedia_coords(client: httpx.Client, store: SignalStore) -> int:
    """Batch-fetch exact GPS coordinates from Wikipedia for all Wikipedia-linked records."""
    rows = store._conn.execute(
        "SELECT id, reference_url FROM signals WHERE (lat IS NULL OR lon IS NULL) AND reference_url LIKE '%en.wikipedia.org/wiki/%'"
    ).fetchall()
    title_to_ids: dict[str, list[int]] = {}
    for row in rows:
        m = WIKI_TITLE_RE.search(str(row["reference_url"] or ""))
        if not m:
            continue
        title = unquote(m.group(1)).replace("_", " ").strip()
        if not title:
            continue
        title_to_ids.setdefault(title, []).append(int(row["id"]))

    titles = list(title_to_ids.keys())
    if not titles:
        return 0

    logger.info("Fetching Wikipedia GPS coordinates for %d unique landmark articles...", len(titles))
    updates: list[tuple[float, float, int]] = []
    for start in range(0, len(titles), 40):
        chunk = titles[start : start + 40]
        try:
            resp = client.get(
                WIKIPEDIA_API,
                params={
                    "action": "query",
                    "titles": "|".join(chunk),
                    "redirects": "1",
                    "prop": "coordinates",
                    "colimit": "50",
                    "format": "json",
                },
                timeout=15.0,
            )
            resp.raise_for_status()
            data = resp.json()
            q = data.get("query") or {}
            redirects = {r["from"]: r["to"] for r in (q.get("redirects") or [])}
            normalized = {n["from"]: n["to"] for n in (q.get("normalized") or [])}
            pages = q.get("pages") or {}
            coords_by_title: dict[str, tuple[float, float]] = {}
            for page in pages.values():
                coords = page.get("coordinates") or []
                if not coords:
                    continue
                lat = float(coords[0]["lat"])
                lon = float(coords[0]["lon"])
                # Sanity bound to Monterey / San Mateo / Bay / Central Coast California
                if 35.6 <= lat <= 37.9 and -122.7 <= lon <= -120.2:
                    coords_by_title[str(page.get("title") or "")] = (lat, lon)

            for orig in chunk:
                norm = normalized.get(orig, orig)
                resolved = redirects.get(norm, norm)
                coord = coords_by_title.get(resolved) or coords_by_title.get(norm)
                if coord:
                    for sid in title_to_ids.get(orig, []):
                        updates.append((coord[0], coord[1], sid))
        except Exception as exc:
            logger.warning("Wikipedia coordinate batch failed: %s", exc)
        time.sleep(0.35)

    count = store.update_signal_coords(updates)
    logger.info("Populated exact GPS coordinates for %d Wikipedia landmarks & structures", count)
    return count


def _search_commons_image(
    client: httpx.Client,
    queries: list[str],
    exclude_urls: set[str],
) -> dict[str, str] | None:
    """Find a clean horizontal landscape photo on Wikimedia Commons for a query."""
    for query in queries:
        try:
            resp = client.get(
                COMMONS_API,
                params={
                    "action": "query",
                    "generator": "search",
                    "gsrsearch": query,
                    "gsrnamespace": "6",
                    "gsrlimit": "8",
                    "prop": "imageinfo",
                    "iiprop": "url|size|extmetadata|mime",
                    "iiurlwidth": "1200",
                    "format": "json",
                },
                timeout=15.0,
            )
            if resp.status_code != 200:
                continue
            pages = (resp.json().get("query") or {}).get("pages") or {}
            candidates: list[tuple[int, dict[str, str]]] = []
            for page in pages.values():
                infos = page.get("imageinfo") or []
                if not infos:
                    continue
                info = infos[0]
                mime = str(info.get("mime") or "")
                if mime not in ("image/jpeg", "image/png", "image/webp"):
                    continue
                width = int(info.get("width") or 0)
                height = int(info.get("height") or 0)
                if width < 600 or height < 350 or width < height * 0.9:
                    continue
                url = str(info.get("thumburl") or info.get("url") or "")
                if not url or url in exclude_urls:
                    continue
                title = str(page.get("title") or "")
                if any(bad in title.lower() for bad in ("map", "logo", "diagram", "svg", "chart", "sign", "plaque")):
                    continue
                meta = info.get("extmetadata") or {}
                author = _clean_html((meta.get("Artist") or {}).get("value")) or "Wikimedia Commons"
                license_name = _clean_html((meta.get("LicenseShortName") or {}).get("value")) or "Public Domain / CC"
                credit = f"{author[:70]} ({license_name})"
                source_url = str(info.get("descriptionurl") or "")
                score = width + (500 if "habs" in title.lower() or "19" in title or "18" in title else 0)
                candidates.append(
                    (
                        score,
                        {
                            "image_url": url,
                            "credit": credit,
                            "source_url": source_url,
                            "title": title,
                        },
                    )
                )
            if candidates:
                candidates.sort(key=lambda pair: -pair[0])
                return candidates[0][1]
        except Exception as exc:
            logger.warning("Commons search failed for %r: %s", query, exc)
        time.sleep(0.35)
    return None


def populate_before_after_comparisons(client: httpx.Client, store: SignalStore) -> int:
    """Fetch and cache Wikimedia Commons Before/After comparison photo pairs."""
    stored = 0
    for spec in COMPARISON_SPECS:
        used: set[str] = set()
        before = _search_commons_image(client, spec["before_queries"], used)
        if not before:
            logger.warning("No 'before' photo found for %s", spec["slug"])
            continue
        used.add(before["image_url"])
        after = _search_commons_image(client, spec["after_queries"], used)
        if not after:
            logger.warning("No 'after' photo found for %s", spec["slug"])
            continue

        store.upsert_photo_comparison(
            slug=spec["slug"],
            title=spec["title"],
            county_name=spec["county_name"],
            corridor=spec["corridor"],
            lat=spec["lat"],
            lon=spec["lon"],
            before_year=spec["before_year"],
            before_label=spec["before_label"],
            before_image_url=before["image_url"],
            before_credit=before["credit"],
            before_source_url=before["source_url"],
            after_year=spec["after_year"],
            after_label=spec["after_label"],
            after_image_url=after["image_url"],
            after_credit=after["credit"],
            after_source_url=after["source_url"],
            story=spec["story"],
        )
        stored += 1
        logger.info("Stored Before/After pair: %s (%s vs %s)", spec["slug"], before["title"], after["title"])
    return stored


def main() -> None:
    db_path = Path("data/signals.db")
    with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        with SignalStore(db_path) as store:
            bridge_cnt = enrich_bridge_osm_coords(store)
            wiki_cnt = enrich_wikipedia_coords(client, store)
            comp_cnt = populate_before_after_comparisons(client, store)
            total_geo = store._conn.execute(
                "SELECT COUNT(*) FROM signals WHERE lat IS NOT NULL AND lon IS NOT NULL"
            ).fetchone()[0]
    logger.info(
        "Spatial & Comparison enrichment complete: +%d bridges, +%d Wikipedia landmarks (total geocoded=%d) | %d Before/After pairs",
        bridge_cnt,
        wiki_cnt,
        total_geo,
        comp_cnt,
    )


if __name__ == "__main__":
    main()
