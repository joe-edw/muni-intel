"""Deterministic content hashing, high-signal keyword triage, and noise pruning."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass

from src.ingest.legistar import AgendaItem

ROUTINE_CONTRACT_MIN_USD = 250_000.0

# Statutory citations like "Paragraph (4) of subdivision (d) of Government Code Section 54956.9"
# should never trigger land-use "subdivision" triage.
LEGAL_SUBDIVISION_RE = re.compile(
    r"\bsubdivision\s*\([a-z0-9]+\)\s+of\s+(?:gov(?:ernment|\.?)\s+code|section)\b",
    re.IGNORECASE,
)

# Ordered (label, compiled_regex) pairs covering the required high-signal keywords.
HIGH_SIGNAL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("rezone", re.compile(r"\brezon(?:e|ed|ing)\b", re.IGNORECASE)),
    ("APN", re.compile(r"\bapns?\b|\bassessor(?:'s|s)?\s+parcel\s+(?:number|no\.?)\b", re.IGNORECASE)),
    ("CUP", re.compile(r"\bcup\b|\bconditional\s+use\s+permit\b|\buse\s+permit\b", re.IGNORECASE)),
    ("subdivision", re.compile(r"\bsubdivi(?:sion|sions|de|ding)\b|\bvesting\s+tentative\s+map\b", re.IGNORECASE)),
    ("variance", re.compile(r"\bvariances?\b", re.IGNORECASE)),
    ("RFP", re.compile(r"\brfp\b|\brequest\s+for\s+proposals?\b|\brfq\b|\bifb\b", re.IGNORECASE)),
    (
        "award contract",
        re.compile(
            r"\baward(?:ing|ed)?\s+(?:a\s+|the\s+)?(?:construction\s+|public\s+works\s+|professional\s+services\s+)?contracts?\b"
            r"|\bcontract\s+award\b|\bbid\s+award\b",
            re.IGNORECASE,
        ),
    ),
    ("CEQA", re.compile(r"\bceqa\b|\bmitigated\s+negative\s+declaration\b|\bnegative\s+declaration\b", re.IGNORECASE)),
    ("EIR", re.compile(r"\beir\b|\benvironmental\s+impact\s+report\b", re.IGNORECASE)),
    ("$", re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?")),
]

# High-signal triggers that override the < $250,000 routine contract renewal/amendment drop rule.
HIGH_SIGNAL_OVERRIDE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("RFP", re.compile(r"\brfp\b|\brequest\s+for\s+proposals?\b", re.IGNORECASE)),
    ("RFQ", re.compile(r"\brfq\b|\brequest\s+for\s+qualifications?\b|\bifb\b", re.IGNORECASE)),
    ("construction", re.compile(r"\bconstruction\b", re.IGNORECASE)),
    (
        "bid award",
        re.compile(
            r"\bbid\s+award\b|\baward(?:ing|ed)?\s+(?:a\s+|the\s+)?(?:construction\s+|public\s+works\s+)?(?:bid|contract)\b",
            re.IGNORECASE,
        ),
    ),
    ("rezone", re.compile(r"\brezon(?:e|ed|ing)\b", re.IGNORECASE)),
    ("CEQA", re.compile(r"\bceqa\b|\beir\b|\benvironmental\s+impact\s+report\b|\bmitigated\s+negative\s+declaration\b", re.IGNORECASE)),
]

# Hard boilerplate / consent-calendar admin exclusions derived from historical low-score audit.
NEGATIVE_EXCLUSION_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "closed_session_litigation",
        re.compile(
            r"\bconference\s+with\s+legal\s+counsel\b|\bclosed\s+session\b"
            r"|\banticipated\s+litigation\b|\bexisting\s+litigation\b",
            re.IGNORECASE,
        ),
    ),
    (
        "discretionary_or_measure_k_grant",
        re.compile(
            r"\bdistrict-discretionary\b|\bone-time\s+grant\s+of\b.*\bmeasure\s+k\b"
            r"|\bboard\s+of\s+supervisors\s*\(district\s+\d+\)\s+discretionary\s+funds\b"
            r"|\bdiscretionary\s+funds\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "budget_appropriation_housekeeping",
        re.compile(
            r"\bauditor-controller\s+to\s+amend\b.*\badopted\s+budget\b"
            r"|\bincreasing\s+appropriations\s+and\s+revenues\b",
            re.IGNORECASE | re.DOTALL,
        ),
    ),
    (
        "donation_acceptance",
        re.compile(
            r"\baccept\s+donations?\s+amounting\s+to\b|\baccepting\s+(?:a\s+)?donations?\b",
            re.IGNORECASE,
        ),
    ),
    (
        "ceremonial_resolution",
        re.compile(
            r"\bceremonial\s+resolution\b|\bpresentation\s+of\s+service\s+awards\b"
            r"|\bresolution\s+(?:honoring|recognizing|commending)\b",
            re.IGNORECASE,
        ),
    ),
]

# Routine service renewals / amendments / consent-calendar admin contract phrases.
ROUTINE_CONTRACT_PATTERNS: re.Pattern[str] = re.compile(
    r"\bamendment\b|\brenew(?:al|ing|ed)?\b|\bextend(?:ing|ed)?\b|\bextension\b"
    r"|\bstandard\s+agreement\b|\bnon-standard\s+agreement\b|\bservice\s+agreement\b"
    r"|\bgrant\s+award\b|\buasi\s+grant\b|\bgrant\s+funds\b"
    r"|\btranslation\b|\binterpreting\b|\bshredding\b|\btoxicology\b"
    r"|\bmessaging\s+agreement\b|\bdatabase\s+support\b|\bon-site\s+support\b"
    r"|\bsoftware\s+services\b|\bpatrol\s+vessel\b|\bhedis\b",
    re.IGNORECASE,
)

# Dollar parser supporting "$61,976.74", "$1.5 million", "$24M", "$300k", etc.
DOLLAR_AMOUNT_RE = re.compile(
    r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(?:\.(\d+))?(?:\s*(million|billion|thousand|m|b|k)\b)?",
    re.IGNORECASE,
)

# Core land-use keywords that should not be pruned by the routine contract dollar cap.
LAND_USE_KEYWORDS = frozenset({"rezone", "APN", "CUP", "subdivision", "variance", "CEQA", "EIR"})


@dataclass(frozen=True)
class TriageResult:
    """Output of deterministic triage and noise pruning on an AgendaItem."""

    content_hash: str
    passed: bool
    matched_keywords: list[str]
    exclusion_reason: str | None = None
    max_dollar_value: float | None = None


def _normalize_whitespace(value: str | None) -> str:
    if not value:
        return ""
    return re.sub(r"\s+", " ", value).strip()


def extract_max_dollar_amount(text: str) -> float | None:
    """Extract the largest USD dollar figure mentioned in text, or None if absent."""
    max_val: float | None = None
    for match in DOLLAR_AMOUNT_RE.finditer(text):
        whole = match.group(1).replace(",", "")
        frac = match.group(2)
        suffix = (match.group(3) or "").lower()
        try:
            value = float(f"{whole}.{frac}" if frac else whole)
        except ValueError:
            continue

        if suffix in ("b", "billion"):
            value *= 1_000_000_000.0
        elif suffix in ("m", "million"):
            value *= 1_000_000.0
        elif suffix in ("k", "thousand"):
            value *= 1_000.0

        if max_val is None or value > max_val:
            max_val = value
    return max_val


def compute_content_hash(item: AgendaItem) -> str:
    """Compute a deterministic SHA-256 hash representing the substantive item content.

    Changes to the item title, matter metadata, notes, action text, or attachment set
    produce a new hash so the store can flag `[UPDATE]` when the same `matter_id`
    reappears with modified content.
    """
    attachment_fingerprint = sorted(
        (
            att.attachment_id,
            _normalize_whitespace(att.name),
            _normalize_whitespace(att.hyperlink),
            _normalize_whitespace(att.last_modified_utc),
        )
        for att in item.attachments
    )
    canonical_payload = {
        "county_slug": item.county_slug,
        "body_id": item.body_id,
        "matter_id": item.matter_id,
        "matter_file": _normalize_whitespace(item.matter_file),
        "title": _normalize_whitespace(item.title),
        "matter_name": _normalize_whitespace(item.matter_name),
        "matter_type": _normalize_whitespace(item.matter_type),
        "matter_status": _normalize_whitespace(item.matter_status),
        "agenda_note": _normalize_whitespace(item.agenda_note),
        "action_name": _normalize_whitespace(item.action_name),
        "action_text": _normalize_whitespace(item.action_text),
        "attachments": attachment_fingerprint,
    }
    encoded = json.dumps(canonical_payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_searchable_text(item: AgendaItem) -> str:
    """Combine item fields and attachment names into a single triage text buffer."""
    parts = [
        item.title,
        item.matter_name or "",
        item.matter_type or "",
        item.agenda_note or "",
        item.action_text or "",
        " ".join(att.name for att in item.attachments if att.name),
    ]
    return "\n".join(part for part in parts if part)


def _has_high_signal_override(text: str) -> bool:
    return any(pattern.search(text) for _, pattern in HIGH_SIGNAL_OVERRIDE_PATTERNS)


def evaluate_triage_text(searchable: str) -> tuple[bool, list[str], str | None, float | None]:
    """Evaluate searchable agenda text against keyword triggers and noise-pruning rules.

    Returns (passed, matched_keywords, exclusion_reason, max_dollar_value).
    """
    sanitized_for_subdivision = LEGAL_SUBDIVISION_RE.sub("", searchable)

    matched: list[str] = []
    for label, pattern in HIGH_SIGNAL_PATTERNS:
        target = sanitized_for_subdivision if label == "subdivision" else searchable
        if pattern.search(target):
            matched.append(label)

    max_dollars = extract_max_dollar_amount(searchable)

    if not matched:
        return (False, [], None, max_dollars)

    # 1. Hard negative exclusion patterns (closed session, Measure K/discretionary grants,
    #    budget appropriations housekeeping < $1M, donations, ceremonial resolutions).
    for excl_name, excl_pattern in NEGATIVE_EXCLUSION_PATTERNS:
        if excl_pattern.search(searchable):
            if excl_name == "budget_appropriation_housekeeping" and (
                max_dollars is not None and max_dollars >= 1_000_000.0
            ):
                continue
            # Allow genuine procurement/land-use items (rezone, CEQA, RFP, RFQ, bid award)
            # to survive budget/grant phrasing, except closed session & discretionary grants.
            if excl_name not in ("closed_session_litigation", "discretionary_or_measure_k_grant"):
                if any(
                    pat.search(searchable)
                    for name, pat in HIGH_SIGNAL_OVERRIDE_PATTERNS
                    if name != "construction"
                ):
                    continue
            return (False, matched, excl_name, max_dollars)

    # 2. Drop routine contract renewals / amendments / minor service agreements < $250,000
    #    unless they carry a high-signal override (RFP, RFQ, construction, bid award, rezone, CEQA)
    #    or land-use keywords.
    has_override = _has_high_signal_override(searchable)
    has_land_use = bool(LAND_USE_KEYWORDS.intersection(matched))
    if not has_override and not has_land_use:
        if max_dollars is not None and max_dollars < ROUTINE_CONTRACT_MIN_USD:
            if ROUTINE_CONTRACT_PATTERNS.search(searchable) or matched == ["$"]:
                return (False, matched, "routine_contract_under_250k", max_dollars)

    return (True, matched, None, max_dollars)


def triage_item(item: AgendaItem) -> TriageResult:
    """Hash an agenda item and test it against high-signal keywords and noise filters."""
    content_hash = compute_content_hash(item)
    searchable = build_searchable_text(item)
    passed, matched, exclusion_reason, max_dollars = evaluate_triage_text(searchable)

    return TriageResult(
        content_hash=content_hash,
        passed=passed,
        matched_keywords=matched,
        exclusion_reason=exclusion_reason,
        max_dollar_value=max_dollars,
    )
