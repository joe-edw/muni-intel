"""Free & Pro Markdown brief rendering and Pro CSV export."""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from src.db.store import StoredSignal, format_iso_week

TEMPLATE_DIR = Path(__file__).resolve().parent

PRO_TIER_PLACEHOLDER = "[Pro Tier]"

# Regex matching standard California APN formats (e.g., 133-172-012 or 133-172-012-000)
APN_PATTERN = re.compile(r"\b\d{3}-\d{3}-\d{3}(?:-\d{3})?\b")
URL_PATTERN = re.compile(r"https?://\S+", re.IGNORECASE)

# Legal suffixes stripped to catch short-form vendor mentions in headlines/summaries.
ENTITY_SUFFIX_RE = re.compile(
    r"(?:,?\s+(?:inc\.?|incorporated|llc\.?|l\.l\.c\.?|llp\.?|l\.l\.p\.?|pc\.?|p\.c\.?"
    r"|corp\.?|corporation|company|co\.?|ltd\.?|limited|lp\.?|l\.p\.?|dba\b.*|trs\.?|tr\.?))+$",
    re.IGNORECASE,
)

# Public agency / jurisdiction terms that should NOT be redacted in the Free tier
# (we redact private vendors, developers, contractors, and property owners).
PUBLIC_AGENCY_MARKERS = (
    "county",
    "board of supervisors",
    "planning commission",
    "zoning administrator",
    "city of ",
    "state of california",
    "caltrans",
    "sheriff",
    "district attorney",
    "department of ",
    "public works",
    "housing authority",
    "water resources agency",
    "natividad medical center",
    "health services",
    "california coastal commission",
)


def _format_usd(value: float | None) -> str:
    if value is None:
        return "—"
    if value >= 1_000_000:
        return f"${value:,.0f} (${value / 1_000_000:.2f}M)"
    return f"${value:,.0f}"


def _is_public_agency_entity(entity: str) -> bool:
    lowered = entity.strip().lower()
    if not lowered:
        return True
    return any(marker in lowered for marker in PUBLIC_AGENCY_MARKERS)


GENERIC_LEADING_WORDS = frozenset(
    {
        "the",
        "county",
        "city",
        "state",
        "san",
        "santa",
        "monterey",
        "california",
        "central",
        "north",
        "south",
        "east",
        "west",
        "national",
        "american",
        "united",
        "first",
        "new",
        "public",
        "community",
        "regional",
        "bay",
        "coast",
        "coastal",
        "valley",
        "housing",
        "health",
        "medical",
        "services",
        "department",
        "office",
        "board",
    }
)


def _entity_redaction_variants(entity: str) -> set[str]:
    """Generate full and short-form name variants for a private vendor/developer entity."""
    clean = entity.strip()
    if not clean or _is_public_agency_entity(clean):
        return set()

    variants: set[str] = {clean}
    no_tm = clean.replace("®", "").replace("™", "").strip()
    if no_tm:
        variants.add(no_tm)

    base = ENTITY_SUFFIX_RE.sub("", no_tm).strip(" ,.-")
    if len(base) >= 3 and not _is_public_agency_entity(base):
        variants.add(base)

    # Catch short-form brand names used in headlines (e.g., "Pick-N-Pull" from
    # "Pick-N-Pull San Jose Auto Dismantlers" or "Granite Rock" from "Granite Rock Company")
    tokens = base.split()
    if tokens:
        first = tokens[0].strip(",.")
        if ("-" in first or "+" in first) and len(first) >= 4 and first.lower() not in GENERIC_LEADING_WORDS:
            variants.add(first)
        if len(tokens) >= 3 and first.lower() not in GENERIC_LEADING_WORDS:
            two_word = " ".join(tokens[:2]).strip(",.")
            if len(two_word) >= 6 and not _is_public_agency_entity(two_word):
                variants.add(two_word)

    return variants


def redact_text_for_free_tier(
    text: str,
    apns: list[str],
    key_entities: list[str],
) -> str:
    """Redact APNs, exact private vendor/developer names, and URLs with `[Pro Tier]`."""
    redacted = text

    # 1. Redact direct URLs
    redacted = URL_PATTERN.sub(PRO_TIER_PLACEHOLDER, redacted)

    # 2. Redact explicit APNs and regex-matched APN strings
    for apn in sorted({a.strip() for a in apns if a and a.strip()}, key=len, reverse=True):
        redacted = re.sub(re.escape(apn), PRO_TIER_PLACEHOLDER, redacted, flags=re.IGNORECASE)
    redacted = APN_PATTERN.sub(PRO_TIER_PLACEHOLDER, redacted)

    # 3. Redact private vendor/developer/contractor/owner entity names (full + short-form variants)
    candidates: set[str] = set()
    for ent in key_entities:
        candidates.update(_entity_redaction_variants(ent))

    for candidate in sorted(candidates, key=len, reverse=True):
        pattern = re.compile(rf"(?<!\w){re.escape(candidate)}(?!\w)", re.IGNORECASE)
        redacted = pattern.sub(PRO_TIER_PLACEHOLDER, redacted)

    # Collapse repeated adjacent placeholders cleanly
    redacted = re.sub(
        r"(?:\[Pro Tier\](?:\s*,\s*|\s+and\s+|\s+)){2,}",
        f"{PRO_TIER_PLACEHOLDER} ",
        redacted,
    )
    redacted = re.sub(r"\[Pro Tier\]\s*\[Pro Tier\]", PRO_TIER_PLACEHOLDER, redacted)
    return redacted.strip()


def compute_brief_metrics(
    brief_signals: list[StoredSignal],
    csv_signals: list[StoredSignal],
) -> dict[str, Any]:
    """Compute top-line weekly metrics shared by Free and Pro briefs."""
    total_volume = sum(
        float(sig.contract_value_usd)
        for sig in brief_signals
        if sig.contract_value_usd is not None
    )
    return {
        "total_contract_volume_usd": total_volume,
        "high_priority_count": sum(1 for s in brief_signals if s.signal_score >= 7),
        "zoning_and_ceqa_count": sum(
            1 for s in brief_signals if s.category in ("Zoning / Land Use", "Environmental / CEQA")
        ),
        "public_works_count": sum(
            1 for s in brief_signals if s.category == "Public Works / Infrastructure"
        ),
        "commercial_dev_count": sum(
            1 for s in brief_signals if s.category == "Commercial Development"
        ),
        "contract_count": sum(
            1 for s in brief_signals if s.category == "Contract / Procurement"
        ),
        "update_count": sum(1 for s in brief_signals if s.is_update),
        "csv_row_count": len(csv_signals),
    }


def _make_jinja_env() -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=False,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["usd"] = _format_usd
    return env


def _build_free_view_models(signals: list[StoredSignal]) -> list[dict[str, Any]]:
    view_models: list[dict[str, Any]] = []
    for sig in signals:
        free_headline = redact_text_for_free_tier(
            sig.display_headline,
            apns=sig.apns,
            key_entities=sig.key_entities,
        )
        free_summary = redact_text_for_free_tier(
            sig.summary,
            apns=sig.apns,
            key_entities=sig.key_entities,
        )
        view_models.append(
            {
                "id": sig.id,
                "county_name": sig.county_name,
                "event_date": sig.event_date,
                "category": sig.category,
                "signal_score": sig.signal_score,
                "is_update": sig.is_update,
                "free_headline": free_headline,
                "free_summary": free_summary,
            }
        )
    return view_models


def render_free_brief(
    brief_signals: list[StoredSignal],
    csv_signals: list[StoredSignal],
    counties: list[str],
    days: int,
    window_start: str,
    window_end: str,
    issue_id: str | None = None,
    report_date: date | None = None,
) -> str:
    """Render the redacted Free-tier Markdown brief (`brief_free_YYYY-MM-DD.md`)."""
    env = _make_jinja_env()
    template = env.get_template("brief_free.md.j2")

    effective_date = report_date or date.today()
    resolved_issue = issue_id or format_iso_week(effective_date)
    metrics = compute_brief_metrics(brief_signals, csv_signals)
    free_models = _build_free_view_models(brief_signals)

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for model in free_models:
        grouped[model["county_name"]].append(model)

    return template.render(
        report_date=effective_date.isoformat(),
        issue_id=resolved_issue,
        window_start=window_start,
        window_end=window_end,
        days=days,
        counties=counties,
        metrics=metrics,
        brief_signals=free_models,
        signals_by_county=dict(grouped),
        generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )


def render_pro_brief(
    brief_signals: list[StoredSignal],
    csv_signals: list[StoredSignal],
    counties: list[str],
    days: int,
    window_start: str,
    window_end: str,
    stats: dict[str, Any],
    dry_run: bool = True,
    issue_id: str | None = None,
    report_date: date | None = None,
) -> str:
    """Render the full unlocked Pro-tier Markdown brief (`brief_pro_YYYY-MM-DD.md`)."""
    env = _make_jinja_env()
    template = env.get_template("brief_pro.md.j2")

    effective_date = report_date or date.today()
    resolved_issue = issue_id or format_iso_week(effective_date)
    metrics = compute_brief_metrics(brief_signals, csv_signals)

    grouped: dict[str, list[StoredSignal]] = defaultdict(list)
    for sig in brief_signals:
        grouped[sig.county_name].append(sig)

    return template.render(
        report_date=effective_date.isoformat(),
        issue_id=resolved_issue,
        window_start=window_start,
        window_end=window_end,
        days=days,
        counties=counties,
        stats=stats,
        metrics=metrics,
        dry_run=dry_run,
        brief_signals=brief_signals,
        signals_by_county=dict(grouped),
        generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )


def write_free_brief(
    markdown_content: str,
    output_dir: str | Path = "output",
    report_date: date | None = None,
) -> Path:
    """Write Free-tier brief to output/brief_free_YYYY-MM-DD.md."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    effective_date = (report_date or date.today()).isoformat()
    out_path = out_dir / f"brief_free_{effective_date}.md"
    out_path.write_text(markdown_content, encoding="utf-8")
    return out_path


def write_pro_brief(
    markdown_content: str,
    output_dir: str | Path = "output",
    report_date: date | None = None,
) -> Path:
    """Write Pro-tier brief to output/brief_pro_YYYY-MM-DD.md."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    effective_date = (report_date or date.today()).isoformat()
    out_path = out_dir / f"brief_pro_{effective_date}.md"
    out_path.write_text(markdown_content, encoding="utf-8")
    return out_path


CSV_COLUMNS = [
    "id",
    "county_name",
    "body_name",
    "event_date",
    "matter_file",
    "matter_id",
    "is_update",
    "category",
    "signal_score",
    "headline",
    "contract_value_usd",
    "apns",
    "zoning_change",
    "key_entities",
    "hearing_or_bid_date",
    "summary",
    "source_quote",
    "source_url",
    "matched_keywords",
    "published_in_issue",
]


def write_pro_csv(
    signals: list[StoredSignal],
    output_dir: str | Path = "output",
    report_date: date | None = None,
) -> Path:
    """Export all Pro CSV signals (signal_score >= 5) to output/signals_pro_YYYY-MM-DD.csv."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    effective_date = (report_date or date.today()).isoformat()
    out_path = out_dir / f"signals_pro_{effective_date}.csv"

    with out_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_COLUMNS)
        writer.writeheader()
        for sig in signals:
            writer.writerow(
                {
                    "id": sig.id,
                    "county_name": sig.county_name,
                    "body_name": sig.body_name,
                    "event_date": sig.event_date,
                    "matter_file": sig.matter_file or "",
                    "matter_id": sig.matter_id if sig.matter_id is not None else "",
                    "is_update": "TRUE" if sig.is_update else "FALSE",
                    "category": sig.category,
                    "signal_score": sig.signal_score,
                    "headline": sig.display_headline,
                    "contract_value_usd": (
                        f"{sig.contract_value_usd:.2f}"
                        if sig.contract_value_usd is not None
                        else ""
                    ),
                    "apns": "; ".join(sig.apns),
                    "zoning_change": sig.zoning_change or "",
                    "key_entities": "; ".join(sig.key_entities),
                    "hearing_or_bid_date": sig.hearing_or_bid_date or "",
                    "summary": sig.summary,
                    "source_quote": sig.source_quote,
                    "source_url": sig.source_url or "",
                    "matched_keywords": "; ".join(sig.matched_keywords),
                    "published_in_issue": sig.published_in_issue or "",
                }
            )
    return out_path


# Backward-compatible wrapper
def render_brief(
    signals: list[StoredSignal],
    counties: list[str],
    days: int,
    window_start: str,
    window_end: str,
    stats: dict[str, Any],
    dry_run: bool = True,
    report_date: date | None = None,
) -> str:
    """Backward-compatible wrapper rendering the Pro brief."""
    return render_pro_brief(
        brief_signals=signals,
        csv_signals=signals,
        counties=counties,
        days=days,
        window_start=window_start,
        window_end=window_end,
        stats=stats,
        dry_run=dry_run,
        report_date=report_date,
    )
