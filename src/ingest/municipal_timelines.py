"""10-Year Historical Municipal Evolution Timelines (2015-2026) — Central Coast Pilot.

Builds a clean, primary-source chronological timeline of transformative civic milestones
(General Plans, Specific Plans, EIRs, Annexations, Housing Elements, Bridges, Highways,
Water/Wastewater Plants, Parks, Zoning Code Overhauls & Major Capital Works) for 5 pilot
jurisdictions across San Benito & Monterey Counties:

  1. San Benito County       (Granicus Peak archive, 2015-2026)
  2. City of Hollister       (eScribe archive, 2018-2026)
  3. City of San Juan Bautista (Revize PDF archive, 2016-2026)
  4. Monterey County         (Legistar /Matters archive, 2015-2026)
  5. City of Salinas         (Legistar /Matters archive, 2015-2026)

Emits `docs/data/timelines.json` and `docs/data/timelines.js` (`window.__CA_TIMELINES__`).

Usage:
    python -m src.ingest.municipal_timelines
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx
import pymupdf

from src.render.site import clean_chronicle_prose

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("muni-timelines")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}
HTML_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Accept": "text/html,application/xhtml+xml,*/*",
}
PDF_HEADERS = {
    "User-Agent": HEADERS["User-Agent"],
    "Accept": "application/pdf,*/*",
}

# Hard exclusions: procedural/routine items that NEVER belong on a historical municipal timeline
NOISE_RE = re.compile(
    r"\b(?:minutes\s+of\s+the|action\s+minutes|approval\s+of\s+minutes|warrant\s+register|"
    r"check\s+register|treasurer(?:'s)?\s+report|financial\s+report|quarterly\s+investment|"
    r"closed\s+session|call\s+to\s+order|roll\s+call|pledge\s+of\s+allegiance|adjournment|"
    r"public\s+comment|oral\s+communications|affidavit\s+of\s+posting|ceremonial|proclamation|"
    r"recognizing|commending|honoring|week\s+of|month\s+of|janitorial|shredding|toxicology|"
    r"translation|interpreting|software\s+license|annual\s+audit|salary\s+schedule|"
    r"memorandum\s+of\s+understanding.*union|bargaining\s+unit|employee\s+benefits|"
    r"conflict\s+of\s+interest\s+code|election\s+canvass|certification\s+of\s+election|"
    r"meeting\s+schedule|holiday\s+schedule|appoint(?:ment|ing)\s+(?:of|to)\s+the|"
    r"reappoint|travel\s+request|conference\s+with\s+legal|anticipated\s+litigation|"
    r"existing\s+litigation|claim\s+for\s+damages|weed\s+abatement|remote\s+zoom|"
    r"americans\s+with\s+disabilities|brown\s+act|webinar|spanish\s+interpretation|"
    r"consent\s+calendar|standing\s+and\s+follow-up|board\s+referrals)\b",
    re.IGNORECASE,
)

# Transformative milestone categories & weighted signals
MILESTONE_SIGNALS: list[tuple[int, str, re.Pattern[str]]] = [
    (
        5,
        "Plans & Growth",
        re.compile(
            r"\b(?:general\s+plan|specific\s+plan|housing\s+element|urban\s+growth\s+boundary|"
            r"sphere\s+of\s+influence|annexation|local\s+coastal\s+program|master\s+plan|"
            r"environmental\s+impact\s+report|final\s+eir|draft\s+eir|community\s+plan|"
            r"downtown\s+specific|climate\s+action\s+plan|active\s+transportation\s+plan|"
            r"capital\s+improvement\s+program|5-year\s+capital)\b",
            re.IGNORECASE,
        ),
    ),
    (
        4,
        "Infrastructure & Water",
        re.compile(
            r"\b(?:bridge|highway\s+\d+|state\s+route\s+\d+|sr\s+\d+|us\s+101|u\.s\.\s+101|"
            r"roundabout|interchange|widening|bypass|expressway|wastewater\s+treatment|"
            r"water\s+treatment|water\s+system|groundwater\s+sustainability|sewer\s+main|"
            r"storm\s+drain|flood\s+control|levee|dam\b|reservoir|fire\s+station|"
            r"airport\s+master|runway|library\s+construction|civic\s+center|city\s+hall|"
            r"park\s+(?:design|construction|master|renovation)|trail\s+(?:project|construction)|"
            r"streetscape|road\s+rehabilitation|pavement\s+rehabilitation|grade\s+separation)\b",
            re.IGNORECASE,
        ),
    ),
    (
        3,
        "Zoning & Housing",
        re.compile(
            r"\b(?:rezon(?:e|ing)|zoning\s+(?:ordinance|code|amendment|text)|"
            r"accessory\s+dwelling\s+unit|adu\s+ordinance|vesting\s+tentative\s+map|"
            r"tentative\s+subdivision|major\s+subdivision|planned\s+unit\s+development|"
            r"mixed-use\s+(?:development|project)|affordable\s+housing|inclusionary\s+housing|"
            r"historic\s+(?:preservation|district|landmark)|development\s+agreement|"
            r"conditional\s+use\s+permit|coastal\s+development\s+permit|impact\s+fee)\b",
            re.IGNORECASE,
        ),
    ),
    (
        2,
        "Capital Works & Policy",
        re.compile(
            r"\b(?:award(?:ing)?\s+(?:a\s+|the\s+)?(?:construction\s+)?contract|"
            r"construction\s+contract|design-build|bid\s+award|bond\s+measure|"
            r"sales\s+tax\s+measure|emergency\s+(?:proclamation|declaration)|"
            r"mitigated\s+negative\s+declaration|ceqa|ordinance\s+amending)\b",
            re.IGNORECASE,
        ),
    ),
]

DOLLAR_RE = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*(million|billion|M|B|K)?", re.IGNORECASE)


def _format_human_date(iso_date: str) -> str:
    if not iso_date or len(iso_date) < 10:
        return iso_date or ""
    try:
        return date.fromisoformat(iso_date[:10]).strftime("%b %d, %Y").replace(" 0", " ")
    except ValueError:
        return iso_date[:10]


def _parse_dollars(text: str) -> tuple[float | None, str | None]:
    best_val = 0.0
    for m in DOLLAR_RE.finditer(text or ""):
        try:
            v = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        mult = (m.group(2) or "").lower()
        if mult in ("billion", "b"):
            v *= 1_000_000_000
        elif mult in ("million", "m"):
            v *= 1_000_000
        elif mult == "k":
            v *= 1_000
        if v > best_val:
            best_val = v
    if best_val < 100_000:
        return None, None
    if best_val >= 1_000_000_000:
        return best_val, f"${best_val / 1_000_000_000:.2f}B"
    if best_val >= 1_000_000:
        return best_val, f"${best_val / 1_000_000:.2f}M"
    return best_val, f"${best_val:,.0f}"


def _score_milestone(text: str, min_dollar_bonus: float = 500_000.0) -> tuple[int, str, str | None]:
    """Score a historical agenda title for transformative civic impact. Returns (score, category, scale_display)."""
    clean = re.sub(r"\s+", " ", text or "").strip()
    if len(clean) < 34 or NOISE_RE.search(clean):
        return 0, "", None

    score = 0
    best_cat = ""
    best_weight = 0
    for weight, cat, pat in MILESTONE_SIGNALS:
        if pat.search(clean):
            score += weight
            if weight > best_weight:
                best_weight = weight
                best_cat = cat

    val, scale = _parse_dollars(clean)
    if val is not None and val >= min_dollar_bonus:
        score += 3 if val >= 2_000_000 else 2
        if not best_cat:
            best_cat = "Infrastructure & Water" if any(k in clean.lower() for k in ("road", "water", "sewer", "bridge", "park", "street", "construct", "build")) else "Capital Works & Policy"

    # Slight boost for adoption / approval / certification verbs
    if score > 0 and re.search(r"\b(?:adopt|certify|approve|award|establish|authorize\s+construction|enact)\b", clean, re.IGNORECASE):
        score += 1

    return score, best_cat or "Capital Works & Policy", scale


def _make_headline_and_summary(raw: str) -> tuple[str, str]:
    clean = clean_chronicle_prose(raw, apns=[], key_entities=[], category="")
    clean = re.sub(r"^(?:[a-zA-Z]|\d{1,2})\.\s+", "", clean).strip()
    if clean.isupper() and len(clean) > 24:
        clean = clean.capitalize()
    first_sent = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])|;\s+|\bRecommendation:", clean)[0].strip()
    if len(first_sent) < 22:
        first_sent = clean[:140]
    head = (
        first_sent[:140].rsplit(" ", 1)[0].rstrip(" ,;:-") + "…"
        if len(first_sent) > 140
        else first_sent
    )
    summary = clean[:420] + ("…" if len(clean) > 420 else "")
    return head, summary


def _select_top_per_year(candidates: list[dict[str, Any]], max_per_year: int = 5) -> list[dict[str, Any]]:
    """Keep the highest-impact, deduplicated milestones per year so timelines stay crisp and readable."""
    by_yr: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for c in candidates:
        by_yr[int(c["year"])].append(c)

    selected: list[dict[str, Any]] = []
    for yr in sorted(by_yr.keys(), reverse=True):
        pool = sorted(by_yr[yr], key=lambda x: (-x["score"], x["event_date"]), reverse=False)
        pool.sort(key=lambda x: (-x["score"], -(x.get("_val") or 0), x["event_date"]))
        seen_keys: set[str] = set()
        picked = 0
        for item in pool:
            k = re.sub(r"\W+", "", item["headline"].lower())[:36]
            if k in seen_keys:
                continue
            seen_keys.add(k)
            clean_item = {kk: vv for kk, vv in item.items() if not kk.startswith("_")}
            selected.append(clean_item)
            picked += 1
            if picked >= max_per_year:
                break
    selected.sort(key=lambda x: x["event_date"], reverse=True)
    return selected


# ---------------------------------------------------------------------------
# 1. Legistar 10-Year Historical Matters Extractor (Monterey County, City of Salinas)
# ---------------------------------------------------------------------------

def crawl_legistar_timeline(
    slug: str,
    jurisdiction: str,
    county_name: str,
    county_slug: str,
    start_year: int = 2015,
    end_year: int = 2026,
    max_per_year: int = 5,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    min_dollar = 1_000_000.0 if "county" in jurisdiction.lower() else 500_000.0

    def _fetch_year(yr: int) -> list[dict[str, Any]]:
        yr_items: list[dict[str, Any]] = []
        try:
            with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=18.0) as client:
                # Pull 2 pages (up to 600 matters) per year using the indexed MatterIntroDate filter
                for skip in (0, 300):
                    r = client.get(
                        f"https://webapi.legistar.com/v1/{slug}/Matters",
                        params={
                            "$filter": f"MatterIntroDate ge datetime'{yr}-01-01' and MatterIntroDate lt datetime'{yr + 1}-01-01'",
                            "$orderby": "MatterIntroDate asc",
                            "$top": "300",
                            "$skip": str(skip),
                        },
                    )
                    if r.status_code != 200 or not isinstance(r.json(), list):
                        break
                    rows = r.json()
                    if not rows:
                        break
                    for m in rows:
                        status = str(m.get("MatterStatusName") or "").strip()
                        # Prefer adopted/approved/passed/filed items; skip withdrawn/failed/draft noise
                        if any(bad in status.lower() for bad in ("withdrawn", "failed", "cancelled", "canceled", "rejected", "draft")):
                            continue
                        title = re.sub(r"\s+", " ", str(m.get("MatterTitle") or m.get("MatterName") or "")).strip()
                        sc, cat, scale = _score_milestone(title, min_dollar_bonus=min_dollar)
                        if sc < 4:
                            continue
                        ev_date = str(m.get("MatterPassedDate") or m.get("MatterIntroDate") or "")[:10]
                        if len(ev_date) < 10:
                            continue
                        head, summary = _make_headline_and_summary(title)
                        mid = m.get("MatterId")
                        mfile = str(m.get("MatterFile") or "").strip() or None
                        mtype = str(m.get("MatterTypeName") or "Legislative Action").strip()
                        val, _ = _parse_dollars(title)
                        yr_items.append(
                            {
                                "id": f"tl-{slug}-{mid}",
                                "jurisdiction": jurisdiction,
                                "county_name": county_name,
                                "county_slug": county_slug,
                                "year": int(ev_date[:4]),
                                "event_date": ev_date,
                                "event_date_display": _format_human_date(ev_date),
                                "category": cat,
                                "body_name": str(m.get("MatterBodyName") or mtype).strip(),
                                "status_badge": status or mtype,
                                "matter_file": mfile,
                                "scale_display": scale,
                                "headline": head,
                                "summary": summary,
                                "doc_url": f"https://{slug}.legistar.com/LegislationDetail.aspx?ID={mid}&GUID={m.get('MatterGuid') or ''}" if mid else f"https://{slug}.legistar.com/",
                                "doc_label": f"Official Legistar Record ({mfile})" if mfile else "Official Legistar Record",
                                "score": sc,
                                "_val": val or 0,
                            }
                        )
                    if len(rows) < 300:
                        break
        except Exception as exc:
            logger.warning("Legistar %s %d failed: %s", slug, yr, exc)
        return yr_items

    with ThreadPoolExecutor(max_workers=4) as ex:
        for batch in ex.map(_fetch_year, range(start_year, end_year + 1)):
            candidates.extend(batch)

    selected = _select_top_per_year(candidates, max_per_year=max_per_year)
    logger.info("Legistar timeline [%s]: %d high-impact milestones (%d-%d) from %d candidates", jurisdiction, len(selected), start_year, end_year, len(candidates))
    return selected


# ---------------------------------------------------------------------------
# 2. San Benito County Granicus Peak 10-Year Historical Archive (2015-2026)
# ---------------------------------------------------------------------------

def crawl_san_benito_granicus_timeline(max_per_year: int = 5) -> list[dict[str, Any]]:
    """Parse historical San Benito County Board of Supervisors & Planning Commission agendas on Granicus Peak."""
    try:
        r = httpx.get(
            "https://cosb.granicus.com/ViewPublisher.php?view_id=1",
            headers=HTML_HEADERS,
            follow_redirects=True,
            timeout=20.0,
        )
        if r.status_code != 200:
            return []
        raw_html = r.text
    except Exception as exc:
        logger.warning("San Benito Granicus ViewPublisher failed: %s", exc)
        return []

    # Extract each table row containing a meeting name, date, and AgendaViewer link
    trs = re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", raw_html, re.IGNORECASE)
    by_year_mtgs: dict[int, list[tuple[str, str, str]]] = defaultdict(list)
    seen_links: set[str] = set()
    for tr in trs:
        am = re.search(r'(?:https?:)?//cosb\.granicus\.com/(?:AgendaViewer|GeneratedAgendaViewer)\.php\?[^"\'\s<>]+', tr)
        if not am:
            continue
        link = am.group(0)
        if link.startswith("//"):
            link = "https:" + link
        if link in seen_links:
            continue
        plain = html_lib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", tr))).strip()
        if not re.search(r"\b(?:board\s+of\s+supervisors|planning\s+commission)\b", plain, re.IGNORECASE):
            continue
        dm = re.search(r"([A-Z][a-z]{2,8}\s+\d{1,2},\s*(201[5-9]|202[0-6]))", plain)
        if not dm:
            continue
        ev_date = ""
        for fmt in ("%b %d, %Y", "%B %d, %Y"):
            try:
                ev_date = datetime.strptime(dm.group(1), fmt).date().isoformat()
                break
            except ValueError:
                pass
        if not ev_date:
            continue
        seen_links.add(link)
        body = "Planning Commission" if "planning commission" in plain.lower() else "Board of Supervisors"
        by_year_mtgs[int(ev_date[:4])].append((ev_date, body, link))

    # Pick up to 5 evenly-spaced meetings per year across 2015-2026 (~40 meetings)
    chosen: list[tuple[str, str, str]] = []
    for yr in sorted(by_year_mtgs.keys(), reverse=True):
        pool = sorted(by_year_mtgs[yr], key=lambda t: t[0])
        if len(pool) <= 5:
            chosen.extend(pool)
        else:
            step = max(1, len(pool) // 5)
            chosen.extend(pool[::step][:5])

    def _parse_granicus_mtg(row: tuple[str, str, str]) -> list[dict[str, Any]]:
        ev_date, body, link = row
        out: list[dict[str, Any]] = []
        try:
            with httpx.Client(headers=HTML_HEADERS, follow_redirects=False, timeout=12.0) as client:
                r0 = client.get(link)
                target = link
                if r0.status_code in (301, 302, 303, 307, 308):
                    loc = str(r0.headers.get("location") or "").strip()
                    if loc:
                        target = loc.replace(
                            "https://granicus_production_attachments.s3.amazonaws.com/",
                            "https://s3.amazonaws.com/granicus_production_attachments/",
                        )
                if not target.lower().endswith((".html", ".htm")):
                    return []
                r1 = client.get(target, follow_redirects=True)
                if r1.status_code != 200 or len(r1.text) < 200:
                    return []
                blocks = re.split(r"</(?:p|div|td|li|tr|h\d)>", r1.text, flags=re.IGNORECASE)
                for j, blk in enumerate(blocks):
                    txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", blk))
                    txt = re.sub(r"\s+", " ", txt).strip()
                    txt = re.sub(r"^(?:\d{1,2}\.\d{1,2}|[A-Z]\.|\d{1,2}\.)\s+", "", txt).strip()
                    if len(txt) < 42 or len(txt) > 520:
                        continue
                    sc, cat, scale = _score_milestone(txt, min_dollar_bonus=250_000.0)
                    if sc < 4:
                        continue
                    head, summary = _make_headline_and_summary(txt)
                    blk_pdfs = re.findall(r'https?://[^"\'\s<>]+(?:download/pdf/[^"\'\s<>]+|\.pdf)', blk, re.IGNORECASE)
                    doc_url = blk_pdfs[0] if blk_pdfs else link
                    val, _ = _parse_dollars(txt)
                    out.append(
                        {
                            "id": f"tl-cosb-{ev_date}-{j}",
                            "jurisdiction": "San Benito County",
                            "county_name": "San Benito County",
                            "county_slug": "san_benito",
                            "year": int(ev_date[:4]),
                            "event_date": ev_date,
                            "event_date_display": _format_human_date(ev_date),
                            "category": cat,
                            "body_name": body,
                            "status_badge": "County Agenda Record",
                            "matter_file": None,
                            "scale_display": scale,
                            "headline": head,
                            "summary": summary,
                            "doc_url": doc_url,
                            "doc_label": "Official San Benito Agenda / PDF",
                            "score": sc,
                            "_val": val or 0,
                        }
                    )
        except Exception:
            pass
        return out

    candidates: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for batch in ex.map(_parse_granicus_mtg, chosen):
            candidates.extend(batch)

    selected = _select_top_per_year(candidates, max_per_year=max_per_year)
    logger.info("Granicus timeline [San Benito County]: %d milestones from %d historical meetings (%d candidates)", len(selected), len(chosen), len(candidates))
    return selected


# ---------------------------------------------------------------------------
# 3. City of Hollister eScribe Historical Timeline (2018-2026)
# ---------------------------------------------------------------------------

def crawl_hollister_escribe_timeline(max_per_year: int = 5) -> list[dict[str, Any]]:
    base = "https://pub-hollister.escribemeetings.com"
    try:
        r = httpx.post(
            f"{base}/MeetingsCalendarView.aspx/GetCalendarMeetings",
            json={"calendarStartDate": "2018-01-01T00:00:00Z", "calendarEndDate": "2027-01-01T00:00:00Z"},
            headers={"User-Agent": HEADERS["User-Agent"], "Content-Type": "application/json; charset=utf-8"},
            timeout=18.0,
        )
        if r.status_code != 200:
            return []
        rows = r.json().get("d") or []
    except Exception as exc:
        logger.warning("Hollister eScribe archive failed: %s", exc)
        return []

    by_year: dict[int, list[tuple[str, str, str, str | None]]] = defaultdict(list)
    for m in rows:
        mname = re.sub(r"\s+", " ", str(m.get("MeetingName") or "")).strip()
        if not mname or "cancel" in mname.lower():
            continue
        if not any(k in mname.lower() for k in ("city council", "planning commission")):
            continue
        dm = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", str(m.get("StartDate") or ""))
        if not dm:
            continue
        ev_date = f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}"
        agenda_html = None
        agenda_pdf = None
        for d in (m.get("MeetingDocumentLink") or []):
            u = str(d.get("Url") or "").strip()
            if not u:
                continue
            full_u = u if u.startswith("http") else f"{base}/{u.lstrip('/')}"
            dtype = str(d.get("Type") or "").lower()
            fmt = str(d.get("Format") or "").lower()
            if dtype == "agenda" and fmt == "html" and not agenda_html:
                agenda_html = full_u
            elif dtype == "agenda" and fmt == ".pdf" and not agenda_pdf:
                agenda_pdf = full_u
        if agenda_html:
            by_year[int(ev_date[:4])].append((ev_date, mname, agenda_html, agenda_pdf))

    # Pick up to 5 evenly-spaced City Council / Planning Commission meetings per year (~38 meetings)
    chosen: list[tuple[str, str, str, str | None]] = []
    for yr in sorted(by_year.keys(), reverse=True):
        pool = sorted(by_year[yr], key=lambda t: t[0])
        if len(pool) <= 5:
            chosen.extend(pool)
        else:
            step = max(1, len(pool) // 5)
            chosen.extend(pool[::step][:5])

    def _parse_escribe_mtg(row: tuple[str, str, str, str | None]) -> list[dict[str, Any]]:
        ev_date, mname, html_url, pdf_url = row
        out: list[dict[str, Any]] = []
        try:
            r1 = httpx.get(html_url, headers=HTML_HEADERS, follow_redirects=True, timeout=14.0)
            if r1.status_code != 200 or len(r1.text) < 400:
                return []
            clean_html = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", r1.text, flags=re.IGNORECASE)
            raw_titles = re.findall(r'AgendaItemTitle[^>]*>([\s\S]{15,700}?)</(?:a|div|span)>', clean_html, re.IGNORECASE)
            for j, raw in enumerate(raw_titles):
                txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw))
                txt = re.sub(r"\s+", " ", txt).strip()
                sc, cat, scale = _score_milestone(txt, min_dollar_bonus=250_000.0)
                if sc < 4:
                    continue
                head, summary = _make_headline_and_summary(txt)
                val, _ = _parse_dollars(txt)
                out.append(
                    {
                        "id": f"tl-hollister-{ev_date}-{j}",
                        "jurisdiction": "City of Hollister",
                        "county_name": "San Benito County",
                        "county_slug": "san_benito",
                        "year": int(ev_date[:4]),
                        "event_date": ev_date,
                        "event_date_display": _format_human_date(ev_date),
                        "category": cat,
                        "body_name": mname,
                        "status_badge": "City Agenda Record",
                        "matter_file": None,
                        "scale_display": scale,
                        "headline": head,
                        "summary": summary,
                        "doc_url": pdf_url or html_url,
                        "doc_label": "Official Hollister Agenda PDF" if pdf_url else "Official Hollister Agenda",
                        "score": sc,
                        "_val": val or 0,
                    }
                )
        except Exception:
            pass
        return out

    candidates: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for batch in ex.map(_parse_escribe_mtg, chosen):
            candidates.extend(batch)

    selected = _select_top_per_year(candidates, max_per_year=max_per_year)
    logger.info("eScribe timeline [City of Hollister]: %d milestones from %d historical meetings (%d candidates)", len(selected), len(chosen), len(candidates))
    return selected


# ---------------------------------------------------------------------------
# 4. City of San Juan Bautista Revize PDF Historical Timeline (2016-2026)
# ---------------------------------------------------------------------------

def crawl_sjb_revize_timeline(max_per_year: int = 4) -> list[dict[str, Any]]:
    base = "https://www.san-juan-bautista.ca.us"
    pages = [
        ("City Council & Planning", f"{base}/government/city_clerk/past_meetings_video_on_demand.php"),
        ("City Council", f"{base}/government/city_clerk/city_council_agendas_and_minutes.php"),
        ("Planning Commission", f"{base}/government/commissions_boards_and_committees/planning_commission/planning_commission_agendas_and_minutes.php"),
    ]
    by_year: dict[int, list[tuple[str, str, str]]] = defaultdict(list)
    seen_pdf: set[str] = set()

    with httpx.Client(headers=HTML_HEADERS, follow_redirects=True, timeout=16.0) as client:
        for default_body, url in pages:
            try:
                r = client.get(url)
                if r.status_code != 200:
                    continue
            except Exception:
                continue
            for tr in re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", r.text, re.IGNORECASE):
                plain = html_lib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", tr))).strip()
                dm = re.search(r"([A-Z][a-z]+\s+\d{1,2},\s*(201[6-9]|202[0-6]))", plain)
                if not dm:
                    continue
                ev_date = ""
                for fmt in ("%B %d, %Y", "%b %d, %Y"):
                    try:
                        ev_date = datetime.strptime(dm.group(1), fmt).date().isoformat()
                        break
                    except ValueError:
                        pass
                if not ev_date:
                    continue
                links = re.findall(r'<a[^>]+href\s*=\s*["\']([^"\']+)["\'][^>]*>([\s\S]*?)</a>', tr, re.IGNORECASE)
                ag_pdf = None
                for href, lbl_raw in links:
                    lbl = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", lbl_raw)).strip().lower()
                    if ".pdf" not in href.lower() or "cancel" in lbl or "minute" in lbl or "packet" in lbl:
                        continue
                    if "agenda" in lbl or "agenda" in href.lower():
                        full_u = href.strip().replace(" ", "%20")
                        if not full_u.startswith("http"):
                            full_u = f"{base}/{full_u.lstrip('/')}"
                        ag_pdf = full_u
                        break
                if not ag_pdf or ag_pdf in seen_pdf:
                    continue
                seen_pdf.add(ag_pdf)
                body = (
                    "Planning Commission" if "planning" in plain.lower()
                    else ("Historic Resources Board" if "historic" in plain.lower() else "City Council")
                )
                by_year[int(ev_date[:4])].append((ev_date, body, ag_pdf))

    # Pick up to 4 evenly-spaced meetings per year (2016-2026 -> ~36 PDFs)
    chosen: list[tuple[str, str, str]] = []
    for yr in sorted(by_year.keys(), reverse=True):
        pool = sorted(by_year[yr], key=lambda t: t[0])
        if len(pool) <= 4:
            chosen.extend(pool)
        else:
            step = max(1, len(pool) // 4)
            chosen.extend(pool[::step][:4])

    def _parse_sjb_pdf(row: tuple[str, str, str]) -> list[dict[str, Any]]:
        ev_date, body, pdf_url = row
        out: list[dict[str, Any]] = []
        try:
            r = httpx.get(pdf_url, headers=PDF_HEADERS, follow_redirects=True, timeout=14.0)
            if r.status_code != 200 or b"%PDF" not in r.content[:20] or len(r.content) > 5_000_000:
                return []
            doc = pymupdf.open(stream=r.content, filetype="pdf")
            raw_text = "\n".join(doc[i].get_text() for i in range(min(len(doc), 5)))
            doc.close()
        except Exception:
            return []

        lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw_text.splitlines() if ln.strip()]
        blocks: list[str] = []
        cur = ""
        for ln in lines:
            if re.match(r"^(?:[A-Z]\.|[0-9]{1,2}\.|[0-9]{1,2}\.[0-9]{1,2}|Recommendation:)", ln) or len(cur) > 280:
                if cur:
                    blocks.append(cur)
                cur = ln
            elif cur:
                cur += " " + ln
            else:
                cur = ln
        if cur:
            blocks.append(cur)

        for j, blk in enumerate(blocks):
            txt = re.sub(r"^(?:[A-Z]\.|[0-9]{1,2}\.[0-9]{1,2}|[0-9]{1,2}\.)\s+", "", blk).strip()
            sc, cat, scale = _score_milestone(txt, min_dollar_bonus=150_000.0)
            if sc < 4:
                continue
            head, summary = _make_headline_and_summary(txt[:460])
            val, _ = _parse_dollars(txt)
            out.append(
                {
                    "id": f"tl-sjb-{ev_date}-{j}",
                    "jurisdiction": "City of San Juan Bautista",
                    "county_name": "San Benito County",
                    "county_slug": "san_benito",
                    "year": int(ev_date[:4]),
                    "event_date": ev_date,
                    "event_date_display": _format_human_date(ev_date),
                    "category": cat,
                    "body_name": body,
                    "status_badge": "Official Agenda PDF",
                    "matter_file": None,
                    "scale_display": scale,
                    "headline": head,
                    "summary": summary,
                    "doc_url": pdf_url,
                    "doc_label": "Official SJB Agenda PDF",
                    "score": sc,
                    "_val": val or 0,
                }
            )
        return out

    candidates: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for batch in ex.map(_parse_sjb_pdf, chosen):
            candidates.extend(batch)

    selected = _select_top_per_year(candidates, max_per_year=max_per_year)
    logger.info("Revize PDF timeline [City of San Juan Bautista]: %d milestones from %d historical PDFs (%d candidates)", len(selected), len(chosen), len(candidates))
    return selected


def build_municipal_timelines(out_dir: Path = Path("docs/data")) -> dict[str, Any]:
    """Build `docs/data/timelines.json` & `docs/data/timelines.js` for the 5 Central Coast pilot jurisdictions."""
    out_dir.mkdir(parents=True, exist_ok=True)
    by_jurisdiction: dict[str, list[dict[str, Any]]] = {
        "San Benito County": crawl_san_benito_granicus_timeline(max_per_year=5),
        "City of Hollister": crawl_hollister_escribe_timeline(max_per_year=5),
        "City of San Juan Bautista": crawl_sjb_revize_timeline(max_per_year=4),
        "Monterey County": crawl_legistar_timeline("monterey", "Monterey County", "Monterey County", "monterey", 2015, 2026, max_per_year=5),
        "City of Salinas": crawl_legistar_timeline("salinas", "City of Salinas", "Monterey County", "monterey", 2015, 2026, max_per_year=5),
    }

    summary_meta: dict[str, dict[str, Any]] = {}
    total_milestones = 0
    for juris, items in by_jurisdiction.items():
        yrs = sorted({i["year"] for i in items})
        summary_meta[juris] = {
            "count": len(items),
            "span": f"{yrs[0]}–{yrs[-1]}" if len(yrs) >= 2 else (str(yrs[0]) if yrs else ""),
            "years": len(yrs),
        }
        total_milestones += len(items)

    payload = {
        "updated": date.today().isoformat(),
        "total_milestones": total_milestones,
        "meta": summary_meta,
        "by_jurisdiction": by_jurisdiction,
    }
    json_text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    (out_dir / "timelines.json").write_text(json_text, encoding="utf-8")
    (out_dir / "timelines.js").write_text(f"window.__CA_TIMELINES__ = {json_text};\n", encoding="utf-8")
    logger.info("Wrote docs/data/timelines.js: %d total historical milestones across %d jurisdictions", total_milestones, len(by_jurisdiction))
    return payload


if __name__ == "__main__":
    build_municipal_timelines()
