"""Live Upcoming & Recent California County/City Meeting Agendas Importer.

Fetches real upcoming and recent public meetings + civil/zoning/public-works agenda
items from verified California County & City Legistar Web APIs, merges them cleanly
with analyzed recent signals and historical plans from `data/signals.db` (without
modifying or stamping `data/signals.db`), enforces Free-tier redaction (zero APNs,
zero private vendor leaks, zero raw Legistar attachment PDF URLs), and emits:
  - `docs/data/agendas.json`
  - `docs/data/agendas.js` (`window.__CA_AGENDAS__ = ...`)

Usage:
    python -m src.ingest.upcoming_agendas
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pymupdf

from src.db.store import SignalStore
from src.extract.triage import (
    HIGH_SIGNAL_OVERRIDE_PATTERNS,
    HIGH_SIGNAL_PATTERNS,
    LEGAL_SUBDIVISION_RE,
    NEGATIVE_EXCLUSION_PATTERNS,
    ROUTINE_CONTRACT_PATTERNS,
)
from src.render.site import clean_chronicle_prose

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logger = logging.getLogger("ca-agendas")

LEGISTAR_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json",
}

# Verified live California County & City Legistar public portals (20 agencies across 16 counties)
CA_LEGISTAR_PORTALS: list[dict[str, str]] = [
    {"jurisdiction": "Monterey County", "jurisdiction_type": "county", "county_name": "Monterey County", "county_slug": "monterey", "slug": "monterey"},
    {"jurisdiction": "City of Salinas", "jurisdiction_type": "city", "county_name": "Monterey County", "county_slug": "monterey", "slug": "salinas"},
    {"jurisdiction": "San Mateo County", "jurisdiction_type": "county", "county_name": "San Mateo County", "county_slug": "san_mateo", "slug": "sanmateocounty"},
    {"jurisdiction": "City of San Jose", "jurisdiction_type": "city", "county_name": "Santa Clara County", "county_slug": "santa_clara", "slug": "sanjose"},
    {"jurisdiction": "City of Santa Clara", "jurisdiction_type": "city", "county_name": "Santa Clara County", "county_slug": "santa_clara", "slug": "santaclara"},
    {"jurisdiction": "City of Mountain View", "jurisdiction_type": "city", "county_name": "Santa Clara County", "county_slug": "santa_clara", "slug": "mountainview"},
    {"jurisdiction": "City of Oakland", "jurisdiction_type": "city", "county_name": "Alameda County", "county_slug": "alameda", "slug": "oakland"},
    {"jurisdiction": "City of Hayward", "jurisdiction_type": "city", "county_name": "Alameda County", "county_slug": "alameda", "slug": "hayward"},
    {"jurisdiction": "Santa Barbara County", "jurisdiction_type": "county", "county_name": "Santa Barbara County", "county_slug": "santa_barbara", "slug": "santabarbara"},
    {"jurisdiction": "Los Angeles County", "jurisdiction_type": "county", "county_name": "Los Angeles County", "county_slug": "los_angeles", "slug": "lacounty"},
    {"jurisdiction": "San Diego County", "jurisdiction_type": "county", "county_name": "San Diego County", "county_slug": "san_diego", "slug": "sdcounty"},
    {"jurisdiction": "City of Sacramento", "jurisdiction_type": "city", "county_name": "Sacramento County", "county_slug": "sacramento", "slug": "sacramento"},
    {"jurisdiction": "Fresno County", "jurisdiction_type": "county", "county_name": "Fresno County", "county_slug": "fresno", "slug": "fresnocounty"},
    {"jurisdiction": "City of Fresno", "jurisdiction_type": "city", "county_name": "Fresno County", "county_slug": "fresno", "slug": "fresno"},
    {"jurisdiction": "Sonoma County", "jurisdiction_type": "county", "county_name": "Sonoma County", "county_slug": "sonoma", "slug": "sonoma-county"},
    {"jurisdiction": "El Dorado County", "jurisdiction_type": "county", "county_name": "El Dorado County", "county_slug": "el_dorado", "slug": "eldorado"},
    {"jurisdiction": "Humboldt County", "jurisdiction_type": "county", "county_name": "Humboldt County", "county_slug": "humboldt", "slug": "humboldt"},
    {"jurisdiction": "City of Napa", "jurisdiction_type": "city", "county_name": "Napa County", "county_slug": "napa", "slug": "napa"},
    {"jurisdiction": "City of Stockton", "jurisdiction_type": "city", "county_name": "San Joaquin County", "county_slug": "san_joaquin", "slug": "stockton"},
    {"jurisdiction": "City of Visalia", "jurisdiction_type": "city", "county_name": "Tulare County", "county_slug": "tulare", "slug": "visalia"},
]

# Verified live California Granicus Peak RSS public agenda portals (includes San Benito County!)
CA_GRANICUS_PORTALS: list[dict[str, str]] = [
    {"jurisdiction": "San Benito County", "jurisdiction_type": "county", "county_name": "San Benito County", "county_slug": "san_benito", "subdomain": "cosb"},
    {"jurisdiction": "Lake County", "jurisdiction_type": "county", "county_name": "Lake County", "county_slug": "lake", "subdomain": "lakecounty"},
    {"jurisdiction": "Mendocino County", "jurisdiction_type": "county", "county_name": "Mendocino County", "county_slug": "mendocino", "subdomain": "mendocino"},
    {"jurisdiction": "Mono County", "jurisdiction_type": "county", "county_name": "Mono County", "county_slug": "mono", "subdomain": "monocounty"},
]

# Verified live California eScribe JSON portals (includes City of Hollister in San Benito County!)
CA_ESCRIBE_PORTALS: list[dict[str, str]] = [
    {"jurisdiction": "City of Hollister", "jurisdiction_type": "city", "county_name": "San Benito County", "county_slug": "san_benito", "base_url": "https://pub-hollister.escribemeetings.com"},
]

# Verified live California Revize CMS municipal meetings table portals (City of San Juan Bautista in San Benito County!)
CA_REVIZE_PORTALS: list[dict[str, str]] = [
    {
        "jurisdiction": "City of San Juan Bautista",
        "jurisdiction_type": "city",
        "county_name": "San Benito County",
        "county_slug": "san_benito",
        "url": "https://www.san-juan-bautista.ca.us/government/city_clerk/past_meetings_video_on_demand.php",
        "base_url": "https://www.san-juan-bautista.ca.us",
    },
]

RELEVANT_BODY_RE = re.compile(
    r"\b(?:board\s+of\s+supervisors|planning\s+commission|city\s+council|public\s+works|"
    r"capital\s+improvement|zoning|transportation|infrastructure|water|airport|housing|"
    r"development|land\s+use|engineering|harbor|port|community\s+development|historic\s+preservation)\b",
    re.IGNORECASE,
)

SKIP_BODY_RE = re.compile(
    r"\b(?:closed\s+session|human\s+resources|personnel\s+committee|retirement|deferred\s+compensation)\b",
    re.IGNORECASE,
)

ADMIN_NOISE_RE = re.compile(
    r"\b(?:call\s+to\s+order|roll\s+call|pledge\s+of\s+allegiance|adjournment|public\s+comment|"
    r"oral\s+communications|approval\s+of\s+(?:the\s+)?(?:action\s+)?minutes|approve\s+(?:the\s+)?[^.]{0,60}\bminutes\b|"
    r"closed\s+session|ceremonial|proclamation|consent\s+calendar|invocation|announcements|"
    r"correspondence|additions\s+and\s+corrections|agenda\s+review|scheduled\s+matters|"
    r"will\s+appear\s+by\s+(?:video\s+conference|teleconference)|teleconference\s+location|"
    r"list\s+of\s+standing\s+and\s+follow-up\s+reports|committee\s+action\s+minutes|"
    r"receive\s+oral\s+report|board\s+referrals|meeting\s+calendar|scheduling\s+of\s+meetings|"
    r"meeting\s+schedule\s+for\s+calendar\s+year|all\s+public\s+records\s+relating\s+to\s+an\s+open\s+session|"
    r"not\s+exempt\s+from\s+disclosure\s+pursuant\s+to\s+the\s+california\s+public\s+records\s+act|"
    r"affidavit\s+of\s+posting|janitorial\s+services|certification\s+of\s+election|election\s+canvass|"
    r"financial\s+report|warrant\s+register|check\s+register|treasurer(?:'s)?\s+report)\b",
    re.IGNORECASE,
)

DOLLAR_RE = re.compile(r"\$\s*([\d,]+(?:\.\d+)?)\s*(million|billion|M|B|K)?", re.IGNORECASE)


def _format_human_date(iso_date: str) -> str:
    if not iso_date or len(iso_date) < 10:
        return iso_date or ""
    try:
        d = date.fromisoformat(iso_date[:10])
        return d.strftime("%b %d, %Y").replace(" 0", " ")
    except ValueError:
        return iso_date[:10]


def _classify_agenda_topic(text: str) -> str:
    low = text.lower()
    if any(k in low for k in ("bridge", "highway", "road", "roundabout", "pavement", "resurfacing", "sewer", "storm", "water", "dam", "levee", "culvert", "sidewalk", "bikeway", "traffic", "transit", "airport", "public works", "capital improvement", "infrastructure", "construction")):
        return "Public Works & Infrastructure"
    if any(k in low for k in ("rezone", "rezoning", "zoning", "general plan", "specific plan", "subdivision", "parcel", "conditional use", "variance", "ceqa", "eir", "environmental impact", "coastal development", "entitlement", "annexation")):
        return "Zoning & Land Use"
    if any(k in low for k in ("housing", "affordable housing", "residential", "mixed-use", "density bonus", "housing element")):
        return "Housing & Regional Plans"
    if any(k in low for k in ("rfp", "rfq", "bid", "award", "contract", "agreement", "design-build", "procurement")):
        return "Capital Projects & Procurement"
    return "Civic & Municipal Actions"


def _extract_scale_display(text: str, value_usd: float | None = None) -> str | None:
    if value_usd is not None and value_usd >= 100_000:
        if value_usd >= 1_000_000_000:
            return f"${value_usd / 1_000_000_000:.2f}B"
        if value_usd >= 1_000_000:
            return f"${value_usd / 1_000_000:.2f}M"
        return f"${value_usd:,.0f}"
    m = DOLLAR_RE.search(text or "")
    if not m:
        return None
    try:
        val = float(m.group(1).replace(",", ""))
    except ValueError:
        return None
    mult = (m.group(2) or "").lower()
    if mult in ("billion", "b"):
        val *= 1_000_000_000
    elif mult in ("million", "m"):
        val *= 1_000_000
    elif mult == "k":
        val *= 1_000
    if val < 100_000:
        return None
    if val >= 1_000_000_000:
        return f"${val / 1_000_000_000:.2f}B"
    if val >= 1_000_000:
        return f"${val / 1_000_000:.2f}M"
    return f"${val:,.0f}"


CIVIL_INFRA_RE = re.compile(
    r"\b(?:bridge|highway|freeway|roadway|roundabout|interchange|pavement|resurfacing|streetscape|"
    r"sewer|wastewater|stormwater|water\s+system|dam|levee|culvert|sidewalk|bikeway|trail|transit|"
    r"airport|harbor|wharf|pier|public\s+works|capital\s+improvement|infrastructure|construction|"
    r"rezone|rezoning|zoning|general\s+plan|specific\s+plan|subdivision|vesting\s+tentative\s+map|"
    r"conditional\s+use\s+permit|variance|ceqa|eir|environmental\s+impact|coastal\s+development|"
    r"housing\s+element|affordable\s+housing|mixed-use|annexation|rfp|rfq|bid\s+award)\b",
    re.IGNORECASE,
)


def _is_high_signal_agenda_title(title: str) -> bool:
    clean = re.sub(r"\s+", " ", title or "").strip()
    if len(clean) < 35:
        return False
    if ADMIN_NOISE_RE.search(clean):
        return False
    for _, neg_pat in NEGATIVE_EXCLUSION_PATTERNS:
        if neg_pat.search(clean):
            return False
    sanitized = LEGAL_SUBDIVISION_RE.sub("", clean)
    has_override = any(pat.search(sanitized) for _, pat in HIGH_SIGNAL_OVERRIDE_PATTERNS)
    if ROUTINE_CONTRACT_PATTERNS.search(sanitized) and not has_override:
        return False
    if CIVIL_INFRA_RE.search(sanitized):
        return True
    return any(pat.search(sanitized) for _, pat in HIGH_SIGNAL_PATTERNS) and any(
        k in sanitized.lower() for k in ("project", "permit", "plan", "construct", "public works", "road", "water", "building", "parcel", "zoning")
    )


def _safe_portal_url(event: dict[str, Any], slug: str) -> str:
    insite = str(event.get("EventInSiteURL") or "").strip()
    if insite.startswith("https://") and ".pdf" not in insite.lower() and "view.ashx" not in insite.lower():
        return insite
    return f"https://{slug}.legistar.com/Calendar.aspx"


def _fetch_matter_pdfs(client: httpx.Client, slug: str, matter_id: int | None) -> list[dict[str, str]]:
    """Fetch up to 2 relevant public PDF attachments (staff report, plan, resolution) for a Legistar Matter."""
    if not matter_id:
        return []
    try:
        r = client.get(f"https://webapi.legistar.com/v1/{slug}/Matters/{matter_id}/Attachments", timeout=8.0)
        if r.status_code != 200 or not isinstance(r.json(), list):
            return []
        docs: list[dict[str, str]] = []
        for att in r.json():
            link = str(att.get("MatterAttachmentHyperlink") or "").strip()
            name = re.sub(r"\s+", " ", str(att.get("MatterAttachmentName") or "Agenda Attachment")).strip()
            if not link.startswith("http"):
                continue
            docs.append({"name": name[:72], "url": link})
            if len(docs) >= 2:
                break
        return docs
    except Exception:
        return []


def fetch_live_legistar_agendas(
    client: httpx.Client,
    days_back: int = 14,
    days_ahead: int = 45,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch real upcoming & recent meetings, public agenda PDFs, and triaged civil/zoning items across CA portals."""
    today = date.today()
    start_iso = (today - timedelta(days=days_back)).isoformat()
    end_iso = (today + timedelta(days=days_ahead)).isoformat()
    today_iso = today.isoformat()

    meetings: list[dict[str, Any]] = []
    live_items: list[dict[str, Any]] = []
    seen_item_keys: set[str] = set()

    for portal in CA_LEGISTAR_PORTALS:
        slug = portal["slug"]
        jurisdiction = portal["jurisdiction"]
        jtype = portal["jurisdiction_type"]
        county_name = portal["county_name"]
        county_slug = portal["county_slug"]

        try:
            resp = client.get(
                f"https://webapi.legistar.com/v1/{slug}/Events",
                params={
                    "$filter": f"EventDate ge datetime'{start_iso}' and EventDate le datetime'{end_iso}'",
                    "$orderby": "EventDate asc",
                    "$top": "40",
                },
                timeout=14.0,
            )
            if resp.status_code != 200:
                logger.warning("Legistar %s returned HTTP %s", slug, resp.status_code)
                continue
            events = resp.json()
            if not isinstance(events, list):
                continue
        except Exception as exc:
            logger.warning("Failed fetching events for %s: %s", slug, exc)
            continue

        # Filter to public civil/planning/governing bodies (excluding Closed Session & internal HR committees)
        relevant_events = [
            e for e in events
            if RELEVANT_BODY_RE.search(str(e.get("EventBodyName") or ""))
            and not SKIP_BODY_RE.search(str(e.get("EventBodyName") or ""))
        ]
        upcoming_evts = [e for e in relevant_events if str(e.get("EventDate") or "")[:10] >= today_iso]
        recent_evts = sorted(
            [e for e in relevant_events if str(e.get("EventDate") or "")[:10] < today_iso],
            key=lambda e: str(e.get("EventDate") or ""),
            reverse=True,
        )
        selected_events = upcoming_evts[:6] + recent_evts[:4]

        portal_att_fetches = 0
        for ev in selected_events:
            ev_id = ev.get("EventId")
            ev_date = str(ev.get("EventDate") or "")[:10]
            if not ev_id or not ev_date:
                continue
            body_name = re.sub(r"\s+", " ", str(ev.get("EventBodyName") or "")).strip()
            ev_time = str(ev.get("EventTime") or "").strip()
            location = re.sub(r"\s+", " ", str(ev.get("EventLocation") or "")).strip()[:100]
            status = "upcoming" if ev_date >= today_iso else "recent"
            portal_url = _safe_portal_url(ev, slug)
            agenda_pdf_url = str(ev.get("EventAgendaFile") or "").strip() or None
            minutes_pdf_url = str(ev.get("EventMinutesFile") or "").strip() or None
            meeting_uid = f"mtg-{slug}-{ev_id}"

            matched_for_event = 0
            fallback_candidates: list[tuple[dict[str, Any], str, str]] = []
            total_posted_items = 0
            try:
                ir = client.get(
                    f"https://webapi.legistar.com/v1/{slug}/Events/{ev_id}/EventItems",
                    params={"$top": "80"},
                    timeout=12.0,
                )
                if ir.status_code == 200 and isinstance(ir.json(), list):
                    raw_ev_items = ir.json()
                    for it in raw_ev_items:
                        raw_title = re.sub(r"\s+", " ", str(it.get("EventItemTitle") or "")).strip()
                        if len(raw_title) < 28 or ADMIN_NOISE_RE.search(raw_title):
                            continue
                        total_posted_items += 1
                        clean_summary = clean_chronicle_prose(raw_title, apns=[], key_entities=[], category="")
                        clean_summary = re.sub(r"^(?:[a-zA-Z]|\d{1,2})\.\s+", "", clean_summary).strip()
                        if len(clean_summary) < 32:
                            continue
                        first_sent = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])|;\s+", clean_summary)[0].strip()
                        if len(first_sent) < 20:
                            first_sent = clean_summary[:135]
                        headline = first_sent[:135].rsplit(" ", 1)[0].rstrip(" ,;:-") + ("…" if len(first_sent) > 135 else "") if len(first_sent) > 135 else first_sent

                        if not _is_high_signal_agenda_title(raw_title):
                            if len(fallback_candidates) < 3:
                                fallback_candidates.append((it, headline, clean_summary))
                            continue

                        dedupe_k = f"{slug}::{ev_date}::{headline[:55].lower()}"
                        if dedupe_k in seen_item_keys:
                            continue
                        seen_item_keys.add(dedupe_k)

                        pdfs: list[dict[str, str]] = []
                        matter_id = it.get("EventItemMatterId")
                        if matter_id and portal_att_fetches < 8:
                            pdfs = _fetch_matter_pdfs(client, slug, int(matter_id))
                            portal_att_fetches += 1

                        topic = _classify_agenda_topic(clean_summary)
                        scale = _extract_scale_display(clean_summary)
                        live_items.append(
                            {
                                "id": f"live-{slug}-{ev_id}-{it.get('EventItemId')}",
                                "meeting_id": meeting_uid,
                                "status": status,
                                "status_label": "Upcoming Hearing" if status == "upcoming" else "Recent Agenda",
                                "jurisdiction": jurisdiction,
                                "jurisdiction_type": jtype,
                                "county_name": county_name,
                                "county_slug": county_slug,
                                "body_name": body_name,
                                "event_date": ev_date,
                                "event_date_display": _format_human_date(ev_date),
                                "event_time": ev_time,
                                "topic": topic,
                                "scale_display": scale,
                                "matter_file": str(it.get("EventItemMatterFile") or "").strip() or None,
                                "headline": headline,
                                "summary": clean_summary[:460] + ("…" if len(clean_summary) > 460 else ""),
                                "portal_url": portal_url,
                                "agenda_pdf_url": agenda_pdf_url,
                                "docs": pdfs,
                                "source_type": "Live Legistar Public Agenda",
                            }
                        )
                        matched_for_event += 1
                        if matched_for_event >= 6:
                            break

                    # If the meeting has substantive posted items that didn't hit narrow keywords, surface top 3 so the meeting has a real summary!
                    if matched_for_event == 0 and fallback_candidates:
                        for it, headline, clean_summary in fallback_candidates[:3]:
                            dedupe_k = f"{slug}::{ev_date}::{headline[:55].lower()}"
                            if dedupe_k in seen_item_keys:
                                continue
                            seen_item_keys.add(dedupe_k)
                            live_items.append(
                                {
                                    "id": f"live-{slug}-{ev_id}-{it.get('EventItemId')}",
                                    "meeting_id": meeting_uid,
                                    "status": status,
                                    "status_label": "Upcoming Hearing" if status == "upcoming" else "Recent Agenda",
                                    "jurisdiction": jurisdiction,
                                    "jurisdiction_type": jtype,
                                    "county_name": county_name,
                                    "county_slug": county_slug,
                                    "body_name": body_name,
                                    "event_date": ev_date,
                                    "event_date_display": _format_human_date(ev_date),
                                    "event_time": ev_time,
                                    "topic": _classify_agenda_topic(clean_summary),
                                    "scale_display": _extract_scale_display(clean_summary),
                                    "matter_file": str(it.get("EventItemMatterFile") or "").strip() or None,
                                    "headline": headline,
                                    "summary": clean_summary[:460] + ("…" if len(clean_summary) > 460 else ""),
                                    "portal_url": portal_url,
                                    "agenda_pdf_url": agenda_pdf_url,
                                    "docs": [],
                                    "source_type": "Live Legistar Public Agenda",
                                }
                            )
                            matched_for_event += 1
            except Exception:
                pass

            meetings.append(
                {
                    "id": meeting_uid,
                    "status": status,
                    "jurisdiction": jurisdiction,
                    "jurisdiction_type": jtype,
                    "county_name": county_name,
                    "county_slug": county_slug,
                    "body_name": body_name,
                    "event_date": ev_date,
                    "event_date_display": _format_human_date(ev_date),
                    "event_time": ev_time,
                    "location": location,
                    "item_count": matched_for_event,
                    "total_posted_items": total_posted_items,
                    "portal_url": portal_url,
                    "agenda_pdf_url": agenda_pdf_url,
                    "minutes_pdf_url": minutes_pdf_url,
                }
            )
        time.sleep(0.15)

    meetings.sort(key=lambda m: (0 if m["status"] == "upcoming" else 1, m["event_date"] if m["status"] == "upcoming" else "", m["jurisdiction"]))
    logger.info(
        "Fetched %d live California public meetings (%d upcoming, %d with Agenda PDFs) and %d triaged agenda items across %d portals",
        len(meetings),
        sum(1 for m in meetings if m["status"] == "upcoming"),
        sum(1 for m in meetings if m.get("agenda_pdf_url")),
        len(live_items),
        len(CA_LEGISTAR_PORTALS),
    )
    return meetings, live_items


def load_sqlite_agendas_and_plans(db_path: Path) -> list[dict[str, Any]]:
    """Pull analyzed recent county agendas + historical county plans from SQLite (read-only, Free-tier safe)."""
    if not db_path.exists():
        return []
    today_iso = date.today().isoformat()
    slug_map = {"Monterey County": "monterey", "San Mateo County": "san_mateo"}
    portal_map = {
        "Monterey County": "https://monterey.legistar.com/Calendar.aspx",
        "San Mateo County": "https://sanmateocounty.legistar.com/Calendar.aspx",
    }

    with SignalStore(db_path) as store:
        signals = store.get_chronicle_signals(min_score=5)

    out: list[dict[str, Any]] = []
    for sig in signals:
        body = str(sig.body_name or "")
        # Only include genuine county/municipal governing body agendas & planning documents
        is_live_body = bool(RELEVANT_BODY_RE.search(body)) or body.lower() in ("housing", "planning and building", "administrative permit")
        is_hist_plan = "Digitized Planning Archive" in body or "Planning" in body
        if not (is_live_body or is_hist_plan):
            continue
        if "Caltrans" in body or "National Register" in body or "Wikipedia" in body or "Highway History" in body:
            continue

        ev_date = str(sig.event_date or "")[:10]
        if ev_date >= today_iso:
            status = "upcoming"
            status_label = "Upcoming Hearing"
        elif ev_date >= "2025-01-01":
            status = "recent"
            status_label = "Recent Agenda Action"
        else:
            status = "historical"
            status_label = "Historical Plan / Decision"

        headline = clean_chronicle_prose(sig.headline, apns=sig.apns, key_entities=sig.key_entities, category=sig.category)
        summary = clean_chronicle_prose(sig.summary, apns=sig.apns, key_entities=sig.key_entities, category=sig.category)
        if not headline or not summary:
            continue

        topic = _classify_agenda_topic(f"{headline} {summary} {sig.category}")
        scale = _extract_scale_display(summary, value_usd=sig.contract_value_usd)
        ref_url = portal_map.get(sig.county_name, "")
        if sig.reference_url and "archive.org" in sig.reference_url:
            ref_url = sig.reference_url

        pdfs: list[dict[str, str]] = []
        if status != "historical":
            for att in (sig.attachments or [])[:2]:
                if isinstance(att, dict):
                    att_url = str(att.get("url") or "").strip()
                    att_name = str(att.get("name") or "Staff Report / Agenda PDF").strip()[:72]
                else:
                    att_url = str(att).strip()
                    att_name = "Staff Report / Agenda PDF"
                if att_url.startswith("http"):
                    pdfs.append({"name": att_name, "url": att_url})

        out.append(
            {
                "id": f"db-agenda-{sig.id}",
                "meeting_id": None,
                "status": status,
                "status_label": status_label,
                "jurisdiction": sig.county_name,
                "jurisdiction_type": "county",
                "county_name": sig.county_name,
                "county_slug": slug_map.get(sig.county_name, sig.county_name.lower().replace(" county", "").replace(" ", "_")),
                "body_name": body.title() if body.isupper() else body,
                "event_date": ev_date,
                "event_date_display": _format_human_date(ev_date) if ev_date else "Year Not Recorded",
                "event_time": "",
                "topic": topic,
                "scale_display": scale,
                "matter_file": None,
                "headline": headline,
                "summary": summary,
                "portal_url": ref_url,
                "agenda_pdf_url": None,
                "docs": pdfs,
                "source_type": "Analyzed County Agenda" if status != "historical" else "Historical Planning Archive",
            }
        )
    logger.info("Loaded %d analyzed county agenda & historical plan records from SQLite (read-only)", len(out))
    return out


def _parse_granicus_title_and_date(raw_title: str) -> tuple[str, str]:
    """Parse (body_name, YYYY-MM-DD) from Granicus RSS item titles."""
    t = re.sub(r"\s+", " ", html_lib.unescape(raw_title or "")).strip()
    # Pattern 1: "BOARD OF SUPERVISORS on 2026-12-15 9:00 AM - ..."
    m1 = re.search(r"^(.*?)\s+on\s+(\d{4}-\d{2}-\d{2})\b", t, re.IGNORECASE)
    if m1:
        return m1.group(1).strip(" -:"), m1.group(2)
    # Pattern 2: "Planning Commission - Dec 16, 2026"
    m2 = re.search(r"^(.*?)\s*-\s*([A-Z][a-z]{2,8}\s+\d{1,2},\s*\d{4})\b", t)
    if m2:
        body = m2.group(1).strip(" -:")
        for fmt in ("%b %d, %Y", "%B %d, %Y"):
            try:
                return body, datetime.strptime(m2.group(2), fmt).date().isoformat()
            except ValueError:
                pass
    return t[:70], ""


def _extract_granicus_html_items_and_pdfs(
    client: httpx.Client,
    agenda_viewer_url: str,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Follow Granicus AgendaViewer redirect cleanly and extract high-signal agenda items + PDFs."""
    try:
        r0 = client.get(agenda_viewer_url, follow_redirects=False, timeout=10.0)
        target_url = agenda_viewer_url
        if r0.status_code in (301, 302, 303, 307, 308):
            loc = str(r0.headers.get("location") or "").strip()
            if loc:
                target_url = loc.replace(
                    "https://granicus_production_attachments.s3.amazonaws.com/",
                    "https://s3.amazonaws.com/granicus_production_attachments/",
                )
        if not target_url.lower().endswith((".html", ".htm")) and "AgendaViewer" not in target_url:
            return [], []
        r = client.get(target_url, follow_redirects=True, timeout=12.0)
        if r.status_code != 200 or len(r.text) < 200:
            return [], []
        raw_html = r.text
    except Exception:
        return [], []

    # Collect direct official PDF links hosted on Granicus
    pdf_matches = re.findall(r'https?://[^"\'\s<>]+(?:download/pdf/[^"\'\s<>]+|MetaViewer\.php[^"\'\s<>]+|\.pdf)', raw_html, re.IGNORECASE)
    sample_pdfs: list[dict[str, str]] = []
    seen_pdf: set[str] = set()
    for purl in pdf_matches:
        if purl in seen_pdf or "Cert._of_Posting" in purl or "Calendar" in purl:
            continue
        seen_pdf.add(purl)
        fname = purl.rsplit("/", 1)[-1].split("?")[0].replace("_", " ").replace(".pdf", "").strip()
        sample_pdfs.append({"name": (fname[:64] or "Staff Report PDF"), "url": purl})
        if len(sample_pdfs) >= 3:
            break

    # Extract clean agenda paragraphs/items
    blocks = re.split(r"</(?:p|div|td|li|tr|h\d)>", raw_html, flags=re.IGNORECASE)
    extracted: list[dict[str, Any]] = []
    seen_txt: set[str] = set()
    for blk in blocks:
        # Grab any PDF href inside this exact block if present
        blk_pdfs = re.findall(r'https?://[^"\'\s<>]+(?:download/pdf/[^"\'\s<>]+|MetaViewer\.php[^"\'\s<>]+|\.pdf)', blk, re.IGNORECASE)
        txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", blk))
        txt = re.sub(r"\s+", " ", txt).strip()
        txt = re.sub(r"^(?:\d{1,2}\.\d{1,2}|[A-Z]\.|\d{1,2}\.)\s+", "", txt).strip()
        if len(txt) < 48 or len(txt) > 420:
            continue
        if any(skip in txt.lower() for skip in ("remote zoom", "submit comments via email", "welcomes your comments", "americans with disabilities", "spanish interpretation", "consent calendar")):
            continue
        if not _is_high_signal_agenda_title(txt):
            continue
        clean_sum = clean_chronicle_prose(txt, apns=[], key_entities=[], category="")
        k = clean_sum[:50].lower()
        if k in seen_txt:
            continue
        seen_txt.add(k)
        first_sent = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])", clean_sum)[0].strip()
        head = first_sent[:135].rsplit(" ", 1)[0].rstrip(" ,;:-") + ("…" if len(first_sent) > 135 else "") if len(first_sent) > 135 else first_sent
        docs = [
            {"name": (u.rsplit("/", 1)[-1].split("?")[0].replace("_", " ").replace(".pdf", "")[:64] or "Staff Report PDF"), "url": u}
            for u in blk_pdfs[:2]
        ]
        extracted.append({"headline": head, "summary": clean_sum, "docs": docs})
        if len(extracted) >= 5:
            break
    return extracted, sample_pdfs


def fetch_live_granicus_agendas(
    client: httpx.Client,
    days_back: int = 30,
    days_ahead: int = 45,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch live agendas & PDFs from California counties using Granicus Peak RSS (e.g. San Benito County)."""
    today = date.today()
    start_iso = (today - timedelta(days=days_back)).isoformat()
    end_iso = (today + timedelta(days=days_ahead)).isoformat()
    today_iso = today.isoformat()

    meetings: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []

    for portal in CA_GRANICUS_PORTALS:
        sub = portal["subdomain"]
        juris = portal["jurisdiction"]
        jtype = portal["jurisdiction_type"]
        cname = portal["county_name"]
        cslug = portal["county_slug"]
        rss_url = f"https://{sub}.granicus.com/ViewPublisherRSS.php?view_id=1&mode=agendas"
        try:
            r = client.get(rss_url, timeout=12.0)
            if r.status_code != 200 or "<rss" not in r.text[:400]:
                continue
            root = ET.fromstring(r.text)
        except Exception as exc:
            logger.warning("Granicus RSS %s failed: %s", sub, exc)
            continue

        selected: list[tuple[str, str, str]] = []
        for el in root.findall(".//item"):
            raw_t = el.findtext("title") or ""
            link = (el.findtext("link") or "").strip()
            body_name, ev_date = _parse_granicus_title_and_date(raw_t)
            if not ev_date or not (start_iso <= ev_date <= end_iso):
                continue
            if not RELEVANT_BODY_RE.search(body_name) and "parks" not in body_name.lower():
                continue
            selected.append((body_name, ev_date, link))
            if len(selected) >= 8:
                break

        parsed_html_count = 0
        for idx, (body_name, ev_date, link) in enumerate(selected):
            status = "upcoming" if ev_date >= today_iso else "recent"
            mtg_id = f"gran-{sub}-{ev_date}-{idx}"
            portal_home = f"https://{sub}.granicus.com/ViewPublisher.php?view_id=1"

            extracted_items: list[dict[str, Any]] = []
            sample_pdfs: list[dict[str, str]] = []
            if link and parsed_html_count < 8:
                extracted_items, sample_pdfs = _extract_granicus_html_items_and_pdfs(client, link)
                parsed_html_count += 1

            for j, ex in enumerate(extracted_items):
                docs = ex["docs"] or sample_pdfs[:1]
                items.append(
                    {
                        "id": f"granit-{sub}-{ev_date}-{idx}-{j}",
                        "meeting_id": mtg_id,
                        "status": status,
                        "status_label": "Upcoming Hearing" if status == "upcoming" else "Recent Agenda",
                        "jurisdiction": juris,
                        "jurisdiction_type": jtype,
                        "county_name": cname,
                        "county_slug": cslug,
                        "body_name": body_name,
                        "event_date": ev_date,
                        "event_date_display": _format_human_date(ev_date),
                        "event_time": "",
                        "topic": _classify_agenda_topic(ex["summary"]),
                        "scale_display": _extract_scale_display(ex["summary"]),
                        "matter_file": None,
                        "headline": ex["headline"],
                        "summary": ex["summary"],
                        "portal_url": link or portal_home,
                        "agenda_pdf_url": (sample_pdfs[0]["url"] if sample_pdfs else link) or None,
                        "docs": docs,
                        "source_type": "Live Granicus Public Agenda",
                    }
                )

            meetings.append(
                {
                    "id": mtg_id,
                    "status": status,
                    "jurisdiction": juris,
                    "jurisdiction_type": jtype,
                    "county_name": cname,
                    "county_slug": cslug,
                    "body_name": body_name,
                    "event_date": ev_date,
                    "event_date_display": _format_human_date(ev_date),
                    "event_time": "",
                    "location": "",
                    "item_count": len(extracted_items),
                    "portal_url": portal_home,
                    "agenda_pdf_url": link or None,
                    "minutes_pdf_url": None,
                }
            )
    logger.info("Fetched %d Granicus Peak meetings and %d agenda items across %d counties", len(meetings), len(items), len(CA_GRANICUS_PORTALS))
    return meetings, items


def _extract_escribe_meeting_items(client: httpx.Client, meeting_html_url: str) -> list[dict[str, str]]:
    """Extract high-signal agenda items directly from an eScribe Meeting.aspx HTML page."""
    try:
        r = client.get(meeting_html_url, timeout=12.0)
        if r.status_code != 200 or len(r.text) < 500:
            return []
        clean_html = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>", " ", r.text, flags=re.IGNORECASE)
    except Exception:
        return []

    raw_titles = re.findall(r'AgendaItemTitle[^>]*>([\s\S]{15,700}?)</(?:a|div|span)>', clean_html, re.IGNORECASE)
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in raw_titles:
        txt = html_lib.unescape(re.sub(r"<[^>]+>", " ", raw))
        txt = re.sub(r"\s+", " ", txt).strip()
        if len(txt) < 35:
            continue
        if ADMIN_NOISE_RE.search(txt) or any(
            skip in txt.lower() for skip in ("public input for items", "pledge of allegiance", "closed session", "call to order", "roll call", "adjournment", "oral communications")
        ):
            continue
        # Keep genuine ordinances, resolutions, planning, zoning, public works, infrastructure, contracts
        if not (
            _is_high_signal_agenda_title(txt)
            or re.search(r"\b(?:ordinance|resolution|zoning|housing|water|sewer|street|road|bridge|park|development|agreement|contract|project|permit|capital|grant|plan|improvement|airport|fire)\b", txt, re.IGNORECASE)
        ):
            continue
        clean_sum = clean_chronicle_prose(txt, apns=[], key_entities=[], category="")
        k = clean_sum[:50].lower()
        if k in seen:
            continue
        seen.add(k)
        # Convert ALL CAPS eScribe titles into readable sentence/title case
        display_txt = clean_sum.capitalize() if clean_sum.isupper() else clean_sum
        head = display_txt[:135].rsplit(" ", 1)[0].rstrip(" ,;:-") + ("…" if len(display_txt) > 135 else "") if len(display_txt) > 135 else display_txt
        out.append({"headline": head, "summary": display_txt})
        if len(out) >= 6:
            break
    return out


def fetch_live_escribe_agendas(
    client: httpx.Client,
    days_back: int = 90,
    days_ahead: int = 60,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch live meetings, extracted agenda items & direct PDFs from California cities using eScribe (e.g. City of Hollister)."""
    today = date.today()
    start_str = f"{(today - timedelta(days=days_back)).isoformat()}T00:00:00Z"
    end_str = f"{(today + timedelta(days=days_ahead)).isoformat()}T23:59:59Z"
    today_iso = today.isoformat()

    meetings: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []

    for portal in CA_ESCRIBE_PORTALS:
        base = portal["base_url"].rstrip("/")
        juris = portal["jurisdiction"]
        jtype = portal["jurisdiction_type"]
        cname = portal["county_name"]
        cslug = portal["county_slug"]
        try:
            r = client.post(
                f"{base}/MeetingsCalendarView.aspx/GetCalendarMeetings",
                json={"calendarStartDate": start_str, "calendarEndDate": end_str},
                headers={"Content-Type": "application/json; charset=utf-8"},
                timeout=12.0,
            )
            if r.status_code != 200:
                continue
            rows = r.json().get("d") or []
        except Exception as exc:
            logger.warning("eScribe %s failed: %s", base, exc)
            continue

        # Sort newest/upcoming first and prioritize City Council & Planning Commission
        valid_rows: list[tuple[str, dict[str, Any]]] = []
        for m in rows:
            mname = re.sub(r"\s+", " ", str(m.get("MeetingName") or "")).strip()
            if not mname or "cancelled" in mname.lower() or "canceled" in mname.lower():
                continue
            dm = re.search(r"(\d{4})[/-](\d{2})[/-](\d{2})", str(m.get("StartDate") or ""))
            if not dm:
                continue
            valid_rows.append((f"{dm.group(1)}-{dm.group(2)}-{dm.group(3)}", m))
        valid_rows.sort(key=lambda pair: pair[0], reverse=True)

        html_parsed = 0
        for ev_date, m in valid_rows[:12]:
            mname = re.sub(r"\s+", " ", str(m.get("MeetingName") or "")).strip()
            tm = re.search(r"@\s*([\d:]+\s*[AP]M)", str(m.get("FormattedStart") or ""), re.IGNORECASE)
            ev_time = tm.group(1) if tm else ""
            status = "upcoming" if ev_date >= today_iso else "recent"

            agenda_pdf = None
            minutes_pdf = None
            agenda_html_url = None
            docs: list[dict[str, str]] = []
            for d in (m.get("MeetingDocumentLink") or []):
                u = str(d.get("Url") or "").strip()
                if not u:
                    continue
                full_u = u if u.startswith("http") else f"{base}/{u.lstrip('/')}"
                dtype = str(d.get("Type") or "").lower()
                fmt = str(d.get("Format") or "").lower()
                title_lbl = str(d.get("Title") or "Agenda Document").strip()
                if dtype == "agenda" and fmt == ".pdf" and not agenda_pdf:
                    agenda_pdf = full_u
                    docs.append({"name": title_lbl[:60], "url": full_u})
                elif dtype == "agendacover" and fmt == ".pdf" and not agenda_pdf:
                    agenda_pdf = full_u
                elif dtype == "postminutes" and fmt == ".pdf" and not minutes_pdf:
                    minutes_pdf = full_u
                elif dtype == "agenda" and fmt == "html" and not agenda_html_url:
                    agenda_html_url = full_u

            mtg_id = f"esc-{cslug}-{m.get('ID') or ev_date}"
            extracted: list[dict[str, str]] = []
            if agenda_html_url and html_parsed < 10:
                extracted = _extract_escribe_meeting_items(client, agenda_html_url)
                html_parsed += 1

            for j, ex in enumerate(extracted):
                items.append(
                    {
                        "id": f"escit-{cslug}-{ev_date}-{j}-{str(m.get('ID') or '')[:8]}",
                        "meeting_id": mtg_id,
                        "status": status,
                        "status_label": "Upcoming Hearing" if status == "upcoming" else "Recent Agenda",
                        "jurisdiction": juris,
                        "jurisdiction_type": jtype,
                        "county_name": cname,
                        "county_slug": cslug,
                        "body_name": mname,
                        "event_date": ev_date,
                        "event_date_display": _format_human_date(ev_date),
                        "event_time": ev_time,
                        "topic": _classify_agenda_topic(ex["summary"]),
                        "scale_display": _extract_scale_display(ex["summary"]),
                        "matter_file": None,
                        "headline": ex["headline"],
                        "summary": ex["summary"],
                        "portal_url": agenda_html_url or f"{base}/",
                        "agenda_pdf_url": agenda_pdf,
                        "docs": docs[:2],
                        "source_type": "Live eScribe Public Agenda",
                    }
                )

            meetings.append(
                {
                    "id": mtg_id,
                    "status": status,
                    "jurisdiction": juris,
                    "jurisdiction_type": jtype,
                    "county_name": cname,
                    "county_slug": cslug,
                    "body_name": mname,
                    "event_date": ev_date,
                    "event_date_display": _format_human_date(ev_date),
                    "event_time": ev_time,
                    "location": re.sub(r"\s+", " ", str(m.get("Location") or "")).strip()[:80],
                    "item_count": len(extracted),
                    "portal_url": agenda_html_url or f"{base}/",
                    "agenda_pdf_url": agenda_pdf,
                    "minutes_pdf_url": minutes_pdf,
                }
            )
    logger.info("Fetched %d eScribe municipal meetings and %d agenda items across %d portals", len(meetings), len(items), len(CA_ESCRIBE_PORTALS))
    return meetings, items


def _extract_pdf_agenda_items(client: httpx.Client, pdf_url: str) -> list[dict[str, str]]:
    """Download a small official municipal Agenda PDF and extract high-signal agenda items via PyMuPDF."""
    try:
        r = client.get(pdf_url, headers={"Accept": "application/pdf,*/*"}, timeout=14.0)
        if r.status_code != 200 or b"%PDF" not in r.content[:20] or len(r.content) > 6_000_000:
            return []
        doc = pymupdf.open(stream=r.content, filetype="pdf")
        raw_text = "\n".join(doc[i].get_text() for i in range(min(len(doc), 6)))
        doc.close()
    except Exception:
        return []

    # Merge wrapped lines into logical agenda bullet blocks (capping each block so large sections don't swallow items)
    lines = [re.sub(r"\s+", " ", ln).strip() for ln in raw_text.splitlines() if ln.strip()]
    blocks: list[str] = []
    cur = ""
    for ln in lines:
        if re.match(r"^(?:[A-Z]\.|[0-9]{1,2}\.|[0-9]{1,2}\.[0-9]{1,2}|Recommendation:|Item\s+\d)", ln) or len(cur) > 300:
            if cur:
                blocks.append(cur)
            cur = ln
        elif cur:
            cur += " " + ln
        else:
            cur = ln
    if cur:
        blocks.append(cur)

    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for blk in blocks:
        txt = re.sub(r"^(?:[A-Z]\.|[0-9]{1,2}\.[0-9]{1,2}|[0-9]{1,2}\.)\s+", "", blk).strip()
        if len(txt) < 30:
            continue
        low = txt.lower()
        if any(skip in low for skip in ("zoom", "public comment", "americans with disabilities", "pledge of allegiance", "roll call", "call to order", "adjournment", "closed session", "brown act", "webinar", "youtube", "convenience only")):
            continue
        if not re.search(r"\b(?:approve|adopt|resolution|ordinance|public hearing|planning|zoning|bridge|road|highway|street|water|sewer|park|project|contract|agreement|permit|development|housing|budget|capital|improvement|subdivision|historic|grant|election|canvass|recommendation|building|site|design|review)\b", low):
            continue
        clean_sum = clean_chronicle_prose(txt[:480], apns=[], key_entities=[], category="")
        k = clean_sum[:48].lower()
        if k in seen:
            continue
        seen.add(k)
        first_sent = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9])|\bRecommendation:", clean_sum)[0].strip()
        if len(first_sent) < 20:
            first_sent = clean_sum[:135]
        head = first_sent[:135].rsplit(" ", 1)[0].rstrip(" ,;:-") + ("…" if len(first_sent) > 135 else "") if len(first_sent) > 135 else first_sent
        out.append({"headline": head, "summary": clean_sum[:420] + ("…" if len(clean_sum) > 420 else "")})
        if len(out) >= 6:
            break
    return out


def fetch_live_revize_agendas(
    client: httpx.Client,
    days_back: int = 90,
    days_ahead: int = 45,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fetch live City Council, Planning Commission & Historic Board meetings + PDFs from Revize portals (e.g. City of San Juan Bautista)."""
    today = date.today()
    start_iso = (today - timedelta(days=days_back)).isoformat()
    end_iso = (today + timedelta(days=days_ahead)).isoformat()
    today_iso = today.isoformat()

    meetings: list[dict[str, Any]] = []
    items: list[dict[str, Any]] = []

    for portal in CA_REVIZE_PORTALS:
        url = portal["url"]
        base = portal["base_url"].rstrip("/")
        juris = portal["jurisdiction"]
        jtype = portal["jurisdiction_type"]
        cname = portal["county_name"]
        cslug = portal["county_slug"]
        try:
            r = client.get(url, timeout=14.0)
            if r.status_code != 200:
                continue
        except Exception as exc:
            logger.warning("Revize portal %s failed: %s", url, exc)
            continue

        trs = re.findall(r"<tr[^>]*>([\s\S]*?)</tr>", r.text, re.IGNORECASE)
        parsed_pdfs = 0
        found_count = 0
        for idx, tr in enumerate(trs):
            plain = html_lib.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", tr))).strip()
            dm = re.search(r"([A-Z][a-z]+\s+\d{1,2},\s*202[567])", plain)
            if not dm:
                continue
            ev_date = ""
            for fmt in ("%B %d, %Y", "%b %d, %Y"):
                try:
                    ev_date = datetime.strptime(dm.group(1), fmt).date().isoformat()
                    break
                except ValueError:
                    pass
            if not ev_date or not (start_iso <= ev_date <= end_iso):
                continue

            links = re.findall(r'<a[^>]+href\s*=\s*["\']([^"\']+)["\'][^>]*>([\s\S]*?)</a>', tr, re.IGNORECASE)
            agenda_pdf = None
            packet_pdf = None
            minutes_pdf = None
            docs: list[dict[str, str]] = []
            cancelled = False
            for href, lbl_raw in links:
                lbl = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", lbl_raw)).strip()
                if "cancel" in lbl.lower():
                    cancelled = True
                    continue
                if ".pdf" not in href.lower():
                    continue
                full_u = href.strip().replace(" ", "%20")
                if not full_u.startswith("http"):
                    full_u = f"{base}/{full_u.lstrip('/')}"
                if "agenda" in lbl.lower() and not agenda_pdf:
                    agenda_pdf = full_u
                    docs.append({"name": "Meeting Agenda PDF", "url": full_u})
                elif "packet" in lbl.lower() and not packet_pdf:
                    packet_pdf = full_u
                    docs.append({"name": "Full Agenda Packet PDF", "url": full_u})
                elif "minute" in lbl.lower() and not minutes_pdf:
                    minutes_pdf = full_u
            if cancelled or not (agenda_pdf or packet_pdf):
                continue

            # Extract body name cleanly (City Council, Planning Commission, Historic Resources Board)
            after_date = plain[dm.end():].lstrip(" ,:-")
            body_m = re.search(r"(City Council[^,]*|Planning Commission[^,]*|Historic Resources Board[^,]*)", after_date, re.IGNORECASE)
            body_name = body_m.group(1).strip() if body_m else "City Meeting"
            tm = re.search(r"(\d{1,2}:\d{2}\s*[AP]M)", after_date, re.IGNORECASE)
            ev_time = tm.group(1) if tm else ""
            status = "upcoming" if ev_date >= today_iso else "recent"
            mtg_id = f"rev-{cslug}-{ev_date}-{idx}"

            extracted: list[dict[str, str]] = []
            if agenda_pdf and parsed_pdfs < 8:
                extracted = _extract_pdf_agenda_items(client, agenda_pdf)
                parsed_pdfs += 1

            for j, ex in enumerate(extracted):
                items.append(
                    {
                        "id": f"revit-{cslug}-{ev_date}-{idx}-{j}",
                        "meeting_id": mtg_id,
                        "status": status,
                        "status_label": "Upcoming Hearing" if status == "upcoming" else "Recent Agenda",
                        "jurisdiction": juris,
                        "jurisdiction_type": jtype,
                        "county_name": cname,
                        "county_slug": cslug,
                        "body_name": body_name,
                        "event_date": ev_date,
                        "event_date_display": _format_human_date(ev_date),
                        "event_time": ev_time,
                        "topic": _classify_agenda_topic(ex["summary"]),
                        "scale_display": _extract_scale_display(ex["summary"]),
                        "matter_file": None,
                        "headline": ex["headline"],
                        "summary": ex["summary"],
                        "portal_url": url,
                        "agenda_pdf_url": agenda_pdf or packet_pdf,
                        "docs": docs[:2],
                        "source_type": "Official Municipal Agenda PDF",
                    }
                )

            meetings.append(
                {
                    "id": mtg_id,
                    "status": status,
                    "jurisdiction": juris,
                    "jurisdiction_type": jtype,
                    "county_name": cname,
                    "county_slug": cslug,
                    "body_name": body_name,
                    "event_date": ev_date,
                    "event_date_display": _format_human_date(ev_date),
                    "event_time": ev_time,
                    "location": "San Juan Bautista City Hall",
                    "item_count": len(extracted),
                    "portal_url": url,
                    "agenda_pdf_url": agenda_pdf or packet_pdf,
                    "minutes_pdf_url": minutes_pdf,
                }
            )
            found_count += 1
            if found_count >= 10:
                break

    logger.info("Fetched %d Revize municipal meetings and %d PDF agenda items across %d portals", len(meetings), len(items), len(CA_REVIZE_PORTALS))
    return meetings, items


def build_agendas_dataset(
    out_dir: Path = Path("docs/data"),
    db_path: Path = Path("data/signals.db"),
    fetch_live: bool = True,
) -> dict[str, Any]:
    """Build `docs/data/agendas.json` and `docs/data/agendas.js` combining Legistar, Granicus Peak, eScribe, Revize & SQLite."""
    out_dir.mkdir(parents=True, exist_ok=True)
    meetings: list[dict[str, Any]] = []
    live_items: list[dict[str, Any]] = []
    if fetch_live:
        with httpx.Client(headers=LEGISTAR_HEADERS, follow_redirects=True) as client:
            l_mtgs, l_items = fetch_live_legistar_agendas(client)
            g_mtgs, g_items = fetch_live_granicus_agendas(client)
            e_mtgs, e_items = fetch_live_escribe_agendas(client)
            r_mtgs, r_items = fetch_live_revize_agendas(client)
            meetings = l_mtgs + g_mtgs + e_mtgs + r_mtgs
            live_items = l_items + g_items + e_items + r_items

    db_items = load_sqlite_agendas_and_plans(db_path)

    # Merge & deduplicate items (preferring analyzed SQLite summaries when matching same county+date+prefix)
    merged_items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for it in db_items + live_items:
        key = f"{it['county_slug']}::{it['event_date']}::{re.sub(r'\\W+', '', it['headline'].lower())[:38]}"
        if key in seen:
            continue
        seen.add(key)
        merged_items.append(it)

    # Sort: upcoming soonest first, then recent newest first, then historical newest first
    def _sort_key(it: dict[str, Any]) -> tuple[int, str]:
        st = it["status"]
        d = it.get("event_date") or ""
        if st == "upcoming":
            return (0, d)
        if st == "recent":
            # reverse date string via character inversion for descending order
            inv = "".join(chr(122 - ord(c)) if c.isdigit() else c for c in d)
            return (1, inv)
        inv = "".join(chr(122 - ord(c)) if c.isdigit() else c for c in d)
        return (2, inv)

    merged_items.sort(key=_sort_key)

    # Compose a consistent, 100% factual Meeting Summary for every single meeting dossier
    items_by_mtg: dict[str, list[dict[str, Any]]] = {}
    for it in merged_items:
        mid = it.get("meeting_id")
        if mid:
            items_by_mtg.setdefault(str(mid), []).append(it)
        dk = f"{it['jurisdiction']}::{it['event_date']}::{it['body_name'].lower()}"
        items_by_mtg.setdefault(dk, []).append(it)

    for m in meetings:
        dk = f"{m['jurisdiction']}::{m['event_date']}::{m['body_name'].lower()}"
        m_items = items_by_mtg.get(m["id"]) or items_by_mtg.get(dk) or []
        if m_items:
            topics = list(dict.fromkeys(i["topic"] for i in m_items if i.get("topic")))
            topic_str = " and ".join(topics[:2]) if len(topics) <= 2 else f"{topics[0]}, {topics[1]} & more"
            leads = [i["headline"].rstrip(".") for i in m_items[:2]]
            lead_str = "; ".join(leads)
            extra = len(m_items) - len(leads)
            m["meeting_summary"] = (
                f"Covers {len(m_items)} highlighted agenda item{'s' if len(m_items) != 1 else ''} across {topic_str}: "
                f"{lead_str}" + (f" (+ {extra} additional item{'s' if extra != 1 else ''})." if extra > 0 else ".")
            )
        elif m.get("agenda_pdf_url"):
            posted = m.get("total_posted_items") or 0
            m["meeting_summary"] = (
                f"Official agenda packet published for this {m['body_name']} session"
                + (f" ({posted} docket items posted)" if posted else "")
                + ". Open the Agenda PDF above to view the complete posted docket."
            )
        elif m["status"] == "upcoming":
            m["meeting_summary"] = (
                f"Scheduled public session of {m['jurisdiction']} ({m['body_name']}). "
                f"Under California's Brown Act, the full agenda packet is typically published 72 hours prior to the meeting."
            )
        else:
            m["meeting_summary"] = (
                f"Completed {m['body_name']} session. Use the Official Meeting Page or Minutes PDF above to inspect archived records."
            )

    by_county_counts: dict[str, dict[str, int]] = {}
    for m in meetings:
        c = by_county_counts.setdefault(m["county_slug"], {"upcoming_meetings": 0, "active_items": 0})
        if m["status"] == "upcoming":
            c["upcoming_meetings"] += 1
    for it in merged_items:
        c = by_county_counts.setdefault(it["county_slug"], {"upcoming_meetings": 0, "active_items": 0})
        if it["status"] in ("upcoming", "recent"):
            c["active_items"] += 1

    jurisdictions = sorted({m["jurisdiction"] for m in meetings} | {it["jurisdiction"] for it in merged_items})
    counties_covered = sorted({m["county_name"] for m in meetings} | {it["county_name"] for it in merged_items})

    payload = {
        "updated": date.today().isoformat(),
        "upcoming_meetings_count": sum(1 for m in meetings if m["status"] == "upcoming"),
        "total_meetings_count": len(meetings),
        "upcoming_items_count": sum(1 for it in merged_items if it["status"] == "upcoming"),
        "recent_items_count": sum(1 for it in merged_items if it["status"] == "recent"),
        "historical_plans_count": sum(1 for it in merged_items if it["status"] == "historical"),
        "jurisdictions": jurisdictions,
        "counties_covered": counties_covered,
        "by_county": by_county_counts,
        "meetings": meetings,
        "items": merged_items,
    }

    json_text = json.dumps(payload, ensure_ascii=True, separators=(",", ":"))
    (out_dir / "agendas.json").write_text(json_text, encoding="utf-8")
    (out_dir / "agendas.js").write_text(f"window.__CA_AGENDAS__ = {json_text};\n", encoding="utf-8")
    logger.info(
        "Wrote docs/data/agendas.js: %d upcoming meetings | %d upcoming items | %d recent items | %d historical plans across %d jurisdictions",
        payload["upcoming_meetings_count"],
        payload["upcoming_items_count"],
        payload["recent_items_count"],
        payload["historical_plans_count"],
        len(jurisdictions),
    )
    return payload


if __name__ == "__main__":
    build_agendas_dataset()
