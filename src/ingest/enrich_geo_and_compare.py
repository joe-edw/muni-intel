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

# Wikimedia Commons Before/After search queries — all dates, labels & captions are pulled verbatim from Commons extmetadata
COMPARISON_SPECS: list[dict[str, Any]] = [
    {
        "slug": "01-bixby-creek-bridge",
        "title": "Bixby Creek Bridge (Wikimedia Commons Archival Comparison)",
        "county_name": "Monterey County",
        "corridor": "Big Sur / Coast",
        "lat": 36.3714,
        "lon": -121.9017,
        "before_queries": [
            "Bixby Creek Bridge construction 1932",
            "Bixby Creek Bridge HABS HAER",
            "Bixby Bridge historic 1932",
        ],
        "after_queries": [
            "Bixby Creek Bridge Big Sur California",
            "Bixby Bridge Highway 1",
        ],
    },
    {
        "slug": "02-san-mateo-hayward-bridge",
        "title": "San Mateo–Hayward Bridge (Wikimedia Commons Archival Comparison)",
        "county_name": "San Mateo County",
        "corridor": "San Mateo / North County",
        "lat": 37.5844,
        "lon": -122.2519,
        "before_queries": [
            "San Mateo-Hayward Bridge 1929",
            "San Mateo Hayward Bridge historic lift span",
            "San Mateo Bridge old",
        ],
        "after_queries": [
            "San Mateo-Hayward Bridge aerial",
            "San Mateo-Hayward Bridge California",
        ],
    },
    {
        "slug": "03-devils-slide-tom-lantos",
        "title": "Devil's Slide & Tom Lantos Tunnels (Wikimedia Commons Comparison)",
        "county_name": "San Mateo County",
        "corridor": "Half Moon Bay / Coastside",
        "lat": 37.5754,
        "lon": -122.5152,
        "before_queries": [
            "Devil's slide rockfall, which closed Route 1 for 5 months",
            "Devil's Slide Highway 1 2006",
        ],
        "after_queries": [
            "Tom Lantos Tunnels Highway 1",
            "Tom Lantos Tunnels Pacifica",
        ],
    },
    {
        "slug": "04-monterey-fishermans-wharf",
        "title": "Monterey Fisherman's Wharf (Wikimedia Commons Comparison)",
        "county_name": "Monterey County",
        "corridor": "Monterey / Pacific Grove",
        "lat": 36.6033,
        "lon": -121.8936,
        "before_queries": [
            "The New Wharf from the harbor 1927",
            "Fisherman's Wharf Monterey historic",
        ],
        "after_queries": [
            "Old Fisherman's Wharf Monterey",
            "Fisherman's Wharf Monterey California",
        ],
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
    prefer_archival: bool = False,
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
                description = _clean_html((meta.get("ImageDescription") or {}).get("value"))[:240]
                date_orig = _clean_html((meta.get("DateTimeOriginal") or {}).get("value"))
                found_years = [int(y) for y in re.findall(r"\b(18\d{2}|19\d{2}|20[0-2]\d)\b", f"{title} {date_orig} {description}")]
                if found_years:
                    year_int = min(found_years) if prefer_archival else max(found_years)
                    year_str = str(year_int)
                else:
                    year_int = None
                    year_str = "Wikimedia Archive"
                credit = f"{author[:70]} ({license_name})"
                source_url = str(info.get("descriptionurl") or "")
                archival_bonus = 0
                if prefer_archival and year_int is not None:
                    archival_bonus = max(0, (2010 - year_int) * 40)
                score = width + archival_bonus + (500 if "habs" in title.lower() or "nara" in title.lower() else 0)
                candidates.append(
                    (
                        score,
                        {
                            "image_url": url,
                            "credit": credit,
                            "source_url": source_url,
                            "title": title.replace("File:", ""),
                            "year": year_str,
                            "description": description,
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
    valid_slugs = [spec["slug"] for spec in COMPARISON_SPECS]
    placeholders = ",".join("?" for _ in valid_slugs)
    store._conn.execute(
        f"DELETE FROM photo_comparisons WHERE slug NOT IN ({placeholders})",
        valid_slugs,
    )
    store._conn.commit()
    stored = 0
    for spec in COMPARISON_SPECS:
        used: set[str] = set()
        before = _search_commons_image(client, spec["before_queries"], used, prefer_archival=True)
        if not before:
            logger.warning("No 'before' photo found for %s", spec["slug"])
            continue
        used.add(before["image_url"])
        after = _search_commons_image(client, spec["after_queries"], used)
        if not after:
            logger.warning("No 'after' photo found for %s", spec["slug"])
            continue

        verbatim_story = (
            f"Left image ({before['year']}): {before['description'] or before['title']}  |  "
            f"Right image ({after['year']}): {after['description'] or after['title']}"
        )
        store.upsert_photo_comparison(
            slug=spec["slug"],
            title=spec["title"],
            county_name=spec["county_name"],
            corridor=spec["corridor"],
            lat=spec["lat"],
            lon=spec["lon"],
            before_year=before["year"],
            before_label=before["title"],
            before_image_url=before["image_url"],
            before_credit=before["credit"],
            before_source_url=before["source_url"],
            after_year=after["year"],
            after_label=after["title"],
            after_image_url=after["image_url"],
            after_credit=after["credit"],
            after_source_url=after["source_url"],
            story=verbatim_story,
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
