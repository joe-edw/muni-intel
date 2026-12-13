"""Static public SEO archive generator (`docs/index.html`) from SQLite."""

from __future__ import annotations

import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from jinja2 import Environment, FileSystemLoader

from src.db.store import SignalStore, StoredSignal, format_iso_week
from src.render.renderer import redact_text_for_free_tier

TEMPLATE_DIR = Path(__file__).resolve().parent
DEFAULT_UPGRADE_URL = "#subscribe"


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


def _build_archive_metrics(signals: list[StoredSignal]) -> dict[str, Any]:
    total_volume = sum(
        float(sig.contract_value_usd)
        for sig in signals
        if sig.contract_value_usd is not None
    )
    return {
        "total_contract_volume_usd": total_volume,
        "total_signals": len(signals),
        "zoning_and_ceqa_count": sum(
            1 for s in signals if s.category in ("Zoning / Land Use", "Environmental / CEQA")
        ),
        "public_works_count": sum(
            1 for s in signals if s.category == "Public Works / Infrastructure"
        ),
        "commercial_dev_count": sum(
            1 for s in signals if s.category == "Commercial Development"
        ),
        "contract_count": sum(
            1 for s in signals if s.category == "Contract / Procurement"
        ),
    }


def _to_free_archive_models(signals: list[StoredSignal]) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    for sig in signals:
        models.append(
            {
                "id": sig.id,
                "county_name": sig.county_name,
                "event_date": sig.event_date,
                "category": sig.category,
                "signal_score": sig.signal_score,
                "is_update": sig.is_update,
                "free_headline": redact_text_for_free_tier(
                    sig.display_headline,
                    apns=sig.apns,
                    key_entities=sig.key_entities,
                ),
                "free_summary": redact_text_for_free_tier(
                    sig.summary,
                    apns=sig.apns,
                    key_entities=sig.key_entities,
                ),
            }
        )
    return models


def render_archive_html(
    signals: list[StoredSignal],
    upgrade_url: str | None = None,
    report_date: date | None = None,
) -> str:
    """Render the Free-gated static SEO archive HTML page."""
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
    resolved_upgrade = (upgrade_url or os.getenv("UPGRADE_URL") or DEFAULT_UPGRADE_URL).strip()
    if not resolved_upgrade:
        resolved_upgrade = DEFAULT_UPGRADE_URL

    free_models = _to_free_archive_models(signals)
    counties = sorted({s.county_name for s in signals})
    categories = sorted({s.category for s in signals})
    metrics = _build_archive_metrics(signals)

    return template.render(
        report_date=effective_date.isoformat(),
        issue_id=format_iso_week(effective_date),
        upgrade_url=resolved_upgrade,
        signals=free_models,
        counties=counties,
        categories=categories,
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
