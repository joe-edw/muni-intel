"""Gemini-powered structured signal extraction for triaged municipal agenda items."""

from __future__ import annotations

import logging
import os
import random
import time
from collections.abc import Callable
from typing import Any, Literal

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from src.ingest.legistar import AgendaItem, AttachmentInfo, LegistarClient

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

SignalCategory = Literal[
    "Zoning / Land Use",
    "Commercial Development",
    "Contract / Procurement",
    "Public Works / Infrastructure",
    "Environmental / CEQA",
    "Other",
]


class MunicipalSignal(BaseModel):
    """Structured municipal intelligence signal extracted by Gemini."""

    category: SignalCategory = Field(
        description=(
            "Primary signal category: 'Zoning / Land Use', 'Commercial Development', "
            "'Contract / Procurement', 'Public Works / Infrastructure', "
            "'Environmental / CEQA', or 'Other'."
        )
    )
    signal_score: int = Field(
        ge=1,
        le=10,
        description=(
            "Commercial/development/contract significance score from 1 (routine/minor) "
            "to 10 (major commercial project, large public works contract, major rezoning/EIR)."
        ),
    )
    headline: str = Field(
        description="Concise, specific intelligence headline (max ~15 words) naming project/vendor/scope."
    )
    apns: list[str] = Field(
        default_factory=list,
        description="List of Assessor's Parcel Numbers (APNs) explicitly mentioned in the text, or empty list.",
    )
    zoning_change: str | None = Field(
        default=None,
        description="Zoning change, CUP, variance, subdivision, or land-use entitlement details if applicable; otherwise null.",
    )
    contract_value_usd: float | None = Field(
        default=None,
        description="Total dollar value in USD as a plain number (e.g. 2500000.0) if a contract/project value is stated; otherwise null.",
    )
    key_entities: list[str] = Field(
        default_factory=list,
        description="Key companies, developers, contractors, property owners, applicants, or agencies named.",
    )
    summary: str = Field(
        description="2-3 sentence executive summary of what is being proposed, approved, or contracted and why it matters."
    )
    hearing_or_bid_date: str | None = Field(
        default=None,
        description="Relevant hearing, meeting, or bid deadline date (prefer YYYY-MM-DD); otherwise null.",
    )
    contract_end_date: str | None = Field(
        default=None,
        description="Contract expiration or term end date (prefer YYYY-MM-DD) if stated in the agenda or report; otherwise null.",
    )
    source_quote: str = Field(
        description="Short verbatim quote (1-2 sentences) from the agenda item or attachment grounding the key signal."
    )


SYSTEM_INSTRUCTION = """You are a senior municipal intelligence analyst specializing in California county land use, commercial real estate development, public works infrastructure, and government contracting.

Given a county agenda item (and optional excerpt from its staff report / board report PDF), extract a single structured MunicipalSignal JSON object.

Scoring rubric for `signal_score` (1-10):
- 9-10: Major commercial/industrial/residential development, large rezoning/EIR, or public works/procurement contract >= $5M.
- 7-8: Notable CUP, subdivision, variance, CEQA MND/EIR, commercial permit, or contract/RFP between $500K and $5M.
- 4-6: Moderate land-use permit, smaller capital project, contract amendment < $500K, or routine CEQA exemption on a real project.
- 1-3: Routine administrative, ceremonial, minor grant/budget housekeeping, or non-commercial item that happened to contain a keyword or dollar figure.

Rules:
- Ground every field strictly in the provided text. Never fabricate APNs, dollar amounts, entities, or dates.
- Normalize `contract_value_usd` to a numeric USD figure (e.g., "$1.25 million" -> 1250000.0). If no dollar figure is stated, return null.
- Keep `source_quote` verbatim from the provided text.
"""


def is_transient_api_error(exc: Exception) -> bool:
    """Return True only for transient HTTP 429 (rate limit) and 503 (unavailable) errors."""
    status_code = getattr(exc, "code", None)
    if status_code is None:
        status_code = getattr(exc, "status_code", None)
    if status_code is not None:
        return int(status_code) in (429, 503)

    err_text = str(exc)
    return any(
        marker in err_text
        for marker in ("429 ", "503 ", "RESOURCE_EXHAUSTED", "'UNAVAILABLE'", '"UNAVAILABLE"', "503 UNAVAILABLE")
    )


def _rank_attachment_for_extraction(att: AttachmentInfo) -> tuple[int, int]:
    """Prioritize Board Reports / Staff Reports / Resolutions / Contracts over generic exhibits."""
    name = (att.name or "").lower()
    priority = 50
    if any(k in name for k in ("board report", "staff report", "board letter", "memo", "report")):
        priority = 10
    elif any(k in name for k in ("agreement", "contract", "rfp", "bid", "resolution", "ordinance")):
        priority = 20
    elif any(k in name for k in ("exhibit", "attachment", "plan", "map")):
        priority = 30
    return (priority, att.attachment_id)


def collect_attachment_excerpts(
    item: AgendaItem,
    legistar_client: LegistarClient,
    max_attachments: int = 1,
    max_pages: int = 6,
    max_chars_per_doc: int = 4500,
) -> str:
    """Download and extract concise text from top-priority PDF attachment(s)."""
    pdf_candidates = [
        att
        for att in item.attachments
        if att.hyperlink and (
            (att.filename and att.filename.lower().endswith(".pdf"))
            or att.hyperlink.lower().endswith(".pdf")
        )
    ]
    if not pdf_candidates:
        return ""

    pdf_candidates.sort(key=_rank_attachment_for_extraction)
    excerpts: list[str] = []
    for att in pdf_candidates[:max_attachments]:
        assert att.hyperlink is not None
        text = legistar_client.extract_pdf_text(
            att.hyperlink,
            max_pages=max_pages,
            max_chars=max_chars_per_doc,
        )
        if text:
            excerpts.append(f"--- Attachment: {att.name or att.filename} ---\n{text}")
    return "\n\n".join(excerpts)


def build_analysis_prompt(
    item: AgendaItem,
    matched_keywords: list[str],
    attachment_excerpt: str = "",
) -> str:
    """Assemble the user prompt sent to Gemini for structured extraction."""
    attachment_names = ", ".join(att.name for att in item.attachments if att.name) or "None"
    parts = [
        f"County: {item.county_name}",
        f"Body: {item.body_name}",
        f"Meeting / Event Date: {item.event_date}",
        f"Matter File: {item.matter_file or 'N/A'}",
        f"Matter Type: {item.matter_type or 'N/A'}",
        f"Matter Status: {item.matter_status or 'N/A'}",
        f"Consent Calendar: {'Yes' if item.is_consent_calendar else 'No'}",
        f"Matched Triage Keywords: {', '.join(matched_keywords)}",
        f"Attachment Titles: {attachment_names}",
        "",
        "Agenda Item Title / Description:",
        item.title,
    ]
    if item.matter_name and item.matter_name.strip() != item.title.strip():
        parts.extend(["", f"Matter Name: {item.matter_name}"])
    if item.agenda_note:
        parts.extend(["", f"Agenda Note: {item.agenda_note}"])
    if item.action_text:
        parts.extend(["", f"Action Text: {item.action_text}"])
    if attachment_excerpt:
        parts.extend(["", "Extracted Attachment Excerpt(s):", attachment_excerpt])
    return "\n".join(parts)


class SignalAnalyzer:
    """Gemini structured output extractor using google-genai with 429/503 exponential backoff."""

    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        max_retries: int = 3,
        base_backoff_seconds: float = 2.0,
        jitter_max_seconds: float = 1.0,
        sleep_fn: Callable[[float], None] = time.sleep,
        jitter_fn: Callable[[float, float], float] = random.uniform,
        client: Any | None = None,
    ) -> None:
        self.model = model or os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL
        self.max_retries = max_retries
        self.base_backoff_seconds = base_backoff_seconds
        self.jitter_max_seconds = jitter_max_seconds
        self._sleep = sleep_fn
        self._jitter = jitter_fn

        if client is not None:
            self._client = client
        else:
            resolved_key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
            if not resolved_key:
                raise ValueError(
                    "Missing GEMINI_API_KEY (or GOOGLE_API_KEY). "
                    "Set it in your environment or .env file before running Gemini extraction."
                )
            self._client = genai.Client(api_key=resolved_key)

    def _compute_backoff(self, retry_index: int) -> float:
        """Compute exponential backoff delay: 2s, 4s, 8s (+ jitter) for retry_index 0, 1, 2."""
        delay = self.base_backoff_seconds * (2 ** retry_index)
        jitter = self._jitter(0.0, self.jitter_max_seconds) if self.jitter_max_seconds > 0 else 0.0
        return delay + jitter

    def analyze(
        self,
        item: AgendaItem,
        matched_keywords: list[str],
        attachment_excerpt: str = "",
    ) -> MunicipalSignal:
        """Extract a validated MunicipalSignal via Gemini structured JSON output.

        Retries transient HTTP 429 and 503 errors with exponential backoff (2s, 4s, 8s + jitter).
        """
        prompt = build_analysis_prompt(
            item=item,
            matched_keywords=matched_keywords,
            attachment_excerpt=attachment_excerpt,
        )

        total_attempts = self.max_retries + 1
        last_exc: Exception | None = None

        for attempt in range(total_attempts):
            try:
                response = self._client.models.generate_content(
                    model=self.model,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=SYSTEM_INSTRUCTION,
                        temperature=0.1,
                        response_mime_type="application/json",
                        response_schema=MunicipalSignal,
                    ),
                )
                if response.parsed is not None:
                    if isinstance(response.parsed, MunicipalSignal):
                        return response.parsed
                    return MunicipalSignal.model_validate(response.parsed)
                if response.text:
                    return MunicipalSignal.model_validate_json(response.text)
                raise ValueError("Gemini returned an empty response body.")
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if not is_transient_api_error(exc):
                    logger.error(
                        "Non-retryable Gemini error for %s item %s (file=%s): %s",
                        item.county_slug,
                        item.event_item_id,
                        item.matter_file or "N/A",
                        exc,
                    )
                    raise

                if attempt < self.max_retries:
                    wait_seconds = self._compute_backoff(attempt)
                    logger.warning(
                        "Transient 429/503 from Gemini for %s item %s (%s); retry %d/%d in %.2fs",
                        item.county_slug,
                        item.event_item_id,
                        exc,
                        attempt + 1,
                        self.max_retries,
                        wait_seconds,
                    )
                    self._sleep(wait_seconds)
                    continue

                logger.error(
                    "Exhausted %d transient retries for %s item %s (file=%s): %s",
                    self.max_retries,
                    item.county_slug,
                    item.event_item_id,
                    item.matter_file or "N/A",
                    exc,
                )
                raise

        if last_exc:
            raise last_exc
        raise RuntimeError("Gemini extraction failed unexpectedly.")
