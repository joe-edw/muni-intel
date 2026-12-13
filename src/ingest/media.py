"""Copyright-safe archival photography fetcher via Wikimedia Commons API.

Caches public-domain & Creative Commons landscape/landmark images per county corridor
in SQLite (`corridor_media`) with clean author, caption, and license attribution.

Usage:
    python -m src.ingest.media
"""

from __future__ import annotations

import argparse
import html
import logging
import re
from pathlib import Path
from typing import Any

import httpx

from src.db.store import SignalStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("chronicle-media")

WIKIMEDIA_API = "https://commons.wikimedia.org/w/api.php"
SAFE_LICENSE_PREFIXES = ("public domain", "pd", "cc0", "cc by", "cc-by")

# Curated photographic search queries per California County::Corridor
CORRIDOR_SEARCH_QUERIES: list[tuple[str, str, str]] = [
    ("Monterey County", "Point Lobos", "Point Lobos State Natural Reserve California coast"),
    ("Monterey County", "Moss Landing", "Moss Landing Harbor Monterey California"),
    ("Monterey County", "Carmel Valley", "Carmel Valley California"),
    ("Monterey County", "Prunedale", "Highway 101 Prunedale California OR Castroville California"),
    ("Monterey County", "Salinas / Davis Rd", "Salinas California"),
    ("Monterey County", "Pajaro Valley", "Pajaro River California Watsonville bridge"),
    ("Monterey County", "Big Sur / Coast", "Bixby Creek Bridge Highway 1 Big Sur California"),
    ("Monterey County", "Countywide", "Monterey County Courthouse Salinas California"),
    ("San Mateo County", "Pescadero", "Pescadero California coast bridge OR Pigeon Point"),
    ("San Mateo County", "Redwood City", "San Mateo County History Museum Courthouse Redwood City"),
    ("San Mateo County", "San Mateo", "San Mateo California downtown OR San Mateo Bridge"),
    ("San Mateo County", "Countywide", "Crystal Springs Reservoir San Mateo County California"),
]

HTML_TAG_RE = re.compile(r"<[^>]+>")


def _strip_html(raw: str | None) -> str:
    if not raw:
        return ""
    text = HTML_TAG_RE.sub(" ", html.unescape(raw))
    return re.sub(r"\s+", " ", text).strip()


def _is_safe_license(license_short: str) -> bool:
    lowered = license_short.strip().lower()
    return any(lowered.startswith(prefix) for prefix in SAFE_LICENSE_PREFIXES)


def _is_good_photo_candidate(title: str, thumb_url: str, width: int, height: int) -> bool:
    lower_title = title.lower()
    if not thumb_url:
        return False
    if any(ext in lower_title for ext in (".svg", ".pdf", ".tif", ".ogg", ".webm", ".gif")):
        return False
    if any(bad in lower_title for bad in ("logo", "seal", "flag", "map", "locator", "coat of arms", "icon", "diagram")):
        return False
    if width < 400 or height < 250:
        return False
    return True


def search_wikimedia_photo(client: httpx.Client, query: str) -> dict[str, Any] | None:
    """Search Wikimedia Commons for a verified public-domain/CC landscape photograph."""
    resp = client.get(
        WIKIMEDIA_API,
        params={
            "action": "query",
            "generator": "search",
            "gsrsearch": f"{query} filetype:bitmap",
            "gsrnamespace": "6",
            "gsrlimit": "8",
            "prop": "imageinfo",
            "iiprop": "url|size|extmetadata",
            "iiurlwidth": "960",
            "format": "json",
        },
    )
    resp.raise_for_status()
    pages = (resp.json().get("query") or {}).get("pages") or {}
    if not pages:
        return None

    # Sort by landscape aspect ratio & resolution preference
    candidates: list[tuple[int, dict[str, Any]]] = []
    for page in pages.values():
        title = str(page.get("title") or "")
        info_list = page.get("imageinfo") or []
        if not info_list:
            continue
        ii = info_list[0]
        thumb_url = str(ii.get("thumburl") or ii.get("url") or "")
        desc_url = str(ii.get("descriptionurl") or "")
        width = int(ii.get("thumbwidth") or ii.get("width") or 0)
        height = int(ii.get("thumbheight") or ii.get("height") or 0)
        if not _is_good_photo_candidate(title, thumb_url, width, height):
            continue

        meta = ii.get("extmetadata") or {}
        license_short = _strip_html((meta.get("LicenseShortName") or {}).get("value"))
        if not _is_safe_license(license_short):
            continue

        author = _strip_html((meta.get("Artist") or {}).get("value"))[:120] or "Wikimedia Commons contributor"
        caption = _strip_html((meta.get("ImageDescription") or {}).get("value"))[:220]
        date_taken = _strip_html((meta.get("DateTimeOriginal") or {}).get("value"))[:20]

        # Prefer horizontal landscape photographs
        score = (10 if width > height else 0) + (5 if "public domain" in license_short.lower() else 2)
        candidates.append(
            (
                score,
                {
                    "image_url": thumb_url,
                    "commons_page_url": desc_url,
                    "title": title.removeprefix("File:"),
                    "caption": caption or title.removeprefix("File:").rsplit(".", 1)[0].replace("_", " "),
                    "author": author,
                    "license_name": license_short,
                    "date_taken": date_taken or None,
                },
            )
        )

    if not candidates:
        return None
    candidates.sort(key=lambda item: -item[0])
    return candidates[0][1]


def populate_corridor_media(db_path: str | Path = "data/signals.db") -> int:
    """Fetch and cache attributed Wikimedia Commons photos for all California corridors."""
    headers = {
        "User-Agent": "CaliforniaCountyChronicle/1.0 (https://joe-edw.github.io/muni-intel/)",
        "Accept": "application/json",
    }
    stored = 0
    with httpx.Client(headers=headers, timeout=20.0, follow_redirects=True) as client, SignalStore(db_path) as store:
        for county_name, corridor, query in CORRIDOR_SEARCH_QUERIES:
            place_key = f"{county_name}::{corridor}"
            try:
                photo = search_wikimedia_photo(client, query)
                if not photo:
                    logger.warning("No verified photo found for %s", place_key)
                    continue
                store.upsert_corridor_media(
                    place_key=place_key,
                    county_name=county_name,
                    corridor=corridor,
                    image_url=photo["image_url"],
                    commons_page_url=photo["commons_page_url"],
                    title=photo["title"],
                    caption=photo["caption"],
                    author=photo["author"],
                    license_name=photo["license_name"],
                    date_taken=photo["date_taken"],
                )
                stored += 1
                logger.info(
                    "Cached photo for %s -> %s (%s)",
                    place_key,
                    photo["title"][:45],
                    photo["license_name"],
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed fetching photo for %s: %s", place_key, exc)
    return stored


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch attributed Wikimedia Commons archival photos per corridor.")
    parser.add_argument("--db", type=Path, default=Path("data/signals.db"))
    args = parser.parse_args()
    count = populate_corridor_media(db_path=args.db)
    logger.info("Cached %d attributed corridor photographs in %s", count, args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
