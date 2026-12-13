"""Deep California landmark & highway widening/upgrade history importer.

Pulls two rich historical sources for Monterey County and San Mateo County:
1. Wikipedia Category Crawl (`Buildings and structures`, `Transportation`, `Parks` + marquee
   landmarks like Old Fisherman's Wharf, Municipal Wharf No. 2, Cannery Row, Monterey Bay Aquarium,
   Moss Landing Power Plant, Bixby Creek Bridge, San Mateo-Hayward Bridge, Dumbarton Bridge,
   Tom Lantos Tunnels / Devil's Slide, Crystal Springs Dam, SFO, Pillar Point Harbor).
2. California State Route / Highway Evolution History Extraction (`SR 1`, `US 101`, `SR 156`,
   `SR 68`, `SR 92`, `SR 84`, `SR 183`, `I-280`, `SR 82`) — extracting dated road construction,
   widening (e.g., 2-lane to 4-lane freeway), bypass, tunnel, and interchange milestones!

All rows are stamped `published_in_issue = 'ARCHIVE-LANDMARKS'` so Friday's weekly email queue
remains untouched.

Usage:
    python -m src.ingest.landmarks_deep
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from src.db.store import SignalStore
from src.extract.analyzer import MunicipalSignal, SignalCategory
from src.ingest.legistar import AgendaItem

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("landmarks-deep")

LANDMARKS_ISSUE_TAG = "ARCHIVE-LANDMARKS"

WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
WIKIPEDIA_REST_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary"

# High-value county categories to crawl for real civic structures, wharves, airports, parks, bridges
COUNTY_WIKI_CATEGORIES: list[tuple[str, str, str]] = [
    ("Monterey County", "monterey", "Category:Buildings and structures in Monterey County, California"),
    ("Monterey County", "monterey", "Category:Transportation in Monterey County, California"),
    ("Monterey County", "monterey", "Category:Bridges in Monterey County, California"),
    ("Monterey County", "monterey", "Category:Parks in Monterey County, California"),
    ("San Mateo County", "sanmateocounty", "Category:Buildings and structures in San Mateo County, California"),
    ("San Mateo County", "sanmateocounty", "Category:Transportation in San Mateo County, California"),
    ("San Mateo County", "sanmateocounty", "Category:Bridges in San Mateo County, California"),
    ("San Mateo County", "sanmateocounty", "Category:Parks in San Mateo County, California"),
]

# Iconic civic & infrastructure landmarks guaranteed to be included even if nested in deeper subcategories
MARQUEE_LANDMARKS: list[tuple[str, str, str]] = [
    ("Monterey County", "monterey", "Fisherman's Wharf (Monterey, California)"),
    ("Monterey County", "monterey", "Monterey Bay Aquarium"),
    ("Monterey County", "monterey", "Cannery Row"),
    ("Monterey County", "monterey", "Moss Landing Power Plant"),
    ("Monterey County", "monterey", "Bixby Bridge"),
    ("Monterey County", "monterey", "Big Creek Bridge"),
    ("Monterey County", "monterey", "Garrapata Creek Bridge"),
    ("Monterey County", "monterey", "Rocky Creek Bridge"),
    ("Monterey County", "monterey", "Colton Hall"),
    ("Monterey County", "monterey", "Old Custom House (Monterey, California)"),
    ("Monterey County", "monterey", "Monterey Regional Airport"),
    ("Monterey County", "monterey", "Salinas Municipal Airport"),
    ("Monterey County", "monterey", "Fort Ord"),
    ("Monterey County", "monterey", "Point Sur Lighthouse"),
    ("Monterey County", "monterey", "Point Pinos Lighthouse"),
    ("Monterey County", "monterey", "Mission San Carlos Borromeo de Carmelo"),
    ("Monterey County", "monterey", "WeatherTech Raceway Laguna Seca"),
    ("Monterey County", "monterey", "Natividad Medical Center"),
    ("San Mateo County", "sanmateocounty", "San Mateo–Hayward Bridge"),
    ("San Mateo County", "sanmateocounty", "Dumbarton Bridge (California)"),
    ("San Mateo County", "sanmateocounty", "Tom Lantos Tunnels"),
    ("San Mateo County", "sanmateocounty", "Devil's Slide (California)"),
    ("San Mateo County", "sanmateocounty", "Crystal Springs Dam"),
    ("San Mateo County", "sanmateocounty", "Crystal Springs Reservoir"),
    ("San Mateo County", "sanmateocounty", "San Francisco International Airport"),
    ("San Mateo County", "sanmateocounty", "Pigeon Point Lighthouse"),
    ("San Mateo County", "sanmateocounty", "Point Montara Light"),
    ("San Mateo County", "sanmateocounty", "Pillar Point Harbor"),
    ("San Mateo County", "sanmateocounty", "Filoli"),
    ("San Mateo County", "sanmateocounty", "Ralston Hall"),
    ("San Mateo County", "sanmateocounty", "San Mateo County History Museum"),
    ("San Mateo County", "sanmateocounty", "Half Moon Bay Airport"),
    ("San Mateo County", "sanmateocounty", "San Carlos Airport"),
    ("San Mateo County", "sanmateocounty", "Cow Palace"),
    ("San Mateo County", "sanmateocounty", "SLAC National Accelerator Laboratory"),
]

# Major State Routes & Highways serving Monterey and San Mateo counties
HIGHWAY_ROUTES: list[tuple[str, str, str, list[str]]] = [
    (
        "California State Route 1",
        "Monterey County",
        "monterey",
        ["monterey", "big sur", "carmel", "bixby", "moss landing", "castroville", "san simeon", "marina", "seaside", "fort ord", "pajaro"],
    ),
    (
        "California State Route 1",
        "San Mateo County",
        "sanmateocounty",
        ["san mateo", "pacifica", "devil's slide", "half moon bay", "pescadero", "montara", "daly city", "san gregorio", "lantos"],
    ),
    (
        "U.S. Route 101 in California",
        "Monterey County",
        "monterey",
        ["monterey", "salinas", "prunedale", "soledad", "king city", "gonzales", "greenfield", "chualar"],
    ),
    (
        "U.S. Route 101 in California",
        "San Mateo County",
        "sanmateocounty",
        ["san mateo", "redwood city", "burlingame", "millbrae", "san bruno", "south san francisco", "menlo park", "bayshore", "san carlos", "belmont"],
    ),
    (
        "California State Route 156",
        "Monterey County",
        "monterey",
        ["monterey", "castroville", "prunedale", "highway 1", "101", "bypass", "widened", "four-lane", "freeway", "expressway"],
    ),
    (
        "California State Route 68",
        "Monterey County",
        "monterey",
        ["monterey", "salinas", "pacific grove", "holman", "asilomar", "toro", "widened", "freeway", "route"],
    ),
    (
        "California State Route 183",
        "Monterey County",
        "monterey",
        ["monterey", "salinas", "castroville", "route", "widened", "highway"],
    ),
    (
        "California State Route 92",
        "San Mateo County",
        "sanmateocounty",
        ["san mateo", "half moon bay", "crystal springs", "bridge", "hayward", "widened", "freeway", "four-lane", "280", "101"],
    ),
    (
        "California State Route 84",
        "San Mateo County",
        "sanmateocounty",
        ["san mateo", "woodside", "redwood city", "menlo park", "dumbarton", "la honda", "san gregorio", "skyline", "bridge", "expressway"],
    ),
    (
        "California State Route 82",
        "San Mateo County",
        "sanmateocounty",
        ["san mateo", "el camino", "redwood city", "burlingame", "daly city", "menlo park", "millbrae", "san bruno", "colma"],
    ),
    (
        "Interstate 280 (California)",
        "San Mateo County",
        "sanmateocounty",
        ["san mateo", "junipero serra", "daly city", "san bruno", "millbrae", "woodside", "crystal springs", "hillsborough", "menlo park", "opened", "completed", "freeway"],
    ),
]

ACTION_MILESTONE_RE = re.compile(
    r"\b(?:built|constructed|opened|completed|widened|upgraded|converted|replaced|designated|renumbered"
    r"|bypassed|bypass|four-lane|4-lane|six-lane|eight-lane|freeway|expressway|tunnel|bridge|interchange"
    r"|realigned|extended|funded|approved|dedicated|paved)\b",
    re.IGNORECASE,
)

YEAR_EXTRACT_RE = re.compile(
    r"\b(?:built|constructed|established|completed|founded|opened|erected|dedicated|chartered|created|incorporated|began|started)\s+"
    r"(?:in\s+|on\s+|around\s+|circa\s+|between\s+)?(?:[A-Z][a-z]+\s+\d{1,2},\s+)?(17\d{2}|18\d{2}|19\d{2}|20[0-2]\d)\b",
    re.IGNORECASE,
)
ANY_YEAR_RE = re.compile(r"\b(17[6-9]\d|18\d{2}|19\d{2}|20[0-2]\d)\b")

SKIP_ARTICLE_RE = re.compile(
    r"^List of |^Category:|^Template:|National Register of Historic Places listings|California Historical Landmarks in ",
    re.IGNORECASE,
)


def _classify_landmark_category(title: str, text: str) -> SignalCategory:
    low = f"{title} {text}".lower()
    if any(k in low for k in ("wharf", "pier", "harbor", "dam", "reservoir", "lighthouse", "power plant", "aquarium")):
        return "Public Works / Infrastructure"
    if any(k in low for k in ("bridge", "highway", "route ", "freeway", "tunnel", "airport", "rail", "station", "road", "expressway")):
        return "Public Works / Infrastructure"
    if any(k in low for k in ("park", "reserve", "beach", "trail", "slough", "state beach", "forest", "watershed")):
        return "Environmental / CEQA"
    if any(k in low for k in ("hotel", "resort", "cannery", "theater", "theatre", "raceway", "mall", "stadium", "cow palace")):
        return "Commercial Development"
    return "Zoning / Land Use"


def _fetch_category_articles(client: httpx.Client, category_title: str) -> list[str]:
    try:
        resp = client.get(
            WIKIPEDIA_API,
            params={
                "action": "query",
                "list": "categorymembers",
                "cmtitle": category_title,
                "cmtype": "page",
                "cmlimit": "100",
                "format": "json",
            },
        )
        resp.raise_for_status()
        members = resp.json().get("query", {}).get("categorymembers") or []
        return [
            str(m["title"])
            for m in members
            if m.get("title") and not SKIP_ARTICLE_RE.search(str(m["title"]))
        ]
    except Exception as exc:  # noqa: BLE001
        logger.warning("Category fetch failed for %s: %s", category_title, exc)
        return []


def _fetch_batched_summaries(
    client: httpx.Client,
    titles: list[str],
    batch_size: int = 20,
) -> dict[str, dict[str, Any]]:
    """Fetch intro summaries, canonical URLs, and thumbnails in polite MediaWiki API batches."""
    results: dict[str, dict[str, Any]] = {}
    for start in range(0, len(titles), batch_size):
        chunk = titles[start : start + batch_size]
        for attempt in range(3):
            resp = client.get(
                WIKIPEDIA_API,
                params={
                    "action": "query",
                    "titles": "|".join(chunk),
                    "redirects": "1",
                    "prop": "extracts|pageimages|info",
                    "exintro": "1",
                    "explaintext": "1",
                    "exsentences": "6",
                    "inprop": "url",
                    "piprop": "thumbnail",
                    "pithumbsize": "640",
                    "format": "json",
                },
                timeout=15.0,
            )
            if resp.status_code == 429:
                time.sleep(2.5 * (attempt + 1))
                continue
            resp.raise_for_status()
            data = resp.json()
            pages = (data.get("query") or {}).get("pages") or {}
            redirects = {
                r["from"]: r["to"]
                for r in ((data.get("query") or {}).get("redirects") or [])
            }
            by_canonical: dict[str, dict[str, Any]] = {}
            for page in pages.values():
                if "missing" in page:
                    continue
                ptitle = str(page.get("title") or "")
                extract = str(page.get("extract") or "").strip()
                if len(extract) < 45:
                    continue
                thumb = (page.get("thumbnail") or {}).get("source")
                fullurl = str(page.get("fullurl") or f"https://en.wikipedia.org/wiki/{quote(ptitle.replace(' ', '_'))}")
                by_canonical[ptitle] = {
                    "title": ptitle,
                    "extract": extract,
                    "thumb": str(thumb) if thumb else None,
                    "url": fullurl,
                }
            for orig in chunk:
                resolved = redirects.get(orig, orig)
                if resolved in by_canonical:
                    results[orig] = by_canonical[resolved]
            break
        time.sleep(0.5)
    return results


def _extract_primary_year(text: str) -> str | None:
    m = YEAR_EXTRACT_RE.search(text)
    if m:
        return m.group(1)
    years = ANY_YEAR_RE.findall(text)
    if years:
        return min(years)
    return None


def _fetch_article_history_year(client: httpx.Client, title: str) -> str | None:
    """Fallback for marquee landmarks whose construction year appears in the History section."""
    try:
        resp = client.get(
            WIKIPEDIA_API,
            params={
                "action": "query",
                "titles": title,
                "redirects": "1",
                "prop": "extracts",
                "explaintext": "1",
                "exchars": "2000",
                "format": "json",
            },
            timeout=15.0,
        )
        if resp.status_code != 200:
            return None
        pages = (resp.json().get("query") or {}).get("pages") or {}
        for page in pages.values():
            ext = str(page.get("extract") or "")
            yr = _extract_primary_year(ext)
            if yr:
                return yr
    except Exception:
        return None
    return None


def ingest_wikipedia_county_landmarks(
    client: httpx.Client,
    store: SignalStore,
) -> list[int]:
    """Import iconic buildings, wharves, airports, dams, bridges & parks from Wikipedia county categories."""
    targets: dict[tuple[str, str], str] = {}
    marquee_titles = {title for _, _, title in MARQUEE_LANDMARKS}

    for county_name, county_slug, title in MARQUEE_LANDMARKS:
        targets[(county_slug, title)] = county_name

    for county_name, county_slug, cat_title in COUNTY_WIKI_CATEGORIES:
        for title in _fetch_category_articles(client, cat_title):
            targets.setdefault((county_slug, title), county_name)
        time.sleep(0.25)

    unique_titles = list(dict.fromkeys(title for (_, title) in targets.keys()))
    logger.info("Fetching batched Wikipedia summaries & archival photos for %d landmark articles...", len(unique_titles))
    summaries_by_title = _fetch_batched_summaries(client, unique_titles, batch_size=20)

    inserted_ids: list[int] = []
    for (county_slug, orig_title), county_name in targets.items():
        data = summaries_by_title.get(orig_title)
        if not data:
            continue
        title = data["title"]
        extract = data["extract"]
        year = _extract_primary_year(extract)
        if not year and orig_title in marquee_titles:
            year = _fetch_article_history_year(client, title)
            time.sleep(0.35)
        if not year:
            continue
        event_date = f"{year}-01-01"

        # Clean 2-3 sentence summary
        sentences = re.split(r"(?<=[.!?])\s+", extract)
        summary = " ".join(sentences[:3]).strip()
        if len(summary) > 460:
            summary = summary[:457].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"

        cat = _classify_landmark_category(title, summary)
        hash_key = json.dumps(
            {"source": "wiki_landmark", "county_slug": county_slug, "title": title},
            sort_keys=True,
        ).encode("utf-8")
        content_hash = hashlib.sha256(hash_key).hexdigest()

        agenda_item = AgendaItem(
            county_name=county_name,
            county_slug=county_slug,
            body_id=0,
            body_name="Civic Landmark Archive (Wikipedia)",
            event_id=0,
            event_date=event_date,
            event_item_id=0,
            title=f"{title} — {summary}",
            matter_id=None,
            matter_file="Landmark",
            matter_type="Civic Landmark",
            attachments=[],
        )
        signal = MunicipalSignal(
            category=cat,
            signal_score=8,
            headline=title[:125],
            apns=[],
            zoning_change=f"Documented Civic Landmark ({year})",
            contract_value_usd=None,
            key_entities=[county_name],
            summary=summary,
            hearing_or_bid_date=event_date,
            contract_end_date=None,
            source_quote=summary[:220],
        )
        status, row_id = store.save_signal(
            item=agenda_item,
            signal=signal,
            content_hash=content_hash,
            matched_keywords=["Landmark", "Wikipedia"],
            image_url=data["thumb"],
            image_credit="Wikimedia Commons" if data["thumb"] else None,
            reference_url=data["url"],
        )
        if status == "new" and row_id is not None:
            inserted_ids.append(row_id)

    logger.info("Stored %d iconic county landmarks & structures from Wikipedia", len(inserted_ids))
    return inserted_ids


def _fetch_plain_article_text(client: httpx.Client, title: str) -> tuple[str, str | None]:
    """Fetch plain-text extract + main thumbnail for a Wikipedia highway article with 429 retry."""
    for attempt in range(3):
        try:
            resp = client.get(
                WIKIPEDIA_API,
                params={
                    "action": "query",
                    "titles": title,
                    "prop": "extracts|pageimages",
                    "explaintext": "1",
                    "piprop": "thumbnail",
                    "pithumbsize": "800",
                    "format": "json",
                },
                timeout=15.0,
            )
            if resp.status_code == 429:
                time.sleep(3.0 * (attempt + 1))
                continue
            resp.raise_for_status()
            pages = resp.json().get("query", {}).get("pages") or {}
            page = next(iter(pages.values()), {})
            text = str(page.get("extract") or "")
            thumb = (page.get("thumbnail") or {}).get("source")
            time.sleep(0.6)
            return (text, str(thumb) if thumb else None)
        except Exception as exc:  # noqa: BLE001
            if attempt == 2:
                logger.warning("Failed fetching highway text for %s: %s", title, exc)
            else:
                time.sleep(2.0)
    return ("", None)


def ingest_highway_evolution_timelines(
    client: httpx.Client,
    store: SignalStore,
) -> list[int]:
    """Extract dated highway construction, widening, bypass, and upgrade milestones for CA State Routes."""
    inserted_ids: list[int] = []
    article_cache: dict[str, tuple[str, str | None]] = {}

    for route_title, county_name, county_slug, geo_terms in HIGHWAY_ROUTES:
        if route_title not in article_cache:
            article_cache[route_title] = _fetch_plain_article_text(client, route_title)
        full_text, route_thumb = article_cache[route_title]
        if not full_text:
            continue

        # Focus on the History & Route description sections
        sentences = re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", full_text))
        ref_url = f"https://en.wikipedia.org/wiki/{quote(route_title.replace(' ', '_'))}#History"

        short_route = (
            route_title.replace("California State Route ", "Highway ")
            .replace(" in California", "")
            .replace(" (California)", "")
        )

        added_for_route = 0
        seen_years: set[str] = set()

        for idx, sent in enumerate(sentences):
            if added_for_route >= 10:
                break
            clean_sent = sent.strip()
            if len(clean_sent) < 45 or len(clean_sent) > 360:
                continue
            low = clean_sent.lower()
            if not any(term in low for term in geo_terms):
                continue
            if not ACTION_MILESTONE_RE.search(clean_sent):
                continue
            years = ANY_YEAR_RE.findall(clean_sent)
            if not years:
                continue
            yr = years[0]
            if int(yr) < 1850 or int(yr) > 2026:
                continue
            # Keep distinct milestone years per route+county to avoid repetitive entries
            if yr in seen_years:
                continue
            seen_years.add(yr)

            # Include the following sentence for extra historical context when short
            story = clean_sent
            if idx + 1 < len(sentences) and len(story) < 200 and len(sentences[idx + 1]) < 220:
                nxt = sentences[idx + 1].strip()
                if not nxt.startswith("=="):
                    story = f"{story} {nxt}"

            # Craft concise headline (e.g., "Highway 1 (1968): Upgraded to four-lane freeway...")
            snippet = clean_sent.rstrip(".")
            if len(snippet) > 95:
                snippet = snippet[:92].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
            headline = f"{short_route}: {snippet}"
            event_date = f"{yr}-01-01"

            hash_key = json.dumps(
                {"source": "highway_history", "county_slug": county_slug, "route": route_title, "year": yr},
                sort_keys=True,
            ).encode("utf-8")
            content_hash = hashlib.sha256(hash_key).hexdigest()

            agenda_item = AgendaItem(
                county_name=county_name,
                county_slug=county_slug,
                body_id=0,
                body_name=f"California Highway History ({short_route})",
                event_id=0,
                event_date=event_date,
                event_item_id=0,
                title=f"{headline} — {story}",
                matter_id=None,
                matter_file=short_route,
                matter_type="Highway Evolution Milestone",
                attachments=[],
            )
            signal = MunicipalSignal(
                category="Public Works / Infrastructure",
                signal_score=8,
                headline=headline[:135],
                apns=[],
                zoning_change=f"{short_route} Corridor Evolution ({yr})",
                contract_value_usd=None,
                key_entities=["Caltrans", county_name],
                summary=story,
                hearing_or_bid_date=event_date,
                contract_end_date=None,
                source_quote=clean_sent[:220],
            )
            status, row_id = store.save_signal(
                item=agenda_item,
                signal=signal,
                content_hash=content_hash,
                matched_keywords=["Highway", short_route],
                image_url=route_thumb,
                image_credit="Wikimedia Commons" if route_thumb else None,
                reference_url=ref_url,
            )
            if status == "new" and row_id is not None:
                inserted_ids.append(row_id)
                added_for_route += 1

        logger.info("Extracted %d dated highway milestones for %s (%s)", added_for_route, short_route, county_name)

    return inserted_ids


def run_deep_landmarks_import(db_path: Path = Path("data/signals.db")) -> dict[str, int]:
    headers = {
        "User-Agent": "CaliforniaCountyChronicle/1.0 (https://joe-edw.github.io/muni-intel/)",
        "Accept": "application/json",
    }
    with httpx.Client(headers=headers, timeout=20.0, follow_redirects=True) as client, SignalStore(db_path) as store:
        landmark_ids = ingest_wikipedia_county_landmarks(client, store)
        highway_ids = ingest_highway_evolution_timelines(client, store)
        all_ids = landmark_ids + highway_ids
        if all_ids:
            store.stamp_published(all_ids, issue_id=LANDMARKS_ISSUE_TAG)

    counts = {
        "landmarks": len(landmark_ids),
        "highway_milestones": len(highway_ids),
        "total": len(all_ids),
    }
    logger.info(
        "Deep landmarks & highway import complete: Landmarks=%d | Highway Milestones=%d | Total=%d (stamped %s)",
        counts["landmarks"],
        counts["highway_milestones"],
        counts["total"],
        LANDMARKS_ISSUE_TAG,
    )
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description="Import deep Wikipedia landmarks & CA highway widening timelines.")
    parser.add_argument("--db", type=Path, default=Path("data/signals.db"))
    args = parser.parse_args()
    run_deep_landmarks_import(db_path=args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
