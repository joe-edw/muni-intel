"""Free & Pro Markdown briefs, bespoke HTML email newsletters, and Pro CSV export."""

from __future__ import annotations

import csv
import os
import re
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from src.db.store import StoredSignal, format_iso_week

TEMPLATE_DIR = Path(__file__).resolve().parent

PRO_TIER_PLACEHOLDER = "[Pro Tier]"
DEFAULT_UPGRADE_URL = "#subscribe"
DEFAULT_ARCHIVE_URL = "https://joe-edw.github.io/muni-intel/"
MAJOR_CONTRACT_THRESHOLD_USD = 2_000_000.0


def _compact_email_html(html: str) -> str:
    """Remove redundant indentation whitespace so emails stay well under Gmail's 102KB clip limit."""
    lines = [line.strip() for line in html.splitlines() if line.strip()]
    return "\n".join(lines)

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


def _format_usd(value: float | None) -> str:
    if value is None:
        return "—"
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


def _is_public_agency_entity(entity: str) -> bool:
    lowered = entity.strip().lower()
    if not lowered:
        return True
    return any(marker in lowered for marker in PUBLIC_AGENCY_MARKERS)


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


def _signal_sort_key(sig: Any) -> tuple[int, float, str]:
    score = sig.signal_score if hasattr(sig, "signal_score") else sig["signal_score"]
    val = sig.contract_value_usd if hasattr(sig, "contract_value_usd") else sig.get("contract_value_usd")
    ev_date = sig.event_date if hasattr(sig, "event_date") else sig["event_date"]
    return (-int(score), -(float(val) if val is not None else -1.0), str(ev_date))


def bucket_signals(signals: list[Any]) -> dict[str, list[Any]]:
    """Organize brief signals into four mutually exclusive editorial buckets.

    1. land_use: Zoning / Land Use, Commercial Development, Environmental / CEQA
    2. public_works: Public Works / Infrastructure
    3. major_contracts: Contract / Procurement >= $1M or score >= 8
    4. watchlist: Remaining mid-tier procurement ($300K-$1M) and other notable items
    """
    buckets: dict[str, list[Any]] = {
        "land_use": [],
        "public_works": [],
        "major_contracts": [],
        "watchlist": [],
    }
    for sig in signals:
        cat = sig.category if hasattr(sig, "category") else sig["category"]
        score = sig.signal_score if hasattr(sig, "signal_score") else sig["signal_score"]
        val = sig.contract_value_usd if hasattr(sig, "contract_value_usd") else sig.get("contract_value_usd")

        if cat in ("Zoning / Land Use", "Commercial Development", "Environmental / CEQA"):
            buckets["land_use"].append(sig)
        elif cat == "Public Works / Infrastructure":
            buckets["public_works"].append(sig)
        elif cat == "Contract / Procurement" and (
            int(score) >= 8 or (val is not None and float(val) >= MAJOR_CONTRACT_THRESHOLD_USD)
        ):
            buckets["major_contracts"].append(sig)
        else:
            buckets["watchlist"].append(sig)

    for key in buckets:
        buckets[key].sort(key=_signal_sort_key)
    return buckets


def select_top_takeaways(signals: list[Any], limit: int = 3) -> list[Any]:
    """Pick the top 3 executive highlights across sectors for 'This Week at a Glance'."""
    if not signals:
        return []
    ranked = sorted(signals, key=_signal_sort_key)
    # Try to diversify across sectors when possible while keeping the #1 deal first
    chosen: list[Any] = []
    seen_ids: set[int] = set()
    seen_cats: set[str] = set()

    for sig in ranked:
        sig_id = sig.id if hasattr(sig, "id") else sig["id"]
        cat = sig.category if hasattr(sig, "category") else sig["category"]
        if cat not in seen_cats:
            chosen.append(sig)
            seen_ids.add(sig_id)
            seen_cats.add(cat)
            if len(chosen) >= limit:
                return chosen

    for sig in ranked:
        sig_id = sig.id if hasattr(sig, "id") else sig["id"]
        if sig_id not in seen_ids:
            chosen.append(sig)
            seen_ids.add(sig_id)
            if len(chosen) >= limit:
                break
    return chosen


def _make_jinja_env(*, autoescape: bool = False) -> Environment:
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATE_DIR)),
        autoescape=autoescape,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    env.filters["usd"] = _format_usd
    env.filters["usd_compact"] = _format_usd_compact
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
                "contract_value_usd": sig.contract_value_usd,
                "contract_end_date": sig.contract_end_date,
                "is_consent_calendar": sig.is_consent_calendar,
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
    env = _make_jinja_env(autoescape=False)
    template = env.get_template("brief_free.md.j2")

    effective_date = report_date or date.today()
    resolved_issue = issue_id or format_iso_week(effective_date)
    metrics = compute_brief_metrics(brief_signals, csv_signals)
    free_models = _build_free_view_models(brief_signals)
    buckets = bucket_signals(free_models)
    takeaways = select_top_takeaways(free_models, limit=3)

    return template.render(
        report_date=effective_date.isoformat(),
        issue_id=resolved_issue,
        window_start=window_start,
        window_end=window_end,
        days=days,
        counties=counties,
        metrics=metrics,
        brief_signals=free_models,
        buckets=buckets,
        takeaways=takeaways,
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
    env = _make_jinja_env(autoescape=False)
    template = env.get_template("brief_pro.md.j2")

    effective_date = report_date or date.today()
    resolved_issue = issue_id or format_iso_week(effective_date)
    metrics = compute_brief_metrics(brief_signals, csv_signals)
    buckets = bucket_signals(brief_signals)
    takeaways = select_top_takeaways(brief_signals, limit=3)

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
        buckets=buckets,
        takeaways=takeaways,
        generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )


def _compute_bucket_volumes(buckets: dict[str, list[Any]]) -> dict[str, float]:
    volumes: dict[str, float] = {}
    for key, items in buckets.items():
        total = 0.0
        for item in items:
            val = item.contract_value_usd if hasattr(item, "contract_value_usd") else item.get("contract_value_usd")
            if val is not None:
                total += float(val)
        volumes[key] = total
    return volumes


def render_free_email_html(
    brief_signals: list[StoredSignal],
    csv_signals: list[StoredSignal],
    counties: list[str],
    days: int,
    window_start: str,
    window_end: str,
    issue_id: str | None = None,
    report_date: date | None = None,
    upgrade_url: str | None = None,
    archive_url: str | None = None,
) -> str:
    """Render the slim Top-5 Executive Radar HTML email for Free subscribers."""
    env = _make_jinja_env(autoescape=True)
    template = env.get_template("email_free.html.j2")

    effective_date = report_date or date.today()
    resolved_issue = issue_id or format_iso_week(effective_date)
    resolved_upgrade = (upgrade_url or os.getenv("UPGRADE_URL") or DEFAULT_UPGRADE_URL).strip() or DEFAULT_UPGRADE_URL
    resolved_archive = (archive_url or os.getenv("ARCHIVE_URL") or DEFAULT_ARCHIVE_URL).strip() or DEFAULT_ARCHIVE_URL
    metrics = compute_brief_metrics(brief_signals, csv_signals)
    free_models = _build_free_view_models(brief_signals)
    buckets = bucket_signals(free_models)
    bucket_volumes = _compute_bucket_volumes(buckets)
    top_radar = select_top_takeaways(free_models, limit=5)

    return _compact_email_html(
        template.render(
            report_date=effective_date.isoformat(),
            issue_id=resolved_issue,
            window_start=window_start,
            window_end=window_end,
            days=days,
            counties=counties,
            metrics=metrics,
            brief_signals=free_models,
            buckets=buckets,
            bucket_volumes=bucket_volumes,
            top_radar=top_radar,
            upgrade_url=resolved_upgrade,
            archive_url=resolved_archive,
            generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        )
    )


def render_pro_email_html(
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
    archive_url: str | None = None,
) -> str:
    """Render the slim Top-5 Executive Radar HTML email for Pro subscribers (+ CSV attached)."""
    env = _make_jinja_env(autoescape=True)
    template = env.get_template("email_pro.html.j2")

    effective_date = report_date or date.today()
    resolved_issue = issue_id or format_iso_week(effective_date)
    resolved_archive = (archive_url or os.getenv("ARCHIVE_URL") or DEFAULT_ARCHIVE_URL).strip() or DEFAULT_ARCHIVE_URL
    metrics = compute_brief_metrics(brief_signals, csv_signals)
    buckets = bucket_signals(brief_signals)
    bucket_volumes = _compute_bucket_volumes(buckets)
    top_radar = select_top_takeaways(brief_signals, limit=5)
    consent_alerts = [
        s for s in brief_signals
        if s.is_consent_calendar and (s.contract_value_usd or 0) >= 500_000
    ][:3]

    return _compact_email_html(
        template.render(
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
            buckets=buckets,
            bucket_volumes=bucket_volumes,
            top_radar=top_radar,
            consent_alerts=consent_alerts,
            archive_url=resolved_archive,
            generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
        )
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


def write_free_email_html(
    html_content: str,
    output_dir: str | Path = "output",
    report_date: date | None = None,
) -> Path:
    """Write Free-tier HTML email to output/email_free_YYYY-MM-DD.html."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    effective_date = (report_date or date.today()).isoformat()
    out_path = out_dir / f"email_free_{effective_date}.html"
    out_path.write_text(html_content, encoding="utf-8")
    return out_path


def write_pro_email_html(
    html_content: str,
    output_dir: str | Path = "output",
    report_date: date | None = None,
) -> Path:
    """Write Pro-tier HTML email to output/email_pro_YYYY-MM-DD.html."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    effective_date = (report_date or date.today()).isoformat()
    out_path = out_dir / f"email_pro_{effective_date}.html"
    out_path.write_text(html_content, encoding="utf-8")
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
    "contract_end_date",
    "is_consent_calendar",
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
                    "contract_end_date": sig.contract_end_date or "",
                    "is_consent_calendar": "TRUE" if sig.is_consent_calendar else "FALSE",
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
