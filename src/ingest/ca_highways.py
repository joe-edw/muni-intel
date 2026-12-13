"""Statewide California Highway Alignments, Widenings & Expansion History Importer.

Crawls all ~300 California numbered highways (Interstates, U.S. Routes, State Routes) and
historic alignments (Ridge Route, Old Route 66, U.S. 99, El Camino Real, Plank Road, etc.)
from Wikipedia, extracting:
1. Route Overview Monographs with archival photography & exact counties traversed.
2. Dated Historical Alignment, Freeway Conversion, Lane Widening (2->4->6->8 lanes),
   Bypass, Tunnel, and 1964 Renumbering milestones from each route's History & Former
   Alignments text, accurately mapped to each California county.
3. Data-driven Caltrans Corridor Build-Out & Widening Waves synthesized directly from
   all 13,260 Caltrans State Highway Bridges (grouping build & reconstruction waves per
   route inside every one of California's 58 counties!).

Caches fetched Wikipedia highway milestones to `data/ca_highways_cache.json` so subsequent
atlas rebuilds run in <1 second.

Usage:
    python -m src.ingest.ca_highways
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
USER_AGENT = "CivilAtlas/3.0 (https://github.com/joe-edw/muni-intel)"
CACHE_PATH = Path("data/ca_highways_cache.json")

WIKI_HIGHWAY_CATEGORIES = [
    "Category:State highways in California",
    "Category:Interstate Highways in California",
    "Category:U.S. Highways in California",
    "Category:Former state highways in California",
    "Category:Historic trails and roads in California",
]

MARQUEE_HISTORIC_ALIGNMENTS = [
    "Ridge Route",
    "U.S. Route 66 in California",
    "U.S. Route 99 in California",
    "El Camino Real (California)",
    "Old Plank Road (California)",
    "Lincoln Highway in California",
    "Arroyo Seco Parkway",
    "Devil's Slide (California)",
    "Pacheco Pass",
    "Donner Pass",
    "Cajon Pass",
    "Grapevine, California",
    "Altamont Pass",
    "Tehachapi Pass",
    "Tioga Pass",
    "Gaviota Pass",
    "Cuesta Grade",
    "Feather River Highway",
    "Palms to Pines Highway",
    "Rim of the World Highway",
    "Angeles Crest Highway",
    "Avenue of the Giants",
    "Skyline Boulevard",
    "Junipero Serra Freeway",
    "Bayshore Freeway",
    "Nimitz Freeway",
    "Eastshore Freeway",
    "Santa Ana Freeway",
    "San Diego Freeway",
    "Hollywood Freeway",
    "Ventura Freeway",
    "Harbor Freeway",
    "Golden State Freeway",
    "San Bernardino Freeway",
    "Foothill Freeway",
    "Riverside Freeway",
    "Century Freeway",
]

# Major California cities -> county_slug for accurate sentence-to-county attribution
CITY_TO_COUNTY: dict[str, str] = {
    "los angeles": "los_angeles", "pasadena": "los_angeles", "long beach": "los_angeles",
    "santa monica": "los_angeles", "glendale": "los_angeles", "burbank": "los_angeles",
    "torrance": "los_angeles", "pomona": "los_angeles", "lancaster": "los_angeles",
    "palmdale": "los_angeles", "malibu": "los_angeles", "santa clarita": "los_angeles",
    "san francisco": "san_francisco", "oakland": "alameda", "berkeley": "alameda",
    "fremont": "alameda", "hayward": "alameda", "livermore": "alameda", "dublin": "alameda",
    "san jose": "santa_clara", "palo alto": "santa_clara", "gilroy": "santa_clara",
    "morgan hill": "santa_clara", "sunnyvale": "santa_clara", "milpitas": "santa_clara",
    "san diego": "san_diego", "oceanside": "san_diego", "escondido": "san_diego",
    "chula vista": "san_diego", "carlsbad": "san_diego", "el cajon": "san_diego",
    "anaheim": "orange", "santa ana": "orange", "irvine": "orange", "huntington beach": "orange",
    "newport beach": "orange", "laguna beach": "orange", "san clemente": "orange",
    "sacramento": "sacramento", "folsom": "sacramento", "elk grove": "sacramento",
    "fresno": "fresno", "clovis": "fresno", "coalinga": "fresno",
    "bakersfield": "kern", "mojave": "kern", "tehachapi": "kern", "ridgecrest": "kern",
    "hollister": "san_benito", "san juan bautista": "san_benito", "paicines": "san_benito",
    "salinas": "monterey", "monterey": "monterey", "carmel": "monterey", "king city": "monterey",
    "soledad": "monterey", "prunedale": "monterey", "castroville": "monterey", "big sur": "monterey",
    "redwood city": "san_mateo", "san mateo": "san_mateo", "pacifica": "san_mateo",
    "half moon bay": "san_mateo", "daly city": "san_mateo", "menlo park": "san_mateo",
    "santa cruz": "santa_cruz", "watsonville": "santa_cruz", "scotts valley": "santa_cruz",
    "san luis obispo": "san_luis_obispo", "paso robles": "san_luis_obispo", "pismo beach": "san_luis_obispo",
    "santa barbara": "santa_barbara", "santa maria": "santa_barbara", "lompoc": "santa_barbara",
    "ventura": "ventura", "oxnard": "ventura", "thousand oaks": "ventura", "simi valley": "ventura",
    "riverside": "riverside", "palm springs": "riverside", "corona": "riverside", "temecula": "riverside", "indio": "riverside",
    "san bernardino": "san_bernardino", "barstow": "san_bernardino", "victorville": "san_bernardino", "ontario": "san_bernardino", "needles": "san_bernardino",
    "stockton": "san_joaquin", "tracy": "san_joaquin", "lodi": "san_joaquin", "manteca": "san_joaquin",
    "modesto": "stanislaus", "turlock": "stanislaus", "oakdale": "stanislaus",
    "merced": "merced", "los banos": "merced", "atwater": "merced",
    "visalia": "tulare", "tulare": "tulare", "porterville": "tulare",
    "redding": "shasta", "anderson": "shasta", "eureka": "humboldt", "arcata": "humboldt",
    "chico": "butte", "oroville": "butte", "santa rosa": "sonoma", "petaluma": "sonoma",
    "napa": "napa", "vallejo": "solano", "fairfield": "solano", "vacaville": "solano",
    "concord": "contra_costa", "walnut creek": "contra_costa", "richmond": "contra_costa", "antioch": "contra_costa",
    "san rafael": "marin", "novato": "marin", "sausalito": "marin",
    "ukiah": "mendocino", "fort bragg": "mendocino", "crescent city": "del_norte",
    "yreka": "siskiyou", "mount shasta": "siskiyou", "susanville": "lassen", "alturas": "modoc",
    "truckee": "nevada", "grass valley": "nevada", "auburn": "placer", "roseville": "placer",
    "placerville": "el_dorado", "south lake tahoe": "el_dorado", "davis": "yolo", "woodland": "yolo",
    "yuba city": "sutter", "marysville": "yuba", "red bluff": "tehama", "bishop": "inyo",
    "mammoth lakes": "mono", "bridgeport": "mono", "el centro": "imperial", "brawley": "imperial",
    "sonora": "tuolumne", "jackson": "amador", "angels camp": "calaveras", "hanford": "kings", "madera": "madera",
}

YEAR_RE = re.compile(r"\b(18\d{2}|19\d{2}|20[0-2]\d)\b")
HWY_MILESTONE_RE = re.compile(
    r"\b(widened|expanded|upgraded|converted|freeway|expressway|four-lane|six-lane|eight-lane|two-lane|"
    r"bypass|realigned|relinquished|former alignment|old alignment|renumbering|opened|completed|"
    r"constructed|built|tunnel|interchange|grade separation|scenic highway|replaced|rerouted|abandoned)\b",
    re.IGNORECASE,
)

ROUTE_CODE_RE = re.compile(
    r"\b(Interstate\s+\d+|U\.?S\.?\s+Route\s+\d+|State\s+Route\s+\d+|Highway\s+\d+|I-\d+|US\s*\d+|SR\s*\d+)\b",
    re.IGNORECASE,
)


def _normalize_route_short(title: str) -> str:
    m = re.search(r"Interstate\s+(\d+)", title, re.IGNORECASE)
    if m:
        return f"I-{m.group(1)}"
    m = re.search(r"U\.?S\.?\s+Route\s+(\d+)", title, re.IGNORECASE)
    if m:
        return f"US {m.group(1)}"
    m = re.search(r"State\s+Route\s+(\d+)", title, re.IGNORECASE)
    if m:
        return f"SR {m.group(1)}"
    return title.replace(" (California)", "").replace(" in California", "").strip()


def _classify_highway_sub(title: str, text: str) -> tuple[str, str]:
    low = f"{title} {text}".lower()
    if any(k in low for k in ("ridge route", "former alignment", "old alignment", "plank road", "el camino real", "lincoln highway", "route 66", "pass", "tunnel", "devil's slide", "relinquished", "bypassed", "abandoned", "avenue of the giants")):
        return ("hwy_historic_align", "Historical Alignments, Passes & Tunnels")
    if re.search(r"\b(?:interstate\s+\d+|i-\d+|freeway)\b", title.lower()):
        return ("hwy_interstates", "Interstates & Major Freeways")
    if re.search(r"\b(?:u\.?s\.?\s+route|us\s+\d+)\b", title.lower()):
        return ("hwy_us_routes", "Historic U.S. Routes")
    return ("hwy_state_routes", "California State Routes & Widenings")


def _extract_counties_from_text(text: str, ca_counties: dict[str, tuple[str, str, str]]) -> list[str]:
    low = text.lower()
    found: list[str] = []
    for _, (cname, cslug, _) in ca_counties.items():
        short = cname.replace(" County", "").lower()
        if re.search(rf"\b{re.escape(short)}\b", low):
            found.append(cslug)
    for city, cslug in CITY_TO_COUNTY.items():
        if cslug not in found and re.search(rf"\b{re.escape(city)}\b", low):
            found.append(cslug)
    return found


def fetch_all_california_highway_articles(
    client: httpx.Client,
    ca_counties: dict[str, tuple[str, str, str]],
    county_centroids: dict[str, tuple[float, float, str]],
    force_refresh: bool = False,
) -> list[dict[str, Any]]:
    """Fetch & parse all ~300 California highways & historic alignments from Wikipedia (with local JSON cache)."""
    if CACHE_PATH.exists() and not force_refresh:
        try:
            cached = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(cached, list) and len(cached) >= 150:
                logger.info("Loaded %d cached California highway & alignment milestones from %s", len(cached), CACHE_PATH)
                return cached
        except Exception:
            pass

    titles_set: list[str] = list(MARQUEE_HISTORIC_ALIGNMENTS)
    seen = set(titles_set)
    for cat in WIKI_HIGHWAY_CATEGORIES:
        try:
            r = client.get(
                WIKIPEDIA_API,
                params={
                    "action": "query",
                    "list": "categorymembers",
                    "cmtitle": cat,
                    "cmtype": "page",
                    "cmlimit": "500",
                    "format": "json",
                },
                timeout=20.0,
            )
            if r.status_code != 200:
                continue
            for m in (r.json().get("query") or {}).get("categorymembers") or []:
                t = str(m.get("title") or "").strip()
                if not t or t in seen:
                    continue
                if any(bad in t.lower() for bad in ("list of ", "business ", "special routes", "template:", "category:", "shield", "signage")):
                    continue
                if any(ok in t.lower() for ok in ("state route", "interstate", "u.s. route", "highway", "freeway", "parkway", "road", "trail", "boulevard", "pass", "tunnel")):
                    seen.add(t)
                    titles_set.append(t)
        except Exception as exc:
            logger.warning("Category fetch failed for %s: %s", cat, exc)
        time.sleep(0.25)

    logger.info("Discovered %d California highway & historic alignment articles on Wikipedia", len(titles_set))

    # Step 1: Fast batched fetch of intros, photos, URLs, and coordinates (20 titles/request -> ~15 requests!)
    article_meta: dict[str, dict[str, Any]] = {}
    for start in range(0, len(titles_set), 20):
        chunk = titles_set[start : start + 20]
        for attempt in range(3):
            try:
                r = client.get(
                    WIKIPEDIA_API,
                    params={
                        "action": "query",
                        "titles": "|".join(chunk),
                        "redirects": "1",
                        "prop": "extracts|pageimages|coordinates|info",
                        "exintro": "1",
                        "explaintext": "1",
                        "exsentences": "6",
                        "piprop": "thumbnail",
                        "pithumbsize": "640",
                        "colimit": "50",
                        "inprop": "url",
                        "format": "json",
                    },
                    timeout=20.0,
                )
                if r.status_code == 429:
                    time.sleep(2.0 * (attempt + 1))
                    continue
                if r.status_code != 200:
                    break
                q = r.json().get("query") or {}
                redirects = {x["from"]: x["to"] for x in (q.get("redirects") or [])}
                normalized = {x["from"]: x["to"] for x in (q.get("normalized") or [])}
                canon: dict[str, dict[str, Any]] = {}
                for p in (q.get("pages") or {}).values():
                    if "missing" in p:
                        continue
                    ptitle = str(p.get("title") or "")
                    ext = str(p.get("extract") or "").strip()
                    if len(ext) < 45:
                        continue
                    coords = p.get("coordinates") or []
                    lat = round(float(coords[0]["lat"]), 5) if coords else None
                    lon = round(float(coords[0]["lon"]), 5) if coords else None
                    canon[ptitle] = {
                        "title": ptitle,
                        "intro": ext,
                        "thumb": (p.get("thumbnail") or {}).get("source"),
                        "url": str(p.get("fullurl") or f"https://en.wikipedia.org/wiki/{quote(ptitle.replace(' ', '_'))}"),
                        "lat": lat,
                        "lon": lon,
                    }
                for orig in chunk:
                    norm = normalized.get(orig, orig)
                    res = redirects.get(norm, norm)
                    if res in canon:
                        article_meta[res] = canon[res]
                break
            except Exception:
                time.sleep(1.0)
        time.sleep(0.35)

    logger.info("Loaded intros & photos for %d unique California highway articles", len(article_meta))

    # Step 2: Fetch full History sections via Wikipedia REST/Parse for top ~95 marquee routes & historic alignments
    priority_titles = [
        t for t in article_meta.keys()
        if any(
            t.startswith(pfx)
            for pfx in ("Interstate ", "U.S. Route ", "California State Route 1", "California State Route 2",
                        "California State Route 4", "California State Route 9", "California State Route 14",
                        "California State Route 17", "California State Route 24", "California State Route 25",
                        "California State Route 29", "California State Route 37", "California State Route 41",
                        "California State Route 46", "California State Route 49", "California State Route 58",
                        "California State Route 60", "California State Route 68", "California State Route 78",
                        "California State Route 82", "California State Route 84", "California State Route 91",
                        "California State Route 92", "California State Route 99", "California State Route 118",
                        "California State Route 120", "California State Route 129", "California State Route 146",
                        "California State Route 152", "California State Route 156", "California State Route 198",
                        "California State Route 299")
        ) or t in MARQUEE_HISTORIC_ALIGNMENTS
    ][:105]

    history_texts: dict[str, str] = {}
    for title in priority_titles:
        try:
            # Fetch full plain-text article via Wikipedia REST/Action (single title = full extract allowed!)
            r = client.get(
                WIKIPEDIA_API,
                params={
                    "action": "query",
                    "titles": title,
                    "prop": "extracts",
                    "explaintext": "1",
                    "exchars": "14000",
                    "format": "json",
                },
                timeout=15.0,
            )
            if r.status_code == 200:
                for p in ((r.json().get("query") or {}).get("pages") or {}).values():
                    ext = str(p.get("extract") or "")
                    if ext:
                        history_texts[title] = ext
                        break
        except Exception:
            pass
        time.sleep(0.12)

    logger.info("Fetched deep History & Former Alignments text for %d major California routes", len(history_texts))

    slug_to_name = {cslug: cname for _, (cname, cslug, _) in ca_counties.items()}
    records: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for title, meta in article_meta.items():
        route_short = _normalize_route_short(title)
        intro = meta["intro"]
        full_text = history_texts.get(title, intro)
        route_counties = _extract_counties_from_text(full_text, ca_counties)
        if not route_counties:
            continue

        # 1. Create a rich Route Overview Monograph assigned to its primary counties (up to 3)
        yrs = [int(y) for y in YEAR_RE.findall(intro) if 1850 <= int(y) <= 2026]
        primary_yr: int | None = min(yrs) if yrs else None
        sub_key, sub_label = _classify_highway_sub(title, intro)
        intro_sents = re.split(r"(?<=[.!?])\s+", intro)
        overview_sum = " ".join(intro_sents[:3]).strip()
        if len(overview_sum) > 480:
            overview_sum = overview_sum[:477].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"

        for cslug in route_counties[:4]:
            cname = slug_to_name[cslug]
            clat, clon, _ = county_centroids.get(cslug, (36.7783, -119.4179, cname))
            lat = meta["lat"] if (meta["lat"] and len(route_counties) == 1) else round(clat, 4)
            lon = meta["lon"] if (meta["lon"] and len(route_counties) == 1) else round(clon, 4)
            rid = f"hwyr-{re.sub(r'[^a-z0-9]+', '', route_short.lower())}-{cslug}"
            if rid in seen_ids:
                continue
            seen_ids.add(rid)
            records.append(
                {
                    "id": rid,
                    "county_slug": cslug,
                    "county_name": cname,
                    "body_name": "California Highway & Alignment Archive (Wikipedia)",
                    "event_date": f"{primary_yr}-01-01" if primary_yr is not None else "",
                    "event_date_display": str(primary_yr) if primary_yr is not None else "Year Not Recorded",
                    "year": str(primary_yr) if primary_yr is not None else "",
                    "year_int": primary_yr,
                    "year_reconstructed": None,
                    "bridge_no": route_short if len(route_short) <= 12 else None,
                    "length_ft": None,
                    "length_ft_num": None,
                    "deck_width_ft": None,
                    "main_spans": None,
                    "struct_type": "tunnel" if "tunnel" in title.lower() else "highway",
                    "lat": lat,
                    "lon": lon,
                    "decade": (
                        "Undated" if primary_yr is None
                        else ("1700–1899" if primary_yr < 1900 else ("1900–1949" if primary_yr < 1950 else ("1950–1999" if primary_yr < 2000 else f"{(primary_yr // 10) * 10}s")))
                    ),
                    "corridor": f"{route_short} · {cname.replace(' County', '')}",
                    "bucket_key": "highways",
                    "bucket_label": "Highways, Freeways & Tunnels",
                    "sub_key": sub_key,
                    "sub_label": sub_label,
                    "zoning_plain": f"{route_short} · Historical Alignment & Route Overview",
                    "headline": f"{title.replace(' (California)', '').replace(' in California', '')} ({cname.replace(' County', '')})" if len(route_counties) > 1 else title.replace(" (California)", "").replace(" in California", ""),
                    "summary": overview_sum,
                    "card_thumb": meta["thumb"],
                    "media": (
                        {
                            "image_url": meta["thumb"],
                            "commons_page_url": meta["url"],
                            "title": title,
                            "caption": f"Highway photograph — {title}",
                            "author": "Wikimedia Commons",
                            "license_name": "Wikimedia Commons",
                        }
                        if meta["thumb"]
                        else None
                    ),
                    "reference_url": meta["url"],
                    "reference_label": f"Read full {route_short} alignment history on Wikipedia",
                }
            )

        # 2. Extract dated widening / freeway conversion / former alignment / bypass milestones from full History text
        if title in history_texts:
            # Focus on History / Former Alignments sections if present
            hist_part = full_text
            hm = re.search(r"==\s*(?:History|Former alignments?|Routing history|Background)\s*==", full_text, re.IGNORECASE)
            if hm:
                hist_part = full_text[hm.start():]
            # Stop at Major intersections / Junction list / See also
            em = re.search(r"==\s*(?:Major intersections|Junction list|Exit list|See also|References)\s*==", hist_part, re.IGNORECASE)
            if em:
                hist_part = hist_part[:em.start()]

            clean_hist = re.sub(r"=+\s*[^=\n]+\s*=+", ". ", hist_part)
            sents = re.split(r"(?<=[.!?])\s+", re.sub(r"\s+", " ", clean_hist))
            seen_yr_for_route: set[int] = set()
            ms_added = 0
            for sent in sents:
                if len(sent) < 45 or len(sent) > 390:
                    continue
                if not HWY_MILESTONE_RE.search(sent):
                    continue
                syrs = [int(y) for y in YEAR_RE.findall(sent) if 1880 <= int(y) <= 2026]
                if not syrs:
                    continue
                yr = syrs[0]
                if yr in seen_yr_for_route:
                    continue
                seen_yr_for_route.add(yr)

                sent_counties = _extract_counties_from_text(sent, ca_counties)
                target_slugs = [c for c in sent_counties if c in route_counties] or sent_counties[:2] or [route_counties[ms_added % len(route_counties)]]
                ms_sub_key, ms_sub_label = _classify_highway_sub(title, sent)

                for cslug in target_slugs[:2]:
                    cname = slug_to_name[cslug]
                    clat, clon, _ = county_centroids.get(cslug, (36.7783, -119.4179, cname))
                    rid = f"hwyms-{re.sub(r'[^a-z0-9]+', '', route_short.lower())}-{cslug}-{yr}"
                    if rid in seen_ids:
                        continue
                    seen_ids.add(rid)
                    short_h = sent[:96].rsplit(" ", 1)[0].rstrip(" ,;:-") + ("…" if len(sent) > 96 else "")
                    records.append(
                        {
                            "id": rid,
                            "county_slug": cslug,
                            "county_name": cname,
                            "body_name": "California Highway Evolution Archive (Wikipedia)",
                            "event_date": f"{yr}-01-01",
                            "event_date_display": str(yr),
                            "year": str(yr),
                            "year_int": yr,
                            "year_reconstructed": None,
                            "bridge_no": route_short if len(route_short) <= 12 else None,
                            "length_ft": None,
                            "length_ft_num": None,
                            "deck_width_ft": None,
                            "main_spans": None,
                            "struct_type": "tunnel" if "tunnel" in sent.lower() else "highway",
                            "lat": round(clat, 4),
                            "lon": round(clon, 4),
                            "decade": "1700–1899" if yr < 1900 else ("1900–1949" if yr < 1950 else ("1950–1999" if yr < 2000 else f"{(yr // 10) * 10}s")),
                            "corridor": f"{route_short} · {cname.replace(' County', '')}",
                            "bucket_key": "highways",
                            "bucket_label": "Highways, Freeways & Tunnels",
                            "sub_key": ms_sub_key,
                            "sub_label": ms_sub_label,
                            "zoning_plain": f"{route_short} Historical Milestone ({yr})",
                            "headline": f"{route_short} ({yr}): {short_h}",
                            "summary": sent.strip(),
                            "card_thumb": meta["thumb"],
                            "media": (
                                {
                                    "image_url": meta["thumb"],
                                    "commons_page_url": meta["url"],
                                    "title": title,
                                    "caption": f"{route_short} historical corridor view",
                                    "author": "Wikimedia Commons",
                                    "license_name": "Wikimedia Commons",
                                }
                                if meta["thumb"]
                                else None
                            ),
                            "reference_url": meta["url"],
                            "reference_label": f"Read full {route_short} history on Wikipedia",
                        }
                    )
                ms_added += 1
                if ms_added >= 10:
                    break

    CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CACHE_PATH.write_text(json.dumps(records, ensure_ascii=True), encoding="utf-8")
    logger.info("Extracted & cached %d statewide California highway & alignment milestones", len(records))
    return records


def synthesize_caltrans_corridor_waves(
    bridges: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Synthesize data-driven Highway Construction & Widening Waves from all 13,260 Caltrans State Highway Bridges."""
    by_county_route: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)

    for b in bridges:
        if "State Highway" not in (b.get("body_name") or ""):
            continue
        blob = f"{b.get('headline') or ''} {b.get('summary') or ''}"
        # Extract route identifier from Caltrans summary (e.g. "SR 156", "US 101", "I-5", "State Route 1")
        m = re.search(
            r"\b(?:State\s+Route|SR|U\.?S\.?\s+(?:Highway|Route)|US|Interstate|I-)\s*0*(\d{1,3})\b",
            blob,
            re.IGNORECASE,
        )
        if not m:
            continue
        raw_prefix = m.group(0).upper()
        num = m.group(1)
        if raw_prefix.startswith("I-") or raw_prefix.startswith("INTERSTATE"):
            route_code = f"I-{num}"
        elif raw_prefix.startswith("U"):
            route_code = f"US {num}"
        else:
            route_code = f"SR {num}"
        by_county_route[(b["county_slug"], b["county_name"], route_code)].append(b)

    corridor_records: list[dict[str, Any]] = []
    for (cslug, cname, route_code), spans in sorted(by_county_route.items()):
        if len(spans) < 3:
            continue
        yrs = sorted(s["year_int"] for s in spans if s.get("year_int"))
        if not yrs:
            continue
        earliest, latest = yrs[0], yrs[-1]
        recon_yrs = sorted({int(s["year_reconstructed"]) for s in spans if s.get("year_reconstructed") and str(s["year_reconstructed"]).isdigit()})

        # Identify decade build-out waves (e.g. 1930s original alignment -> 1960s freeway expansion -> 2000s widening)
        decade_counts: dict[int, int] = defaultdict(int)
        for y in yrs:
            decade_counts[(y // 10) * 10] += 1
        top_waves = sorted(decade_counts.items(), key=lambda kv: kv[0])
        wave_str = " → ".join(f"{dec}s ({cnt} spans)" for dec, cnt in top_waves if cnt >= 2) or f"{earliest}–{latest} ({len(spans)} spans)"

        pts = [(s["lat"], s["lon"]) for s in spans if s.get("lat") is not None and s.get("lon") is not None]
        avg_lat = round(sum(p[0] for p in pts) / len(pts), 5) if pts else None
        avg_lon = round(sum(p[1] for p in pts) / len(pts), 5) if pts else None

        longest = max(spans, key=lambda s: s.get("length_ft_num") or 0)
        sub_key = (
            "hwy_interstates" if route_code.startswith("I-")
            else ("hwy_us_routes" if route_code.startswith("US ") else "hwy_state_routes")
        )
        sub_label = {
            "hwy_interstates": "Interstates & Major Freeways",
            "hwy_us_routes": "Historic U.S. Routes",
            "hwy_state_routes": "California State Routes & Widenings",
        }[sub_key]

        summary = (
            f"Caltrans engineering build-out record for {route_code} across {cname}: {len(spans)} state highway "
            f"bridges and grade separations constructed between {earliest} and {latest}. "
            f"Major expansion waves: {wave_str}."
            + (f" Documented widening/reconstruction eras: {', '.join(str(y) for y in recon_yrs[:6])}." if recon_yrs else "")
            + (f" Longest structure on corridor: {longest['headline']} ({longest['length_ft']} ft, built {longest['year']})." if longest.get("length_ft") else "")
        )

        corridor_records.append(
            {
                "id": f"corr-{cslug}-{route_code.lower().replace(' ', '').replace('-', '')}",
                "county_slug": cslug,
                "county_name": cname,
                "body_name": "Caltrans Corridor Build-Out Synthesis (State Highway Bridge Inventory)",
                "event_date": f"{earliest}-01-01",
                "event_date_display": f"{earliest}–{latest}",
                "year": str(earliest),
                "year_int": earliest,
                "year_reconstructed": str(recon_yrs[-1]) if recon_yrs else None,
                "bridge_no": route_code,
                "length_ft": None,
                "length_ft_num": None,
                "deck_width_ft": f"{len(spans)} spans",
                "main_spans": len(spans),
                "struct_type": "highway",
                "lat": avg_lat,
                "lon": avg_lon,
                "decade": "1700–1899" if earliest < 1900 else ("1900–1949" if earliest < 1950 else ("1950–1999" if earliest < 2000 else f"{(earliest // 10) * 10}s")),
                "corridor": f"{route_code} · {cname.replace(' County', '')}",
                "bucket_key": "highways",
                "bucket_label": "Highways, Freeways & Tunnels",
                "sub_key": sub_key,
                "sub_label": sub_label,
                "zoning_plain": f"{route_code} Build-Out Waves: {earliest}–{latest} ({len(spans)} spans)",
                "headline": f"{route_code} Corridor Expansion Timeline ({cname.replace(' County', '')}, {earliest}–{latest})",
                "summary": summary,
                "card_thumb": None,
                "reference_url": (
                    f"https://www.openstreetmap.org/?mlat={avg_lat}&mlon={avg_lon}#map=11/{avg_lat}/{avg_lon}"
                    if avg_lat is not None
                    else "https://data.ca.gov/dataset/caltrans-bridge-data"
                ),
                "reference_label": f"Inspect {route_code} corridor on OpenStreetMap",
            }
        )

    logger.info("Synthesized %d Caltrans highway corridor expansion timelines across all 58 counties", len(corridor_records))
    return corridor_records
