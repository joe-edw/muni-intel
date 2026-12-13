"""Static public SEO & interactive civic intelligence explorer (`docs/index.html`)."""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from src.db.store import SignalStore, StoredSignal, format_iso_week
from src.render.renderer import (
    MAJOR_CONTRACT_THRESHOLD_USD,
    redact_text_for_free_tier,
)

TEMPLATE_DIR = Path(__file__).resolve().parent
DEFAULT_UPGRADE_URL = "#subscribe"

SECTOR_LABELS = {
    "land_use": "Land Use, Zoning & CEQA",
    "public_works": "Public Works & Infrastructure",
    "major_contracts": "Major Contracts (≥ $2M)",
    "watchlist": "Procurement Watchlist",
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


def _build_archive_metrics(signals: list[StoredSignal], report_date_iso: str) -> dict[str, Any]:
    total_volume = sum(
        float(sig.contract_value_usd)
        for sig in signals
        if sig.contract_value_usd is not None
    )
    upcoming_count = sum(1 for s in signals if s.event_date >= report_date_iso)
    historical_count = len(signals) - upcoming_count
    consent_count = sum(1 for s in signals if s.is_consent_calendar)
    expiring_count = sum(1 for s in signals if s.contract_end_date)

    return {
        "total_contract_volume_usd": total_volume,
        "total_signals": len(signals),
        "upcoming_count": upcoming_count,
        "historical_count": historical_count,
        "consent_count": consent_count,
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


def _to_free_archive_models(
    signals: list[StoredSignal],
    report_date_iso: str,
) -> list[dict[str, Any]]:
    """Build strictly Free-tier redacted view models (zero APNs, private vendors, or PDF URLs)."""
    models: list[dict[str, Any]] = []
    for sig in signals:
        sector_key, sector_label = _classify_sector(sig)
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
        models.append(
            {
                "id": sig.id,
                "county_name": sig.county_name,
                "body_name": sig.body_name,
                "event_date": sig.event_date,
                "is_upcoming": sig.event_date >= report_date_iso,
                "category": sig.category,
                "sector_key": sector_key,
                "sector_label": sector_label,
                "signal_score": sig.signal_score,
                "contract_value_usd": sig.contract_value_usd,
                "value_display": (
                    _format_usd_compact(sig.contract_value_usd)
                    if sig.contract_value_usd is not None
                    else None
                ),
                "contract_end_date": sig.contract_end_date,
                "is_consent_calendar": sig.is_consent_calendar,
                "is_update": sig.is_update,
                "has_apns": bool(sig.apns),
                "entity_count": len(sig.key_entities),
                "attachment_count": len(sig.attachments),
                "free_headline": free_headline,
                "free_summary": free_summary,
            }
        )
    return models


def render_archive_html(
    signals: list[StoredSignal],
    upgrade_url: str | None = None,
    report_date: date | None = None,
) -> str:
    """Render the interactive Free-gated Civic Archive & Intelligence Explorer HTML page."""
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
    resolved_upgrade = (upgrade_url or os.getenv("UPGRADE_URL") or DEFAULT_UPGRADE_URL).strip()
    if not resolved_upgrade:
        resolved_upgrade = DEFAULT_UPGRADE_URL

    free_models = _to_free_archive_models(signals, report_date_iso=report_date_iso)
    counties = sorted({s.county_name for s in signals})
    categories = sorted({s.category for s in signals})
    sectors = [
        (key, label)
        for key, label in SECTOR_LABELS.items()
        if any(m["sector_key"] == key for m in free_models)
    ]
    metrics = _build_archive_metrics(signals, report_date_iso=report_date_iso)

    # Safe embedded JSON for the interactive slide-over drawer (contains ONLY redacted Free fields)
    signals_json_safe = json.dumps(free_models, ensure_ascii=True).replace("</", "<\\/")

    return template.render(
        report_date=report_date_iso,
        issue_id=format_iso_week(effective_date),
        upgrade_url=resolved_upgrade,
        signals=free_models,
        signals_json=signals_json_safe,
        counties=counties,
        categories=categories,
        sectors=sectors,
        metrics=metrics,
        generated_at_utc=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    )


def generate_public_archive(
    db_path: str | Path = "data/signals.db",
    output_path: str | Path = "docs/index.html",
    min_score: int = 7,
    upgrade_url: str | None = None,
    report_date: date | None = None,
) -> Path:
    """Read all high-priority signals (score >= 7, newest first) from SQLite and write docs/index.html."""
    with SignalStore(db_path) as store:
        signals = store.get_archive_signals(min_score=min_score)

    html = render_archive_html(
        signals=signals,
        upgrade_url=upgrade_url,
        report_date=report_date,
    )
    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(html, encoding="utf-8")
    return out_file
