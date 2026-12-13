"""Entry point for the Municipal Intelligence Pipeline.

Usage:
    python main.py --days 14 --dry-run
    python main.py --days 14 --publish
    python main.py --days 14 --publish --send
    python main.py --days 14 --dry-run --include-published
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, timedelta
from pathlib import Path

from dotenv import load_dotenv

from src.db.store import SignalStore, format_iso_week
from src.extract.analyzer import SignalAnalyzer, collect_attachment_excerpts
from src.extract.triage import triage_item
from src.ingest.legistar import AgendaItem, LegistarClient, load_counties_config
from src.render.publish import send_weekly_briefs
from src.render.renderer import (
    render_free_brief,
    render_free_email_html,
    render_pro_brief,
    render_pro_email_html,
    write_free_brief,
    write_free_email_html,
    write_pro_brief,
    write_pro_csv,
    write_pro_email_html,
)
from src.render.site import generate_public_archive

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
logging.getLogger("httpcore2").setLevel(logging.WARNING)
logging.getLogger("google_genai.models").setLevel(logging.WARNING)
logger = logging.getLogger("municipal-intel")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Ingest county Legistar agendas, prune routine noise, extract signals via Gemini, "
            "store in SQLite, render Free/Pro briefs + CSV + public SEO archive, and optionally email via Resend."
        )
    )
    parser.add_argument(
        "--days",
        type=int,
        default=14,
        help="Number of past days to ingest events from (default: 14).",
    )
    parser.add_argument(
        "--upcoming-days",
        type=int,
        default=7,
        help="Number of upcoming days to include for already-published agendas (default: 7).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Write Free/Pro briefs, CSV, and docs/index.html without modifying published_in_issue or emailing.",
    )
    mode_group.add_argument(
        "--publish",
        action="store_true",
        help="Stamp published_in_issue = 'YYYY-Www' on rendered items after writing output files.",
    )
    parser.add_argument(
        "--send",
        action="store_true",
        help="Send Free and Pro HTML briefs via Resend (cannot be combined with --dry-run).",
    )
    parser.add_argument(
        "--include-published",
        action="store_true",
        help="Include previously published rows when rendering (useful for testing).",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config/counties.yaml"),
        help="Path to counties YAML config (default: config/counties.yaml).",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("data/signals.db"),
        help="Path to SQLite database (default: data/signals.db).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("output"),
        help="Directory for rendered Free/Pro briefs and CSV exports (default: output).",
    )
    parser.add_argument(
        "--docs-output",
        type=Path,
        default=Path("docs/index.html"),
        help="Output path for the static public SEO archive HTML (default: docs/index.html).",
    )
    parser.add_argument(
        "--brief-min-score",
        type=int,
        default=7,
        help="Minimum signal_score for Free/Pro weekly briefs (default: 7; [UPDATE] items always included).",
    )
    parser.add_argument(
        "--csv-min-score",
        type=int,
        default=5,
        help="Minimum signal_score for Pro CSV export (default: 5).",
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=None,
        help="Optional cap on the number of newly analyzed items per run (useful for testing).",
    )
    parser.add_argument(
        "--no-pdf",
        action="store_true",
        help="Skip downloading and parsing PDF attachments with PyMuPDF.",
    )

    args = parser.parse_args(argv)
    if args.dry_run and args.send:
        parser.error("--send cannot be used with --dry-run (dry runs never send emails).")
    return args


def run_pipeline(args: argparse.Namespace) -> dict[str, Path]:
    load_dotenv()

    counties = load_counties_config(args.config)
    if not counties:
        raise RuntimeError(f"No counties configured in {args.config}")

    today = date.today()
    issue_id = format_iso_week(today)
    window_start = (today - timedelta(days=args.days)).isoformat()
    window_end = (today + timedelta(days=args.upcoming_days)).isoformat()
    is_dry_run = args.dry_run or not args.publish

    stats = {
        "ingested": 0,
        "triaged": 0,
        "pruned_noise": 0,
        "new_signals": 0,
        "updated_signals": 0,
        "duplicates_skipped": 0,
        "analysis_errors": 0,
    }

    all_items: list[AgendaItem] = []
    with LegistarClient() as legistar, SignalStore(args.db) as store:
        # 1. Ingest
        for county in counties:
            logger.info("=== Ingesting %s (%s) ===", county.name, county.legistar_slug)
            try:
                county_items = legistar.fetch_county_items(
                    county=county,
                    days=args.days,
                    upcoming_days=args.upcoming_days,
                )
                all_items.extend(county_items)
            except Exception as exc:  # noqa: BLE001
                logger.error("Failed to ingest %s (%s): %s", county.name, county.legistar_slug, exc)

        stats["ingested"] = len(all_items)
        logger.info("Total agenda items ingested across %d counties: %d", len(counties), len(all_items))

        # 2. Triage, Noise Pruning & Deduplication
        to_analyze: list[tuple[AgendaItem, str, list[str], str]] = []
        seen_hashes_in_run: set[str] = set()

        for item in all_items:
            triage = triage_item(item)
            if not triage.passed:
                if triage.exclusion_reason is not None:
                    stats["pruned_noise"] += 1
                continue
            stats["triaged"] += 1

            if triage.content_hash in seen_hashes_in_run:
                stats["duplicates_skipped"] += 1
                continue
            seen_hashes_in_run.add(triage.content_hash)

            dedup_status, _prev_hash = store.check_dedup_status(
                content_hash=triage.content_hash,
                county_slug=item.county_slug,
                matter_id=item.matter_id,
            )
            if dedup_status == "duplicate":
                stats["duplicates_skipped"] += 1
                continue

            to_analyze.append((item, triage.content_hash, triage.matched_keywords, dedup_status))

        logger.info(
            "Triage complete: %d passed | %d pruned as noise | %d duplicates skipped | %d queued for Gemini",
            stats["triaged"],
            stats["pruned_noise"],
            stats["duplicates_skipped"],
            len(to_analyze),
        )

        if args.max_items is not None and len(to_analyze) > args.max_items:
            logger.info("Applying --max-items=%d cap (truncating from %d)", args.max_items, len(to_analyze))
            to_analyze = to_analyze[: args.max_items]

        # 3. Analyze via Gemini (with 429/503 exponential backoff) & Persist to SQLite
        if to_analyze:
            analyzer = SignalAnalyzer()
            for idx, (item, content_hash, matched_keywords, expected_status) in enumerate(to_analyze, start=1):
                logger.info(
                    "[%d/%d] Analyzing %s | %s | File=%s | Keywords=%s (%s)",
                    idx,
                    len(to_analyze),
                    item.county_name,
                    item.body_name,
                    item.matter_file or item.event_item_id,
                    ",".join(matched_keywords),
                    expected_status.upper(),
                )
                excerpt = ""
                if not args.no_pdf and item.attachments:
                    excerpt = collect_attachment_excerpts(item, legistar)

                try:
                    signal = analyzer.analyze(
                        item=item,
                        matched_keywords=matched_keywords,
                        attachment_excerpt=excerpt,
                    )
                    saved_status, row_id = store.save_signal(
                        item=item,
                        signal=signal,
                        content_hash=content_hash,
                        matched_keywords=matched_keywords,
                    )
                    if saved_status == "new":
                        stats["new_signals"] += 1
                    elif saved_status == "update":
                        stats["updated_signals"] += 1
                    else:
                        stats["duplicates_skipped"] += 1
                    logger.info(
                        "  -> Stored row #%s [%s] score=%d | %s | %s",
                        row_id,
                        saved_status.upper(),
                        signal.signal_score,
                        signal.category,
                        signal.headline,
                    )
                except Exception as exc:  # noqa: BLE001
                    stats["analysis_errors"] += 1
                    logger.error(
                        "  -> Skipping failed item %s:%s after retries: %s",
                        item.county_slug,
                        item.event_item_id,
                        exc,
                    )

        # 4. Query Unpublished (or --include-published) Signals for Free/Pro Briefs & CSV
        brief_signals = store.get_signals_since(
            start_date=window_start,
            min_score=args.brief_min_score,
            include_published=args.include_published,
            include_updates=True,
        )
        csv_signals = store.get_signals_since(
            start_date=window_start,
            min_score=args.csv_min_score,
            include_published=args.include_published,
            include_updates=False,
        )

        # 5. Render & Write Briefs, CSV, and Public SEO Archive (`docs/index.html`)
        county_names = [c.name for c in counties]
        free_md = render_free_brief(
            brief_signals=brief_signals,
            csv_signals=csv_signals,
            counties=county_names,
            days=args.days,
            window_start=window_start,
            window_end=window_end,
            issue_id=issue_id,
            report_date=today,
        )
        pro_md = render_pro_brief(
            brief_signals=brief_signals,
            csv_signals=csv_signals,
            counties=county_names,
            days=args.days,
            window_start=window_start,
            window_end=window_end,
            stats=stats,
            dry_run=is_dry_run,
            issue_id=issue_id,
            report_date=today,
        )

        free_path = write_free_brief(free_md, output_dir=args.output_dir, report_date=today)
        pro_path = write_pro_brief(pro_md, output_dir=args.output_dir, report_date=today)
        free_html = render_free_email_html(
            brief_signals=brief_signals,
            csv_signals=csv_signals,
            counties=county_names,
            days=args.days,
            window_start=window_start,
            window_end=window_end,
            issue_id=issue_id,
            report_date=today,
        )
        pro_html = render_pro_email_html(
            brief_signals=brief_signals,
            csv_signals=csv_signals,
            counties=county_names,
            days=args.days,
            window_start=window_start,
            window_end=window_end,
            stats=stats,
            dry_run=is_dry_run,
            issue_id=issue_id,
            report_date=today,
        )
        free_html_path = write_free_email_html(free_html, output_dir=args.output_dir, report_date=today)
        pro_html_path = write_pro_email_html(pro_html, output_dir=args.output_dir, report_date=today)
        csv_path = write_pro_csv(csv_signals, output_dir=args.output_dir, report_date=today)
        archive_path = generate_public_archive(
            db_path=args.db,
            output_path=args.docs_output,
            min_score=args.brief_min_score,
            report_date=today,
        )

        logger.info("Wrote Free brief     -> %s (%d signals)", free_path, len(brief_signals))
        logger.info("Wrote Pro brief      -> %s (%d signals)", pro_path, len(brief_signals))
        logger.info("Wrote Free email     -> %s", free_html_path)
        logger.info("Wrote Pro email      -> %s", pro_html_path)
        logger.info("Wrote Pro CSV        -> %s (%d rows, score >= %d)", csv_path, len(csv_signals), args.csv_min_score)
        logger.info("Wrote Public Archive -> %s", archive_path)

        # 6. Email Delivery (only when --send is passed and NOT --dry-run)
        if args.send and not args.dry_run:
            send_weekly_briefs(
                free_brief_path=free_path,
                pro_brief_path=pro_path,
                csv_path=csv_path,
                report_date=today,
                issue_id=issue_id,
                free_html_path=free_html_path,
                pro_html_path=pro_html_path,
            )
        else:
            logger.info("Email delivery skipped (pass --publish --send to deliver via Resend).")

        # 7. Issue-State Stamping (only when --publish is explicitly passed)
        if args.publish:
            rendered_ids = sorted({s.id for s in brief_signals} | {s.id for s in csv_signals})
            stamped = store.stamp_published(rendered_ids, issue_id=issue_id)
            logger.info(
                "Published issue %s: stamped published_in_issue on %d rows in %s",
                issue_id,
                stamped,
                args.db,
            )
        else:
            logger.info(
                "Dry-run mode: published_in_issue left unmodified (query filter: %s).",
                "ALL" if args.include_published else "published_in_issue IS NULL",
            )

        db_stats = store.get_stats()
        logger.info(
            "SQLite summary (%s): total=%d | updates=%d | high(>=7)=%d | published=%d | unpublished=%d",
            args.db,
            db_stats["total_rows"],
            db_stats["update_rows"],
            db_stats["high_signal_rows"],
            db_stats["published_rows"],
            db_stats["unpublished_rows"],
        )

    return {
        "free_brief": free_path,
        "pro_brief": pro_path,
        "free_email_html": free_html_path,
        "pro_email_html": pro_html_path,
        "pro_csv": csv_path,
        "public_archive": archive_path,
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        run_pipeline(args)
        return 0
    except Exception as exc:  # noqa: BLE001
        logger.error("Pipeline failed: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
