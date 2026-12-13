"""Official Caltrans State Highway & Local Bridges importer (Monterey & San Mateo Counties).

Pulls all bridges from Caltrans's live public ArcGIS FeatureServers (sourced from data.ca.gov)
with exact Year Built, Bridge Number, Route/Facility, City, Material/Design, Span Length, and GPS.

All rows are stamped `published_in_issue = 'ARCHIVE-BRIDGES'` so they enrich the public
California County Chronicle without affecting Friday's weekly email/CSV queue.

Usage:
    python -m src.ingest.caltrans_bridges
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx

from src.db.store import SignalStore
from src.extract.analyzer import MunicipalSignal
from src.ingest.legistar import AgendaItem

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("caltrans-bridges")

BRIDGES_ISSUE_TAG = "ARCHIVE-BRIDGES"

CALTRANS_LAYERS: list[tuple[str, str, str]] = [
    (
        "State Highway Bridge",
        "https://caltrans-gis.dot.ca.gov/arcgis/rest/services/CHhighway/State_Highway_Bridges/FeatureServer/0/query",
        "https://data.ca.gov/dataset/state-highway-bridges",
    ),
    (
        "Local County/City Bridge",
        "https://caltrans-gis.dot.ca.gov/arcgis/rest/services/CHhighway/Local_Bridges/FeatureServer/0/query",
        "https://data.ca.gov/dataset/local-bridges",
    ),
]

COUNTY_MAP: dict[str, tuple[str, str]] = {
    "MON": ("Monterey County", "monterey"),
    "SM": ("San Mateo County", "sanmateocounty"),
}

ACRONYM_FIXES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bUs\b"), "US"),
    (re.compile(r"\bSr\b"), "SR"),
    (re.compile(r"\bSh\b"), "SH"),
    (re.compile(r"\bI-(\d+)\b", re.IGNORECASE), r"I-\1"),
    (re.compile(r"\bOc\b"), "Overcrossing"),
    (re.compile(r"\bUc\b"), "Undercrossing"),
    (re.compile(r"\bOh\b"), "Overhead"),
    (re.compile(r"\bUp\b"), "Underpass"),
    (re.compile(r"\bSep\b"), "Separation"),
    (re.compile(r"\bBr\b"), "Bridge"),
    (re.compile(r"\bCr\b"), "Creek"),
    (re.compile(r"\bRd\b"), "Road"),
    (re.compile(r"\bBlvd\b"), "Blvd."),
    (re.compile(r"\bAve\b"), "Ave."),
    (re.compile(r"\bSt\b"), "St."),
    (re.compile(r"\bHwy\b"), "Highway"),
    (re.compile(r"\bN\b"), "North"),
    (re.compile(r"\bS\b"), "South"),
    (re.compile(r"\bE\b"), "East"),
    (re.compile(r"\bW\b"), "West"),
]


def _humanize_caltrans_text(raw: Any) -> str:
    text = str(raw or "").strip()
    if not text or text in ("00000", "0", "NONE", "N/A"):
        return ""
    titled = text.title()
    for pat, repl in ACRONYM_FIXES:
        titled = pat.sub(repl, titled)
    return re.sub(r"\s+", " ", titled).strip()


def _strip_code_prefix(raw: Any) -> str:
    text = str(raw or "").strip()
    if ":" in text:
        text = text.split(":", 1)[1].strip()
    return text


def _fetch_all_features(client: httpx.Client, url: str, where: str) -> list[dict[str, Any]]:
    features: list[dict[str, Any]] = []
    offset = 0
    page_size = 500
    while True:
        resp = client.get(
            url,
            params={
                "where": where,
                "outFields": "*",
                "resultOffset": str(offset),
                "resultRecordCount": str(page_size),
                "f": "json",
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        batch = payload.get("features") or []
        features.extend(batch)
        if not payload.get("exceededTransferLimit") or len(batch) < page_size:
            break
        offset += len(batch)
    return features


def import_caltrans_bridges(db_path: Path = Path("data/signals.db")) -> dict[str, int]:
    """Import all Caltrans State Highway & Local Bridges for Monterey and San Mateo counties."""
    headers = {"User-Agent": "CaliforniaCountyChronicle/1.0 (https://joe-edw.github.io/muni-intel/)"}
    inserted_ids: list[int] = []
    counts_by_layer: dict[str, int] = {}

    with httpx.Client(headers=headers, timeout=25.0, follow_redirects=True) as client, SignalStore(db_path) as store:
        for layer_label, url, dataset_url in CALTRANS_LAYERS:
            features = _fetch_all_features(client, url, "CO IN ('MON','SM')")
            logger.info("Fetched %d %s records from Caltrans GIS", len(features), layer_label)
            layer_added = 0

            for feat in features:
                a = feat.get("attributes") or {}
                co_code = str(a.get("CO") or "").strip().upper()
                if co_code not in COUNTY_MAP:
                    continue
                county_name, county_slug = COUNTY_MAP[co_code]

                bridge_num = str(a.get("BRIDGE") or a.get("OBJECTID") or "").strip()
                yrblt_raw = str(a.get("YRBLT") or "").strip()
                yr_match = re.search(r"(18\d{2}|19\d{2}|20[0-2]\d)", yrblt_raw)
                if not yr_match:
                    continue
                year_built = yr_match.group(1)
                event_date = f"{year_built}-01-01"

                raw_name = _humanize_caltrans_text(a.get("NAME"))
                facility = _humanize_caltrans_text(a.get("FAC"))
                city = _humanize_caltrans_text(a.get("CITY"))
                loc_desc = _humanize_caltrans_text(a.get("LOC"))
                intersec = _humanize_caltrans_text(a.get("INTERSEC"))
                design = _strip_code_prefix(a.get("DESIGN_MAIN") or a.get("DESIGN_MAI"))
                material = _strip_code_prefix(a.get("MATERIAL_MAIN") or a.get("MATERIAL_M"))
                lat = a.get("LAT")
                lon = a.get("LON")

                try:
                    length_m = float(a.get("LENG")) if a.get("LENG") not in (None, "") else None
                except (TypeError, ValueError):
                    length_m = None
                try:
                    deck_m = float(a.get("DECKWIDTH")) if a.get("DECKWIDTH") not in (None, "") else None
                except (TypeError, ValueError):
                    deck_m = None
                try:
                    spans = int(float(a.get("MAINSPANS"))) if a.get("MAINSPANS") not in (None, "") else None
                except (TypeError, ValueError):
                    spans = None

                # Build clean readable title (e.g., "Cordilleras Creek Bridge — State Route 82 (Redwood City)")
                base_name = raw_name or f"Bridge {bridge_num}"
                if "bridge" not in base_name.lower() and not any(
                    w in base_name.lower() for w in ("overcrossing", "undercrossing", "overhead", "underpass", "separation", "viaduct", "tunnel", "culvert")
                ):
                    base_name = f"{base_name} Bridge"

                headline = base_name
                if facility and facility.lower() not in headline.lower():
                    headline = f"{headline} — {facility}"
                if city and city.lower() not in headline.lower():
                    headline = f"{headline} ({city})"

                # Build factual engineering summary
                spec_bits: list[str] = []
                if material and design:
                    spec_bits.append(f"{material} {design}")
                elif design or material:
                    spec_bits.append(design or material)
                if length_m and length_m > 0:
                    length_ft = round(length_m * 3.28084)
                    spec_bits.append(f"length {length_ft:,} ft ({length_m:.1f} m)")
                if spans and spans > 0:
                    spec_bits.append(f"{spans} main span{'s' if spans != 1 else ''}")
                if deck_m and deck_m > 0:
                    deck_ft = round(deck_m * 3.28084)
                    spec_bits.append(f"deck width {deck_ft} ft")

                summary_parts = [
                    f"Caltrans {layer_label} #{bridge_num} built in {year_built}",
                ]
                if facility and intersec and facility.lower() != intersec.lower():
                    summary_parts[0] += f", carrying {facility} over {intersec}"
                elif facility:
                    summary_parts[0] += f" on {facility}"
                if city:
                    summary_parts[0] += f" in {city}"
                summary_parts[0] += "."

                if spec_bits:
                    summary_parts.append(f"Engineering specs: {'; '.join(spec_bits)}.")
                if loc_desc:
                    summary_parts.append(f"Caltrans location: {loc_desc}.")
                if lat and lon:
                    summary_parts.append(f"Coordinates: {float(lat):.4f}, {float(lon):.4f}.")

                summary = " ".join(summary_parts)

                # Reference URL: OpenStreetMap exact pin or Caltrans Open Data page
                ref_url = (
                    f"https://www.openstreetmap.org/?mlat={float(lat):.5f}&mlon={float(lon):.5f}#map=16/{float(lat):.5f}/{float(lon):.5f}"
                    if lat and lon
                    else dataset_url
                )

                hash_key = json.dumps(
                    {"source": "caltrans_bridge", "county_slug": county_slug, "bridge": bridge_num},
                    sort_keys=True,
                ).encode("utf-8")
                content_hash = hashlib.sha256(hash_key).hexdigest()

                agenda_item = AgendaItem(
                    county_name=county_name,
                    county_slug=county_slug,
                    body_id=0,
                    body_name=f"Caltrans Bridge Inventory ({layer_label})",
                    event_id=0,
                    event_date=event_date,
                    event_item_id=0,
                    title=f"{headline} — {summary}",
                    matter_id=None,
                    matter_file=f"Bridge {bridge_num}",
                    matter_type=layer_label,
                    attachments=[],
                )
                signal = MunicipalSignal(
                    category="Public Works / Infrastructure",
                    signal_score=6 if (length_m or 0) < 60 else 8,
                    headline=headline[:130],
                    apns=[],
                    zoning_change=(f"{material} {design}".strip() or layer_label),
                    contract_value_usd=None,
                    key_entities=["Caltrans", county_name],
                    summary=summary,
                    hearing_or_bid_date=event_date,
                    contract_end_date=None,
                    source_quote=summary[:220],
                )

                status, row_id = store.save_signal(
                    item=agenda_item,
                    signal=signal,
                    content_hash=content_hash,
                    matched_keywords=["Bridge", "Caltrans"],
                    image_url=None,
                    image_credit=None,
                    reference_url=ref_url,
                )
                if status == "new" and row_id is not None:
                    inserted_ids.append(row_id)
                    layer_added += 1

            counts_by_layer[layer_label] = layer_added

        if inserted_ids:
            store.stamp_published(inserted_ids, issue_id=BRIDGES_ISSUE_TAG)

    logger.info(
        "Caltrans bridge import complete: %s | Total=%d (stamped %s)",
        counts_by_layer,
        len(inserted_ids),
        BRIDGES_ISSUE_TAG,
    )
    return {**counts_by_layer, "total": len(inserted_ids)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Import Caltrans State & Local Bridges for Monterey & San Mateo.")
    parser.add_argument("--db", type=Path, default=Path("data/signals.db"))
    args = parser.parse_args()
    import_caltrans_bridges(db_path=args.db)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
