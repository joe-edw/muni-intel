"""Multi-century historical chronicle importer from public open repositories (1770s-2005).

Pulls verified, copyright-safe county history and archival imagery from:
1. Wikipedia National Register of Historic Places (NRHP) county tables (exact built years,
   descriptions, towns, Wikipedia links, and Wikimedia Commons photos).
2. Wikidata SPARQL (highways, bridges, towns, parks, rail lines, and civic milestones
   with Wikimedia Commons photos and Wikipedia REST summaries).
3. Internet Archive digitized pre-2002 county General Plans & highway/circulation reports.

All imported rows are stamped `published_in_issue = 'ARCHIVE-HISTORY'` so they enrich the
public California County Chronicle without affecting Friday's weekly Pro/Free email queue.

Usage:
    python -m src.ingest.history
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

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
logger = logging.getLogger("chronicle-history")

HISTORY_ISSUE_TAG = "ARCHIVE-HISTORY"

WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
WIKIPEDIA_REST_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary"
WIKIDATA_SPARQL = "https://query.wikidata.org/sparql"
INTERNET_ARCHIVE_SEARCH = "https://archive.org/advancedsearch.php"

NRHP_COUNTY_PAGES: list[tuple[str, str, str]] = [
    (
        "Monterey County",
        "monterey",
        "National Register of Historic Places listings in Monterey County, California",
    ),
    (
        "San Mateo County",
        "sanmateocounty",
        "National Register of Historic Places listings in San Mateo County, California",
    ),
]

WIKIDATA_COUNTIES: list[tuple[str, str, str]] = [
    ("Monterey County", "monterey", "Q108072"),
    ("San Mateo County", "sanmateocounty", "Q108101"),
]

# Keywords to filter Wikidata items strictly to physical/civic evolution milestones
WIKIDATA_KEEP_RE = re.compile(
    r"\b(?:route|highway|bridge|lighthouse|park|reserve|city|town|community|village|cdp|census-designated"
    r"|rail|train|station|airport|harbor|port|dam|reservoir|courthouse|mission|ranch|hotel|school"
    r"|college|university|hospital|library|museum|building|house|mansion|adobe|district|monument"
    r"|pier|wharf|tunnel|freeway|expressway|power\s+plant|base|fort|airfield|trail)\b",
    re.IGNORECASE,
)

WIKIDATA_SKIP_RE = re.compile(
    r"\b(?:band|album|song|film|movie|television|episode|actor|politician|athlete|player"
    r"|murder|shooting|earthquake|wildfire|radio\s+station|newspaper|company|startup|software)\b",
    re.IGNORECASE,
)

BUILT_YEAR_RE = re.compile(
    r"\b(?:built|constructed|established|completed|founded|opened|erected|dedicated|designed|dates?\s+to|dating\s+from|from)\s+"
    r"(?:in\s+|around\s+|circa\s+|c\.\s*)?(17\d{2}|18\d{2}|19\d{2}|200[0-5])\b",
    re.IGNORECASE,
)
ANY_HISTORIC_YEAR_RE = re.compile(r"\b(17[6-9]\d|18\d{2}|19\d{2})\b")

IA_PLAN_KEYWORDS_RE = re.compile(
    r"\b(?:general\s+plan|circulation\s+element|housing\s+element|coastal\s+plan|highway|bridge"
    r"|transportation\s+plan|master\s+plan|zoning|land\s+use|environmental\s+impact|water\s+resources"
    r"|regional\s+plan|redevelopment|specific\s+plan|park\s+plan)\b",
    re.IGNORECASE,
)


def _strip_wikitext(raw: str | None) -> str:
    """Convert MediaWiki markup into clean, readable plain English."""
    if not raw:
        return ""
    text = raw
    # Remove HTML comments and <ref>...</ref> citations
    text = re.sub(r"<!--[\s\S]*?-->", " ", text)
    text = re.sub(r"<ref[^>]*>[\s\S]*?</ref>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<ref[^/>]*/>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    # Convert wikilinks [[Target|Label]] -> Label and [[Target]] -> Target
    text = re.sub(r"\[\[(?:[^|\]]*\|)?([^\]]+)\]\]", r"\1", text)
    # Remove remaining templates like {{convert|...}} or {{citation needed}}
    for _ in range(3):
        text = re.sub(r"\{\{[^{}]*\}\}", " ", text)
    text = text.replace("'''", "").replace("''", "")
    return re.sub(r"\s+", " ", text).strip()


def _commons_thumb_url(filename: str | None, width: int = 800) -> str | None:
    """Build a reliable Wikimedia Commons thumbnail URL from a filename or FilePath URL."""
    if not filename:
        return None
    clean = filename.strip()
    if clean.startswith("http"):
        # Wikidata P18 returns http://commons.wikimedia.org/wiki/Special:FilePath/...
        clean = unquote(clean.rsplit("/", 1)[-1])
    clean = clean.removeprefix("File:").removeprefix("Image:").strip().replace(" ", "_")
    if not clean:
        return None
    lower = clean.lower()
    if any(lower.endswith(ext) for ext in (".svg", ".pdf", ".tif", ".tiff", ".ogg", ".webm", ".gif")):
        return None
    return f"https://commons.wikimedia.org/wiki/Special:FilePath/{quote(clean)}?width={width}"


def _extract_historical_date(description: str, fallback_date: str) -> tuple[str, str | None]:
    """Extract the primary construction/founding date (YYYY-01-01) and preserve NRHP date."""
    match = BUILT_YEAR_RE.search(description)
    if match:
        yr = match.group(1)
        return (f"{yr}-01-01", fallback_date if fallback_date and not fallback_date.startswith(yr) else None)
    all_years = ANY_HISTORIC_YEAR_RE.findall(description)
    if all_years:
        earliest = min(all_years)
        return (f"{earliest}-01-01", fallback_date if fallback_date and not fallback_date.startswith(earliest) else None)
    if fallback_date and len(fallback_date) >= 4:
        return (fallback_date[:10], None)
    return ("1900-01-01", None)


def _classify_historical_category(text: str) -> SignalCategory:
    low = text.lower()
    if any(k in low for k in ("bridge", "highway", "route ", "freeway", "road", "rail", "lighthouse", "harbor", "wharf", "pier", "dam", "reservoir", "airport", "power plant", "courthouse", "post office", "library")):
        return "Public Works / Infrastructure"
    if any(k in low for k in ("park", "reserve", "forest", "river", "coast", "beach", "wildlife", "watershed", "environmental")):
        return "Environmental / CEQA"
    if any(k in low for k in ("hotel", "resort", "cannery", "mill", "theater", "theatre", "bank", "commercial", "inn", "store")):
        return "Commercial Development"
    return "Zoning / Land Use"


def parse_nrhp_rows(wikitext: str) -> list[dict[str, str]]:
    """Parse {{NRHP row ...}} templates from a Wikipedia county NRHP list page."""
    raw_blocks = re.findall(r"\{\{NRHP row([\s\S]*?)\n\}\}", wikitext)
    parsed_rows: list[dict[str, str]] = []
    for block in raw_blocks:
        fields: dict[str, str] = {}
        current_key: str | None = None
        for line in block.splitlines():
            stripped = line.strip()
            if stripped.startswith("|") and "=" in stripped:
                key, val = stripped[1:].split("=", 1)
                current_key = key.strip().lower()
                fields[current_key] = val.strip()
            elif current_key is not None and stripped:
                fields[current_key] = f"{fields[current_key]} {stripped}"
        if fields.get("name"):
            parsed_rows.append(fields)
    return parsed_rows


def ingest_nrhp_landmarks(
    client: httpx.Client,
    store: SignalStore,
) -> list[int]:
    """Import National Register of Historic Places landmarks for Monterey & San Mateo counties."""
    inserted_ids: list[int] = []
    for county_name, county_slug, page_title in NRHP_COUNTY_PAGES:
        resp = client.get(
            WIKIPEDIA_API,
            params={
                "action": "query",
                "titles": page_title,
                "prop": "revisions",
                "rvprop": "content",
                "rvslots": "main",
                "format": "json",
            },
        )
        resp.raise_for_status()
        pages = resp.json().get("query", {}).get("pages") or {}
        page = next(iter(pages.values()), {})
        revisions = page.get("revisions") or []
        if not revisions:
            continue
        wikitext = revisions[0].get("slots", {}).get("main", {}).get("*", "")
        rows = parse_nrhp_rows(wikitext)
        logger.info("Parsed %d NRHP landmarks for %s", len(rows), county_name)

        for row in rows:
            name = _strip_wikitext(row.get("name"))
            if not name:
                continue
            city = _strip_wikitext(row.get("city"))
            address = _strip_wikitext(row.get("address"))
            desc = _strip_wikitext(row.get("description"))
            nrhp_date = _strip_wikitext(row.get("date"))
            article = _strip_wikitext(row.get("article")) or name
            image_file = row.get("image")

            event_date, listed_date = _extract_historical_date(desc, nrhp_date)
            location_str = ", ".join(p for p in (address, city) if p and "restricted" not in p.lower())
            headline = f"{name} ({city})" if city and city.lower() not in name.lower() else name

            summary_parts = []
            if desc:
                summary_parts.append(desc if desc.endswith(".") else f"{desc}.")
            else:
                summary_parts.append(f"Historic property documented in {city or county_name}.")
            if location_str:
                summary_parts.append(f"Location: {location_str}.")
            if listed_date:
                summary_parts.append(f"Added to the National Register of Historic Places on {listed_date[:10]}.")
            summary = " ".join(summary_parts)

            cat = _classify_historical_category(f"{name} {desc}")
            img_url = _commons_thumb_url(image_file)
            ref_url = f"https://en.wikipedia.org/wiki/{quote(article.replace(' ', '_'))}"

            hash_key = json.dumps(
                {"source": "nrhp", "county_slug": county_slug, "refnum": row.get("refnum") or name},
                sort_keys=True,
            ).encode("utf-8")
            content_hash = hashlib.sha256(hash_key).hexdigest()

            agenda_item = AgendaItem(
                county_name=county_name,
                county_slug=county_slug,
                body_id=0,
                body_name="National Register of Historic Places",
                event_id=0,
                event_date=event_date,
                event_item_id=0,
                title=f"{headline} — {summary}",
                matter_id=None,
                matter_file=f"NRHP {row.get('refnum')}" if row.get("refnum") else "NRHP",
                matter_type="Historic Landmark",
                attachments=[],
            )
            signal = MunicipalSignal(
                category=cat,
                signal_score=7,
                headline=headline,
                apns=[],
                zoning_change=(
                    f"National Register of Historic Places ({listed_date[:10]})"
                    if listed_date
                    else "National Register of Historic Places"
                ),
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
                matched_keywords=["Historic", "NRHP"],
                image_url=img_url,
                image_credit="Wikimedia Commons" if img_url else None,
                reference_url=ref_url,
            )
            if status == "new" and row_id is not None:
                inserted_ids.append(row_id)

    return inserted_ids


def _fetch_wiki_extract(client: httpx.Client, article_url: str) -> tuple[str, str | None]:
    """Fetch a clean 2-3 sentence summary and thumbnail from Wikipedia REST API."""
    if not article_url or "/wiki/" not in article_url:
        return ("", None)
    slug = article_url.split("/wiki/", 1)[1]
    try:
        resp = client.get(f"{WIKIPEDIA_REST_SUMMARY}/{slug}", timeout=10.0)
        if resp.status_code != 200:
            return ("", None)
        data = resp.json()
        extract = str(data.get("extract") or "").strip()
        # Keep first 2 sentences for crisp chronicle readability
        sentences = re.split(r"(?<=[.!?])\s+", extract)
        short = " ".join(sentences[:2]).strip()
        thumb = (data.get("thumbnail") or {}).get("source")
        return (short, str(thumb) if thumb else None)
    except Exception:  # noqa: BLE001
        return ("", None)


def ingest_wikidata_infrastructure(
    client: httpx.Client,
    store: SignalStore,
) -> list[int]:
    """Import dated pre-2005 highways, bridges, towns, parks, and civic landmarks via Wikidata SPARQL."""
    inserted_ids: list[int] = []

    for county_name, county_slug, qid in WIKIDATA_COUNTIES:
        sparql = f"""
        SELECT DISTINCT ?item ?itemLabel ?itemDescription ?inception ?instanceLabel ?image ?article WHERE {{
          ?item wdt:P131 wd:{qid} .
          ?item wdt:P571 ?inception .
          FILTER(YEAR(?inception) >= 1769 && YEAR(?inception) <= 2005)
          OPTIONAL {{ ?item wdt:P31 ?instance . }}
          OPTIONAL {{ ?item wdt:P18 ?image . }}
          OPTIONAL {{
            ?article schema:about ?item ;
                     schema:isPartOf <https://en.wikipedia.org/> .
          }}
          SERVICE wikibase:label {{ bd:serviceParam wikibase:language "en". }}
        }}
        LIMIT 140
        """
        try:
            resp = client.get(
                WIKIDATA_SPARQL,
                params={"query": sparql, "format": "json"},
                headers={"Accept": "application/sparql-results+json"},
                timeout=20.0,
            )
            resp.raise_for_status()
            bindings = resp.json().get("results", {}).get("bindings") or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("Wikidata SPARQL failed for %s: %s", county_name, exc)
            continue

        # Deduplicate by QID (since multiple P31 instance types return multiple rows)
        by_qid: dict[str, dict[str, Any]] = {}
        for b in bindings:
            uri = b.get("item", {}).get("value", "")
            item_qid = uri.rsplit("/", 1)[-1]
            label = b.get("itemLabel", {}).get("value", "")
            if not label or label.startswith("Q"):
                continue
            desc = b.get("itemDescription", {}).get("value", "")
            inst = b.get("instanceLabel", {}).get("value", "")
            inception = b.get("inception", {}).get("value", "")[:10]
            img = b.get("image", {}).get("value")
            article = b.get("article", {}).get("value")

            entry = by_qid.setdefault(
                item_qid,
                {
                    "qid": item_qid,
                    "label": label,
                    "desc": desc,
                    "instances": set(),
                    "inception": inception,
                    "image": img,
                    "article": article,
                },
            )
            if inst:
                entry["instances"].add(inst)
            if img and not entry["image"]:
                entry["image"] = img
            if article and not entry["article"]:
                entry["article"] = article

        # Filter to true physical/civic/highway/town/park evolution items
        filtered: list[dict[str, Any]] = []
        for entry in by_qid.values():
            inst_text = " ".join(entry["instances"])
            blob = f"{entry['label']} {entry['desc']} {inst_text}"
            if WIKIDATA_SKIP_RE.search(blob):
                continue
            if not WIKIDATA_KEEP_RE.search(blob):
                continue
            if not entry["article"]:
                continue
            filtered.append(entry)

        logger.info("Wikidata returned %d filtered pre-2005 civic/infrastructure milestones for %s", len(filtered), county_name)

        # Concurrently enrich with crisp 2-sentence Wikipedia REST summaries
        with ThreadPoolExecutor(max_workers=6) as pool:
            summaries = list(pool.map(lambda e: _fetch_wiki_extract(client, e["article"]), filtered))

        for entry, (wiki_summary, wiki_thumb) in zip(filtered, summaries):
            event_date = entry["inception"]
            if not re.match(r"^\d{4}-\d{2}-\d{2}$", event_date):
                continue
            year = event_date[:4]
            inst_label = ", ".join(sorted(entry["instances"])[:2]) or "Civic Milestone"
            summary = wiki_summary or f"{entry['label']} ({entry['desc'] or inst_label}) established in {county_name} in {year}."
            cat = _classify_historical_category(f"{entry['label']} {entry['desc']} {inst_label} {summary}")
            img_url = _commons_thumb_url(entry["image"]) or wiki_thumb

            hash_key = json.dumps(
                {"source": "wikidata", "county_slug": county_slug, "qid": entry["qid"]},
                sort_keys=True,
            ).encode("utf-8")
            content_hash = hashlib.sha256(hash_key).hexdigest()

            agenda_item = AgendaItem(
                county_name=county_name,
                county_slug=county_slug,
                body_id=0,
                body_name="Historical Archive (Wikidata / Wikipedia)",
                event_id=0,
                event_date=event_date,
                event_item_id=0,
                title=f"{entry['label']} — {summary}",
                matter_id=None,
                matter_file=entry["qid"],
                matter_type=inst_label,
                attachments=[],
            )
            signal = MunicipalSignal(
                category=cat,
                signal_score=8 if any(k in inst_label.lower() for k in ("route", "highway", "bridge", "park", "city", "town")) else 7,
                headline=entry["label"],
                apns=[],
                zoning_change=inst_label.capitalize(),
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
                matched_keywords=["History", "Wikidata"],
                image_url=img_url,
                image_credit="Wikimedia Commons" if img_url else None,
                reference_url=entry["article"],
            )
            if status == "new" and row_id is not None:
                inserted_ids.append(row_id)

    return inserted_ids


def ingest_internet_archive_plans(
    client: httpx.Client,
    store: SignalStore,
    max_per_county: int = 12,
) -> list[int]:
    """Import digitized pre-2002 Monterey & San Mateo General Plans and Highway Reports from Internet Archive."""
    inserted_ids: list[int] = []
    for county_name, county_slug, _ in WIKIDATA_COUNTIES:
        query = (
            f'"{county_name}" AND ("general plan" OR "circulation element" OR "highway" '
            f'OR "coastal plan" OR "transportation plan" OR "master plan") '
            f'AND mediatype:texts AND date:[1920-01-01 TO 2002-12-31]'
        )
        try:
            resp = client.get(
                INTERNET_ARCHIVE_SEARCH,
                params={
                    "q": query,
                    "fl[]": ["identifier", "title", "date", "creator", "description"],
                    "sort[]": "date asc",
                    "rows": "30",
                    "output": "json",
                },
                timeout=15.0,
            )
            resp.raise_for_status()
            docs = resp.json().get("response", {}).get("docs") or []
        except Exception as exc:  # noqa: BLE001
            logger.warning("Internet Archive search failed for %s: %s", county_name, exc)
            continue

        added_here = 0
        seen_titles: set[str] = set()
        for doc in docs:
            if added_here >= max_per_county:
                break
            ident = str(doc.get("identifier") or "").strip()
            title = str(doc.get("title") or "").strip()
            raw_date = str(doc.get("date") or "")[:10]
            if not ident or not title or not re.match(r"^\d{4}", raw_date):
                continue
            if not IA_PLAN_KEYWORDS_RE.search(title):
                continue
            norm_t = title.lower()[:65]
            if norm_t in seen_titles:
                continue
            seen_titles.add(norm_t)

            event_date = raw_date if len(raw_date) == 10 else f"{raw_date[:4]}-01-01"
            creator = doc.get("creator")
            if isinstance(creator, list):
                creator = ", ".join(str(c) for c in creator[:2])
            raw_desc = doc.get("description")
            if isinstance(raw_desc, list):
                raw_desc = " ".join(str(d) for d in raw_desc)
            clean_desc = _strip_wikitext(str(raw_desc or ""))[:260]

            summary = (
                clean_desc
                if len(clean_desc) >= 60
                else (
                    f"Digitized historical planning report published in {event_date[:4]}"
                    + (f" by {creator}" if creator else "")
                    + f" documenting long-range planning and infrastructure in {county_name}."
                )
            )
            cat = _classify_historical_category(f"{title} {summary}")
            ref_url = f"https://archive.org/details/{quote(ident)}"

            hash_key = json.dumps(
                {"source": "internet_archive", "county_slug": county_slug, "identifier": ident},
                sort_keys=True,
            ).encode("utf-8")
            content_hash = hashlib.sha256(hash_key).hexdigest()

            agenda_item = AgendaItem(
                county_name=county_name,
                county_slug=county_slug,
                body_id=0,
                body_name="Digitized Planning Archive (Internet Archive)",
                event_id=0,
                event_date=event_date,
                event_item_id=0,
                title=f"{title} — {summary}",
                matter_id=None,
                matter_file=ident[:32],
                matter_type="Historical Planning Report",
                attachments=[],
            )
            signal = MunicipalSignal(
                category=cat,
                signal_score=7,
                headline=title[:120],
                apns=[],
                zoning_change="Digitized Historical Planning Document",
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
                matched_keywords=["Planning Archive", "Internet Archive"],
                image_url=None,
                image_credit=None,
                reference_url=ref_url,
            )
            if status == "new" and row_id is not None:
                inserted_ids.append(row_id)
                added_here += 1

        logger.info("Imported %d digitized pre-2002 planning reports from Internet Archive for %s", added_here, county_name)

    return inserted_ids


def run_history_import(db_path: Path = Path("data/signals.db")) -> dict[str, int]:
    """Run all three public historical importers and stamp inserted rows ARCHIVE-HISTORY."""
    headers = {
        "User-Agent": "CaliforniaCountyChronicle/1.0 (https://joe-edw.github.io/muni-intel/)",
        "Accept": "application/json",
    }
    with httpx.Client(headers=headers, timeout=20.0, follow_redirects=True) as client, SignalStore(db_path) as store:
        nrhp_ids = ingest_nrhp_landmarks(client, store)
        wd_ids = ingest_wikidata_infrastructure(client, store)
        ia_ids = ingest_internet_archive_plans(client, store)

        all_ids = nrhp_ids + wd_ids + ia_ids
        if all_ids:
            store.stamp_published(all_ids, issue_id=HISTORY_ISSUE_TAG)

    counts = {
        "nrhp": len(nrhp_ids),
        "wikidata": len(wd_ids),
        "internet_archive": len(ia_ids),
        "total": len(all_ids),
    }
    logger.info(
        "Historical import complete: NRHP=%d | Wikidata=%d | Internet Archive=%d | Total=%d (stamped %s)",
        counts["nrhp"],
        counts["wikidata"],
        counts["internet_archive"],
        counts["total"],
        HISTORY_ISSUE_TAG,
    )
    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description="Import 1770s-2005 county history from NRHP, Wikidata, and Internet Archive.")
    parser.add_argument("--db", type=Path, default=Path("data/signals.db"))
    args = parser.parse_args()
    run_history_import(db_path=args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
