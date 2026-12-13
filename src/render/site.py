"""Static public California County Chronicle (`docs/index.html`), Pro Data/API page (`docs/api.html`), and Newsroom/Pro explorers."""

from __future__ import annotations

import json
import os
import re
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from jinja2 import Environment, FileSystemLoader

from src.db.store import SignalStore, StoredSignal, format_iso_week
from src.render.renderer import (
    APN_PATTERN,
    MAJOR_CONTRACT_THRESHOLD_USD,
    URL_PATTERN,
    _entity_redaction_variants,
    redact_text_for_free_tier,
)

TEMPLATE_DIR = Path(__file__).resolve().parent
DEFAULT_UPGRADE_URL = "#plans"

ExplorerTier = Literal["free", "newsroom", "pro"]

SECTOR_LABELS = {
    "land_use": "Land Use, Zoning & CEQA",
    "public_works": "Public Works & Infrastructure",
    "major_contracts": "Major Contracts (≥ $2M)",
    "watchlist": "Procurement Watchlist",
}

ASSET_BUCKETS: list[tuple[str, str, str]] = [
    ("bridges", "Bridges & Crossings", "Caltrans state & local bridges, coastal concrete arches, steel trusses & trans-bay spans"),
    ("highways", "Highways, Freeways & Tunnels", "State route widenings, bypasses, tunnels, interchanges & corridor evolution"),
    ("wharves_water", "Dams, Wharves & Coastal Works", "Maritime wharves, harbors, gravity dams, reservoirs, lighthouses & coastal reserves"),
    ("buildings", "Airports, Transit & Civic Works", "Airports, civic halls, courthouses, Spanish missions & historic public architecture"),
    ("planning", "Regional Plans & Land Use", "County general plans, housing elements, coastal programs & major land-use entitlements"),
]

ASSET_BUCKET_LABELS: dict[str, str] = {key: label for key, label, _ in ASSET_BUCKETS}

# Level 2 Sub-Buckets nested inside each Level 1 Discipline (Progressive Disclosure)
SUB_BUCKETS: dict[str, list[tuple[str, str, str]]] = {
    "bridges": [
        ("bridges_hwy1", "Highway 1 Coastal Spans", "Reinforced concrete arches, coastal viaducts & Big Sur / Coastside bridges along State Route 1"),
        ("bridges_bay", "Trans-Bay & Tidal Crossings", "San Mateo–Hayward, Dumbarton, Bayshore & lagoon crossings spanning San Francisco Bay"),
        ("bridges_us101", "U.S. 101 & Freeway Interchanges", "Grade separations, overcrossings, ramps & multi-span structures along U.S. 101, I-280, SR 92 & SR 156"),
        ("bridges_historic", "Historic Pre-1950 Bridges", "Early 20th-century concrete arches, steel trusses & vintage county spans built before 1950"),
        ("bridges_local", "County & Local Creek Bridges", "Municipal and rural crossings over rivers, creeks, sloughs & rail corridors"),
    ],
    "highways": [
        ("hwy_interstates", "Interstates & Major Freeways", "Interstate construction, lane widenings & freeway interchanges (I-5, I-10, I-80, I-280, I-405, I-580, I-880)"),
        ("hwy_us_routes", "Historic U.S. Routes", "U.S. 101, U.S. 50, U.S. 395, U.S. 99 & Route 66 freeway conversions, bypasses & alignments"),
        ("hwy_state_routes", "California State Routes & Widenings", "State Route 1, SR 25, SR 99, SR 156 & statewide Caltrans expressway expansions and build-out waves"),
        ("hwy_historic_align", "Historical Alignments, Passes & Tunnels", "Bypassed roads, mountain passes, tunnels & early alignments (Ridge Route, Devil's Slide, Pacheco Pass, Caldecott)"),
    ],
    "wharves_water": [
        ("water_wharves", "Wharves, Piers & Harbors", "Historic fishing wharves, municipal piers, commercial harbors & waterfront redevelopment"),
        ("water_dams", "Dams, Reservoirs & Watersheds", "Concrete gravity-arch dams, municipal reservoirs, water supply & flood-control engineering"),
        ("water_lights", "Lighthouses & Maritime Stations", "19th-century coastal Fresnel lighthouses, fog signal stations & maritime navigation works"),
        ("water_coast", "Coastal Parks, Sloughs & Reserves", "Protected coastal headlands, estuarine sloughs & regional open-space infrastructure"),
    ],
    "buildings": [
        ("civic_aviation", "Airports, Rail & Research Facilities", "International and municipal airports, rail depots, military bases & national engineering labs"),
        ("civic_public", "Government, Courthouses & Civic Works", "Historic government halls, county courthouses, public works buildings & civic campuses"),
        ("civic_heritage", "Missions, Adobes & Historic Architecture", "Spanish colonial missions, early California adobes & National Register architectural landmarks"),
    ],
    "planning": [
        ("plan_general", "General Plans, Housing & Zoning", "Long-range county general plans, housing elements, zoning ordinances & growth policy"),
        ("plan_coastal", "Coastal Programs, EIRs & Subdivisions", "Local Coastal Programs, CEQA Environmental Impact Reports & major commercial land-use permits"),
    ],
}

SUB_BUCKET_LOOKUP: dict[str, tuple[str, str]] = {
    sub_key: (label, desc)
    for subs in SUB_BUCKETS.values()
    for sub_key, label, desc in subs
}

NON_CIVIL_BIO_PATTERNS = re.compile(
    r"\b(?:served in the california state assembly|was an american (?:painter|poet|novelist|actor|politician|author|golfer|writer|composer)"
    r"|historic drinking establishment|first round table pizza|pizza restaurant|banquet hall in operation"
    r"|rapid re-housing services|homeless services|behavioral health services|substance use disorder|child welfare)\b",
    re.IGNORECASE,
)

DECK_WIDTH_RE = re.compile(r"deck width\s+([\d,]+)\s*ft", re.IGNORECASE)
MAIN_SPANS_RE = re.compile(r"(\d+)\s+main\s+spans?", re.IGNORECASE)

CORRIDOR_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("Monterey / Pacific Grove", re.compile(r"\bpacific\s+grove\b|\basilomar\b|\bcannery\s+row\b|\bmonterey\s+peninsula\b|\bpresidio\s+of\s+monterey\b|\bcity\s+of\s+monterey\b|\bfisherman'?s\s+wharf\b|\bcolton\s+hall\b|\bmonterey,\s*ca", re.IGNORECASE)),
    ("Carmel / Carmel Valley", re.compile(r"\bcarmel\s+valley\b|\bcarmel-by-the-sea\b|\bcarmel\s+mission\b|\bdouglas\s+ranch\b|\bcarmel\b", re.IGNORECASE)),
    ("Big Sur / Coast", re.compile(r"\bbig\s+sur\b|\bbixby\b|\bpoint\s+sur\b|\bhighway\s+1\b|\bstate\s+route\s+1\b|\bcoastal\s+development\b", re.IGNORECASE)),
    ("Point Lobos", re.compile(r"\bpoint\s+lobos\b", re.IGNORECASE)),
    ("Moss Landing", re.compile(r"\bmoss\s+landing\b|\bdolan\s+road\b|\belkhorn\s+slough\b", re.IGNORECASE)),
    ("Prunedale / Castroville", re.compile(r"\bprunedale\b|\bsan\s+miguel\s+canyon\b|\bcastroville\b", re.IGNORECASE)),
    ("Salinas / South County", re.compile(r"\bdavis\s+road\b|\bsalinas\b|\bking\s+city\b|\bsoledad\b|\bgonzales\b|\bgreenfield\b|\bjolon\b|\bsan\s+antonio\b", re.IGNORECASE)),
    ("Pajaro Valley", re.compile(r"\bpajaro\b|\bwatsonville\b", re.IGNORECASE)),
    ("Pescadero", re.compile(r"\bpescadero\b|\bpigeon\s+point\b|\baño\s+nuevo\b|\bano\s+nuevo\b", re.IGNORECASE)),
    ("Half Moon Bay / Coastside", re.compile(r"\bhalf\s+moon\s+bay\b|\bcoastside\b|\bpacifica\b|\bmontara\b|\bel\s+granada\b|\bdevil'?s\s+slide\b|\bsan\s+gregorio\b", re.IGNORECASE)),
    ("Redwood City", re.compile(r"\bredwood\s+city\b|\bcounty\s+office\s+building\s+1\b|\bsan\s+carlos\b", re.IGNORECASE)),
    ("Menlo Park / Woodside", re.compile(r"\bmenlo\s+park\b|\bwoodside\b|\batherton\b|\bportola\s+valley\b|\bfiloli\b|\beast\s+palo\s+alto\b", re.IGNORECASE)),
    ("San Mateo / North County", re.compile(r"\bmonte\s+diablo\b|\bcity\s+of\s+san\s+mateo\b|\bsan\s+mateo\s+bridge\b|\bburlingame\b|\bhillsborough\b|\bmillbrae\b|\bsan\s+bruno\b|\bsouth\s+san\s+francisco\b|\bdaly\s+city\b|\bbelmont\b|\bfoster\s+city\b|\bcolma\b", re.IGNORECASE)),
]

ERA_ORDER = ["1700–1899", "1900–1949", "1950–1999", "2000s", "2010s", "2020s"]

RECONSTRUCTED_RE = re.compile(r"(?:reconstructed|widened|rehabilitated)(?:\s+in)?\s*:?\s*(\d{4})", re.IGNORECASE)
BRIDGE_NO_RE = re.compile(r"Bridge\s*#\s*([A-Z0-9]{2}(?:\s*[A-Z0-9-]{2,8}))", re.IGNORECASE)
LENGTH_FT_RE = re.compile(r"length\s+([\d,]+)\s*ft", re.IGNORECASE)

# Curated Interactive Corridor Field Guides (Gribblenation-inspired Guided Story Mode)
FIELD_GUIDES: list[dict[str, Any]] = [
    {
        "id": "highway-1-coast",
        "title": "Highway 1: Carving the Big Sur & San Mateo Coast",
        "span": "1919–2024",
        "county": "Monterey & San Mateo Counties",
        "summary": "From 1930s convict-labor cliff cuts and reinforced concrete arches to the 2013 twin-bore Tom Lantos Tunnels bypassing Devil's Slide.",
        "bucket": "highways",
        "steps": [
            {
                "year": "1932",
                "title": "Bixby Creek Bridge Opens Big Sur",
                "lat": 36.3714,
                "lon": -121.9017,
                "zoom": 14,
                "search": "Bixby",
                "note": "Spanning 320 feet across Bixby Canyon on a towering open-spandrel concrete arch, this $199,861 structure became California's signature coastal engineering icon.",
            },
            {
                "year": "1938",
                "title": "Big Creek Bridge & South Coast Spans",
                "lat": 36.0706,
                "lon": -121.5997,
                "zoom": 13,
                "search": "Big Creek",
                "note": "Engineered by F.W. Panhorst with twin cantilevered concrete arches to conquer Big Sur's steep coastal gorges without unstable hillside footings.",
            },
            {
                "year": "1965",
                "title": "California's First State Scenic Highway",
                "lat": 36.2704,
                "lon": -121.8081,
                "zoom": 11,
                "search": "Highway 1",
                "note": "Monterey County's 72-mile Big Sur stretch became the very first officially designated California State Scenic Highway, locking in strict coastal corridor preservation.",
            },
            {
                "year": "2013",
                "title": "Tom Lantos Tunnels Bypass Devil's Slide",
                "lat": 37.5754,
                "lon": -122.5152,
                "zoom": 14,
                "search": "Tom Lantos",
                "note": "After 76 years of cliffside landslides severing Coastside San Mateo County, twin 4,200-foot New Austrian Tunneling Method bores permanently moved Highway 1 inland.",
            },
        ],
    },
    {
        "id": "bay-crossings",
        "title": "Crossing the Bay: San Mateo–Hayward & Dumbarton Spans",
        "span": "1927–2002",
        "county": "San Mateo County",
        "summary": "How two trans-bay crossings evolved from narrow 1920s vertical-lift toll bridges into modern high-level orthotropic steel and prestressed concrete spans.",
        "bucket": "bridges",
        "steps": [
            {
                "year": "1927",
                "title": "First Vehicular Bay Crossing at Dumbarton",
                "lat": 37.5045,
                "lon": -122.1194,
                "zoom": 13,
                "search": "Dumbarton",
                "note": "Opened in January 1927 as the very first highway bridge across San Francisco Bay, using nine steel truss spans and a 228-foot vertical-lift channel drawbridge.",
            },
            {
                "year": "1967",
                "title": "San Mateo–Hayward Orthotropic Steel Span",
                "lat": 37.5844,
                "lon": -122.2519,
                "zoom": 13,
                "search": "San Mateo-Hayward",
                "note": "Replacing the 1929 two-lane drawbridge, Caltrans erected a 135-foot-high orthotropic steel box-girder main span (750-foot central span) later paired with a widened 6-lane flat trestle in 2002.",
            },
            {
                "year": "1981",
                "title": "High-Level Dumbarton Replacement Bridge",
                "lat": 37.5045,
                "lon": -122.1194,
                "zoom": 13,
                "search": "Dumbarton",
                "note": "An 85-foot clearance four-lane concrete and steel girder bridge eliminated drawbridge marine delays and connected Silicon Valley to the East Bay.",
            },
        ],
    },
    {
        "id": "monterey-waterfront",
        "title": "Monterey's Waterfront: Wharves, Canneries & Civic Origins",
        "span": "1827–1984",
        "county": "Monterey County",
        "summary": "Two centuries of maritime infrastructure—from Alta California's Custom House and steamship wharves to Cannery Row's adaptive reuse.",
        "bucket": "wharves_water",
        "steps": [
            {
                "year": "1827",
                "title": "Old Custom House & Harbor Anchorage",
                "lat": 36.6033,
                "lon": -121.8936,
                "zoom": 15,
                "search": "Custom House",
                "note": "California's oldest standing government building oversaw maritime trade at Monterey Harbor and became California Historical Landmark #1.",
            },
            {
                "year": "1926",
                "title": "Fisherman's Wharf & Maritime Industry",
                "lat": 36.6042,
                "lon": -121.8935,
                "zoom": 15,
                "search": "Fisherman's Wharf",
                "note": "Expanded from an 1870 steamship landing and rebuilt by the City of Monterey in 1926 to anchor the Bay's booming wholesale fishing and sardine economy.",
            },
            {
                "year": "1984",
                "title": "Cannery Row Transformed: Monterey Bay Aquarium",
                "lat": 36.6183,
                "lon": -121.9018,
                "zoom": 15,
                "search": "Monterey Bay Aquarium",
                "note": "Built directly atop the structural footprint of the historic Hovden Cannery with seawater intake pipes reaching deep into Monterey Bay.",
            },
        ],
    },
    {
        "id": "peninsula-lifelines",
        "title": "Peninsula Lifelines: Dams, Airports & the U.S. 101 Boom",
        "span": "1888–2026",
        "county": "San Mateo County",
        "summary": "Earthquake-tested water supply engineering, international aviation on bayfill, and the transformation of 'Bloody Bayshore' into a modern freeway.",
        "bucket": "highways",
        "steps": [
            {
                "year": "1890",
                "title": "Lower Crystal Springs Dam & 1906 Quake Survival",
                "lat": 37.5293,
                "lon": -122.3612,
                "zoom": 14,
                "search": "Crystal Springs",
                "note": "Constructed from interlocking concrete blocks beside the San Andreas Fault, surviving the 1906 earthquake intact and modernized with a raised spillway and new Skyline bridge.",
            },
            {
                "year": "1927",
                "title": "San Francisco International Airport (Mills Field)",
                "lat": 37.6213,
                "lon": -122.3790,
                "zoom": 13,
                "search": "San Francisco International Airport",
                "note": "Built on San Mateo County bayshore tidelands in 1927 and expanded across decades of bayfill runways, Bay Area Rapid Transit rail access, and seismic base-isolated terminals.",
            },
            {
                "year": "1957",
                "title": "U.S. 101 Bayshore Freeway & Overwater Causeway",
                "lat": 37.5630,
                "lon": -122.3130,
                "zoom": 12,
                "search": "U.S. Route 101",
                "note": "Upgrading the hazardous four-lane undivided Bayshore Highway into a grade-separated multi-lane freeway catalyzed Peninsula suburban and commercial growth.",
            },
        ],
    },
]


def _year_to_era(year_str: str) -> str:
    try:
        yr = int(year_str)
    except ValueError:
        return "2020s"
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

TIER_META: dict[ExplorerTier, dict[str, str]] = {
    "free": {
        "badge": "FREE · CIVIC CHRONICLE",
        "title": "California County Chronicle",
        "subtitle": "Interactive public timeline of how California counties evolve.",
        "accent": "#1f4d36",
    },
    "newsroom": {
        "badge": "PRESS · NEWSROOM & BEAT DESK",
        "title": "County Watchdog & Reporting Intelligence Desk",
        "subtitle": (
            "Built for local journalists, assignment desks, and investigative reporters: unlocked vendor and "
            "applicant names, Consent Calendar Big-Spend flags, verbatim board report quotes, 1-click PDFs, "
            "matter [UPDATE] tracking, and 1-click copyable story citations."
        ),
        "accent": "#b45309",
    },
    "pro": {
        "badge": "COMMERCIAL PRO · ENGINEERING, DEV & GOVCON",
        "title": "Full Municipal Deal, Parcel & Procurement Terminal",
        "subtitle": (
            "Complete commercial intelligence across California counties: real-time upcoming bids and hearings, "
            "exact APNs and zoning entitlements, full vendor lists, contract expiration pipeline, 1-click "
            "staff report PDFs, and instant filtered CSV export."
        ),
        "accent": "#1d4ed8",
    },
}


def _format_usd(value: float | None) -> str:
    if value is None:
        return "$0"
    if value >= 1_000_000:
        return f"${value:,.0f} (${value / 1_000_000:.2f}M)"
    return f"${value:,.0f}"


def _format_usd_compact(value: float | None) -> str:
    if value is None or value == 0:
        return "$0"
    if value >= 1_000_000_000:
        return f"${value / 1_000_000_000:.2f}B"
    if value >= 1_000_000:
        return f"${value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"${value / 1_000:.0f}K"
    return f"${value:,.0f}"


def _format_date_human(iso_date: str) -> str:
    try:
        dt = datetime.strptime(iso_date[:10], "%Y-%m-%d")
        return dt.strftime("%b %d, %Y").replace(" 0", " ")
    except ValueError:
        return iso_date


def infer_place_corridor(sig: StoredSignal) -> str:
    """Infer a local California corridor/community label for timeline browsing."""
    blob = f"{sig.headline}\n{sig.summary}\n{sig.raw_title}"
    for label, pattern in CORRIDOR_PATTERNS:
        if pattern.search(blob):
            return label
    return "Countywide"


def _classify_chronicle_bucket(sig: StoredSignal) -> tuple[str, str]:
    """Classify a chronicle milestone into one of the 5 intuitive consumer Asset Buckets."""
    body_low = (sig.body_name or "").lower()
    head_low = (sig.headline or "").lower()
    head_body = f"{sig.headline} {sig.body_name}".lower()

    if "bridge inventory" in body_low or any(
        k in head_low for k in ("bridge", "overcrossing", "undercrossing", "overhead", "underpass", "viaduct", "culvert", "separation")
    ):
        return ("bridges", ASSET_BUCKET_LABELS["bridges"])

    if "highway history" in body_low or any(
        k in head_low
        for k in (
            "highway ",
            "u.s. route",
            "state route",
            "interstate ",
            "freeway",
            "roundabout",
            "tunnel",
            "devil's slide",
            "caltrans",
            "road ",
            "corridor",
            "interchange",
            "expressway",
            "el camino",
            "circulation element",
        )
    ):
        return ("highways", ASSET_BUCKET_LABELS["highways"])

    if any(
        k in head_low
        for k in (
            "wharf",
            "pier",
            "harbor",
            "lighthouse",
            "light station",
            "point sur light",
            "pigeon point",
            "dam",
            "reservoir",
            "river",
            "point lobos",
            "beach",
            "state park",
            "county park",
            "reserve",
            "slough",
            "drought",
            "watershed",
            "forest",
            "aquarium",
            "coast",
            "bay",
            "lagoon",
        )
    ) and "coastal development permit" not in head_low and "local coastal program" not in head_low:
        return ("wharves_water", ASSET_BUCKET_LABELS["wharves_water"])

    if any(
        k in head_body
        for k in (
            "general plan",
            "housing element",
            "specific plan",
            "zoning",
            "ordinance",
            "subdivision",
            "use permit",
            "coastal development permit",
            "local coastal program",
            "williamson act",
            "density bonus",
            "sb 9",
            "planning report",
            "environmental impact report",
            "ceqa",
            "master plan",
            "rezone",
            "vacation rental",
            "planning commission",
        )
    ):
        return ("planning", ASSET_BUCKET_LABELS["planning"])

    return ("buildings", ASSET_BUCKET_LABELS["buildings"])


def _is_civil_engineering_record(sig: StoredSignal) -> bool:
    """Curate out non-infrastructure biographies, restaurants/taverns, and social-service contracts."""
    blob = f"{sig.headline} {sig.summary}"
    if NON_CIVIL_BIO_PATTERNS.search(blob):
        return False
    return True


def _classify_sub_bucket(sig: StoredSignal, bucket_key: str, year_int: int) -> tuple[str, str]:
    """Classify an asset into its Level 2 expandable Sub-Bucket for progressive disclosure."""
    blob = f"{sig.headline} {sig.summary} {sig.body_name} {sig.zoning_change or ''}".lower()

    if bucket_key == "bridges":
        if any(k in blob for k in ("san mateo-hayward", "san mateo–hayward", "dumbarton", "bayshore", "marina lagoon", "foster city", "sf bay", "slough")):
            sub = "bridges_bay"
        elif any(k in blob for k in ("state route 1", "highway 1", "sr 1", "sr-1", "bixby", "big creek", "rocky creek", "garrapata", "old coast", "cabrillo highway", "05-mon-001", "04-sm-001")):
            sub = "bridges_hwy1"
        elif year_int < 1950:
            sub = "bridges_historic"
        elif any(k in blob for k in ("101", "280", "380", "sr 92", "state route 92", "sr 84", "sr 156", "sr 68", "overcrossing", "separation", "interchange", "state highway bridge")):
            sub = "bridges_us101"
        else:
            sub = "bridges_local"
    elif bucket_key == "highways":
        if any(k in blob for k in ("ridge route", "devil's slide", "tom lantos", "tunnel", "pass", "former alignment", "old alignment", "plank road", "el camino real", "route 66", "relinquished")):
            sub = "hwy_historic_align"
        elif any(k in blob for k in ("interstate ", "i-5", "i-8", "i-10", "i-15", "i-80", "i-280", "i-405", "i-580", "i-680", "i-880")):
            sub = "hwy_interstates"
        elif any(k in blob for k in ("u.s. route", "us 101", "u.s. 101", "highway 101", "bayshore", "us 50", "us 395", "us 99")):
            sub = "hwy_us_routes"
        else:
            sub = "hwy_state_routes"
    elif bucket_key == "wharves_water":
        if any(k in blob for k in ("lighthouse", "light station", "lightstation", "point montara light", "pigeon point", "point sur light", "point pinos")):
            sub = "water_lights"
        elif any(k in blob for k in ("dam", "reservoir", "watershed", "drought", "water", "aqueduct")):
            sub = "water_dams"
        elif any(k in blob for k in ("wharf", "pier", "harbor", "marina", "aquarium", "cannery")):
            sub = "water_wharves"
        else:
            sub = "water_coast"
    elif bucket_key == "planning":
        if any(k in blob for k in ("coastal", "ceqa", "environmental impact", "subdivision", "use permit", "cup")):
            sub = "plan_coastal"
        else:
            sub = "plan_general"
    else:
        if any(k in blob for k in ("airport", "airfield", "rail", "station", "depot", "slac", "power plant", "fort ord", "presidio", "tunnel", "caltrain", "bart")):
            sub = "civic_aviation"
        elif any(k in blob for k in ("courthouse", "city hall", "county office", "colton hall", "custom house", "civic", "post office", "library", "hospital", "school", "fire station", "solar", "renovation", "board of supervisors", "public works")):
            sub = "civic_public"
        else:
            sub = "civic_heritage"

    return (sub, SUB_BUCKET_LOOKUP[sub][0])


def _infer_struct_type(sig: StoredSignal, bucket_key: str) -> str:
    """Infer minimalist architectural silhouette icon key for drafting cards."""
    blob = f"{sig.headline} {sig.zoning_change or ''} {sig.summary}".lower()
    if bucket_key == "bridges":
        if "arch" in blob:
            return "arch"
        if "truss" in blob:
            return "truss"
        if "box" in blob or "girder" in blob or "stringer" in blob or "viaduct" in blob:
            return "girder"
        return "bridge"
    if bucket_key == "highways":
        if "tunnel" in blob:
            return "tunnel"
        return "highway"
    if bucket_key == "wharves_water":
        if "lighthouse" in blob or "light " in blob:
            return "lighthouse"
        if "dam" in blob or "reservoir" in blob:
            return "dam"
        return "wharf"
    if bucket_key == "planning":
        return "plan"
    if any(k in blob for k in ("airport", "airfield")):
        return "airport"
    return "civic"


def _classify_sector(sig: StoredSignal) -> tuple[str, str]:
    if sig.category in ("Zoning / Land Use", "Commercial Development", "Environmental / CEQA"):
        return ("land_use", SECTOR_LABELS["land_use"])
    if sig.category == "Public Works / Infrastructure":
        return ("public_works", SECTOR_LABELS["public_works"])
    if sig.category == "Contract / Procurement" and (
        sig.signal_score >= 8
        or (sig.contract_value_usd is not None and sig.contract_value_usd >= MAJOR_CONTRACT_THRESHOLD_USD)
    ):
        return ("major_contracts", SECTOR_LABELS["major_contracts"])
    return ("watchlist", SECTOR_LABELS["watchlist"])


def clean_chronicle_prose(
    text: str,
    apns: list[str],
    key_entities: list[str],
    category: str = "",
) -> str:
    """Produce natural editorial prose for the Free Chronicle without APNs, URLs, or ugly lock tags."""
    cleaned = text
    # Strip URLs & parenthetical URL references cleanly
    cleaned = re.sub(r"\(\s*see\s+https?://[^)]+\)", "", cleaned, flags=re.IGNORECASE)
    cleaned = URL_PATTERN.sub("", cleaned)

    # Strip explicit APN mentions cleanly (e.g. "at APN 133-172-012" -> "")
    for apn in sorted({a.strip() for a in apns if a and a.strip()}, key=len, reverse=True):
        cleaned = re.sub(rf"\b(?:at\s+)?apns?\s*{re.escape(apn)}\b", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(re.escape(apn), "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b(?:at\s+)?apns?\s*" + APN_PATTERN.pattern, "", cleaned, flags=re.IGNORECASE)
    cleaned = APN_PATTERN.sub("", cleaned)

    # Replace private vendor/applicant names with natural editorial phrasing (no [Pro Tier] brackets)
    replacement = (
        "the project applicant"
        if category in ("Zoning / Land Use", "Commercial Development", "Environmental / CEQA")
        else "a private contractor"
    )
    candidates: set[str] = set()
    for ent in key_entities:
        candidates.update(_entity_redaction_variants(ent))

    for candidate in sorted(candidates, key=len, reverse=True):
        pattern = re.compile(rf"(?<!\w){re.escape(candidate)}(?!\w)", re.IGNORECASE)
        cleaned = pattern.sub(replacement, cleaned)

    # Tidy punctuation / duplicate filler after substitutions
    cleaned = re.sub(r"\b(a private contractor|the project applicant)(?:\s*,?\s*(?:and\s+)?\1)+\b", r"\1", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+([,.;:])", r"\1", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip(" ,;-")
    return cleaned


def _build_archive_metrics(signals: list[StoredSignal], report_date_iso: str) -> dict[str, Any]:
    total_volume = sum(
        float(sig.contract_value_usd)
        for sig in signals
        if sig.contract_value_usd is not None
    )
    upcoming_count = sum(1 for s in signals if s.event_date >= report_date_iso)
    historical_count = len(signals) - upcoming_count
    consent_count = sum(1 for s in signals if s.is_consent_calendar)
    consent_big_spend = sum(
        float(s.contract_value_usd)
        for s in signals
        if s.is_consent_calendar and s.contract_value_usd is not None
    )
    expiring_count = sum(1 for s in signals if s.contract_end_date)

    return {
        "total_contract_volume_usd": total_volume,
        "total_signals": len(signals),
        "upcoming_count": upcoming_count,
        "historical_count": historical_count,
        "consent_count": consent_count,
        "consent_big_spend_usd": consent_big_spend,
        "expiring_count": expiring_count,
        "zoning_and_ceqa_count": sum(
            1 for s in signals if s.category in ("Zoning / Land Use", "Environmental / CEQA", "Commercial Development")
        ),
        "public_works_count": sum(
            1 for s in signals if s.category == "Public Works / Infrastructure"
        ),
        "contract_count": sum(
            1 for s in signals if s.category == "Contract / Procurement"
        ),
    }


def _to_chronicle_models(
    signals: list[StoredSignal],
    report_date_iso: str,
    media_map: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build clean, natural editorial models for the Gribblenation-inspired Public Chronicle."""
    resolved_media = media_map or {}
    models: list[dict[str, Any]] = []
    for sig in signals:
        if not _is_civil_engineering_record(sig):
            continue
        bucket_key, bucket_label = _classify_chronicle_bucket(sig)
        corridor = infer_place_corridor(sig)
        year_str = sig.event_date[:4] if len(sig.event_date) >= 4 else "2026"
        era = _year_to_era(year_str)

        place_key = f"{sig.county_name}::{corridor}"
        fallback_key = f"{sig.county_name}::Countywide"
        corridor_media = resolved_media.get(place_key) or resolved_media.get(fallback_key)

        # Prefer per-landmark photo when available (NRHP / Wikidata), otherwise fall back to corridor photo
        if sig.image_url:
            media = {
                "image_url": sig.image_url,
                "commons_page_url": sig.reference_url or "",
                "title": sig.headline,
                "caption": f"Archival photograph — {sig.headline}",
                "author": sig.image_credit or "Wikimedia Commons",
                "license_name": "Wikimedia Commons",
            }
            card_thumb = sig.image_url
        else:
            media = corridor_media
            card_thumb = None

        # Only expose public non-Legistar reference links (Wikipedia / Internet Archive / OpenStreetMap / Caltrans)
        public_ref_url = None
        public_ref_label = None
        if sig.reference_url:
            if "wikipedia.org" in sig.reference_url:
                public_ref_url = sig.reference_url
                public_ref_label = "Read historical article on Wikipedia"
            elif "archive.org" in sig.reference_url:
                public_ref_url = sig.reference_url
                public_ref_label = "Read digitized report on Internet Archive"
            elif "openstreetmap.org" in sig.reference_url:
                public_ref_url = sig.reference_url
                public_ref_label = "View exact bridge pin on OpenStreetMap"
            elif "data.ca.gov" in sig.reference_url:
                public_ref_url = sig.reference_url
                public_ref_label = "View Caltrans Open Data source"

        headline = clean_chronicle_prose(
            sig.headline,
            apns=sig.apns,
            key_entities=sig.key_entities,
            category=sig.category,
        )
        summary = clean_chronicle_prose(
            sig.summary,
            apns=sig.apns,
            key_entities=sig.key_entities,
            category=sig.category,
        )
        zoning_plain = (
            clean_chronicle_prose(
                sig.zoning_change,
                apns=sig.apns,
                key_entities=sig.key_entities,
                category=sig.category,
            )
            if sig.zoning_change
            else None
        )
        try:
            year_int = int(year_str)
        except ValueError:
            year_int = 2026

        spec_blob = f"{zoning_plain or ''} {summary}"
        recon_match = RECONSTRUCTED_RE.search(spec_blob)
        bridge_match = BRIDGE_NO_RE.search(spec_blob)
        length_match = LENGTH_FT_RE.search(spec_blob)
        deck_match = DECK_WIDTH_RE.search(spec_blob)
        spans_match = MAIN_SPANS_RE.search(spec_blob)
        sub_key, sub_label = _classify_sub_bucket(sig, bucket_key, year_int)
        struct_type = _infer_struct_type(sig, bucket_key)
        length_ft_num = (
            int(length_match.group(1).replace(",", ""))
            if length_match
            else None
        )

        models.append(
            {
                "id": sig.id,
                "county_name": sig.county_name,
                "body_name": sig.body_name,
                "event_date": sig.event_date,
                "event_date_display": (
                    year_str if sig.event_date.endswith("-01-01") and year_int < 2003 else _format_date_human(sig.event_date)
                ),
                "year": year_str,
                "year_int": year_int,
                "year_reconstructed": recon_match.group(1) if recon_match else None,
                "bridge_no": bridge_match.group(1).strip() if bridge_match else None,
                "length_ft": length_match.group(1) if length_match else None,
                "length_ft_num": length_ft_num,
                "deck_width_ft": deck_match.group(1) if deck_match else None,
                "main_spans": int(spans_match.group(1)) if spans_match else None,
                "struct_type": struct_type,
                "lat": round(sig.lat, 5) if sig.lat is not None else None,
                "lon": round(sig.lon, 5) if sig.lon is not None else None,
                "decade": era,
                "is_upcoming": sig.event_date >= report_date_iso,
                "corridor": corridor,
                "bucket_key": bucket_key,
                "bucket_label": bucket_label,
                "sub_key": sub_key,
                "sub_label": sub_label,
                "category": sig.category,
                "value_display": (
                    _format_usd_compact(sig.contract_value_usd)
                    if sig.contract_value_usd is not None
                    else None
                ),
                "zoning_plain": zoning_plain,
                "headline": headline,
                "summary": summary,
                "card_thumb": card_thumb,
                "media": media,
                "reference_url": public_ref_url,
                "reference_label": public_ref_label,
            }
        )
    return models


def _to_paid_tier_models(
    signals: list[StoredSignal],
    report_date_iso: str,
    tier: ExplorerTier,
) -> list[dict[str, Any]]:
    """Build unlocked models for Newsroom and Commercial Pro terminals."""
    models: list[dict[str, Any]] = []
    for sig in signals:
        sector_key, sector_label = _classify_sector(sig)
        if tier == "newsroom":
            headline = redact_text_for_free_tier(sig.display_headline, apns=sig.apns, key_entities=[])
            summary = redact_text_for_free_tier(sig.summary, apns=sig.apns, key_entities=[])
            models.append(
                {
                    "id": sig.id,
                    "county_name": sig.county_name,
                    "body_name": sig.body_name,
                    "event_date": sig.event_date,
                    "matter_file": sig.matter_file,
                    "is_upcoming": sig.event_date >= report_date_iso,
                    "category": sig.category,
                    "sector_key": sector_key,
                    "sector_label": sector_label,
                    "signal_score": sig.signal_score,
                    "contract_value_usd": sig.contract_value_usd,
                    "value_display": (
                        _format_usd(sig.contract_value_usd)
                        if sig.contract_value_usd is not None
                        else None
                    ),
                    "is_consent_calendar": sig.is_consent_calendar,
                    "is_update": sig.is_update,
                    "previous_headline": sig.previous_headline,
                    "key_entities": sig.key_entities,
                    "source_quote": sig.source_quote,
                    "source_url": sig.source_url,
                    "has_apns": bool(sig.apns),
                    "has_end_date": bool(sig.contract_end_date),
                    "entity_count": len(sig.key_entities),
                    "attachment_count": len(sig.attachments),
                    "headline": headline,
                    "summary": summary,
                }
            )
        else:
            models.append(
                {
                    "id": sig.id,
                    "county_name": sig.county_name,
                    "body_name": sig.body_name,
                    "event_date": sig.event_date,
                    "hearing_or_bid_date": sig.hearing_or_bid_date,
                    "matter_file": sig.matter_file,
                    "matter_id": sig.matter_id,
                    "is_upcoming": sig.event_date >= report_date_iso,
                    "category": sig.category,
                    "sector_key": sector_key,
                    "sector_label": sector_label,
                    "signal_score": sig.signal_score,
                    "contract_value_usd": sig.contract_value_usd,
                    "value_display": (
                        _format_usd(sig.contract_value_usd)
                        if sig.contract_value_usd is not None
                        else None
                    ),
                    "contract_end_date": sig.contract_end_date,
                    "is_consent_calendar": sig.is_consent_calendar,
                    "is_update": sig.is_update,
                    "previous_headline": sig.previous_headline,
                    "previous_contract_value_usd": sig.previous_contract_value_usd,
                    "apns": sig.apns,
                    "zoning_change": sig.zoning_change,
                    "key_entities": sig.key_entities,
                    "source_quote": sig.source_quote,
                    "source_url": sig.source_url,
                    "attachments": sig.attachments[:10],
                    "has_apns": bool(sig.apns),
                    "has_end_date": bool(sig.contract_end_date),
                    "entity_count": len(sig.key_entities),
                    "attachment_count": len(sig.attachments),
                    "headline": sig.display_headline,
                    "summary": sig.summary,
                }
            )
    return models


def render_chronicle_html(
    signals: list[StoredSignal],
    report_date: date | None = None,
    media_map: dict[str, dict[str, Any]] | None = None,
    external_data_script: str | None = None,
    comparisons: list[dict[str, Any]] | None = None,
    ca_index_script: str | None = None,
    ca_index_meta: dict[str, Any] | None = None,
    corridors_script: str | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """Render the Modern Civil Engineering Atlas (`docs/index.html`) and return (html, models)."""
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template("chronicle.html.j2")

    effective_date = report_date or date.today()
    report_date_iso = effective_date.isoformat()
    resolved_media = media_map or {}
    resolved_comparisons = comparisons or []
    chronicle_models = _to_chronicle_models(
        signals,
        report_date_iso=report_date_iso,
        media_map=resolved_media,
    )

    county_counter = Counter(m["county_name"] for m in chronicle_models)
    county_counts = sorted(county_counter.items(), key=lambda kv: (-kv[1], kv[0]))
    counties = [c for c, _ in county_counts]

    corridor_counter = Counter(m["corridor"] for m in chronicle_models)
    corridors = [p for p, _ in sorted(corridor_counter.items(), key=lambda kv: (kv[0] == "Countywide", -kv[1], kv[0]))]

    bucket_counter = Counter(m["bucket_key"] for m in chronicle_models)
    bucket_summaries = [
        {
            "key": key,
            "label": label,
            "description": desc,
            "count": bucket_counter.get(key, 0),
        }
        for key, label, desc in ASSET_BUCKETS
    ]

    decade_counter = Counter(m["decade"] for m in chronicle_models)
    decades = [
        (era, decade_counter[era])
        for era in ERA_ORDER
        if decade_counter.get(era, 0) > 0
    ]

    # Build 10-year construction boom histogram (Pre-1900 + 1900s through 2020s)
    hist_bins: list[dict[str, Any]] = []
    pre_1900 = sum(1 for m in chronicle_models if m["year_int"] < 1900)
    hist_bins.append({"label": "<1900", "start": 1700, "end": 1899, "count": pre_1900})
    for start_yr in range(1900, 2030, 10):
        end_yr = min(start_yr + 9, 2029)
        cnt = sum(1 for m in chronicle_models if start_yr <= m["year_int"] <= end_yr)
        hist_bins.append({"label": f"{start_yr}s", "start": start_yr, "end": end_yr, "count": cnt})

    years = sorted({m["year"] for m in chronicle_models})
    span_label = f"{years[0]}–{years[-1]}" if len(years) >= 2 else (years[0] if years else report_date_iso[:4])
    latest_date = chronicle_models[0]["event_date_display"] if chronicle_models else report_date_iso

    featured_plates = [
        m for m in resolved_media.values()
        if m.get("corridor") != "Countywide"
    ][:4]
    if not featured_plates:
        featured_plates = list(resolved_media.values())[:4]

    ca_buckets = (ca_index_meta or {}).get("buckets") or {}
    ca_featured = (ca_index_meta or {}).get("featured") or []
    ca_counties_meta = (ca_index_meta or {}).get("counties") or []

    # Build Level 1 -> Level 2 Progressive Disclosure Hierarchy Tree
    disciplines_tree: list[dict[str, Any]] = []
    for b_key, b_label, b_desc in ASSET_BUCKETS:
        b_items = [m for m in chronicle_models if m["bucket_key"] == b_key]
        b_years = sorted({m["year_int"] for m in b_items}) if b_items else []
        b_span = f"{b_years[0]}–{b_years[-1]}" if len(b_years) >= 2 else (str(b_years[0]) if b_years else "")
        # Prefer iconic California statewide hero photo when statewide index is present
        b_hero = next((f["card_thumb"] for f in ca_featured if f.get("bucket_key") == b_key and f.get("card_thumb")), None)
        if not b_hero:
            b_hero = next((m["card_thumb"] for m in b_items if m.get("card_thumb")), None)
        if not b_hero:
            b_hero = next((m["media"]["image_url"] for m in b_items if m.get("media") and m["media"].get("image_url")), None)

        subs_list: list[dict[str, Any]] = []
        for s_key, s_label, s_desc in SUB_BUCKETS.get(b_key, []):
            s_items = [m for m in b_items if m["sub_key"] == s_key]
            s_years = sorted({m["year_int"] for m in s_items}) if s_items else []
            s_span = f"{s_years[0]}–{s_years[-1]}" if len(s_years) >= 2 else (str(s_years[0]) if s_years else "")
            s_hero = next((f["card_thumb"] for f in ca_featured if f.get("sub_key") == s_key and f.get("card_thumb")), None) or next((m["card_thumb"] for m in s_items if m.get("card_thumb")), None)
            s_samples = [m["headline"] for m in s_items if m.get("card_thumb")][:2] or [m["headline"] for m in s_items[:2]]
            subs_list.append(
                {
                    "key": s_key,
                    "label": s_label,
                    "description": s_desc,
                    "count": ((ca_index_meta or {}).get("subs") or {}).get(s_key, len(s_items)),
                    "span": s_span,
                    "hero_url": s_hero,
                    "samples": s_samples,
                }
            )
        disciplines_tree.append(
            {
                "key": b_key,
                "label": b_label,
                "description": b_desc,
                "count": ca_buckets.get(b_key, len(b_items)),
                "span": b_span or "1769–2026",
                "hero_url": b_hero,
                "sub_buckets": subs_list,
            }
        )

    photo_count = int((ca_index_meta or {}).get("total_photos") or sum(1 for m in chronicle_models if m.get("card_thumb")))
    geocoded_count = int((ca_index_meta or {}).get("total_geocoded") or sum(1 for m in chronicle_models if m.get("lat") is not None and m.get("lon") is not None))
    display_total = int((ca_index_meta or {}).get("total_records") or len(chronicle_models))
    display_county_count = int((ca_index_meta or {}).get("county_count") or len(counties))
    signals_json_safe = (
        "[]"
        if external_data_script
        else json.dumps(chronicle_models, ensure_ascii=True).replace("</", "<\\/")
    )
    media_json_safe = json.dumps(resolved_media, ensure_ascii=True).replace("</", "<\\/")
    comparisons_json_safe = json.dumps(resolved_comparisons, ensure_ascii=True).replace("</", "<\\/")
    field_guides_json_safe = json.dumps(FIELD_GUIDES, ensure_ascii=True).replace("</", "<\\/")
    histogram_json_safe = json.dumps(
        (ca_index_meta or {}).get("histogram") or hist_bins,
        ensure_ascii=True,
    ).replace("</", "<\\/")
    disciplines_json_safe = json.dumps(disciplines_tree, ensure_ascii=True).replace("</", "<\\/")

    # Group California counties by region for clean dropdown optgroups
    ca_regions: dict[str, list[dict[str, Any]]] = {}
    for c_meta in ca_counties_meta:
        ca_regions.setdefault(c_meta["region"], []).append(c_meta)

    html = template.render(
        report_date=report_date_iso,
        latest_date=latest_date,
        span_label=span_label,
        total_records=display_total,
        county_total=display_county_count,
        photo_count=photo_count,
        geocoded_count=geocoded_count,
        comparison_count=len(resolved_comparisons),
        external_data_script=external_data_script,
        ca_index_script=ca_index_script,
        corridors_script=corridors_script,
        has_statewide=bool(ca_index_script),
        ca_regions=ca_regions,
        signals_json=signals_json_safe,
        media_json=media_json_safe,
        comparisons_json=comparisons_json_safe,
        field_guides_json=field_guides_json_safe,
        decade_histogram_json=histogram_json_safe,
        disciplines_tree=disciplines_tree,
        disciplines_json=disciplines_json_safe,
        featured_plates=featured_plates,
        bucket_summaries=bucket_summaries,
        counties=counties,
        county_counts=county_counts,
        corridors=corridors,
        decades=decades,
        generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )
    return (html, chronicle_models)


def render_api_page_html(
    counties: list[str],
    upgrade_url: str | None = None,
    report_date: date | None = None,
) -> str:
    """Render the dedicated quiet Pro Data, Newsroom & API Access page (`docs/api.html`)."""
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    template = env.get_template("api.html.j2")
    effective_date = report_date or date.today()
    resolved_upgrade = (upgrade_url or os.getenv("UPGRADE_URL") or DEFAULT_UPGRADE_URL).strip() or DEFAULT_UPGRADE_URL
    if resolved_upgrade == "#subscribe":
        resolved_upgrade = "#plans"

    return template.render(
        report_date=effective_date.isoformat(),
        counties=counties or ["Monterey County", "San Mateo County"],
        upgrade_url=resolved_upgrade,
        generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )


def render_archive_html(
    signals: list[StoredSignal],
    upgrade_url: str | None = None,
    report_date: date | None = None,
    tier: ExplorerTier = "free",
    media_map: dict[str, dict[str, Any]] | None = None,
) -> str:
    """Render the public Free Chronicle (`chronicle.html.j2`) or Newsroom/Pro terminal (`archive.html.j2`)."""
    if tier == "free":
        html, _ = render_chronicle_html(signals=signals, report_date=report_date, media_map=media_map)
        return html

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["usd"] = _format_usd
    env.filters["usd_compact"] = _format_usd_compact
    template = env.get_template("archive.html.j2")

    effective_date = report_date or date.today()
    report_date_iso = effective_date.isoformat()
    resolved_upgrade = (upgrade_url or os.getenv("UPGRADE_URL") or DEFAULT_UPGRADE_URL).strip() or DEFAULT_UPGRADE_URL

    tier_models = _to_paid_tier_models(signals, report_date_iso=report_date_iso, tier=tier)
    counties = sorted({s.county_name for s in signals})
    categories = sorted({s.category for s in signals})
    metrics = _build_archive_metrics(signals, report_date_iso=report_date_iso)
    signals_json_safe = json.dumps(tier_models, ensure_ascii=True).replace("</", "<\\/")

    return template.render(
        tier=tier,
        tier_meta=TIER_META[tier],
        report_date=report_date_iso,
        issue_id=format_iso_week(effective_date),
        upgrade_url=resolved_upgrade,
        signals=tier_models,
        signals_json=signals_json_safe,
        counties=counties,
        categories=categories,
        metrics=metrics,
        generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )


def generate_api_page(
    db_path: str | Path = "data/signals.db",
    output_path: str | Path = "docs/api.html",
    upgrade_url: str | None = None,
    report_date: date | None = None,
) -> Path:
    """Generate the dedicated Pro Data & API page at docs/api.html."""
    with SignalStore(db_path) as store:
        signals = store.get_archive_signals(min_score=1)
    counties = sorted({s.county_name for s in signals})
    html = render_api_page_html(
        counties=counties,
        upgrade_url=upgrade_url,
        report_date=report_date,
    )
    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(html, encoding="utf-8")
    return out_file


def generate_public_archive(
    db_path: str | Path = "data/signals.db",
    output_path: str | Path = "docs/index.html",
    min_score: int = 7,
    upgrade_url: str | None = None,
    report_date: date | None = None,
    tier: ExplorerTier = "free",
) -> Path:
    """Generate the public Free Civic Chronicle (`docs/index.html` + `docs/api.html`) or paid terminal."""
    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)

    media_map: dict[str, dict[str, Any]] = {}
    comparisons: list[dict[str, Any]] = []
    with SignalStore(db_path) as store:
        if tier == "free":
            signals = store.get_chronicle_signals(min_score=min(min_score, 4))
            if not signals:
                signals = store.get_archive_signals(min_score=min_score)
            media_map = store.get_all_corridor_media()
            comparisons = store.get_all_photo_comparisons()
        else:
            signals = store.get_archive_signals(min_score=min_score)

    if tier == "free":
        data_dir = out_file.parent / "data"
        data_dir.mkdir(parents=True, exist_ok=True)

        ca_index_json_path = data_dir / "ca" / "index.json"
        ca_index_script: str | None = None
        ca_index_meta: dict[str, Any] | None = None
        if ca_index_json_path.exists():
            ca_index_meta = json.loads(ca_index_json_path.read_text(encoding="utf-8"))
            ca_index_script = "data/ca/index.js"

        corridors_script = "data/corridors.js" if (data_dir / "corridors.js").exists() else None

        html, chronicle_models = render_chronicle_html(
            signals=signals,
            report_date=report_date,
            media_map=media_map,
            external_data_script="data/chronicle.js",
            comparisons=comparisons,
            ca_index_script=ca_index_script,
            ca_index_meta=ca_index_meta,
            corridors_script=corridors_script,
        )
        out_file.write_text(html, encoding="utf-8")

        # Write external JS/JSON dataset so 1,200+ bridges/highways/landmarks load & search in <10ms
        # on BOTH GitHub Pages (HTTPS) and local double-click (file://) with zero CORS issues.
        json_text = json.dumps(chronicle_models, ensure_ascii=True)
        (data_dir / "chronicle.json").write_text(json_text, encoding="utf-8")
        (data_dir / "chronicle.js").write_text(
            f"window.__CHRONICLE_DATA__ = {json_text};\n",
            encoding="utf-8",
        )

        # Generate companion quiet Data & API page alongside docs/index.html
        api_path = out_file.parent / "api.html"
        counties = sorted({s.county_name for s in signals})
        api_html = render_api_page_html(
            counties=counties,
            upgrade_url=upgrade_url,
            report_date=report_date,
        )
        api_path.write_text(api_html, encoding="utf-8")
    else:
        html = render_archive_html(
            signals=signals,
            upgrade_url=upgrade_url,
            report_date=report_date,
            tier=tier,
            media_map=media_map,
        )
        out_file.write_text(html, encoding="utf-8")

    return out_file
