"""Canonical California Highway Monographs Importer (Zero Clutter, Multi-County).

Builds ONE canonical monograph per official California highway route (Interstates,
U.S. Highways, California State Routes) plus distinct Mountain Passes, Tunnels &
Historic Roads:

1. Queries official Caltrans GIS (`CHhighway/Postmiles_1_mile`) for the authoritative
   243-route × 58-county matrix — so every highway appears cleanly in EVERY county it
   traverses, and opening any highway shows ALL counties it passes through.
2. Fetches Wikipedia overview, archival photograph, and cited History milestones for
   each canonical highway and caches them to `data/ca_highways_canonical_cache.json`.
3. Embeds all widening projects, bypasses, realignments, and official Caltrans bridge
   construction/reconstruction waves INSIDE each highway's single `embedded_timeline`
   instead of creating cluttered separate widening/milestone cards.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("ca-highways")

WIKIPEDIA_API = "https://en.wikipedia.org/w/api.php"
CALTRANS_POSTMILES_QUERY = (
    "https://caltrans-gis.dot.ca.gov/arcgis/rest/services/CHhighway/Postmiles_1_mile/MapServer/0/query"
)
USER_AGENT = "CivilAtlas/3.1 (https://github.com/joe-edw/muni-intel)"
CACHE_PATH = Path("data/ca_highways_canonical_cache.json")

WIKI_HIGHWAY_CATEGORIES = [
    "Category:State highways in California",
    "Category:Interstate Highways in California",
    "Category:U.S. Highways in California",
]

# Distinct physical passes, tunnels, and historic overland roads (NOT duplicate numbered routes)
DISTINCT_PASSES_AND_HISTORIC_ROADS: list[tuple[str, str, list[str]]] = [
    ("Pacheco Pass", "hwy_historic_align", ["santa_clara", "merced"]),
    ("Donner Pass", "hwy_historic_align", ["nevada", "placer"]),
    ("Cajon Pass", "hwy_historic_align", ["san_bernardino"]),
    ("Grapevine, California", "hwy_historic_align", ["kern", "los_angeles"]),
    ("Altamont Pass", "hwy_historic_align", ["alameda", "san_joaquin"]),
    ("Tehachapi Pass", "hwy_historic_align", ["kern"]),
    ("Tioga Pass", "hwy_historic_align", ["tuolumne", "mono"]),
    ("Gaviota Pass", "hwy_historic_align", ["santa_barbara"]),
    ("Cuesta Grade", "hwy_historic_align", ["san_luis_obispo"]),
    ("Devil's Slide (California)", "hwy_historic_align", ["san_mateo"]),
    ("Tom Lantos Tunnels", "hwy_historic_align", ["san_mateo"]),
    ("Caldecott Tunnel", "hwy_historic_align", ["alameda", "contra_costa"]),
    ("Ridge Route", "hwy_historic_align", ["los_angeles", "kern"]),
    ("U.S. Route 66 in California", "hwy_us_routes", ["san_bernardino", "los_angeles"]),
    ("U.S. Route 99 in California", "hwy_us_routes", ["imperial", "riverside", "san_bernardino", "los_angeles", "kern", "tulare", "fresno", "madera", "merced", "stanislaus", "san_joaquin", "sacramento", "sutter", "butte", "tehama", "shasta", "siskiyou"]),
    ("El Camino Real (California)", "hwy_historic_align", ["san_diego", "orange", "los_angeles", "ventura", "santa_barbara", "san_luis_obispo", "monterey", "san_benito", "santa_clara", "san_mateo", "san_francisco", "marin", "sonoma"]),
    ("Old Plank Road (California)", "hwy_historic_align", ["imperial"]),
    ("Lincoln Highway in California", "hwy_historic_align", ["san_francisco", "alameda", "san_joaquin", "sacramento", "placer", "el_dorado", "nevada"]),
    ("Arroyo Seco Parkway", "hwy_historic_align", ["los_angeles"]),
    ("Avenue of the Giants", "hwy_historic_align", ["humboldt"]),
    ("Skyline Boulevard", "hwy_historic_align", ["san_francisco", "san_mateo", "santa_clara", "santa_cruz"]),
    ("Feather River Highway", "hwy_historic_align", ["butte", "plumas"]),
    ("Palms to Pines Highway", "hwy_historic_align", ["riverside"]),
    ("Rim of the World Highway", "hwy_historic_align", ["san_bernardino"]),
    ("Angeles Crest Highway", "hwy_historic_align", ["los_angeles"]),
]

# Official California Interstates and active U.S. Highways (used to label Caltrans Route numbers accurately)
CA_INTERSTATE_NUMS: set[str] = {
    "5", "8", "10", "15", "40", "80", "105", "110", "205", "210", "215",
    "280", "380", "405", "505", "580", "605", "680", "710", "780", "805", "880", "980",
}
CA_US_ROUTE_NUMS: set[str] = {"6", "50", "95", "97", "101", "199", "395"}

YEAR_RE = re.compile(r"\b(17\d{2}|18\d{2}|19\d{2}|20[0-2]\d)\b")
HWY_MILESTONE_RE = re.compile(
    r"\b(?:widened|widen|four-lane|4-lane|six-lane|6-lane|eight-lane|8-lane|two-lane|2-lane|"
    r"bypass|bypassed|realigned|realignment|relocated|relocation|expressway|freeway|"
    r"interchange|opened|completed|constructed|built|designated|renumbered|relinquished|"
    r"replaced|upgraded|converted|extended|paved|tunnel|viaduct|stagecoach|toll road|dam|reservoir)\b",
    re.IGNORECASE,
)
BRIDGE_ROUTE_RE = re.compile(r"\b(?:ROUTE|RTE|SR|STATE\s+ROUTE|HWY|HIGHWAY|US|U\.S\.|I-?)\s*0?(\d{1,3})\b", re.IGNORECASE)


def _route_kind_and_labels(route_num: str) -> tuple[str, str, str, str, str]:
    """Return (route_code, canonical_headline, sub_key, sub_label, wiki_title) for a Caltrans RouteNum."""
    num = str(int(route_num)) if route_num.isdigit() else route_num.strip()
    if num in CA_INTERSTATE_NUMS:
        return (
            f"I-{num}",
            f"Interstate {num} in California",
            "hwy_interstates",
            "Interstate Highways",
            f"Interstate {num} in California",
        )
    if num in CA_US_ROUTE_NUMS:
        return (
            f"US {num}",
            f"U.S. Route {num} in California",
            "hwy_us_routes",
            "U.S. Highways",
            f"U.S. Route {num} in California",
        )
    return (
        f"SR {num}",
        f"California State Route {num}",
        "hwy_state_routes",
        "California State Routes",
        f"California State Route {num}",
    )


def _split_sentences_safe(text: str) -> list[str]:
    protected = re.sub(
        r"\b(U\.S\.|St\.|Mt\.|Ft\.|No\.|Co\.|Dr\.|Mr\.|Mrs\.|Jr\.|Sr\.|ca\.|c\.)\s+",
        lambda m: m.group(0).replace(".", "\uE000"),
        text or "",
    )
    protected = re.sub(r"\b([A-Z])\.\s+", lambda m: f"{m.group(1)}\uE000 ", protected)
    return [s.replace("\uE000", ".").strip() for s in re.split(r"(?<=[.!?])\s+", protected) if s.strip()]


def fetch_caltrans_route_counties(
    client: httpx.Client,
    ca_counties: dict[str, tuple[str, str, str]],
) -> dict[str, list[str]]:
    """Query official Caltrans GIS Postmiles for the authoritative RouteNum -> [county_slug] mapping."""
    try:
        resp = client.get(
            CALTRANS_POSTMILES_QUERY,
            params={
                "where": "1=1",
                "outFields": "Route,County",
                "returnDistinctValues": "true",
                "returnGeometry": "false",
                "f": "json",
            },
            timeout=25.0,
        )
        resp.raise_for_status()
        feats = resp.json().get("features") or []
    except Exception as exc:
        logger.warning("Caltrans Postmiles Route->County query failed: %s", exc)
        return {}

    route_to_slugs: dict[str, set[str]] = defaultdict(set)
    for f in feats:
        a = f.get("attributes") or {}
        r_raw = str(a.get("Route") or "").strip()
        co_code = str(a.get("County") or "").strip().upper()
        if not r_raw or co_code not in ca_counties:
            continue
        num = str(int(r_raw)) if r_raw.isdigit() else r_raw
        _, cslug, _ = ca_counties[co_code]
        route_to_slugs[num].add(cslug)

    result = {r: sorted(slugs) for r, slugs in route_to_slugs.items()}
    logger.info(
        "Loaded official Caltrans Route->County matrix: %d routes across %d county-route pairs",
        len(result),
        sum(len(v) for v in result.values()),
    )
    return result


def _discover_category_titles(client: httpx.Client, category: str) -> set[str]:
    titles: set[str] = set()
    cmcontinue = None
    while True:
        params: dict[str, str] = {
            "action": "query",
            "list": "categorymembers",
            "cmtitle": category,
            "cmnamespace": "0",
            "cmlimit": "250",
            "format": "json",
        }
        if cmcontinue:
            params["cmcontinue"] = cmcontinue
        try:
            resp = client.get(WIKIPEDIA_API, params=params, timeout=20.0)
            if resp.status_code != 200:
                break
            data = resp.json()
        except Exception:
            break
        for m in (data.get("query") or {}).get("categorymembers") or []:
            t = str(m.get("title") or "").strip()
            if t and not t.lower().startswith(("list of", "history of", "state highways in", "california state highway")):
                titles.add(t)
        cmcontinue = (data.get("continue") or {}).get("cmcontinue")
        if not cmcontinue:
            break
        time.sleep(0.15)
    return titles


def _fetch_wiki_intros_and_photos(client: httpx.Client, titles: list[str]) -> dict[str, dict[str, Any]]:
    meta: dict[str, dict[str, Any]] = {}
    for start in range(0, len(titles), 20):
        chunk = titles[start : start + 20]
        for attempt in range(3):
            try:
                resp = client.get(
                    WIKIPEDIA_API,
                    params={
                        "action": "query",
                        "titles": "|".join(chunk),
                        "redirects": "1",
                        "prop": "extracts|pageimages|info|coordinates",
                        "exintro": "1",
                        "explaintext": "1",
                        "pithumbsize": "900",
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
            except Exception:
                time.sleep(1.0)
                continue

            redirects = {r["from"]: r["to"] for r in (q.get("redirects") or [])}
            normalized = {n["from"]: n["to"] for n in (q.get("normalized") or [])}
            pages_by_title: dict[str, dict[str, Any]] = {}
            for p in (q.get("pages") or {}).values():
                if p.get("missing") is not None:
                    continue
                pt = str(p.get("title") or "").strip()
                intro = re.sub(r"\s+", " ", str(p.get("extract") or "")).strip()
                if not pt or not intro:
                    continue
                coords = p.get("coordinates") or []
                lat = float(coords[0]["lat"]) if coords else None
                lon = float(coords[0]["lon"]) if coords else None
                if lat is not None and not (32.4 <= lat <= 42.1 and -124.6 <= lon <= -114.0):
                    lat, lon = None, None
                pages_by_title[pt] = {
                    "title": pt,
                    "intro": intro,
                    "thumb": (p.get("thumbnail") or {}).get("source"),
                    "url": str(p.get("fullurl") or f"https://en.wikipedia.org/wiki/{quote(pt.replace(' ', '_'))}"),
                    "lat": lat,
                    "lon": lon,
                }

            for orig in chunk:
                norm = normalized.get(orig, orig)
                resolved = redirects.get(norm, norm)
                if resolved in pages_by_title:
                    meta[orig] = pages_by_title[resolved]
            break
        time.sleep(0.25)
    return meta


def _extract_history_milestones_from_text(full_text: str, source_label: str) -> list[dict[str, Any]]:
    """Extract verbatim dated widening/alignment/realignment milestones from Wikipedia History text."""
    hist_part = full_text
    hm = re.search(r"==\s*(?:History|Former alignments?|Routing history|Background|Names)\s*==", full_text, re.IGNORECASE)
    if hm:
        hist_part = full_text[hm.start():]
    em = re.search(r"==\s*(?:Major intersections|Junction list|Exit list|See also|References|External links)\s*==", hist_part, re.IGNORECASE)
    if em:
        hist_part = hist_part[:em.start()]

    clean_hist = re.sub(r"=+\s*[^=\n]+\s*=+", ". ", hist_part)
    sents = _split_sentences_safe(re.sub(r"\s+", " ", clean_hist))
    events: list[dict[str, Any]] = []
    seen_yr: set[int] = set()
    for sent in sents:
        if len(sent) < 42 or len(sent) > 420:
            continue
        if not HWY_MILESTONE_RE.search(sent):
            continue
        yrs = [int(y) for y in YEAR_RE.findall(sent) if 1800 <= int(y) <= 2026]
        if not yrs:
            continue
        yr = yrs[0]
        if yr in seen_yr:
            continue
        seen_yr.add(yr)
        events.append(
            {
                "year": str(yr),
                "year_int": yr,
                "label": "Historical Alignment / Widening",
                "source": source_label,
                "text": sent,
            }
        )
    events.sort(key=lambda e: e["year_int"])
    return events[:14]


def _fetch_wiki_history_milestones(
    client: httpx.Client,
    titles: list[str],
) -> dict[str, list[dict[str, Any]]]:
    """Fetch full plain-text History sections for priority routes to embed widening milestones inside each monograph."""
    out: dict[str, list[dict[str, Any]]] = {}
    for idx, title in enumerate(titles):
        for attempt in range(2):
            try:
                resp = client.get(
                    WIKIPEDIA_API,
                    params={
                        "action": "query",
                        "titles": title,
                        "redirects": "1",
                        "prop": "extracts",
                        "explaintext": "1",
                        "exchars": "9000",
                        "format": "json",
                    },
                    timeout=18.0,
                )
                if resp.status_code == 429:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                if resp.status_code != 200:
                    break
                pages = (resp.json().get("query") or {}).get("pages") or {}
                for p in pages.values():
                    ext = str(p.get("extract") or "").strip()
                    if len(ext) > 250:
                        ms = _extract_history_milestones_from_text(ext, f"Wikipedia · {p.get('title') or title}")
                        if ms:
                            out[title] = ms
                break
            except Exception:
                time.sleep(0.5)
        if (idx + 1) % 30 == 0:
            logger.info("Embedded Wikipedia widening/history timelines for %d/%d priority routes...", idx + 1, len(titles))
        time.sleep(0.16)
    return out


def _index_caltrans_bridges_by_route(
    caltrans_bridges: list[dict[str, Any]],
) -> tuple[dict[str, list[dict[str, Any]]], dict[tuple[str, str], list[dict[str, Any]]]]:
    """Group Caltrans State Highway Bridges by RouteNum (statewide and per-county)."""
    by_route: dict[str, list[dict[str, Any]]] = defaultdict(list)
    by_route_county: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for b in caltrans_bridges:
        if "State Highway" not in str(b.get("body_name") or ""):
            continue
        blob = f"{b.get('headline') or ''} {b.get('summary') or ''} {b.get('corridor') or ''}"
        m = BRIDGE_ROUTE_RE.search(blob)
        if not m:
            continue
        rnum = str(int(m.group(1)))
        by_route[rnum].append(b)
        by_route_county[(rnum, str(b.get("county_slug") or ""))].append(b)
    return by_route, by_route_county


def _build_caltrans_bridge_wave_events(route_code: str, spans: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build factual Caltrans bridge build-out & widening wave timeline items from official YRBLT/YRRECON."""
    if not spans:
        return []
    era_bins: dict[str, list[dict[str, Any]]] = defaultdict(list)
    recon_spans: list[tuple[int, dict[str, Any]]] = []
    for s in spans:
        yr = s.get("year_int")
        if isinstance(yr, int):
            decade = f"{(yr // 10) * 10}s"
            era_bins[decade].append(s)
        ryr = s.get("year_reconstructed")
        if ryr and str(ryr).isdigit():
            recon_spans.append((int(ryr), s))

    events: list[dict[str, Any]] = []
    for dec, grp in sorted(era_bins.items()):
        yrs = sorted(s["year_int"] for s in grp if isinstance(s.get("year_int"), int))
        counties_hit = sorted({str(s.get("county_name") or "").replace(" County", "") for s in grp if s.get("county_name")})
        sample_names = [str(s.get("headline") or "").split("—")[0].strip() for s in grp[:3] if s.get("headline")]
        yr_range = f"{yrs[0]}–{yrs[-1]}" if len(yrs) >= 2 and yrs[0] != yrs[-1] else str(yrs[0])
        co_str = ", ".join(counties_hit[:5]) + ("…" if len(counties_hit) > 5 else "")
        events.append(
            {
                "year": str(yrs[0]),
                "year_int": yrs[0],
                "label": f"Caltrans Bridge Construction Wave ({dec})",
                "source": "Caltrans State Highway Bridge Inventory",
                "text": (
                    f"{len(grp)} official Caltrans state highway bridge(s) constructed along {route_code} "
                    f"({yr_range}) across {co_str}"
                    + (f" — including {', '.join(sample_names)}" if sample_names else "")
                    + "."
                ),
            }
        )

    if recon_spans:
        recon_spans.sort(key=lambda t: t[0])
        r_first, r_last = recon_spans[0][0], recon_spans[-1][0]
        r_range = f"{r_first}–{r_last}" if r_first != r_last else str(r_first)
        events.append(
            {
                "year": str(r_first),
                "year_int": r_first,
                "label": "Caltrans Widening & Structural Reconstruction",
                "source": "Caltrans State Highway Bridge Inventory",
                "text": (
                    f"{len(recon_spans)} bridge(s) along {route_code} carry official Caltrans reconstruction/"
                    f"widening records ({r_range})."
                ),
            }
        )
    events.sort(key=lambda e: e["year_int"])
    return events


def build_canonical_highways(
    client: httpx.Client,
    ca_counties: dict[str, tuple[str, str, str]],
    county_centroids: dict[str, tuple[float, float, str]],
    caltrans_bridges: list[dict[str, Any]],
    sqlite_highway_milestones: list[dict[str, Any]] | None = None,
    use_cache: bool = True,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Return (statewide_canonical_highways, per_county_highway_entries).

    - `statewide_canonical_highways`: ONE unique canonical monograph per highway route
      (all ~243 Caltrans routes + distinct passes/tunnels) for Statewide browsing.
    - `per_county_highway_entries`: Each canonical highway placed cleanly into EVERY
      county it traverses (1 card per highway per county, carrying its full multi-county
      `counties` & `county_slugs` list and complete `embedded_timeline`).
    """
    slug_to_name = {slug: cname for _, (cname, slug, _) in ca_counties.items()}
    route_to_slugs = fetch_caltrans_route_counties(client, ca_counties)
    bridges_by_route, bridges_by_route_county = _index_caltrans_bridges_by_route(caltrans_bridges)

    # Fold any bridge-observed route counties into route_to_slugs if Caltrans Postmiles missed any
    for (rnum, cslug) in bridges_by_route_county.keys():
        if cslug in slug_to_name:
            route_to_slugs.setdefault(rnum, [])
            if cslug not in route_to_slugs[rnum]:
                route_to_slugs[rnum].append(cslug)

    # Build the exact list of Wikipedia titles we need metadata for
    route_nums_sorted = sorted(route_to_slugs.keys(), key=lambda x: (0 if x.isdigit() else 1, int(x) if x.isdigit() else 9999, x))
    needed_titles: list[str] = []
    route_wiki_map: dict[str, str] = {}
    for rnum in route_nums_sorted:
        _, _, _, _, wtitle = _route_kind_and_labels(rnum)
        route_wiki_map[rnum] = wtitle
        needed_titles.append(wtitle)
        # Fallback title for single-state Interstates/US routes without "in California" suffix
        if wtitle.endswith(" in California"):
            needed_titles.append(wtitle.replace(" in California", ""))

    for ptitle, _, _ in DISTINCT_PASSES_AND_HISTORIC_ROADS:
        needed_titles.append(ptitle)

    # Load or fetch Wikipedia metadata + embedded history timelines
    wiki_cache: dict[str, Any] = {}
    if use_cache and CACHE_PATH.exists():
        try:
            wiki_cache = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            wiki_cache = {}

    article_meta: dict[str, dict[str, Any]] = wiki_cache.get("article_meta") or {}
    history_milestones: dict[str, list[dict[str, Any]]] = wiki_cache.get("history_milestones") or {}

    missing_titles = [t for t in dict.fromkeys(needed_titles) if t not in article_meta]
    cache_dirty = False
    if missing_titles:
        logger.info("Fetching Wikipedia intros & photos for %d canonical California highway & pass titles...", len(missing_titles))
        fetched = _fetch_wiki_intros_and_photos(client, missing_titles)
        article_meta.update(fetched)
        cache_dirty = True

    # Fetch embedded Wikipedia widening/alignment timelines for key marquee routes & passes (live browser fetches ALL others on demand!)
    priority_for_history: list[str] = [p[0] for p in DISTINCT_PASSES_AND_HISTORIC_ROADS]
    for rnum in ("1", "5", "8", "10", "15", "17", "25", "50", "68", "80", "82", "84", "92", "99", "101", "110", "129", "146", "152", "156", "280", "395", "405", "580", "680", "880"):
        wt = route_wiki_map.get(rnum, "")
        if not wt:
            continue
        resolved_title = (article_meta.get(wt) or article_meta.get(wt.replace(" in California", "")) or {}).get("title")
        if resolved_title and resolved_title not in priority_for_history:
            priority_for_history.append(resolved_title)
    missing_hist = [t for t in priority_for_history if t not in history_milestones]
    if missing_hist:
        logger.info("Fetching embedded widening/alignment milestones for %d marquee routes & passes...", len(missing_hist))
        history_milestones.update(_fetch_wiki_history_milestones(client, missing_hist))
        cache_dirty = True

    if cache_dirty:
        CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(
            json.dumps({"article_meta": article_meta, "history_milestones": history_milestones}, ensure_ascii=False),
            encoding="utf-8",
        )
        logger.info("Cached canonical highway metadata (%d articles, %d timelines) to %s", len(article_meta), len(history_milestones), CACHE_PATH)
    else:
        logger.info("Loaded %d cached canonical highway articles (%d timelines) from %s", len(article_meta), len(history_milestones), CACHE_PATH)

    # Index optional legacy SQLite highway milestone rows (Monterey / San Mateo) by route_num so they fold cleanly into timelines
    sqlite_by_route: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in (sqlite_highway_milestones or []):
        blob = f"{row.get('body_name') or ''} {row.get('headline') or ''}"
        m = BRIDGE_ROUTE_RE.search(blob)
        if m:
            sqlite_by_route[str(int(m.group(1)))].append(row)

    statewide_canon: list[dict[str, Any]] = []
    per_county_entries: list[dict[str, Any]] = []

    def _compute_midpoint(spans: list[dict[str, Any]], fallback_slug: str, wiki_meta: dict[str, Any] | None) -> tuple[float, float]:
        pts = [(s["lat"], s["lon"]) for s in spans if s.get("lat") is not None and s.get("lon") is not None]
        if pts:
            pts.sort()
            mid = pts[len(pts) // 2]
            return round(mid[0], 5), round(mid[1], 5)
        if wiki_meta and wiki_meta.get("lat") is not None:
            return round(float(wiki_meta["lat"]), 5), round(float(wiki_meta["lon"]), 5)
        clat, clon, _ = county_centroids.get(fallback_slug, (36.7783, -119.4179, ""))
        return round(clat, 4), round(clon, 4)

    # 1. Build ONE Canonical Monograph for each of the ~243 official Caltrans State/US/Interstate Routes
    for rnum in route_nums_sorted:
        cslugs = sorted(s for s in route_to_slugs.get(rnum, []) if s in slug_to_name)
        if not cslugs:
            continue
        cnames = [slug_to_name[s] for s in cslugs]
        cshorts = [cn.replace(" County", "") for cn in cnames]
        route_code, default_headline, sub_key, sub_label, wtitle = _route_kind_and_labels(rnum)
        meta = article_meta.get(wtitle) or article_meta.get(wtitle.replace(" in California", ""))

        spans_all = bridges_by_route.get(rnum, [])
        bridge_years = sorted(s["year_int"] for s in spans_all if isinstance(s.get("year_int"), int))
        bridge_span_str = f"{bridge_years[0]}–{bridge_years[-1]}" if len(bridge_years) >= 2 else (str(bridge_years[0]) if bridge_years else "")

        # Combine embedded widening/alignment milestones + Caltrans bridge build-out waves + Monterey/San Mateo SQLite notes
        timeline: list[dict[str, Any]] = []
        if meta:
            timeline.extend(history_milestones.get(meta["title"], []) or history_milestones.get(wtitle, []))
        timeline.extend(_build_caltrans_bridge_wave_events(route_code, spans_all))
        for srow in sqlite_by_route.get(rnum, []):
            yr = srow.get("year_int")
            if isinstance(yr, int):
                timeline.append(
                    {
                        "year": str(yr),
                        "year_int": yr,
                        "label": "County Corridor Milestone",
                        "source": str(srow.get("body_name") or "County Highway Archive"),
                        "text": f"{srow.get('headline')}: {srow.get('summary')}",
                    }
                )
        # Deduplicate & sort timeline chronologically
        dedup_tl: list[dict[str, Any]] = []
        seen_tl: set[str] = set()
        for ev in sorted(timeline, key=lambda e: (e.get("year_int") or 9999, e.get("label") or "")):
            k = f"{ev.get('year')}::{str(ev.get('text') or '')[:48].lower()}"
            if k in seen_tl:
                continue
            seen_tl.add(k)
            dedup_tl.append(ev)

        # Primary year strictly from documented primary sources (earliest timeline/bridge year, else None)
        intro_yrs = [int(y) for y in YEAR_RE.findall(meta["intro"]) if 1850 <= int(y) <= 2026] if meta else []
        tl_yrs = [int(ev["year_int"]) for ev in dedup_tl if isinstance(ev.get("year_int"), int)]
        all_documented_yrs = intro_yrs + bridge_years + tl_yrs
        primary_yr: int | None = min(all_documented_yrs) if all_documented_yrs else None

        if meta:
            intro_sents = _split_sentences_safe(meta["intro"])
            summary = " ".join(intro_sents[:3]).strip()
            if len(summary) > 480:
                summary = summary[:477].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
        else:
            summary = (
                f"{default_headline} ({route_code}) is a California state highway traversing "
                f"{', '.join(cnames)}"
                + (f", with {len(spans_all)} official Caltrans state highway bridge structures ({bridge_span_str})." if spans_all else ".")
            )

        counties_summary = (
            cnames[0]
            if len(cnames) == 1
            else (
                " · ".join(cshorts)
                if len(cshorts) <= 4
                else f"{len(cnames)} Counties ({', '.join(cshorts[:3])} + {len(cnames) - 3} more)"
            )
        )
        canonical_id = f"hwy-{re.sub(r'[^a-z0-9]+', '-', route_code.lower()).strip('-')}"
        sw_lat, sw_lon = _compute_midpoint(spans_all, cslugs[0], meta)
        ref_url = meta["url"] if meta else "https://gisdata-caltrans.opendata.arcgis.com/"
        ref_label = f"Read full {route_code} alignment history on Wikipedia" if meta else "View Caltrans GIS Highway Network"

        base_record: dict[str, Any] = {
            "id": canonical_id,
            "county_slug": cslugs[0],
            "county_name": counties_summary,
            "counties": cnames,
            "county_slugs": cslugs,
            "route_num": rnum,
            "route_code": route_code,
            "bridge_count": len(spans_all),
            "bridge_span": bridge_span_str,
            "embedded_timeline": dedup_tl[:20],
            "body_name": "Caltrans State Highway Network & Wikipedia Archive",
            "event_date": f"{primary_yr}-01-01" if primary_yr is not None else "",
            "event_date_display": (
                f"{primary_yr}–{bridge_years[-1]}"
                if (primary_yr is not None and bridge_years and bridge_years[-1] > primary_yr)
                else (str(primary_yr) if primary_yr is not None else "Year Not Recorded")
            ),
            "year": str(primary_yr) if primary_yr is not None else "",
            "year_int": primary_yr,
            "year_reconstructed": None,
            "bridge_no": route_code,
            "length_ft": None,
            "length_ft_num": None,
            "deck_width_ft": None,
            "main_spans": len(spans_all) if spans_all else None,
            "struct_type": "highway",
            "lat": sw_lat,
            "lon": sw_lon,
            "decade": (
                "Undated" if primary_yr is None
                else ("1700–1899" if primary_yr < 1900 else ("1900–1949" if primary_yr < 1950 else ("1950–1999" if primary_yr < 2000 else f"{(primary_yr // 10) * 10}s")))
            ),
            "corridor": counties_summary,
            "bucket_key": "highways",
            "bucket_label": "Highways, Freeways & Tunnels",
            "sub_key": sub_key,
            "sub_label": sub_label,
            "zoning_plain": f"{route_code} · {len(cnames)} {'County' if len(cnames) == 1 else 'Counties'}" + (f" · {len(spans_all)} Caltrans Spans" if spans_all else ""),
            "headline": default_headline.replace(" in California", ""),
            "summary": summary,
            "card_thumb": meta["thumb"] if meta else None,
            "media": (
                {
                    "image_url": meta["thumb"],
                    "commons_page_url": meta["url"],
                    "title": meta["title"],
                    "caption": f"{default_headline} — Wikimedia Commons",
                    "author": "Wikimedia Commons",
                    "license_name": "Wikimedia Commons",
                }
                if (meta and meta.get("thumb"))
                else None
            ),
            "reference_url": ref_url,
            "reference_label": ref_label,
            "is_icon": True,
        }
        statewide_canon.append(base_record)

        # Place this exact canonical highway into EVERY county shard it traverses (with county-centered pin!)
        for cslug in cslugs:
            co_spans = bridges_by_route_county.get((rnum, cslug), [])
            co_lat, co_lon = _compute_midpoint(co_spans, cslug, None)
            co_rec = dict(base_record)
            co_rec["county_slug"] = cslug
            co_rec["lat"] = co_lat
            co_rec["lon"] = co_lon
            per_county_entries.append(co_rec)

    # 2. Build ONE Canonical Monograph for each distinct Mountain Pass, Tunnel, or Historic Overland Road
    for ptitle, psub, pslugs in DISTINCT_PASSES_AND_HISTORIC_ROADS:
        meta = article_meta.get(ptitle)
        if not meta:
            continue
        valid_slugs = [s for s in pslugs if s in slug_to_name]
        if not valid_slugs:
            continue
        cnames = [slug_to_name[s] for s in valid_slugs]
        cshorts = [cn.replace(" County", "") for cn in cnames]
        counties_summary = (
            cnames[0]
            if len(cnames) == 1
            else (
                " · ".join(cshorts)
                if len(cshorts) <= 4
                else f"{len(cnames)} Counties ({', '.join(cshorts[:3])} + {len(cnames) - 3} more)"
            )
        )
        tl = history_milestones.get(meta["title"], []) or history_milestones.get(ptitle, [])
        intro_yrs = [int(y) for y in YEAR_RE.findall(meta["intro"]) if 1750 <= int(y) <= 2026]
        tl_yrs = [int(ev["year_int"]) for ev in tl if isinstance(ev.get("year_int"), int)]
        all_yrs = intro_yrs + tl_yrs
        primary_yr = min(all_yrs) if all_yrs else None

        intro_sents = _split_sentences_safe(meta["intro"])
        summary = " ".join(intro_sents[:3]).strip()
        if len(summary) > 480:
            summary = summary[:477].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"

        clean_head = meta["title"].replace(" (California)", "").replace(" in California", "")
        pid = f"hwy-pass-{re.sub(r'[^a-z0-9]+', '-', clean_head.lower()).strip('-')}"
        sub_label = "U.S. Highways" if psub == "hwy_us_routes" else "Mountain Passes, Tunnels & Historic Roads"
        lat, lon = _compute_midpoint([], valid_slugs[0], meta)

        # Detect associated route number (e.g. Pacheco Pass -> SR 152, Devil's Slide -> SR 1)
        rm = re.search(r"\b(?:State\s+Route|SR|U\.S\.\s+Route|Interstate)\s+(\d{1,3})\b", meta["intro"], re.IGNORECASE)
        assoc_rnum = rm.group(1) if rm else None

        pass_rec: dict[str, Any] = {
            "id": pid,
            "county_slug": valid_slugs[0],
            "county_name": counties_summary,
            "counties": cnames,
            "county_slugs": valid_slugs,
            "route_num": assoc_rnum,
            "route_code": f"Route {assoc_rnum}" if assoc_rnum else None,
            "bridge_count": 0,
            "bridge_span": "",
            "embedded_timeline": tl[:18],
            "body_name": "California Historic Highway & Pass Monograph (Wikipedia)",
            "event_date": f"{primary_yr}-01-01" if primary_yr is not None else "",
            "event_date_display": str(primary_yr) if primary_yr is not None else "Year Not Recorded",
            "year": str(primary_yr) if primary_yr is not None else "",
            "year_int": primary_yr,
            "year_reconstructed": None,
            "bridge_no": None,
            "length_ft": None,
            "length_ft_num": None,
            "deck_width_ft": None,
            "main_spans": None,
            "struct_type": "tunnel" if "tunnel" in clean_head.lower() else "highway",
            "lat": lat,
            "lon": lon,
            "decade": (
                "Undated" if primary_yr is None
                else ("1700–1899" if primary_yr < 1900 else ("1900–1949" if primary_yr < 1950 else ("1950–1999" if primary_yr < 2000 else f"{(primary_yr // 10) * 10}s")))
            ),
            "corridor": counties_summary,
            "bucket_key": "highways",
            "bucket_label": "Highways, Freeways & Tunnels",
            "sub_key": psub,
            "sub_label": sub_label,
            "zoning_plain": sub_label + (f" · Route {assoc_rnum}" if assoc_rnum else ""),
            "headline": clean_head,
            "summary": summary,
            "card_thumb": meta["thumb"],
            "media": (
                {
                    "image_url": meta["thumb"],
                    "commons_page_url": meta["url"],
                    "title": meta["title"],
                    "caption": f"{clean_head} — Wikimedia Commons",
                    "author": "Wikimedia Commons",
                    "license_name": "Wikimedia Commons",
                }
                if meta.get("thumb")
                else None
            ),
            "reference_url": meta["url"],
            "reference_label": "Read historical article on Wikipedia",
            "is_icon": True,
        }
        statewide_canon.append(pass_rec)
        for cslug in valid_slugs:
            co_rec = dict(pass_rec)
            co_rec["county_slug"] = cslug
            if len(valid_slugs) > 1 and cslug != valid_slugs[0]:
                clat, clon, _ = county_centroids.get(cslug, (lat, lon, ""))
                co_rec["lat"] = round(clat, 4)
                co_rec["lon"] = round(clon, 4)
            per_county_entries.append(co_rec)

    logger.info(
        "Built %d canonical statewide highways & passes (%d clean multi-county shard entries, zero separate widening clutter)",
        len(statewide_canon),
        len(per_county_entries),
    )
    return statewide_canon, per_county_entries
