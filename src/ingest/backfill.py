"""Multi-decade historical landmark backfill from Legistar /Matters archives (2003-2025).

Usage:
    python -m src.ingest.backfill --start-year 2003 --end-year 2025 --per-year 3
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

from src.db.store import SignalStore
from src.extract.analyzer import MunicipalSignal, SignalCategory
from src.extract.triage import extract_max_dollar_amount
from src.ingest.legistar import AgendaItem, CountyConfig, LegistarClient, load_counties_config

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("chronicle-backfill")

ARCHIVE_ISSUE_TAG = "ARCHIVE-BACKFILL"

# Strict landmark physical-evolution triggers (weighted for selecting top milestones per year)
LANDMARK_RULES: list[tuple[str, int, SignalCategory, re.Pattern[str]]] = [
    ("General Plan", 10, "Zoning / Land Use", re.compile(r"\bgeneral\s+plan\b", re.IGNORECASE)),
    ("EIR", 9, "Environmental / CEQA", re.compile(r"\benvironmental\s+impact\s+report\b|\bfinal\s+eir\b|\bdraft\s+eir\b", re.IGNORECASE)),
    ("Bridge", 9, "Public Works / Infrastructure", re.compile(r"\bbridge\s+(?:replacement|rehabilitation|seismic|project|construction)\b|\bdavis\s+road\s+bridge\b", re.IGNORECASE)),
    ("Highway / Corridor", 9, "Public Works / Infrastructure", re.compile(r"\b(?:highway|state\s+route|route)\s+(?:1|68|92|101|156|183|84|280)\b|\broundabout\b|\binterchange\b", re.IGNORECASE)),
    ("Historic Resource", 9, "Zoning / Land Use", re.compile(r"\bregister\s+of\s+historic\b|\bhistoric\s+(?:landmark|preservation|courthouse|resource)\b", re.IGNORECASE)),
    ("Housing Element", 8, "Zoning / Land Use", re.compile(r"\bhousing\s+element\b|\bspecific\s+plan\b|\blocal\s+coastal\s+program\b", re.IGNORECASE)),
    ("Major Subdivision", 8, "Commercial Development", re.compile(r"\bvesting\s+tentative\s+map\b|\bmajor\s+subdivision\b|\bmaster\s+plan\b", re.IGNORECASE)),
    ("Public Facility", 8, "Public Works / Infrastructure", re.compile(r"\bcounty\s+office\s+building\b|\bcourthouse\b|\bnew\s+library\b|\bcommunity\s+center\b|\bsolar\s+project\b", re.IGNORECASE)),
    ("Watershed / Coast", 8, "Environmental / CEQA", re.compile(r"\bpajaro\s+river\b|\bpoint\s+lobos\b|\bmoss\s+landing\b|\bpescadero\b|\bcarmel\s+river\b|\bflood\s+control\b", re.IGNORECASE)),
    ("Rezone / Coastal", 7, "Zoning / Land Use", re.compile(r"\brezon(?:e|ing)\b|\bcoastal\s+development\s+permit\b|\bmitigated\s+negative\s+declaration\b", re.IGNORECASE)),
]

NOISE_EXCLUDE_RE = re.compile(
    r"\bpledge\s+of\s+allegiance\b|\bminutes\b|\bclosed\s+session\b|\bceremonial\b"
    r"|\bproclamation\b|\bcommending\b|\bhonoring\b|\brecognizing\b|\bstars\s+awards\b"
    r"|\bconference\s+with\s+legal\s+counsel\b|\bpersonnel\b|\bappointment\s+of\b"
    r"|\bmeasure\s+k\b|\bdiscretionary\s+funds\b|\bshredding\b|\btoxicology\b",
    re.IGNORECASE,
)


def _clean_whitespace(text: str | None) -> str:
    if not text:
        return ""
    return re.sub(r"\s+", " ", text).strip()


def _make_clean_headline(raw_title: str, matter_name: str | None) -> str:
    """Distill a readable editorial headline from a Legistar historical MatterTitle/MatterName."""
    candidate = _clean_whitespace(matter_name) or _clean_whitespace(raw_title)
    # Strip boilerplate leading verbs like "a. Adopt a resolution to..."
    candidate = re.sub(r"^(?:[a-z]\.\s*)?(?:adopt\s+a\s+resolution\s+(?:to\s+)?|consider\s+|public\s+hearing\s+to\s+consider\s+|approve\s+and\s+authorize\s+)", "", candidate, flags=re.IGNORECASE)
    # Trim overly long titles at sentence or word boundary
    first_sentence = re.split(r"(?<=[.!?])\s+", candidate)[0].strip()
    if 25 <= len(first_sentence) <= 120:
        return first_sentence.rstrip(".")
    if len(candidate) <= 115:
        return candidate.rstrip(".")
    return candidate[:112].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"


def _make_clean_summary(raw_title: str, body_name: str, intro_date: str, matter_type: str | None) -> str:
    cleaned = _clean_whitespace(raw_title)
    if len(cleaned) > 360:
        cleaned = cleaned[:357].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
    if len(cleaned) >= 80:
        return cleaned
    mtype = matter_type or "legislative matter"
    return f"Historical {mtype.lower()} recorded by {body_name} on {intro_date}: {cleaned}"


def score_landmark_matter(matter: dict[str, Any]) -> tuple[int, SignalCategory, list[str]] | None:
    """Score a raw Legistar Matter for historical chronicle significance."""
    title = _clean_whitespace(matter.get("MatterTitle"))
    name = _clean_whitespace(matter.get("MatterName"))
    mtype = _clean_whitespace(matter.get("MatterTypeName"))
    combined = f"{title}\n{name}"
    if len(combined.strip()) < 35:
        return None
    if NOISE_EXCLUDE_RE.search(f"{mtype}\n{combined}"):
        return None

    best_score = 0
    best_cat: SignalCategory = "Zoning / Land Use"
    matched_labels: list[str] = []

    for label, weight, category, pattern in LANDMARK_RULES:
        if pattern.search(combined):
            matched_labels.append(label)
            if weight > best_score:
                best_score = weight
                best_cat = category

    if not matched_labels:
        return None

    # Boost slightly if multiple landmark triggers or large dollar figure appear
    dollars = extract_max_dollar_amount(combined)
    if dollars is not None and dollars >= 1_000_000:
        best_score = min(10, best_score + 1)
    if len(matched_labels) >= 2:
        best_score = min(10, best_score + 1)

    return (best_score, best_cat, matched_labels)


def _fetch_year_matters(
    client: LegistarClient,
    slug: str,
    year: int,
    top: int = 250,
) -> list[dict[str, Any]]:
    odata_filter = (
        f"MatterIntroDate ge datetime'{year}-01-01' "
        f"and MatterIntroDate lt datetime'{year + 1}-01-01'"
    )
    try:
        data = client._get_json(
            f"{slug}/Matters",
            params={
                "$filter": odata_filter,
                "$orderby": "MatterIntroDate desc",
                "$top": str(top),
            },
        )
        return data if isinstance(data, list) else []
    except Exception as exc:  # noqa: BLE001
        logger.warning("Skipping %s year %d (%s)", slug, year, exc)
        return []


def backfill_county_history(
    county: CountyConfig,
    store: SignalStore,
    client: LegistarClient,
    start_year: int = 2003,
    end_year: int = 2025,
    per_year: int = 3,
) -> int:
    """Backfill top landmark physical-evolution matters across [start_year, end_year]."""
    years = list(range(start_year, end_year + 1))
    logger.info(
        "Backfilling %s (%s) across %d-%d (up to %d landmarks/year)...",
        county.name,
        county.legistar_slug,
        start_year,
        end_year,
        per_year,
    )

    with ThreadPoolExecutor(max_workers=5) as pool:
        year_results = list(
            pool.map(
                lambda yr: (yr, _fetch_year_matters(client, county.legistar_slug, yr)),
                years,
            )
        )

    inserted_ids: list[int] = []
    for yr, matters in year_results:
        if not matters:
            continue

        scored_candidates: list[tuple[int, float, dict[str, Any], SignalCategory, list[str]]] = []
        seen_titles: set[str] = set()
        for matter in matters:
            scored = score_landmark_matter(matter)
            if scored is None:
                continue
            score, cat, labels = scored
            raw_title = _clean_whitespace(matter.get("MatterTitle") or matter.get("MatterName"))
            norm_key = raw_title[:80].lower()
            if norm_key in seen_titles:
                continue
            seen_titles.add(norm_key)
            dollars = extract_max_dollar_amount(raw_title) or 0.0
            scored_candidates.append((score, dollars, matter, cat, labels))

        if not scored_candidates:
            continue

        scored_candidates.sort(key=lambda t: (-t[0], -t[1]))
        chosen = scored_candidates[:per_year]

        for score, dollars, matter, cat, labels in chosen:
            matter_id = matter.get("MatterId")
            intro_date = str(matter.get("MatterIntroDate") or f"{yr}-06-15")[:10]
            raw_title = _clean_whitespace(matter.get("MatterTitle") or matter.get("MatterName"))
            matter_name = _clean_whitespace(matter.get("MatterName"))
            matter_file = matter.get("MatterFile")
            body_name = _clean_whitespace(matter.get("MatterBodyName")) or "Board of Supervisors"
            body_id = int(matter.get("MatterBodyId") or 138)
            matter_type = _clean_whitespace(matter.get("MatterTypeName")) or "Historical Matter"

            # Deterministic content hash for idempotent backfill deduplication
            hash_payload = json.dumps(
                {
                    "backfill": True,
                    "county_slug": county.legistar_slug,
                    "matter_id": matter_id,
                    "intro_date": intro_date,
                    "title": raw_title,
                },
                sort_keys=True,
                ensure_ascii=True,
            ).encode("utf-8")
            content_hash = hashlib.sha256(hash_payload).hexdigest()

            agenda_item = AgendaItem(
                county_name=county.name,
                county_slug=county.legistar_slug,
                body_id=body_id,
                body_name=body_name,
                event_id=0,
                event_date=intro_date,
                event_item_id=int(matter_id or 0),
                title=raw_title,
                matter_id=int(matter_id) if matter_id is not None else None,
                matter_file=str(matter_file) if matter_file else None,
                matter_name=matter_name or None,
                matter_type=matter_type,
                matter_status=_clean_whitespace(matter.get("MatterStatusName")) or None,
                is_consent_calendar=False,
                attachments=[],
            )

            headline = _make_clean_headline(raw_title, matter_name)
            summary = _make_clean_summary(raw_title, body_name, intro_date, matter_type)
            signal = MunicipalSignal(
                category=cat,
                signal_score=max(6, min(10, score)),
                headline=headline,
                apns=[],
                zoning_change=(
                    f"{matter_type} ({', '.join(labels)})"
                    if cat in ("Zoning / Land Use", "Environmental / CEQA", "Commercial Development")
                    else None
                ),
                contract_value_usd=dollars if dollars > 0 else None,
                key_entities=[county.name],
                summary=summary,
                hearing_or_bid_date=intro_date,
                contract_end_date=None,
                source_quote=raw_title[:220],
            )

            status, row_id = store.save_signal(
                item=agenda_item,
                signal=signal,
                content_hash=content_hash,
                matched_keywords=labels,
            )
            if status in ("new", "update") and row_id is not None:
                inserted_ids.append(row_id)

    # Stamp historical rows with ARCHIVE-BACKFILL so they enrich the Chronicle
    # without polluting Friday's weekly unpublished email/CSV!
    if inserted_ids:
        store.stamp_published(inserted_ids, issue_id=ARCHIVE_ISSUE_TAG)

    logger.info(
        "%s (%s): stored %d historical landmark milestones (stamped %s)",
        county.name,
        county.legistar_slug,
        len(inserted_ids),
        ARCHIVE_ISSUE_TAG,
    )
    return len(inserted_ids)


def run_backfill(
    config_path: Path = Path("config/counties.yaml"),
    db_path: Path = Path("data/signals.db"),
    start_year: int = 2003,
    end_year: int = 2025,
    per_year: int = 3,
) -> int:
    counties = load_counties_config(config_path)
    total_inserted = 0
    with LegistarClient() as client, SignalStore(db_path) as store:
        for county in counties:
            total_inserted += backfill_county_history(
                county=county,
                store=store,
                client=client,
                start_year=start_year,
                end_year=end_year,
                per_year=per_year,
            )
    return total_inserted


def main() -> int:
    parser = argparse.ArgumentParser(description="Backfill multi-decade landmark milestones from Legistar.")
    parser.add_argument("--config", type=Path, default=Path("config/counties.yaml"))
    parser.add_argument("--db", type=Path, default=Path("data/signals.db"))
    parser.add_argument("--start-year", type=int, default=2003)
    parser.add_argument("--end-year", type=int, default=2025)
    parser.add_argument("--per-year", type=int, default=3)
    args = parser.parse_args()

    total = run_backfill(
        config_path=args.config,
        db_path=args.db,
        start_year=args.start_year,
        end_year=args.end_year,
        per_year=args.per_year,
    )
    logger.info("Total historical landmarks added across all counties: %d", total)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
