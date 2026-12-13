"""Build the All-58-County California Civil Engineering Atlas (`docs/data/ca/`).

Ingests four authoritative, zero-key public datasets across all 58 California counties:
1. Caltrans State Highway & Local Bridge Inventories (~25,862 official bridges with GPS & specs)
2. USACE National Inventory of Dams (~1,534 California dams & reservoirs with height, storage & GPS)
3. Curated Statewide Iconic California Civil Landmarks & Highway Histories (Wikipedia + Wikimedia photos + GPS)
4. Deep Monterey & San Mateo county records from `data/signals.db` (NRHP, plans, Legistar & Internet Archive)

Outputs lightweight, lazy-loaded county shards (`docs/data/ca/<county_slug>.js`) plus a fast
statewide index (`docs/data/ca/index.js` & `docs/data/ca/index.json`) so GitHub Pages AND local
`file://` browsing load instantaneously while keeping `data/signals.db` lean for Friday's cron.

Usage:
    python -m src.ingest.california_atlas
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from src.db.store import SignalStore
from src.render.site import (
    ASSET_BUCKETS,
    SUB_BUCKETS,
    _to_chronicle_models,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("ca-atlas")

USER_AGENT = "CivilAtlas/3.0 (https://github.com/joe-edw/muni-intel)"

STATE_BRIDGES_URL = (
    "https://caltrans-gis.dot.ca.gov/arcgis/rest/services/CHhighway/"
    "State_Highway_Bridges/FeatureServer/0/query"
)
LOCAL_BRIDGES_URL = (
    "https://caltrans-gis.dot.ca.gov/arcgis/rest/services/CHhighway/"
    "Local_Bridges/FeatureServer/0/query"
)
USACE_NID_URL = (
    "https://geospatial.sec.usace.army.mil/dls/rest/services/NID/"
    "National_Inventory_of_Dams_Public_Service/FeatureServer/0/query"
)
WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"

# Complete Registry of All 58 California Counties: Caltrans CO -> (Full Name, slug, Region)
CA_COUNTIES: dict[str, tuple[str, str, str]] = {
    "ALA": ("Alameda County", "alameda", "Bay Area"),
    "ALP": ("Alpine County", "alpine", "Sierra & Gold Country"),
    "AMA": ("Amador County", "amador", "Sierra & Gold Country"),
    "BUT": ("Butte County", "butte", "Northern California"),
    "CAL": ("Calaveras County", "calaveras", "Sierra & Gold Country"),
    "CC": ("Contra Costa County", "contra_costa", "Bay Area"),
    "COL": ("Colusa County", "colusa", "Sacramento Valley"),
    "DN": ("Del Norte County", "del_norte", "Northern California"),
    "ED": ("El Dorado County", "el_dorado", "Sierra & Gold Country"),
    "FRE": ("Fresno County", "fresno", "Central Valley"),
    "GLE": ("Glenn County", "glenn", "Northern California"),
    "HUM": ("Humboldt County", "humboldt", "Northern California"),
    "IMP": ("Imperial County", "imperial", "Southern California"),
    "INY": ("Inyo County", "inyo", "Sierra & Gold Country"),
    "KER": ("Kern County", "kern", "Central Valley"),
    "KIN": ("Kings County", "kings", "Central Valley"),
    "LA": ("Los Angeles County", "los_angeles", "Southern California"),
    "LAK": ("Lake County", "lake", "Northern California"),
    "LAS": ("Lassen County", "lassen", "Northern California"),
    "MAD": ("Madera County", "madera", "Central Valley"),
    "MEN": ("Mendocino County", "mendocino", "Northern California"),
    "MER": ("Merced County", "merced", "Central Valley"),
    "MNO": ("Mono County", "mono", "Sierra & Gold Country"),
    "MOD": ("Modoc County", "modoc", "Northern California"),
    "MON": ("Monterey County", "monterey", "Central Coast"),
    "MPA": ("Mariposa County", "mariposa", "Sierra & Gold Country"),
    "MRN": ("Marin County", "marin", "Bay Area"),
    "NAP": ("Napa County", "napa", "Bay Area"),
    "NEV": ("Nevada County", "nevada", "Sierra & Gold Country"),
    "ORA": ("Orange County", "orange", "Southern California"),
    "PLA": ("Placer County", "placer", "Sierra & Gold Country"),
    "PLU": ("Plumas County", "plumas", "Northern California"),
    "RIV": ("Riverside County", "riverside", "Southern California"),
    "SAC": ("Sacramento County", "sacramento", "Sacramento Valley"),
    "SB": ("Santa Barbara County", "santa_barbara", "Central Coast"),
    "SBD": ("San Bernardino County", "san_bernardino", "Southern California"),
    "SBT": ("San Benito County", "san_benito", "Central Coast"),
    "SCL": ("Santa Clara County", "santa_clara", "Bay Area"),
    "SCR": ("Santa Cruz County", "santa_cruz", "Central Coast"),
    "SD": ("San Diego County", "san_diego", "Southern California"),
    "SF": ("San Francisco County", "san_francisco", "Bay Area"),
    "SHA": ("Shasta County", "shasta", "Northern California"),
    "SIE": ("Sierra County", "sierra", "Sierra & Gold Country"),
    "SIS": ("Siskiyou County", "siskiyou", "Northern California"),
    "SJ": ("San Joaquin County", "san_joaquin", "Central Valley"),
    "SLO": ("San Luis Obispo County", "san_luis_obispo", "Central Coast"),
    "SM": ("San Mateo County", "san_mateo", "Bay Area"),
    "SOL": ("Solano County", "solano", "Bay Area"),
    "SON": ("Sonoma County", "sonoma", "Bay Area"),
    "STA": ("Stanislaus County", "stanislaus", "Central Valley"),
    "SUT": ("Sutter County", "sutter", "Sacramento Valley"),
    "TEH": ("Tehama County", "tehama", "Northern California"),
    "TRI": ("Trinity County", "trinity", "Northern California"),
    "TUL": ("Tulare County", "tulare", "Central Valley"),
    "TUO": ("Tuolumne County", "tuolumne", "Sierra & Gold Country"),
    "VEN": ("Ventura County", "ventura", "Southern California"),
    "YOL": ("Yolo County", "yolo", "Sacramento Valley"),
    "YUB": ("Yuba County", "yuba", "Sacramento Valley"),
}

NAME_TO_META: dict[str, tuple[str, str, str]] = {
    full.lower(): (full, slug, region) for full, slug, region in CA_COUNTIES.values()
}
SHORT_NAME_TO_META: dict[str, tuple[str, str, str]] = {
    full.replace(" County", "").lower(): (full, slug, region)
    for full, slug, region in CA_COUNTIES.values()
}

# Iconic Statewide California Civil Engineering Landmarks (Wikipedia Title, Caltrans CO, bucket_key, sub_key)
STATEWIDE_ICONS: list[tuple[str, str, str, str]] = [
    # Major Bridges
    ("Golden Gate Bridge", "SF", "bridges", "bridges_bay"),
    ("San Francisco–Oakland Bay Bridge", "SF", "bridges", "bridges_bay"),
    ("Carquinez Bridge", "CC", "bridges", "bridges_bay"),
    ("Benicia–Martinez Bridge", "CC", "bridges", "bridges_bay"),
    ("Richmond–San Rafael Bridge", "MRN", "bridges", "bridges_bay"),
    ("Antioch Bridge", "CC", "bridges", "bridges_bay"),
    ("San Mateo–Hayward Bridge", "SM", "bridges", "bridges_bay"),
    ("Dumbarton Bridge (California)", "SM", "bridges", "bridges_bay"),
    ("Vincent Thomas Bridge", "LA", "bridges", "bridges_bay"),
    ("Long Beach International Gateway", "LA", "bridges", "bridges_bay"),
    ("San Diego–Coronado Bridge", "SD", "bridges", "bridges_bay"),
    ("Foresthill Bridge", "PLA", "bridges", "bridges_local"),
    ("Sundial Bridge", "SHA", "bridges", "bridges_local"),
    ("Tower Bridge (California)", "SAC", "bridges", "bridges_historic"),
    ("Colorado Street Bridge (Pasadena, California)", "LA", "bridges", "bridges_historic"),
    ("Sixth Street Viaduct", "LA", "bridges", "bridges_local"),
    ("Cold Spring Canyon Arch Bridge", "SB", "bridges", "bridges_hwy1"),
    ("Bixby Bridge", "MON", "bridges", "bridges_hwy1"),
    ("Rio Vista Bridge", "SOL", "bridges", "bridges_local"),
    ("I Street Bridge", "SAC", "bridges", "bridges_historic"),
    ("Bidwell Bar Bridge", "BUT", "bridges", "bridges_local"),
    ("Fernbridge, California", "HUM", "bridges", "bridges_historic"),
    ("Samoa Bridge", "HUM", "bridges", "bridges_bay"),
    ("Gaviota Gorge Tunnel", "SB", "highways", "hwy_us101"),
    # Highways & Tunnels
    ("Arroyo Seco Parkway", "LA", "highways", "hwy_us101"),
    ("Caldecott Tunnel", "ALA", "highways", "hwy_peninsula"),
    ("Robin Williams Tunnel", "MRN", "highways", "hwy_us101"),
    ("Yerba Buena Tunnel", "SF", "highways", "hwy_peninsula"),
    ("Robert C. Levy Tunnel", "SF", "highways", "hwy_peninsula"),
    ("Tom Lantos Tunnels", "SM", "highways", "hwy_sr1"),
    ("California State Route 1", "MON", "highways", "hwy_sr1"),
    ("U.S. Route 101 in California", "LA", "highways", "hwy_us101"),
    ("Interstate 5 in California", "SAC", "highways", "hwy_us101"),
    ("Interstate 80 in California", "SAC", "highways", "hwy_peninsula"),
    ("Interstate 10 in California", "LA", "highways", "hwy_us101"),
    ("Interstate 405 (California)", "LA", "highways", "hwy_us101"),
    ("Interstate 280 (California)", "SM", "highways", "hwy_peninsula"),
    ("California State Route 99", "FRE", "highways", "hwy_monterey"),
    ("Four Level Interchange", "LA", "highways", "hwy_us101"),
    ("Judge Harry Pregerson Interchange", "LA", "highways", "hwy_us101"),
    ("MacArthur Maze", "ALA", "highways", "hwy_peninsula"),
    ("Cajon Pass", "SBD", "highways", "hwy_us101"),
    ("Donner Pass", "NEV", "highways", "hwy_peninsula"),
    ("Grapevine, California", "KER", "highways", "hwy_us101"),
    # Dams, Aqueducts, Wharves & Lighthouses
    ("Oroville Dam", "BUT", "wharves_water", "water_dams"),
    ("Shasta Dam", "SHA", "wharves_water", "water_dams"),
    ("O'Shaughnessy Dam (California)", "TUO", "wharves_water", "water_dams"),
    ("Folsom Dam", "SAC", "wharves_water", "water_dams"),
    ("New Melones Dam", "CAL", "wharves_water", "water_dams"),
    ("New Don Pedro Dam", "TUO", "wharves_water", "water_dams"),
    ("Pine Flat Dam", "FRE", "wharves_water", "water_dams"),
    ("Friant Dam", "FRE", "wharves_water", "water_dams"),
    ("Monticello Dam", "NAP", "wharves_water", "water_dams"),
    ("Mulholland Dam", "LA", "wharves_water", "water_dams"),
    ("Sepulveda Dam", "LA", "wharves_water", "water_dams"),
    ("Prado Dam", "RIV", "wharves_water", "water_dams"),
    ("Diamond Valley Lake", "RIV", "wharves_water", "water_dams"),
    ("Lower Crystal Springs Dam", "SM", "wharves_water", "water_dams"),
    ("San Luis Dam", "MER", "wharves_water", "water_dams"),
    ("Los Angeles Aqueduct", "INY", "wharves_water", "water_dams"),
    ("California Aqueduct", "KER", "wharves_water", "water_dams"),
    ("Colorado River Aqueduct", "RIV", "wharves_water", "water_dams"),
    ("Port of Los Angeles", "LA", "wharves_water", "water_wharves"),
    ("Port of Long Beach", "LA", "wharves_water", "water_wharves"),
    ("Port of Oakland", "ALA", "wharves_water", "water_wharves"),
    ("Santa Monica Pier", "LA", "wharves_water", "water_wharves"),
    ("Huntington Beach Pier", "ORA", "wharves_water", "water_wharves"),
    ("Santa Cruz Wharf", "SCR", "wharves_water", "water_wharves"),
    ("Stearns Wharf", "SB", "wharves_water", "water_wharves"),
    ("Fisherman's Wharf (Monterey, California)", "MON", "wharves_water", "water_wharves"),
    ("Point Reyes Lighthouse", "MRN", "wharves_water", "water_lights"),
    ("Old Point Loma Lighthouse", "SD", "wharves_water", "water_lights"),
    ("Point Arena Light", "MEN", "wharves_water", "water_lights"),
    ("Point Bonita Lighthouse", "MRN", "wharves_water", "water_lights"),
    ("Point Cabrillo Light", "MEN", "wharves_water", "water_lights"),
    ("Pigeon Point Lighthouse", "SM", "wharves_water", "water_lights"),
    ("Point Sur Lighthouse", "MON", "wharves_water", "water_lights"),
    ("Alcatraz Island Lighthouse", "SF", "wharves_water", "water_lights"),
    # Airports, Transit & Major Civic Works
    ("Los Angeles International Airport", "LA", "buildings", "civic_aviation"),
    ("San Francisco International Airport", "SM", "buildings", "civic_aviation"),
    ("San Diego International Airport", "SD", "buildings", "civic_aviation"),
    ("Oakland International Airport", "ALA", "buildings", "civic_aviation"),
    ("San Jose International Airport", "SCL", "buildings", "civic_aviation"),
    ("Sacramento International Airport", "SAC", "buildings", "civic_aviation"),
    ("John Wayne Airport", "ORA", "buildings", "civic_aviation"),
    ("Fresno Yosemite International Airport", "FRE", "buildings", "civic_aviation"),
    ("Los Angeles Union Station", "LA", "buildings", "civic_aviation"),
    ("Salesforce Transit Center", "SF", "buildings", "civic_aviation"),
    ("San Francisco Ferry Building", "SF", "buildings", "civic_aviation"),
    ("Bay Area Rapid Transit", "ALA", "buildings", "civic_aviation"),
    ("San Francisco cable car system", "SF", "buildings", "civic_aviation"),
    ("Tehachapi Loop", "KER", "buildings", "civic_aviation"),
    ("California State Capitol", "SAC", "buildings", "civic_public"),
    ("Los Angeles City Hall", "LA", "buildings", "civic_public"),
    ("San Francisco City Hall", "SF", "buildings", "civic_public"),
    ("Santa Barbara County Courthouse", "SB", "buildings", "civic_public"),
    ("Griffith Observatory", "LA", "buildings", "civic_public"),
    ("Sutro Tower", "SF", "buildings", "civic_public"),
    ("Mount Wilson Observatory", "LA", "buildings", "civic_public"),
    ("Palomar Observatory", "SD", "buildings", "civic_public"),
    ("Lick Observatory", "SCL", "buildings", "civic_public"),
    ("Diablo Canyon Power Plant", "SLO", "buildings", "civic_aviation"),
    ("Hearst Castle", "SLO", "buildings", "civic_heritage"),
    ("Mission Santa Barbara", "SB", "buildings", "civic_heritage"),
    ("Mission San Juan Capistrano", "ORA", "buildings", "civic_heritage"),
    ("Mission San Diego de Alcalá", "SD", "buildings", "civic_heritage"),
    ("Mission San Francisco de Asís", "SF", "buildings", "civic_heritage"),
    ("Mission San Luis Rey de Francia", "SD", "buildings", "civic_heritage"),
]

YEAR_RE = re.compile(r"\b(17\d{2}|18\d{2}|19\d{2}|20[0-2]\d)\b")
BUILT_YEAR_RE = re.compile(
    r"(?:built|completed|opened|constructed|established|founded|dedicated|erected)\s+(?:in\s+|between\s+)?(17\d{2}|18\d{2}|19\d{2}|20[0-2]\d)",
    re.IGNORECASE,
)


def _clean_title(val: str | None) -> str:
    if not val:
        return ""
    text = re.sub(r"\s+", " ", str(val)).strip()
    if text.isupper():
        text = text.title()
    for pat, rep in (
        (r"\bSr\b", "SR"),
        (r"\bUs\b", "US"),
        (r"\bI-(\d+)", r"I-\1"),
        (r"\bOc\b", "Overcrossing"),
        (r"\bUc\b", "Undercrossing"),
        (r"\bOh\b", "Overhead"),
        (r"\bUp\b", "Underpass"),
        (r"\bSep\b", "Separation"),
        (r"\bCrk?\b", "Creek"),
        (r"\bRiv\b", "River"),
        (r"\bRd\b", "Road"),
        (r"\bAve\b", "Avenue"),
        (r"\bBlvd\b", "Boulevard"),
        (r"\bHwy\b", "Highway"),
        (r"\bNb\b", "NB"),
        (r"\bSb\b", "SB"),
        (r"\bEb\b", "EB"),
        (r"\bWb\b", "WB"),
    ):
        text = re.sub(pat, rep, text)
    return text


def _year_to_era(yr: int) -> str:
    if yr < 1900:
        return "1700–1899"
    if yr < 1950:
        return "1900–1949"
    if yr < 2000:
        return "1950–1999"
    if yr < 2010:
        return "2000s"
    if yr < 2020:
        return "2010s"
    return "2020s"


def _classify_bridge_sub(name: str, fac: str, feat: str, yr: int, is_state: bool) -> str:
    blob = f"{name} {fac} {feat}".lower()
    if any(k in blob for k in ("bay bridge", "golden gate", "san mateo-hayward", "dumbarton", "carquinez", "benicia", "richmond-san rafael", "coronado", "vincent thomas", "antioch", "bayshore", "sf bay", "slough", "harbor", "estuary")):
        return "bridges_bay"
    if any(k in blob for k in ("state route 1", "highway 1", "sr 1", "sr-1", "route 001", "bixby", "cabrillo", "pacific coast")):
        return "bridges_hwy1"
    if yr < 1950:
        return "bridges_historic"
    if is_state or any(k in blob for k in ("101", "i-5", "i-10", "i-80", "i-280", "i-405", "overcrossing", "separation", "interchange", "freeway")):
        return "bridges_us101"
    return "bridges_local"


def _infer_bridge_struct(struct_desc: str) -> str:
    low = struct_desc.lower()
    if "arch" in low:
        return "arch"
    if "truss" in low:
        return "truss"
    if "box" in low or "girder" in low or "stringer" in low or "slab" in low:
        return "girder"
    return "bridge"


def fetch_all_caltrans_bridges(client: httpx.Client) -> list[dict[str, Any]]:
    """Paginate all ~25,862 California State & Local bridges across all 58 counties."""
    records: list[dict[str, Any]] = []
    sources = [
        (STATE_BRIDGES_URL, True, "Caltrans State Highway Bridge Inventory"),
        (LOCAL_BRIDGES_URL, False, "Caltrans Local County/City Bridge Inventory"),
    ]

    for url, is_state, source_label in sources:
        offset = 0
        batch_size = 2000
        fetched_here = 0
        while True:
            resp = client.get(
                url,
                params={
                    "where": "1=1",
                    "outFields": "*",
                    "returnGeometry": "false",
                    "resultOffset": str(offset),
                    "resultRecordCount": str(batch_size),
                    "f": "json",
                },
                timeout=40.0,
            )
            resp.raise_for_status()
            data = resp.json()
            feats = data.get("features") or []
            if not feats:
                break

            for feat in feats:
                a = feat.get("attributes") or {}
                co = str(a.get("CO") or "").strip().upper()
                if co not in CA_COUNTIES:
                    continue
                county_name, county_slug, _ = CA_COUNTIES[co]
                yr_match = re.search(r"(18\d{2}|19\d{2}|20[0-2]\d)", str(a.get("YRBLT") or ""))
                if not yr_match:
                    continue
                yr = int(yr_match.group(1))

                bridge_no = str(a.get("BRIDGE") or a.get("OBJECTID") or "").strip()
                raw_name = _clean_title(a.get("NAME"))
                fac = _clean_title(a.get("FAC"))
                intersec = _clean_title(a.get("INTERSEC"))
                city = _clean_title(a.get("CITY"))
                loc = _clean_title(a.get("LOC"))

                design_raw = str(a.get("DESIGN_MAIN") or a.get("DESIGN_MAI") or "").strip()
                mat_raw = str(a.get("MATERIAL_MAIN") or a.get("MATERIAL_M") or "").strip()
                design = design_raw.split(":", 1)[1].strip() if ":" in design_raw else design_raw
                material = mat_raw.split(":", 1)[1].strip() if ":" in mat_raw else mat_raw
                struct_desc = " ".join(p for p in (material, design) if p).strip() or "Bridge Structure"

                headline = raw_name or (f"{fac} over {intersec}" if fac and intersec else f"Bridge #{bridge_no}")
                if city and city.lower() not in headline.lower() and city.lower() not in ("unincorporated", "00000", "0"):
                    headline = f"{headline} ({city})"

                length_ft_num: int | None = None
                length_ft_str: str | None = None
                try:
                    val_m = float(a.get("LENG") or 0)
                    if val_m > 0:
                        length_ft_num = int(round(val_m * 3.28084))
                        length_ft_str = f"{length_ft_num:,}"
                except (TypeError, ValueError):
                    pass

                deck_ft_str: str | None = None
                try:
                    dk_m = float(a.get("DECKWIDTH") or 0)
                    if dk_m > 0:
                        deck_ft_str = f"{int(round(dk_m * 3.28084)):,}"
                except (TypeError, ValueError):
                    pass

                spans_num: int | None = None
                try:
                    sp = int(float(a.get("MAINSPANS") or 0))
                    if sp > 0:
                        spans_num = sp
                except (TypeError, ValueError):
                    pass

                yr_recon: str | None = None
                rc_match = re.search(r"(18\d{2}|19\d{2}|20[0-2]\d)", str(a.get("YRRECON") or ""))
                if rc_match and int(rc_match.group(1)) != yr:
                    yr_recon = rc_match.group(1)

                lat: float | None = None
                lon: float | None = None
                try:
                    la = float(a.get("LAT"))
                    lo = float(a.get("LON"))
                    if 32.0 <= la <= 42.5 and -125.0 <= lo <= -113.5:
                        lat, lon = round(la, 5), round(lo, 5)
                except (TypeError, ValueError):
                    pass

                sub_key = _classify_bridge_sub(headline, fac, intersec, yr, is_state)
                sub_label = dict((k, lbl) for k, lbl, _ in SUB_BUCKETS["bridges"])[sub_key]

                parts = [f"Caltrans {'State Highway' if is_state else 'Local'} Bridge #{bridge_no} built in {yr}"]
                if yr_recon:
                    parts[0] += f" (reconstructed {yr_recon})"
                if fac and intersec:
                    parts[0] += f", carrying {fac} over {intersec}"
                elif fac:
                    parts[0] += f" on {fac}"
                if city and city.lower() not in ("unincorporated", "00000", "0"):
                    parts[0] += f" in {city}"
                parts[0] += "."

                specs = [struct_desc]
                if length_ft_str:
                    specs.append(f"length {length_ft_str} ft")
                if spans_num:
                    specs.append(f"{spans_num} main span{'s' if spans_num != 1 else ''}")
                if deck_ft_str:
                    specs.append(f"deck width {deck_ft_str} ft")
                parts.append("Specs: " + "; ".join(specs) + ".")
                if loc:
                    parts.append(f"Location: {loc}.")

                ref_url = (
                    f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=16/{lat}/{lon}"
                    if lat is not None and lon is not None
                    else "https://data.ca.gov/dataset/caltrans-bridge-data"
                )

                records.append(
                    {
                        "id": f"br-{co.lower()}-{a.get('OBJECTID')}-{'s' if is_state else 'l'}",
                        "county_slug": county_slug,
                        "county_name": county_name,
                        "body_name": source_label,
                        "event_date": f"{yr}-01-01",
                        "event_date_display": str(yr),
                        "year": str(yr),
                        "year_int": yr,
                        "year_reconstructed": yr_recon,
                        "bridge_no": bridge_no,
                        "length_ft": length_ft_str,
                        "length_ft_num": length_ft_num,
                        "deck_width_ft": deck_ft_str,
                        "main_spans": spans_num,
                        "struct_type": _infer_bridge_struct(struct_desc),
                        "lat": lat,
                        "lon": lon,
                        "decade": _year_to_era(yr),
                        "corridor": city if city and city.lower() not in ("unincorporated", "00000", "0") else county_name.replace(" County", ""),
                        "bucket_key": "bridges",
                        "bucket_label": "Bridges & Crossings",
                        "sub_key": sub_key,
                        "sub_label": sub_label,
                        "zoning_plain": struct_desc,
                        "headline": headline,
                        "summary": " ".join(parts),
                        "card_thumb": None,
                        "reference_url": ref_url,
                        "reference_label": "View exact bridge pin on OpenStreetMap" if lat is not None else "View Caltrans Open Data",
                    }
                )
                fetched_here += 1

            offset += len(feats)
            if not data.get("exceededTransferLimit") and len(feats) < batch_size:
                break
        logger.info("Fetched %d records from %s", fetched_here, source_label)
    return records


def fetch_california_dams(client: httpx.Client) -> list[dict[str, Any]]:
    """Fetch all ~1,534 California dams & reservoirs from the USACE National Inventory of Dams."""
    records: list[dict[str, Any]] = []
    out_fields = (
        "OBJECTID,NIDID,NAME,COUNTYSTATE,CITY,RIVER_OR_STREAM,PRIMARY_DAM_TYPE,"
        "PRIMARY_PURPOSE,DAM_HEIGHT,DAM_LENGTH,YEAR_COMPLETED,YEARS_MODIFIED,"
        "NID_STORAGE,PRIMARY_OWNER_TYPE,LATITUDE,LONGITUDE"
    )
    offset = 0
    batch_size = 1000
    while True:
        resp = client.get(
            USACE_NID_URL,
            params={
                "where": "STATE='California'",
                "outFields": out_fields,
                "returnGeometry": "false",
                "orderByFields": "OBJECTID ASC",
                "resultOffset": str(offset),
                "resultRecordCount": str(batch_size),
                "f": "json",
            },
            timeout=35.0,
        )
        resp.raise_for_status()
        feats = resp.json().get("features") or []
        if not feats:
            break

        for feat in feats:
            a = feat.get("attributes") or {}
            cstate = str(a.get("COUNTYSTATE") or "").split(",")[0].strip().lower()
            meta = SHORT_NAME_TO_META.get(cstate) or NAME_TO_META.get(cstate)
            if not meta:
                continue
            county_name, county_slug, _ = meta
            name = _clean_title(a.get("NAME"))
            if not name:
                continue
            try:
                yr = int(a.get("YEAR_COMPLETED") or 0)
            except (TypeError, ValueError):
                yr = 0
            if yr < 1850 or yr > 2026:
                yr = 1950  # Fallback for undated historic dams; flagged in display

            nid_id = str(a.get("NIDID") or "").strip()
            river = _clean_title(a.get("RIVER_OR_STREAM"))
            dam_type = _clean_title(a.get("PRIMARY_DAM_TYPE")) or "Dam Structure"
            purpose = _clean_title(a.get("PRIMARY_PURPOSE"))
            owner = _clean_title(a.get("PRIMARY_OWNER_TYPE"))
            city = _clean_title(a.get("CITY"))
            yr_mod = str(a.get("YEARS_MODIFIED") or "").strip() or None

            height_ft: int | None = None
            try:
                h = float(a.get("DAM_HEIGHT") or 0)
                if h > 0:
                    height_ft = int(round(h))
            except (TypeError, ValueError):
                pass

            length_ft_num: int | None = None
            length_ft_str: str | None = None
            try:
                ln = float(a.get("DAM_LENGTH") or 0)
                if ln > 0:
                    length_ft_num = int(round(ln))
                    length_ft_str = f"{length_ft_num:,}"
            except (TypeError, ValueError):
                pass

            storage_af: int | None = None
            try:
                st = float(a.get("NID_STORAGE") or 0)
                if st > 0:
                    storage_af = int(round(st))
            except (TypeError, ValueError):
                pass

            lat: float | None = None
            lon: float | None = None
            try:
                la = float(a.get("LATITUDE"))
                lo = float(a.get("LONGITUDE"))
                if 32.0 <= la <= 42.5 and -125.0 <= lo <= -113.5:
                    lat, lon = round(la, 5), round(lo, 5)
            except (TypeError, ValueError):
                pass

            year_known = bool(a.get("YEAR_COMPLETED")) and 1850 <= int(a.get("YEAR_COMPLETED") or 0) <= 2026
            summary_parts = [
                f"{name} ({dam_type}) in {county_name}"
                + (f", completed in {yr}" if year_known else "")
                + (f" on {river}" if river else "")
                + "."
            ]
            specs: list[str] = []
            if height_ft:
                specs.append(f"height {height_ft:,} ft")
            if length_ft_str:
                specs.append(f"crest length {length_ft_str} ft")
            if storage_af:
                specs.append(f"storage {storage_af:,} acre-feet")
            if purpose:
                specs.append(f"purpose: {purpose}")
            if owner:
                specs.append(f"owner: {owner}")
            if specs:
                summary_parts.append("Engineering specs: " + "; ".join(specs) + ".")

            spec_label = dam_type + (f" · {height_ft:,} ft high" if height_ft else "")
            ref_url = (
                f"https://nid.sec.usace.army.mil/#/dams/system/{nid_id}/summary"
                if nid_id
                else (f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=15/{lat}/{lon}" if lat else None)
            )

            records.append(
                {
                    "id": f"dam-{nid_id or a.get('OBJECTID')}",
                    "county_slug": county_slug,
                    "county_name": county_name,
                    "body_name": "USACE National Inventory of Dams",
                    "event_date": f"{yr}-01-01",
                    "event_date_display": str(yr) if year_known else "Historic",
                    "year": str(yr),
                    "year_int": yr,
                    "year_reconstructed": yr_mod[:4] if yr_mod and yr_mod[:4].isdigit() else None,
                    "bridge_no": nid_id or None,
                    "length_ft": length_ft_str,
                    "length_ft_num": length_ft_num,
                    "deck_width_ft": f"{height_ft:,} ft high" if height_ft else None,
                    "main_spans": None,
                    "struct_type": "dam",
                    "lat": lat,
                    "lon": lon,
                    "decade": _year_to_era(yr),
                    "corridor": city or (river or county_name.replace(" County", "")),
                    "bucket_key": "wharves_water",
                    "bucket_label": "Dams, Wharves & Coastal Works",
                    "sub_key": "water_dams",
                    "sub_label": "Dams, Reservoirs & Watersheds",
                    "zoning_plain": spec_label,
                    "headline": name if "dam" in name.lower() else f"{name} Dam",
                    "summary": " ".join(summary_parts),
                    "card_thumb": None,
                    "reference_url": ref_url,
                    "reference_label": "View official USACE NID Dam Profile",
                }
            )
        offset += len(feats)
        if len(feats) < batch_size:
            break

    logger.info("Fetched %d California dams from USACE National Inventory of Dams", len(records))
    return records


def fetch_statewide_icons(client: httpx.Client) -> list[dict[str, Any]]:
    """Fetch archival photos, summaries & exact GPS for ~105 iconic California civil engineering landmarks."""
    titles = [t for t, _, _, _ in STATEWIDE_ICONS]
    by_title: dict[str, dict[str, Any]] = {}

    for start in range(0, len(titles), 20):
        chunk = titles[start : start + 20]
        for attempt in range(3):
            resp = client.get(
                WIKIPEDIA_API,
                params={
                    "action": "query",
                    "titles": "|".join(chunk),
                    "redirects": "1",
                    "prop": "extracts|pageimages|coordinates|info",
                    "exintro": "1",
                    "explaintext": "1",
                    "exsentences": "4",
                    "piprop": "thumbnail",
                    "pithumbsize": "720",
                    "colimit": "50",
                    "inprop": "url",
                    "format": "json",
                },
                timeout=20.0,
            )
            if resp.status_code == 429:
                time.sleep(2.0 * (attempt + 1))
                continue
            resp.raise_for_status()
            q = resp.json().get("query") or {}
            redirects = {r["from"]: r["to"] for r in (q.get("redirects") or [])}
            normalized = {n["from"]: n["to"] for n in (q.get("normalized") or [])}
            pages = q.get("pages") or {}
            canon: dict[str, dict[str, Any]] = {}
            for p in pages.values():
                if "missing" in p:
                    continue
                ptitle = str(p.get("title") or "")
                extract = str(p.get("extract") or "").strip()
                if len(extract) < 40:
                    continue
                coords = p.get("coordinates") or []
                lat = round(float(coords[0]["lat"]), 5) if coords else None
                lon = round(float(coords[0]["lon"]), 5) if coords else None
                canon[ptitle] = {
                    "title": ptitle,
                    "extract": extract,
                    "thumb": (p.get("thumbnail") or {}).get("source"),
                    "url": str(p.get("fullurl") or f"https://en.wikipedia.org/wiki/{quote(ptitle.replace(' ', '_'))}"),
                    "lat": lat,
                    "lon": lon,
                }
            for orig in chunk:
                norm = normalized.get(orig, orig)
                resolved = redirects.get(norm, norm)
                if resolved in canon:
                    by_title[orig] = canon[resolved]
            break
        time.sleep(0.45)

    bucket_labels = {k: lbl for k, lbl, _ in ASSET_BUCKETS}
    sub_labels = {sk: slbl for subs in SUB_BUCKETS.values() for sk, slbl, _ in subs}

    records: list[dict[str, Any]] = []
    for idx, (orig_title, co, bucket_key, sub_key) in enumerate(STATEWIDE_ICONS, start=1):
        info = by_title.get(orig_title)
        if not info or co not in CA_COUNTIES:
            continue
        county_name, county_slug, _ = CA_COUNTIES[co]
        extract = info["extract"]
        m = BUILT_YEAR_RE.search(extract)
        if m:
            yr = int(m.group(1))
        else:
            yrs = [int(y) for y in YEAR_RE.findall(extract)]
            yr = min(yrs) if yrs else 1930

        sentences = re.split(r"(?<=[.!?])\s+", extract)
        summary = " ".join(sentences[:3]).strip()
        if len(summary) > 480:
            summary = summary[:477].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"

        struct_type = (
            "arch" if "arch" in summary.lower()
            else ("truss" if "truss" in summary.lower()
            else ("tunnel" if "tunnel" in info["title"].lower()
            else ("dam" if sub_key == "water_dams"
            else ("lighthouse" if sub_key == "water_lights"
            else ("wharf" if sub_key == "water_wharves"
            else ("airport" if "airport" in info["title"].lower()
            else ("highway" if bucket_key == "highways"
            else ("bridge" if bucket_key == "bridges" else "civic"))))))))
        )

        records.append(
            {
                "id": f"icon-{idx:03d}-{county_slug}",
                "county_slug": county_slug,
                "county_name": county_name,
                "body_name": "California Civil Engineering Monograph (Wikipedia)",
                "event_date": f"{yr}-01-01",
                "event_date_display": str(yr),
                "year": str(yr),
                "year_int": yr,
                "year_reconstructed": None,
                "bridge_no": None,
                "length_ft": None,
                "length_ft_num": None,
                "deck_width_ft": None,
                "main_spans": None,
                "struct_type": struct_type,
                "lat": info["lat"],
                "lon": info["lon"],
                "decade": _year_to_era(yr),
                "corridor": county_name.replace(" County", ""),
                "bucket_key": bucket_key,
                "bucket_label": bucket_labels[bucket_key],
                "sub_key": sub_key,
                "sub_label": sub_labels[sub_key],
                "zoning_plain": f"California Landmark · {sub_labels[sub_key]}",
                "headline": info["title"],
                "summary": summary,
                "card_thumb": info["thumb"],
                "media": (
                    {
                        "image_url": info["thumb"],
                        "commons_page_url": info["url"],
                        "title": info["title"],
                        "caption": f"Archival photograph — {info['title']}",
                        "author": "Wikimedia Commons",
                        "license_name": "Wikimedia Commons",
                    }
                    if info["thumb"]
                    else None
                ),
                "reference_url": info["url"],
                "reference_label": "Read historical article on Wikipedia",
                "is_icon": True,
            }
        )
    logger.info("Fetched %d statewide iconic California civil landmarks with photos & GPS", len(records))
    return records


def load_deep_local_county_records(db_path: Path) -> list[dict[str, Any]]:
    """Pull our deep Monterey & San Mateo NRHP, highway history, planning & Legistar records."""
    if not db_path.exists():
        return []
    with SignalStore(db_path) as store:
        signals = store.get_chronicle_signals(min_score=4)
        media_map = store.get_all_corridor_media()
    models = _to_chronicle_models(signals, report_date_iso=date.today().isoformat(), media_map=media_map)

    out: list[dict[str, Any]] = []
    for m in models:
        # Skip Caltrans bridges here because the statewide Caltrans fetch already includes all 58 counties!
        if "Caltrans" in (m.get("body_name") or "") and "Bridge Inventory" in (m.get("body_name") or ""):
            continue
        meta = NAME_TO_META.get(str(m.get("county_name") or "").lower())
        if not meta:
            continue
        _, county_slug, _ = meta
        m["county_slug"] = county_slug
        m["id"] = f"local-{m['id']}"
        out.append(m)
    logger.info("Loaded %d deep Monterey & San Mateo historical/planning records from SQLite", len(out))
    return out


def build_california_shards(
    out_dir: Path = Path("docs/data/ca"),
    db_path: Path = Path("data/signals.db"),
) -> dict[str, Any]:
    """Fetch all 58 California counties and emit lazy-loaded county shards + statewide index."""
    out_dir.mkdir(parents=True, exist_ok=True)

    with httpx.Client(headers={"User-Agent": USER_AGENT}, follow_redirects=True) as client:
        bridges = fetch_all_caltrans_bridges(client)
        dams = fetch_california_dams(client)
        icons = fetch_statewide_icons(client)
    local_deep = load_deep_local_county_records(db_path)

    # Group all records by county_slug, deduplicating icons vs local_deep by normalized headline
    by_county: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_titles: set[tuple[str, str]] = set()

    # Priority order: icons first (rich photos), then local_deep, then dams, then bridges
    for rec in icons + local_deep + dams + bridges:
        cslug = rec["county_slug"]
        norm_h = re.sub(r"\W+", "", str(rec.get("headline") or "").lower())
        if rec.get("bucket_key") != "bridges":
            key = (cslug, norm_h)
            if key in seen_titles:
                continue
            seen_titles.add(key)
        by_county[cslug].append(rec)

    county_summaries: list[dict[str, Any]] = []
    statewide_bucket_counts: Counter[str] = Counter()
    statewide_sub_counts: Counter[str] = Counter()
    statewide_hist: Counter[int] = Counter()
    total_records = 0
    total_geocoded = 0
    total_photos = 0
    featured_icons: list[dict[str, Any]] = []

    for co_code, (county_name, county_slug, region) in sorted(CA_COUNTIES.items(), key=lambda kv: kv[1][0]):
        recs = by_county.get(county_slug, [])
        # Sort so iconic photographed landmarks & newest/notable records surface nicely, keeping chronological clean
        recs.sort(key=lambda r: (0 if r.get("is_icon") else (1 if r.get("card_thumb") else 2), -(r.get("year_int") or 0)))

        # Write compact per-county JS shard (works on BOTH GitHub Pages HTTPS and local file://!)
        shard_json = json.dumps(recs, ensure_ascii=True, separators=(",", ":"))
        (out_dir / f"{county_slug}.js").write_text(
            f"window.__CA_SHARDS__ = window.__CA_SHARDS__ || {{}};\nwindow.__CA_SHARDS__[{json.dumps(county_slug)}] = {shard_json};\n",
            encoding="utf-8",
        )

        b_counts = Counter(r["bucket_key"] for r in recs)
        s_counts = Counter(r["sub_key"] for r in recs)
        for bk, cnt in b_counts.items():
            statewide_bucket_counts[bk] += cnt
        for sk, cnt in s_counts.items():
            statewide_sub_counts[sk] += cnt

        yrs = sorted({r["year_int"] for r in recs if r.get("year_int")})
        span = f"{yrs[0]}–{yrs[-1]}" if len(yrs) >= 2 else (str(yrs[0]) if yrs else "")
        pts = [(r["lat"], r["lon"]) for r in recs if r.get("lat") is not None and r.get("lon") is not None]
        avg_lat = round(sum(p[0] for p in pts) / len(pts), 4) if pts else 36.7783
        avg_lon = round(sum(p[1] for p in pts) / len(pts), 4) if pts else -119.4179
        hero = next((r["card_thumb"] for r in recs if r.get("card_thumb")), None)

        for r in recs:
            yr = r.get("year_int") or 1950
            decade_bin = 1800 if yr < 1900 else (yr // 10) * 10
            statewide_hist[decade_bin] += 1
            if r.get("is_icon") or (r.get("card_thumb") and len(featured_icons) < 320):
                if r.get("is_icon"):
                    featured_icons.append(r)

        total_records += len(recs)
        total_geocoded += len(pts)
        total_photos += sum(1 for r in recs if r.get("card_thumb"))

        county_summaries.append(
            {
                "code": co_code,
                "slug": county_slug,
                "name": county_name,
                "short": county_name.replace(" County", ""),
                "region": region,
                "total": len(recs),
                "mapped": len(pts),
                "photos": sum(1 for r in recs if r.get("card_thumb")),
                "span": span,
                "lat": avg_lat,
                "lon": avg_lon,
                "hero_url": hero,
                "buckets": dict(b_counts),
                "subs": dict(s_counts),
            }
        )

    # Also add top photographed Monterey/San Mateo landmarks into featured_icons (up to ~180 total icons)
    seen_feat = {f["id"] for f in featured_icons}
    for r in local_deep:
        if r.get("card_thumb") and r["id"] not in seen_feat and len(featured_icons) < 220:
            featured_icons.append(r)
            seen_feat.add(r["id"])

    hist_bins = [{"label": "<1900", "start": 1700, "end": 1899, "count": statewide_hist.get(1800, 0)}]
    for start_yr in range(1900, 2030, 10):
        hist_bins.append({"label": f"{start_yr}s", "start": start_yr, "end": min(start_yr + 9, 2029), "count": statewide_hist.get(start_yr, 0)})

    index_payload = {
        "state": "California",
        "county_count": len(county_summaries),
        "total_records": total_records,
        "total_geocoded": total_geocoded,
        "total_photos": total_photos,
        "buckets": dict(statewide_bucket_counts),
        "subs": dict(statewide_sub_counts),
        "histogram": hist_bins,
        "counties": county_summaries,
        "featured": featured_icons,
    }
    index_json = json.dumps(index_payload, ensure_ascii=True, separators=(",", ":"))
    (out_dir / "index.json").write_text(index_json, encoding="utf-8")
    (out_dir / "index.js").write_text(
        f"window.__CA_ATLAS_INDEX__ = {index_json};\n",
        encoding="utf-8",
    )

    total_kb = sum(p.stat().st_size for p in out_dir.glob("*.js")) / 1024
    logger.info(
        "Built All-58-County California Atlas: %d records (%d GPS-mapped, %d photos, %d statewide icons) across 58 shards (%.1f MB total JS)",
        total_records,
        total_geocoded,
        total_photos,
        len(featured_icons),
        total_kb / 1024,
    )
    return index_payload


if __name__ == "__main__":
    build_california_shards()
