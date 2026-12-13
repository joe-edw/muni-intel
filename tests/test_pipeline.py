"""Unit and integration tests for retry backoff, triage noise pruning, Free/Pro redaction, CSV export, and issue stamping."""

from __future__ import annotations

import base64
import csv
import json
import tempfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from main import parse_args
from src.db.store import SignalStore, format_iso_week
from src.extract.analyzer import MunicipalSignal, SignalAnalyzer
from src.extract.triage import compute_content_hash, triage_item
from src.ingest.backfill import score_landmark_matter
from src.ingest.legistar import AgendaItem, AttachmentInfo
from src.render.publish import send_weekly_briefs
from src.render.renderer import (
    bucket_signals,
    redact_text_for_free_tier,
    render_free_brief,
    render_free_email_html,
    render_pro_brief,
    render_pro_email_html,
    write_pro_csv,
)
from src.render.site import (
    _classify_chronicle_bucket,
    _classify_sub_bucket,
    _is_civil_engineering_record,
    generate_public_archive,
)


def _sample_item(**overrides) -> AgendaItem:
    base = dict(
        county_name="Monterey County",
        county_slug="monterey",
        body_id=205,
        body_name="County of Monterey Planning Commission",
        event_id=9221,
        event_date="2026-12-09",
        event_item_id=285269,
        matter_id=67356,
        matter_file="PC 26-109",
        title=(
            "Public hearing for Conditional Use Permit (CUP) and CEQA MND for "
            "commercial redevelopment at APN 133-172-012; $2,400,000 site improvements."
        ),
        attachments=[
            AttachmentInfo(
                attachment_id=182424,
                name="Board Report",
                filename="report.pdf",
                hyperlink="https://legistar.granicus.com/Monterey/attachments/report.pdf",
                last_modified_utc="2026-12-01T00:00:00",
            )
        ],
    )
    base.update(overrides)
    return AgendaItem(**base)


def _sample_signal(**overrides) -> MunicipalSignal:
    base = dict(
        category="Commercial Development",
        signal_score=8,
        headline="Pick-N-Pull Commercial Redevelopment CUP & CEQA Review at APN 133-172-012",
        apns=["133-172-012"],
        zoning_change="Conditional Use Permit for commercial auto/industrial facility",
        contract_value_usd=2_400_000.0,
        key_entities=[
            "Pick-N-Pull San Jose Auto Dismantlers, Inc.",
            "Granite Rock Company",
            "Monterey County",
        ],
        summary=(
            "Monterey County Planning Commission considers a 10-year CUP renewal for "
            "Pick-N-Pull San Jose Auto Dismantlers at APN 133-172-012 with $2.4M in "
            "site work by Granite Rock Company (see https://legistar.granicus.com/Monterey/attachments/report.pdf)."
        ),
        hearing_or_bid_date="2026-12-09",
        source_quote="Public hearing for Conditional Use Permit (CUP) and CEQA MND.",
    )
    base.update(overrides)
    return MunicipalSignal(**base)


# ---------------------------------------------------------------------------
# (a) 429 / 503 Exponential Backoff Retry Tests
# ---------------------------------------------------------------------------


class _FakeTransientError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"{code} {message}")
        self.code = code


def test_analyzer_retries_429_and_503_with_exponential_backoff_and_succeeds() -> None:
    expected_signal = _sample_signal()
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = [
        _FakeTransientError(429, "RESOURCE_EXHAUSTED: Free tier quota exceeded"),
        _FakeTransientError(503, "UNAVAILABLE: Model experiencing high demand"),
        SimpleNamespace(parsed=expected_signal, text=None),
    ]

    recorded_sleeps: list[float] = []
    analyzer = SignalAnalyzer(
        client=mock_client,
        max_retries=3,
        base_backoff_seconds=2.0,
        jitter_max_seconds=0.5,
        sleep_fn=recorded_sleeps.append,
        jitter_fn=lambda lo, hi: 0.25,
    )

    result = analyzer.analyze(_sample_item(), ["CUP", "CEQA"])
    assert result == expected_signal
    assert mock_client.models.generate_content.call_count == 3
    # Attempt 0 fail -> 2.0 + 0.25 = 2.25s; Attempt 1 fail -> 4.0 + 0.25 = 4.25s
    assert recorded_sleeps == [2.25, 4.25]


def test_analyzer_exhausts_3_exponential_backoff_retries_on_persistent_503() -> None:
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = _FakeTransientError(
        503, "UNAVAILABLE: overloaded"
    )

    recorded_sleeps: list[float] = []
    analyzer = SignalAnalyzer(
        client=mock_client,
        max_retries=3,
        base_backoff_seconds=2.0,
        jitter_max_seconds=1.0,
        sleep_fn=recorded_sleeps.append,
        jitter_fn=lambda lo, hi: 0.5,
    )

    with pytest.raises(_FakeTransientError):
        analyzer.analyze(_sample_item(), ["$"])

    # 1 initial call + 3 retries = 4 calls; sleeps = 2s, 4s, 8s (+0.5s jitter)
    assert mock_client.models.generate_content.call_count == 4
    assert recorded_sleeps == [2.5, 4.5, 8.5]


def test_analyzer_does_not_retry_non_transient_404_error() -> None:
    mock_client = MagicMock()
    mock_client.models.generate_content.side_effect = _FakeTransientError(
        404, "NOT_FOUND: model unavailable"
    )

    recorded_sleeps: list[float] = []
    analyzer = SignalAnalyzer(
        client=mock_client,
        max_retries=3,
        sleep_fn=recorded_sleeps.append,
    )

    with pytest.raises(_FakeTransientError):
        analyzer.analyze(_sample_item(), ["$"])

    assert mock_client.models.generate_content.call_count == 1
    assert recorded_sleeps == []


# ---------------------------------------------------------------------------
# (b) Triage Noise Pruning & Exclusion Filter Tests
# ---------------------------------------------------------------------------


def test_triage_matches_high_signal_keywords_and_avoids_false_positives() -> None:
    item = _sample_item()
    res = triage_item(item)
    assert res.passed is True
    for kw in ("CUP", "CEQA", "APN", "$"):
        assert kw in res.matched_keywords
    assert len(res.content_hash) == 64

    noise = _sample_item(
        title="Ceremonial resolution recognizing their long service to occupy community parks.",
        attachments=[],
    )
    noise_res = triage_item(noise)
    assert noise_res.passed is False
    assert noise_res.matched_keywords == []

    combo = _sample_item(
        title="Rezone parcel for 40-lot subdivision with variance; issue RFP to award contract following EIR.",
        attachments=[],
    )
    combo_res = triage_item(combo)
    assert combo_res.passed is True
    for kw in ("rezone", "subdivision", "variance", "RFP", "award contract", "EIR"):
        assert kw in combo_res.matched_keywords


def test_triage_prunes_boilerplate_and_routine_contracts_under_250k() -> None:
    # 1. Closed session citing statutory "subdivision (d) of Gov. Code"
    closed_session = _sample_item(
        title="Conference with Legal Counsel - Anticipated Litigation (Paragraph (4) of subdivision (d) of Government Code Section 54956.9)",
        attachments=[],
    )
    res_cs = triage_item(closed_session)
    assert res_cs.passed is False

    # 2. Measure K district-discretionary one-time grant
    measure_k = _sample_item(
        title="Measure K: Adopt a resolution authorizing a one-time grant of district-discretionary Measure K funds, not to exceed $50,000, to Catholic Charities.",
        attachments=[],
    )
    res_mk = triage_item(measure_k)
    assert res_mk.passed is False
    assert res_mk.exclusion_reason == "discretionary_or_measure_k_grant"

    # 3. Routine contract amendment under $250,000 (no override triggers)
    small_amendment = _sample_item(
        title="Approve Amendment No. 1 to Agreement A-17536 with BlueCrest for on-site support services adding $39,495 for a total of $121,946.",
        attachments=[],
    )
    res_small = triage_item(small_amendment)
    assert res_small.passed is False
    assert res_small.exclusion_reason == "routine_contract_under_250k"
    assert res_small.max_dollar_value == 121_946.0

    # 4. Routine amendment >= $250,000 passes
    large_amendment = _sample_item(
        title="Approve Amendment No. 2 with Viking Construction Management Services extending the agreement for a total amount of $650,000.",
        attachments=[],
    )
    res_large = triage_item(large_amendment)
    assert res_large.passed is True

    # 5. Under $250,000 BUT contains high-signal trigger (RFP / RFQ / construction / bid award / rezone / CEQA) -> passes!
    override_cases = [
        "Issue RFP for countywide GIS modernization valued at $180,000.",
        "Issue RFQ for on-call civil engineering design services up to $200,000.",
        "Amendment No. 1 for $140,000 bridge construction change order.",
        "Approve bid award of $195,000 for storm drain culvert replacement.",
        "Adopt rezone amendment with $45,000 reimbursement agreement.",
        "Execute $95,000 consultant amendment for CEQA environmental review.",
    ]
    for title in override_cases:
        res_ov = triage_item(_sample_item(title=title, attachments=[]))
        assert res_ov.passed is True, f"Expected override to keep: {title}"


# ---------------------------------------------------------------------------
# (c) Free vs. Pro Redaction, CSV Export, SQLite Dedupe & Issue-State Stamping
# ---------------------------------------------------------------------------


def test_free_tier_redaction_strips_apns_private_entities_and_urls() -> None:
    sig = _sample_signal()
    redacted_headline = redact_text_for_free_tier(sig.headline, sig.apns, sig.key_entities)
    redacted_summary = redact_text_for_free_tier(sig.summary, sig.apns, sig.key_entities)

    for forbidden in (
        "133-172-012",
        "Pick-N-Pull",
        "Granite Rock",
        "https://legistar.granicus.com",
    ):
        assert forbidden not in redacted_headline
        assert forbidden not in redacted_summary

    # Public jurisdiction name should remain readable
    assert "Monterey County" in redacted_summary
    assert "[Pro Tier]" in redacted_headline
    assert "[Pro Tier]" in redacted_summary


def test_free_vs_pro_rendering_csv_and_issue_stamping() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "signals.db"
        out_dir = tmp_path / "output"

        with SignalStore(db_path) as store:
            # 1. High-priority signal (score 8)
            item_v1 = _sample_item()
            hash_v1 = compute_content_hash(item_v1)
            sig_v1 = _sample_signal(signal_score=8)
            st1, row1 = store.save_signal(item_v1, sig_v1, hash_v1, ["CUP", "CEQA", "APN", "$"])
            assert st1 == "new" and row1 is not None

            # Duplicate hash skipped
            st_dup, row_dup = store.save_signal(item_v1, sig_v1, hash_v1, ["CUP", "CEQA"])
            assert st_dup == "duplicate" and row_dup is None

            # 2. Updated version of same matter_id (score 6, but [UPDATE] MUST appear in brief!)
            item_v2 = _sample_item(title=item_v1.title + " Updated scope to $3,100,000.")
            hash_v2 = compute_content_hash(item_v2)
            sig_v2 = _sample_signal(
                signal_score=6,
                contract_value_usd=3_100_000.0,
                headline="Pick-N-Pull Commercial Redevelopment Expanded to $3.1M at APN 133-172-012",
            )
            st2, row2 = store.save_signal(item_v2, sig_v2, hash_v2, ["CUP", "CEQA", "$"])
            assert st2 == "update" and row2 is not None

            # 3. Medium signal (score 5 -> in CSV, NOT in primary brief)
            item_med = _sample_item(
                event_item_id=300001,
                matter_id=99001,
                matter_file="A 26-700",
                title="Public Works $600,000 road striping contract with Acme Striping LLC.",
            )
            sig_med = _sample_signal(
                category="Public Works / Infrastructure",
                signal_score=5,
                headline="Acme Striping LLC $600K Road Striping Contract",
                apns=[],
                contract_value_usd=600_000.0,
                key_entities=["Acme Striping LLC", "Monterey County"],
                summary="Monterey County contracts with Acme Striping LLC for $600,000 road striping.",
            )
            st3, row3 = store.save_signal(
                item_med, sig_med, compute_content_hash(item_med), ["$"]
            )
            assert st3 == "new" and row3 is not None

            # 4. Low signal (score 3 -> excluded from both brief AND CSV)
            item_low = _sample_item(
                event_item_id=300002,
                matter_id=99002,
                matter_file="A 26-701",
                title="Minor routine administrative contract.",
            )
            sig_low = _sample_signal(
                category="Other",
                signal_score=3,
                headline="Minor Admin Item",
                apns=[],
                contract_value_usd=10_000.0,
                key_entities=["Monterey County"],
                summary="Routine item.",
            )
            store.save_signal(item_low, sig_low, compute_content_hash(item_low), ["$"])

            # Brief query: score >= 7 OR is_update=1, unpublished only
            brief_signals = store.get_signals_since(
                "2026-11-01",
                min_score=7,
                include_published=False,
                include_updates=True,
            )
            # Only item_v2 (is_update=1) qualifies for the primary brief
            assert [s.id for s in brief_signals] == [row2]
            assert brief_signals[0].previous_headline == sig_v1.headline
            assert brief_signals[0].previous_contract_value_usd == 2_400_000.0

            # CSV query: score >= 5, unpublished only (row2 score=6, row3 score=5)
            csv_signals = store.get_signals_since(
                "2026-11-01",
                min_score=5,
                include_published=False,
                include_updates=False,
            )
            assert {s.id for s in csv_signals} == {row2, row3}

            report_dt = date(2026, 12, 12)
            issue_id = format_iso_week(report_dt)

            free_md = render_free_brief(
                brief_signals=brief_signals,
                csv_signals=csv_signals,
                counties=["Monterey County"],
                days=14,
                window_start="2026-11-28",
                window_end="2026-12-19",
                issue_id=issue_id,
                report_date=report_dt,
            )
            pro_md = render_pro_brief(
                brief_signals=brief_signals,
                csv_signals=csv_signals,
                counties=["Monterey County"],
                days=14,
                window_start="2026-11-28",
                window_end="2026-12-19",
                stats={"ingested": 10, "triaged": 4, "pruned_noise": 2},
                dry_run=True,
                issue_id=issue_id,
                report_date=report_dt,
            )
            csv_path = write_pro_csv(csv_signals, output_dir=out_dir, report_date=report_dt)

            # Verify Free tier redacts APNs, vendor names, and PDF links
            assert "[Pro Tier]" in free_md
            assert "$3,100,000 ($3.10M)" in free_md
            assert "133-172-012" not in free_md
            assert "Pick-N-Pull" not in free_md
            assert "Granite Rock" not in free_md
            assert "https://legistar.granicus.com" not in free_md

            # Verify Pro tier unlocks APNs, entities, diff, quote, and 1-click PDF links
            assert "133-172-012" in pro_md
            assert "Pick-N-Pull San Jose Auto Dismantlers, Inc." in pro_md
            assert "https://legistar.granicus.com/Monterey/attachments/report.pdf" in pro_md
            assert "$2,400,000 ($2.40M) → $3,100,000 ($3.10M)" in pro_md
            assert sig_v2.source_quote in pro_md

            # Verify CSV rows (score >= 5 only)
            with csv_path.open("r", encoding="utf-8-sig") as fh:
                csv_rows = list(csv.DictReader(fh))
            assert len(csv_rows) == 2
            assert all(int(r["signal_score"]) >= 5 for r in csv_rows)

            # Verify dry-run left published_in_issue NULL
            assert store.get_stats()["published_rows"] == 0

            # Stamp --publish and verify next week's unpublished query excludes stamped items
            stamped_count = store.stamp_published(
                [s.id for s in csv_signals], issue_id=issue_id
            )
            assert stamped_count == 2
            assert store.get_stats()["published_rows"] == 2

            # Next run with include_published=False sees 0 old items
            next_week_brief = store.get_signals_since(
                "2026-11-01", min_score=7, include_published=False, include_updates=True
            )
            assert next_week_brief == []

            # --include-published allows re-rendering for testing
            with_published = store.get_signals_since(
                "2026-11-01", min_score=7, include_published=True, include_updates=True
            )
            assert [s.id for s in with_published] == [row2]
            assert with_published[0].published_in_issue == issue_id


# ---------------------------------------------------------------------------
# (d) Public SEO Archive (`docs/index.html`) & Resend Email Delivery Tests
# ---------------------------------------------------------------------------


def test_public_archive_html_enforces_free_tier_gate_and_filters() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "signals.db"
        html_path = tmp_path / "docs" / "index.html"

        with SignalStore(db_path) as store:
            # Older high-priority Monterey signal (score 9) with APN, private vendors, PDF URL
            item_mo = _sample_item(event_date="2026-12-08", matter_id=70001)
            sig_mo = _sample_signal(signal_score=9)
            store.save_signal(item_mo, sig_mo, compute_content_hash(item_mo), ["CUP", "CEQA", "APN", "$"])

            # Newer high-priority San Mateo signal (score 7)
            item_sm = _sample_item(
                county_name="San Mateo County",
                county_slug="sanmateocounty",
                body_id=138,
                body_name="BOARD OF SUPERVISORS",
                event_id=1719,
                event_date="2026-12-12",
                event_item_id=97001,
                matter_id=70002,
                matter_file="26-1100",
                title="Award $10,000,000 County Office Building renovation contract to Turner Builders Inc.",
                attachments=[
                    AttachmentInfo(
                        attachment_id=9001,
                        name="Board Report",
                        filename="smc_report.pdf",
                        hyperlink="https://sanmateocounty.legistar1.com/sanmateocounty/attachments/smc_report.pdf",
                    )
                ],
            )
            sig_sm = _sample_signal(
                category="Public Works / Infrastructure",
                signal_score=7,
                headline="Turner Builders Inc. Awarded $10M County Office Building Renovation",
                apns=["052-331-040"],
                contract_value_usd=10_000_000.0,
                key_entities=["Turner Builders Inc.", "San Mateo County"],
                summary="San Mateo County awards a $10M renovation contract to Turner Builders Inc. at APN 052-331-040.",
            )
            store.save_signal(item_sm, sig_sm, compute_content_hash(item_sm), ["award contract", "$"])

            # Low-score routine admin item (score 3) -> must NOT appear in Chronicle
            item_mid = _sample_item(event_item_id=97002, matter_id=70003, title="Minor $300,000 service agreement.")
            sig_mid = _sample_signal(category="Other", signal_score=3, headline="Routine Admin Item Should Stay Hidden")
            store.save_signal(item_mid, sig_mid, compute_content_hash(item_mid), ["$"])

        out_file = generate_public_archive(
            db_path=db_path,
            output_path=html_path,
            min_score=7,
            upgrade_url="https://muniintel.example/pro",
            report_date=date(2026, 12, 13),
        )
        assert out_file.exists()
        api_file = html_path.parent / "api.html"
        data_json_file = html_path.parent / "data" / "chronicle.json"
        data_js_file = html_path.parent / "data" / "chronicle.js"
        assert api_file.exists()
        assert data_json_file.exists()
        assert data_js_file.exists()

        html = out_file.read_text(encoding="utf-8")
        api_html = api_file.read_text(encoding="utf-8")
        data_json_raw = data_json_file.read_text(encoding="utf-8")
        data_js_raw = data_js_file.read_text(encoding="utf-8")
        records = json.loads(data_json_raw)

        # Only the 2 place-evolution entries are emitted, newest first (San Mateo 2026-12-12 before Monterey 2026-12-08)
        assert len(records) == 2
        assert records[0]["county_name"] == "San Mateo County"
        assert records[0]["event_date"] == "2026-12-12"
        assert records[1]["county_name"] == "Monterey County"
        assert records[1]["event_date"] == "2026-12-08"
        assert "Routine Admin Item Should Stay Hidden" not in data_json_raw
        assert data_js_raw.startswith("window.__CHRONICLE_DATA__ = ")

        # Chronicle is editorial (no [Pro Tier] spam), includes Asset Buckets, and subtle Data & API link
        assert "[Pro Tier]" not in html
        assert "[Pro Tier]" not in data_json_raw
        assert 'href="api.html"' in html
        assert 'id="bucket-grid"' in html
        assert 'data-bucket="bridges"' in html
        assert 'data-bucket="highways"' in html
        assert '<script src="data/chronicle.js"></script>' in html
        assert "California County Chronicle" in html

        # Companion api.html carries the Pro Data & API tiers and upgrade URL
        assert 'href="https://muniintel.example/pro"' in api_html
        assert "Programmatic API" in api_html

        # Free-tier gate: ZERO Pro-tier APNs, private vendor names, or Legistar PDF URLs leaked anywhere
        combined_public = html + "\n" + data_json_raw + "\n" + data_js_raw
        for forbidden in (
            "133-172-012",
            "052-331-040",
            "Pick-N-Pull",
            "Granite Rock",
            "Turner Builders",
            "legistar.granicus.com",
            "sanmateocounty.legistar1.com",
            ".pdf",
        ):
            assert forbidden not in combined_public


def test_publish_formats_resend_payloads_and_csv_attachment() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        free_md = tmp_path / "brief_free_2026-12-13.md"
        pro_md = tmp_path / "brief_pro_2026-12-13.md"
        csv_file = tmp_path / "signals_pro_2026-12-13.csv"

        free_md.write_text("# Free Brief\n\n| Metric | Value |\n| --- | --- |\n| Signals | 33 |\n", encoding="utf-8")
        pro_md.write_text("# Pro Brief\n\n> Verbatim quote from board report.\n", encoding="utf-8")
        csv_content = "id,county_name,signal_score,headline\n1,Monterey County,9,Big Project\n"
        csv_file.write_bytes(csv_content.encode("utf-8"))

        with patch("src.render.publish.resend.Emails.send") as mock_send:
            mock_send.side_effect = [{"id": "email_free_123"}, {"id": "email_pro_456"}]
            results = send_weekly_briefs(
                free_brief_path=free_md,
                pro_brief_path=pro_md,
                csv_path=csv_file,
                report_date=date(2026, 12, 13),
                issue_id="2026-W50",
                api_key="re_test_key",
                email_from="Municipal Intel <briefs@example.com>",
                free_recipients=["free1@example.com", "free2@example.com"],
                pro_recipients=["pro@example.com"],
            )

        assert results == {"free": {"id": "email_free_123"}, "pro": {"id": "email_pro_456"}}
        assert mock_send.call_count == 2

        free_payload = mock_send.call_args_list[0].args[0]
        assert free_payload["from"] == "Municipal Intel <briefs@example.com>"
        assert free_payload["to"] == ["free1@example.com", "free2@example.com"]
        assert "Free" in free_payload["subject"]
        assert "2026-W50" in free_payload["subject"]
        assert 'style="' in free_payload["html"]
        assert "<table" in free_payload["html"]
        assert "attachments" not in free_payload

        pro_payload = mock_send.call_args_list[1].args[0]
        assert pro_payload["from"] == "Municipal Intel <briefs@example.com>"
        assert pro_payload["to"] == ["pro@example.com"]
        assert "Pro" in pro_payload["subject"]
        assert 'style="' in pro_payload["html"]
        assert "<blockquote" in pro_payload["html"]
        assert len(pro_payload["attachments"]) == 1

        att = pro_payload["attachments"][0]
        assert att["filename"] == "signals_pro_2026-12-13.csv"
        assert att["content_type"] == "text/csv"
        decoded_csv = base64.b64decode(att["content"]).decode("utf-8")
        assert decoded_csv == csv_content


def test_cli_blocks_send_during_dry_run() -> None:
    with pytest.raises(SystemExit):
        parse_args(["--days", "14", "--dry-run", "--send"])


def test_editorial_bucketing_and_bespoke_html_newsletters() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "signals.db"
        with SignalStore(db_path) as store:
            # 1. Land Use (Commercial Development)
            i1 = _sample_item(event_item_id=1, matter_id=80001)
            store.save_signal(i1, _sample_signal(category="Commercial Development", signal_score=8), compute_content_hash(i1), ["CUP"])
            # 2. Public Works
            i2 = _sample_item(event_item_id=2, matter_id=80002, title="Bridge replacement $4,500,000 construction.")
            store.save_signal(i2, _sample_signal(category="Public Works / Infrastructure", signal_score=8, contract_value_usd=4_500_000.0, headline="Bridge Replacement Contract"), compute_content_hash(i2), ["$"])
            # 3. Major Contract (>= $1M)
            i3 = _sample_item(event_item_id=3, matter_id=80003, title="Security $24,000,000 RFP.")
            store.save_signal(i3, _sample_signal(category="Contract / Procurement", signal_score=10, contract_value_usd=24_000_000.0, headline="Security Services $24M"), compute_content_hash(i3), ["RFP", "$"])
            # 4. Watchlist ($600k, score 7)
            i4 = _sample_item(event_item_id=4, matter_id=80004, title="Care contract $600,000.")
            store.save_signal(i4, _sample_signal(category="Contract / Procurement", signal_score=7, contract_value_usd=600_000.0, headline="Care Services $600K"), compute_content_hash(i4), ["$"])

            signals = store.get_signals_since("2026-11-01", min_score=7, include_updates=True)

        buckets = bucket_signals(signals)
        assert len(buckets["land_use"]) == 1
        assert len(buckets["public_works"]) == 1
        assert len(buckets["major_contracts"]) == 1
        assert len(buckets["watchlist"]) == 1

        pro_html = render_pro_email_html(
            brief_signals=signals,
            csv_signals=signals,
            counties=["Monterey County"],
            days=14,
            window_start="2026-11-29",
            window_end="2026-12-20",
            stats={"ingested": 20, "triaged": 4, "pruned_noise": 1},
            issue_id="2026-W50",
            report_date=date(2026, 12, 13),
        )
        free_html = render_free_email_html(
            brief_signals=signals,
            csv_signals=signals,
            counties=["Monterey County"],
            days=14,
            window_start="2026-11-29",
            window_end="2026-12-20",
            issue_id="2026-W50",
            report_date=date(2026, 12, 13),
            upgrade_url="https://muniintel.example/pro",
        )

        # Verify Top-5 Executive Radar & 4-sector snapshot appear in both emails
        for marker in (
            "Top 5 Signals This Week",
            "01 &middot; Land Use, Zoning &amp; Commercial Dev",
            "02 &middot; Public Works &amp; Capital Infrastructure",
            "03 &middot; Major Contracts &amp; Procurement",
            "04 &middot; Notable Procurement Watchlist",
        ):
            assert marker in pro_html
            assert marker in free_html

        # Pro unlocks APNs, entities, and Legistar PDF links
        assert "133-172-012" in pro_html
        assert "Open Staff Report PDF" in pro_html
        assert "legistar.granicus.com" in pro_html

        # Free redacts APNs, private vendors, and Legistar PDF links
        for forbidden in ("133-172-012", "Pick-N-Pull", "Granite Rock", "legistar.granicus.com", ".pdf"):
            assert forbidden not in free_html
        assert "Unlock Pro Data" in free_html
        assert "Browse Free Archive" in free_html


def test_landmark_backfill_scoring_and_corridor_media_rendering() -> None:
    # Landmark bridge EIR passes; ceremonial pledge is excluded
    good = score_landmark_matter(
        {
            "MatterTitle": "Adopt Final Environmental Impact Report (EIR) for Highway 156 Bridge Replacement Project ($12,000,000).",
            "MatterName": "Highway 156 Bridge Replacement EIR",
            "MatterTypeName": "Resolution",
        }
    )
    assert good is not None
    assert good[0] >= 9

    bad = score_landmark_matter(
        {
            "MatterTitle": "Pledge of Allegiance and ceremonial proclamation honoring local staff.",
            "MatterName": "Pledge of Allegiance",
            "MatterTypeName": "Minutes",
        }
    )
    assert bad is None

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "signals.db"
        html_path = tmp_path / "docs" / "index.html"
        with SignalStore(db_path) as store:
            item = _sample_item(event_date="2012-05-14", matter_id=55555)
            store.save_signal(
                item,
                _sample_signal(category="Public Works / Infrastructure", signal_score=9, headline="Point Lobos Trail Bridge Project"),
                compute_content_hash(item),
                ["Bridge"],
            )
            store.upsert_corridor_media(
                place_key="Monterey County::Point Lobos",
                county_name="Monterey County",
                corridor="Point Lobos",
                image_url="https://upload.wikimedia.org/wikipedia/commons/sample_point_lobos.jpg",
                commons_page_url="https://commons.wikimedia.org/wiki/File:Sample_Point_Lobos.jpg",
                title="Sample_Point_Lobos.jpg",
                caption="Point Lobos coastline view",
                author="Jane Photographer",
                license_name="CC BY-SA 4.0",
            )
            media = store.get_all_corridor_media()
            assert "Monterey County::Point Lobos" in media

        out = generate_public_archive(db_path=db_path, output_path=html_path, tier="free")
        html = out.read_text(encoding="utf-8")
        assert "2010s" in html
        assert "sample_point_lobos.jpg" in html
        assert "CC BY-SA 4.0" in html
        assert "[Pro Tier]" not in html


def test_chronicle_asset_bucket_classification() -> None:
    cases = [
        ("Bixby Creek Bridge — Built 1932", "Caltrans State Highway Bridge Inventory", "Public Works / Infrastructure", "bridges"),
        ("California State Route 1 — 1968 Four-Lane Freeway Upgrade", "California Highway History Archive", "Public Works / Infrastructure", "highways"),
        ("Old Fisherman's Wharf — Built 1845", "Wikipedia Historical Landmark", "Public Works / Infrastructure", "wharves_water"),
        ("Adopt 2023–2031 Housing Element & General Plan Update", "Board of Supervisors", "Zoning / Land Use", "planning"),
        ("Colton Hall Civic Museum", "National Register of Historic Places", "Zoning / Land Use", "buildings"),
    ]
    for headline, body_name, category, expected_bucket in cases:
        sig = SimpleNamespace(headline=headline, body_name=body_name, category=category)
        bucket_key, _ = _classify_chronicle_bucket(sig)
        assert bucket_key == expected_bucket

    # Verify Level 2 Sub-Bucket classification and civil-engineering curation filter
    bixby = SimpleNamespace(
        headline="Bixby Bridge — State Route 1",
        summary="Reinforced concrete open-spandrel arch bridge along Highway 1.",
        body_name="Caltrans State Highway Bridge Inventory",
        zoning_change="Concrete Arch",
    )
    assert _classify_sub_bucket(bixby, "bridges", 1932)[0] == "bridges_hwy1"
    assert _is_civil_engineering_record(bixby) is True

    bio = SimpleNamespace(
        headline="Frank Hubbard Powers",
        summary="Frank Hubbard Powers served in the California State Assembly for the 41st district.",
    )
    assert _is_civil_engineering_record(bio) is False


def test_primary_source_data_integrity_no_synthetic_corridors_or_fallbacks() -> None:
    # Unverified hand-authored corridor routes and AI essays must remain removed
    assert not Path("config/highway_evolutions.yaml").exists()
    assert not Path("src/ingest/corridor_geometry.py").exists()
    assert not Path("docs/data/corridors.js").exists()

    # Undated primary records must classify cleanly without needing a synthetic year
    undated_bridge = SimpleNamespace(
        headline="Salinas River Local Crossing",
        summary="Local county crossing without recorded construction year.",
        body_name="Caltrans Local County/City Bridge Inventory",
        zoning_change="Concrete Slab",
    )
    assert _classify_sub_bucket(undated_bridge, "bridges", None)[0] == "bridges_local"

    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        db_path = tmp_path / "signals.db"
        html_path = tmp_path / "docs" / "index.html"
        with SignalStore(db_path) as store:
            item = _sample_item(event_date="", matter_id=77777)
            store.save_signal(
                item,
                _sample_signal(
                    category="Public Works / Infrastructure",
                    signal_score=8,
                    headline="Undated County Bridge Record",
                ),
                compute_content_hash(item),
                ["Bridge"],
            )
        out = generate_public_archive(db_path=db_path, output_path=html_path, tier="free")
        html = out.read_text(encoding="utf-8")
        data_js = (tmp_path / "docs" / "data" / "chronicle.js").read_text(encoding="utf-8")
        for forbidden in ("corridors.js", "caCorridors", "FIELD_GUIDES", "renderCorridorStudio", "renderGuidesTab"):
            assert forbidden not in html
        for required_primary_source in (
            "SHN_Odometer/MapServer/0/query",
            "USA_Topo_Maps/MapServer/tile",
            "loadLiveWikipediaMonograph",
            "loadLiveArchivalMedia",
            "buildCorridorProofHtml",
            "matchesActiveCounty",
            "normalizeEmbeddedTimeline",
            "data-jump-county",
        ):
            assert required_primary_source in html
        assert "Year Not Recorded" in data_js
        assert '"year_int": null' in data_js





