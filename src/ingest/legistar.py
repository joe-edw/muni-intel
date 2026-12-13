"""Legistar Web API v1 client for ingesting county agendas, items, and attachments."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import httpx
import pymupdf
import yaml
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

LEGISTAR_API_BASE = "https://webapi.legistar.com/v1"
DEFAULT_BODY_KEYWORDS = ("planning", "supervisor", "public works")
MAX_PDF_BYTES = 15 * 1024 * 1024  # 15 MB safety limit


class CountyConfig(BaseModel):
    """Configuration for a single Legistar-backed county."""

    name: str
    state: str = "CA"
    legistar_slug: str
    portal_base_url: str | None = None
    body_ids: list[int] = Field(default_factory=list)
    body_keywords: list[str] = Field(default_factory=lambda: list(DEFAULT_BODY_KEYWORDS))


class AttachmentInfo(BaseModel):
    """Metadata for a Legistar Matter Attachment."""

    attachment_id: int
    name: str
    filename: str | None = None
    hyperlink: str | None = None
    last_modified_utc: str | None = None
    is_supporting_document: bool = False


class AgendaItem(BaseModel):
    """Normalized municipal agenda item ingested from Legistar."""

    county_name: str
    county_slug: str
    body_id: int
    body_name: str
    event_id: int
    event_date: str  # YYYY-MM-DD
    event_location: str | None = None
    event_agenda_url: str | None = None
    event_item_id: int
    agenda_number: str | None = None
    title: str
    matter_id: int | None = None
    matter_file: str | None = None
    matter_name: str | None = None
    matter_type: str | None = None
    matter_status: str | None = None
    agenda_note: str | None = None
    action_name: str | None = None
    action_text: str | None = None
    is_consent_calendar: bool = False
    last_modified_utc: str | None = None
    attachments: list[AttachmentInfo] = Field(default_factory=list)

    @property
    def source_url(self) -> str | None:
        """Best available public URL for this item (attachment or event agenda)."""
        for att in self.attachments:
            if att.hyperlink:
                return att.hyperlink
        return self.event_agenda_url


def load_counties_config(config_path: str | Path) -> list[CountyConfig]:
    """Load county configurations from YAML."""
    path = Path(config_path)
    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}
    counties_data = raw.get("counties", [])
    return [CountyConfig.model_validate(entry) for entry in counties_data]


class LegistarClient:
    """Synchronous HTTP client for Granicus Legistar Web API v1."""

    def __init__(self, timeout: float = 30.0, max_retries: int = 3) -> None:
        self.timeout = timeout
        self.max_retries = max_retries
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={
                "Accept": "application/json",
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            },
        )
        self._attachment_cache: dict[tuple[str, int], list[AttachmentInfo]] = {}
        self._cache_lock = threading.Lock()

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> LegistarClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _get_json(self, path: str, params: dict[str, str] | None = None) -> Any:
        url = f"{LEGISTAR_API_BASE}/{path.lstrip('/')}"
        last_exc: Exception | None = None
        for attempt in range(1, self.max_retries + 1):
            try:
                resp = self._client.get(url, params=params)
                if resp.status_code in (429, 500, 502, 503, 504) and attempt < self.max_retries:
                    backoff = 1.5 * attempt
                    logger.warning(
                        "Transient HTTP %s from %s; retrying in %.1fs (%d/%d)",
                        resp.status_code,
                        url,
                        backoff,
                        attempt,
                        self.max_retries,
                    )
                    time.sleep(backoff)
                    continue
                resp.raise_for_status()
                return resp.json()
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self.max_retries:
                    backoff = 1.5 * attempt
                    logger.warning("Network error on %s (%s); retrying in %.1fs", url, exc, backoff)
                    time.sleep(backoff)
                    continue
                raise
        if last_exc:
            raise last_exc
        raise RuntimeError(f"Failed to fetch {url}")

    def get_bodies(self, slug: str) -> list[dict[str, Any]]:
        """Fetch all bodies for a Legistar client slug."""
        data = self._get_json(f"{slug}/Bodies")
        return data if isinstance(data, list) else []

    def resolve_target_bodies(self, county: CountyConfig) -> dict[int, str]:
        """Return {BodyId: BodyName} for configured Planning/Supervisors/Public Works bodies."""
        all_bodies = self.get_bodies(county.legistar_slug)
        resolved: dict[int, str] = {}

        if county.body_ids:
            configured = set(county.body_ids)
            for body in all_bodies:
                bid = body.get("BodyId")
                if bid in configured:
                    resolved[int(bid)] = str(body.get("BodyName") or f"Body {bid}").strip()
            missing = configured - set(resolved.keys())
            if missing:
                logger.warning(
                    "%s (%s): configured body_ids not found in live /Bodies: %s",
                    county.name,
                    county.legistar_slug,
                    sorted(missing),
                )
            return resolved

        # Fallback: match active bodies by configured keywords
        keywords = [kw.lower() for kw in (county.body_keywords or DEFAULT_BODY_KEYWORDS)]
        for body in all_bodies:
            if body.get("BodyActiveFlag") != 1:
                continue
            bid = body.get("BodyId")
            bname = str(body.get("BodyName") or "").strip()
            if bid is not None and any(kw in bname.lower() for kw in keywords):
                resolved[int(bid)] = bname
        return resolved

    def get_events(
        self,
        slug: str,
        start_date: date,
        end_date: date,
        target_body_ids: set[int] | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch Legistar events within [start_date, end_date], optionally filtered by body IDs."""
        odata_filter = (
            f"EventDate ge datetime'{start_date.isoformat()}' "
            f"and EventDate le datetime'{end_date.isoformat()}'"
        )
        events = self._get_json(
            f"{slug}/Events",
            params={"$filter": odata_filter, "$orderby": "EventDate desc"},
        )
        if not isinstance(events, list):
            return []
        if target_body_ids is None:
            return events
        return [ev for ev in events if ev.get("EventBodyId") in target_body_ids]

    def get_event_items(self, slug: str, event_id: int) -> list[dict[str, Any]]:
        """Fetch all agenda items for a single Legistar event."""
        data = self._get_json(f"{slug}/Events/{event_id}/EventItems")
        return data if isinstance(data, list) else []

    def get_matter_attachments(self, slug: str, matter_id: int) -> list[AttachmentInfo]:
        """Fetch attachments for a Legistar matter (cached per client session)."""
        cache_key = (slug, matter_id)
        with self._cache_lock:
            if cache_key in self._attachment_cache:
                return self._attachment_cache[cache_key]

        try:
            data = self._get_json(f"{slug}/Matters/{matter_id}/Attachments")
        except httpx.HTTPStatusError as exc:
            logger.warning(
                "Could not fetch attachments for %s matter %s (HTTP %s)",
                slug,
                matter_id,
                exc.response.status_code,
            )
            with self._cache_lock:
                self._attachment_cache[cache_key] = []
            return []

        attachments: list[AttachmentInfo] = []
        if isinstance(data, list):
            for raw in data:
                att_id = raw.get("MatterAttachmentId")
                if att_id is None:
                    continue
                attachments.append(
                    AttachmentInfo(
                        attachment_id=int(att_id),
                        name=str(raw.get("MatterAttachmentName") or "").strip(),
                        filename=raw.get("MatterAttachmentFileName"),
                        hyperlink=raw.get("MatterAttachmentHyperlink"),
                        last_modified_utc=raw.get("MatterAttachmentLastModifiedUtc"),
                        is_supporting_document=bool(raw.get("MatterAttachmentIsSupportingDocument")),
                    )
                )

        with self._cache_lock:
            self._attachment_cache[cache_key] = attachments
        return attachments

    def fetch_county_items(
        self,
        county: CountyConfig,
        days: int = 14,
        upcoming_days: int = 7,
    ) -> list[AgendaItem]:
        """Ingest Events, EventItems, and Matter Attachments for one county."""
        today = date.today()
        start_date = today - timedelta(days=days)
        end_date = today + timedelta(days=upcoming_days)

        target_bodies = self.resolve_target_bodies(county)
        if not target_bodies:
            logger.warning("No target bodies resolved for %s (%s)", county.name, county.legistar_slug)
            return []

        logger.info(
            "%s (%s): resolved %d target bodies: %s",
            county.name,
            county.legistar_slug,
            len(target_bodies),
            ", ".join(f"{bid}={name}" for bid, name in sorted(target_bodies.items())),
        )

        events = self.get_events(
            county.legistar_slug,
            start_date=start_date,
            end_date=end_date,
            target_body_ids=set(target_bodies.keys()),
        )
        logger.info(
            "%s (%s): found %d matching events between %s and %s",
            county.name,
            county.legistar_slug,
            len(events),
            start_date.isoformat(),
            end_date.isoformat(),
        )

        agenda_items: list[AgendaItem] = []
        for ev in events:
            event_id = ev.get("EventId")
            body_id = ev.get("EventBodyId")
            if event_id is None or body_id is None:
                continue

            raw_date = str(ev.get("EventDate") or "")[:10]
            body_name = str(ev.get("EventBodyName") or target_bodies.get(int(body_id), "")).strip()
            event_location = ev.get("EventLocation")
            event_agenda_url = ev.get("EventAgendaFile") or ev.get("EventInSiteURL")

            raw_items = self.get_event_items(county.legistar_slug, int(event_id))
            logger.info(
                "  Event %s | %s | %s -> %d raw items",
                event_id,
                raw_date,
                body_name,
                len(raw_items),
            )

            # Prefetch unique matter attachments concurrently for this event
            candidate_matter_ids = sorted(
                {
                    int(item["EventItemMatterId"])
                    for item in raw_items
                    if item.get("EventItemMatterId") is not None
                    and str(item.get("EventItemTitle") or "").strip()
                    and (county.legistar_slug, int(item["EventItemMatterId"])) not in self._attachment_cache
                }
            )
            if candidate_matter_ids:
                with ThreadPoolExecutor(max_workers=6) as pool:
                    list(
                        pool.map(
                            lambda mid: self.get_matter_attachments(county.legistar_slug, mid),
                            candidate_matter_ids,
                        )
                    )

            in_consent_section = False
            for item in raw_items:
                title = str(item.get("EventItemTitle") or "").strip()
                matter_id = item.get("EventItemMatterId")
                if not title:
                    continue
                if matter_id is None:
                    upper_title = title.upper()
                    if "CONSENT" in upper_title:
                        in_consent_section = True
                    elif any(
                        marker in upper_title
                        for marker in (
                            "REGULAR",
                            "SCHEDULED",
                            "PUBLIC HEARING",
                            "CLOSED SESSION",
                            "ADJOURN",
                            "MATTERS SET",
                        )
                    ):
                        in_consent_section = False
                # Skip short procedural section dividers without an associated matter
                if matter_id is None and len(title) < 40:
                    continue

                attachments: list[AttachmentInfo] = []
                if matter_id is not None:
                    attachments = self.get_matter_attachments(county.legistar_slug, int(matter_id))

                is_consent = bool(item.get("EventItemConsent")) or in_consent_section

                agenda_items.append(
                    AgendaItem(
                        county_name=county.name,
                        county_slug=county.legistar_slug,
                        body_id=int(body_id),
                        body_name=body_name,
                        event_id=int(event_id),
                        event_date=raw_date,
                        event_location=str(event_location).strip() if event_location else None,
                        event_agenda_url=str(event_agenda_url).strip() if event_agenda_url else None,
                        event_item_id=int(item["EventItemId"]),
                        agenda_number=(
                            str(item["EventItemAgendaNumber"]).strip()
                            if item.get("EventItemAgendaNumber") is not None
                            else None
                        ),
                        title=title,
                        matter_id=int(matter_id) if matter_id is not None else None,
                        matter_file=item.get("EventItemMatterFile"),
                        matter_name=item.get("EventItemMatterName"),
                        matter_type=item.get("EventItemMatterType"),
                        matter_status=item.get("EventItemMatterStatus"),
                        agenda_note=item.get("EventItemAgendaNote"),
                        action_name=item.get("EventItemActionName"),
                        action_text=item.get("EventItemActionText"),
                        is_consent_calendar=is_consent,
                        last_modified_utc=item.get("EventItemLastModifiedUtc"),
                        attachments=attachments,
                    )
                )

        return agenda_items

    def extract_pdf_text(
        self,
        url: str,
        max_pages: int = 4,
        max_chars: int = 6000,
    ) -> str:
        """Download a PDF attachment and extract leading text with PyMuPDF."""
        try:
            resp = self._client.get(url, timeout=25.0)
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "").lower()
            raw_bytes = resp.content
            if not raw_bytes or len(raw_bytes) > MAX_PDF_BYTES:
                return ""
            if "pdf" not in content_type and not raw_bytes.startswith(b"%PDF"):
                return ""

            doc = pymupdf.open(stream=raw_bytes, filetype="pdf")
            try:
                chunks: list[str] = []
                total_len = 0
                for page_idx in range(min(len(doc), max_pages)):
                    page_text = doc[page_idx].get_text("text").strip()
                    if not page_text:
                        continue
                    remaining = max_chars - total_len
                    if remaining <= 0:
                        break
                    chunk = f"[Page {page_idx + 1}]\n{page_text}"[:remaining]
                    chunks.append(chunk)
                    total_len += len(chunk)
                return "\n\n".join(chunks).strip()
            finally:
                doc.close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("Skipping PDF text extraction for %s: %s", url, exc)
            return ""
