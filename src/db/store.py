"""SQLite persistence layer with content-hash deduplication, [UPDATE] detection, and issue stamping."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from src.extract.analyzer import MunicipalSignal
from src.ingest.legistar import AgendaItem

DedupStatus = Literal["new", "update", "duplicate"]

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    county_slug TEXT NOT NULL,
    county_name TEXT NOT NULL,
    body_id INTEGER NOT NULL,
    body_name TEXT NOT NULL,
    event_id INTEGER NOT NULL,
    event_date TEXT NOT NULL,
    event_item_id INTEGER NOT NULL,
    matter_id INTEGER,
    matter_file TEXT,
    content_hash TEXT NOT NULL UNIQUE,
    is_update INTEGER NOT NULL DEFAULT 0,
    previous_hash TEXT,
    matched_keywords_json TEXT NOT NULL,
    source_url TEXT,
    attachments_json TEXT NOT NULL,
    category TEXT NOT NULL,
    signal_score INTEGER NOT NULL,
    headline TEXT NOT NULL,
    apns_json TEXT NOT NULL,
    zoning_change TEXT,
    contract_value_usd REAL,
    key_entities_json TEXT NOT NULL,
    summary TEXT NOT NULL,
    hearing_or_bid_date TEXT,
    contract_end_date TEXT,
    is_consent_calendar INTEGER NOT NULL DEFAULT 0,
    source_quote TEXT NOT NULL,
    raw_title TEXT NOT NULL,
    image_url TEXT,
    image_credit TEXT,
    reference_url TEXT,
    lat REAL,
    lon REAL,
    published_in_issue TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_signals_county_matter
    ON signals (county_slug, matter_id);

CREATE INDEX IF NOT EXISTS idx_signals_event_date
    ON signals (event_date);

CREATE INDEX IF NOT EXISTS idx_signals_score
    ON signals (signal_score DESC);

CREATE TABLE IF NOT EXISTS corridor_media (
    place_key TEXT PRIMARY KEY,
    county_name TEXT NOT NULL,
    corridor TEXT NOT NULL,
    image_url TEXT NOT NULL,
    commons_page_url TEXT NOT NULL,
    title TEXT NOT NULL,
    caption TEXT,
    author TEXT,
    license_name TEXT,
    date_taken TEXT,
    fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS photo_comparisons (
    slug TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    county_name TEXT NOT NULL,
    corridor TEXT NOT NULL,
    lat REAL,
    lon REAL,
    before_year TEXT NOT NULL,
    before_label TEXT NOT NULL,
    before_image_url TEXT NOT NULL,
    before_credit TEXT,
    before_source_url TEXT,
    after_year TEXT NOT NULL,
    after_label TEXT NOT NULL,
    after_image_url TEXT NOT NULL,
    after_credit TEXT,
    after_source_url TEXT,
    story TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def format_iso_week(target_date: date | None = None) -> str:
    """Return ISO week issue identifier formatted as 'YYYY-Www'."""
    iso = (target_date or date.today()).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


class StoredSignal(BaseModel):
    """Hydrated signal record read back from SQLite."""

    id: int
    county_slug: str
    county_name: str
    body_id: int
    body_name: str
    event_id: int
    event_date: str
    event_item_id: int
    matter_id: int | None = None
    matter_file: str | None = None
    content_hash: str
    is_update: bool = False
    previous_hash: str | None = None
    previous_headline: str | None = None
    previous_contract_value_usd: float | None = None
    previous_summary: str | None = None
    matched_keywords: list[str] = Field(default_factory=list)
    source_url: str | None = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    category: str
    signal_score: int
    headline: str
    apns: list[str] = Field(default_factory=list)
    zoning_change: str | None = None
    contract_value_usd: float | None = None
    key_entities: list[str] = Field(default_factory=list)
    summary: str
    hearing_or_bid_date: str | None = None
    contract_end_date: str | None = None
    is_consent_calendar: bool = False
    source_quote: str
    raw_title: str
    image_url: str | None = None
    image_credit: str | None = None
    reference_url: str | None = None
    lat: float | None = None
    lon: float | None = None
    published_in_issue: str | None = None
    created_at: str
    updated_at: str

    @property
    def display_headline(self) -> str:
        """Headline prefixed with [UPDATE] when the matter changed since prior ingestion."""
        if self.is_update and not self.headline.startswith("[UPDATE]"):
            return f"[UPDATE] {self.headline}"
        return self.headline


class SignalStore:
    """SQLite store for deduplicated municipal intelligence signals."""

    def __init__(self, db_path: str | Path = "data/signals.db") -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self.init_db()

    def close(self) -> None:
        try:
            self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        except sqlite3.Error:
            pass
        self._conn.close()

    def __enter__(self) -> SignalStore:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def init_db(self) -> None:
        """Create tables/indexes and run idempotent column migrations on existing DBs."""
        with self._conn:
            self._conn.executescript(SCHEMA_SQL)
            existing_cols = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(signals)").fetchall()
            }
            if "published_in_issue" not in existing_cols:
                self._conn.execute("ALTER TABLE signals ADD COLUMN published_in_issue TEXT")
            if "contract_end_date" not in existing_cols:
                self._conn.execute("ALTER TABLE signals ADD COLUMN contract_end_date TEXT")
            if "is_consent_calendar" not in existing_cols:
                self._conn.execute(
                    "ALTER TABLE signals ADD COLUMN is_consent_calendar INTEGER NOT NULL DEFAULT 0"
                )
            if "image_url" not in existing_cols:
                self._conn.execute("ALTER TABLE signals ADD COLUMN image_url TEXT")
            if "image_credit" not in existing_cols:
                self._conn.execute("ALTER TABLE signals ADD COLUMN image_credit TEXT")
            if "reference_url" not in existing_cols:
                self._conn.execute("ALTER TABLE signals ADD COLUMN reference_url TEXT")
            if "lat" not in existing_cols:
                self._conn.execute("ALTER TABLE signals ADD COLUMN lat REAL")
            if "lon" not in existing_cols:
                self._conn.execute("ALTER TABLE signals ADD COLUMN lon REAL")
            self._conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_signals_published_issue
                    ON signals (published_in_issue)
                """
            )

    def check_dedup_status(
        self,
        content_hash: str,
        county_slug: str,
        matter_id: int | None,
    ) -> tuple[DedupStatus, str | None]:
        """Determine whether an item is a duplicate, an [UPDATE] to an existing matter, or new."""
        cur = self._conn.execute(
            "SELECT id FROM signals WHERE content_hash = ? LIMIT 1",
            (content_hash,),
        )
        if cur.fetchone() is not None:
            return ("duplicate", None)

        if matter_id is not None:
            cur = self._conn.execute(
                """
                SELECT content_hash
                FROM signals
                WHERE county_slug = ? AND matter_id = ?
                ORDER BY id DESC
                LIMIT 1
                """,
                (county_slug, matter_id),
            )
            existing = cur.fetchone()
            if existing is not None:
                return ("update", str(existing["content_hash"]))

        return ("new", None)

    def save_signal(
        self,
        item: AgendaItem,
        signal: MunicipalSignal,
        content_hash: str,
        matched_keywords: list[str],
        image_url: str | None = None,
        image_credit: str | None = None,
        reference_url: str | None = None,
    ) -> tuple[DedupStatus, int | None]:
        """Insert a signal if not already stored, flagging [UPDATE] when matter_id has a new hash."""
        status, previous_hash = self.check_dedup_status(
            content_hash=content_hash,
            county_slug=item.county_slug,
            matter_id=item.matter_id,
        )
        if status == "duplicate":
            return ("duplicate", None)

        is_update = status == "update"
        now_iso = datetime.now(timezone.utc).isoformat()
        attachments_payload = [att.model_dump() for att in item.attachments]

        with self._conn:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO signals (
                    county_slug, county_name, body_id, body_name,
                    event_id, event_date, event_item_id, matter_id, matter_file,
                    content_hash, is_update, previous_hash,
                    matched_keywords_json, source_url, attachments_json,
                    category, signal_score, headline, apns_json, zoning_change,
                    contract_value_usd, key_entities_json, summary,
                    hearing_or_bid_date, contract_end_date, is_consent_calendar,
                    source_quote, raw_title,
                    image_url, image_credit, reference_url,
                    published_in_issue, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    NULL, ?, ?
                )
                """,
                (
                    item.county_slug,
                    item.county_name,
                    item.body_id,
                    item.body_name,
                    item.event_id,
                    item.event_date,
                    item.event_item_id,
                    item.matter_id,
                    item.matter_file,
                    content_hash,
                    1 if is_update else 0,
                    previous_hash,
                    json.dumps(matched_keywords),
                    item.source_url,
                    json.dumps(attachments_payload),
                    signal.category,
                    int(signal.signal_score),
                    signal.headline,
                    json.dumps(signal.apns),
                    signal.zoning_change,
                    signal.contract_value_usd,
                    json.dumps(signal.key_entities),
                    signal.summary,
                    signal.hearing_or_bid_date,
                    signal.contract_end_date,
                    1 if item.is_consent_calendar else 0,
                    signal.source_quote,
                    item.title,
                    image_url,
                    image_credit,
                    reference_url,
                    now_iso,
                    now_iso,
                ),
            )
            if cur.rowcount == 0:
                return ("duplicate", None)
            return (status, cur.lastrowid)

    @staticmethod
    def _row_to_signal(row: sqlite3.Row) -> StoredSignal:
        keys = set(row.keys())
        return StoredSignal(
            id=row["id"],
            county_slug=row["county_slug"],
            county_name=row["county_name"],
            body_id=row["body_id"],
            body_name=row["body_name"],
            event_id=row["event_id"],
            event_date=row["event_date"],
            event_item_id=row["event_item_id"],
            matter_id=row["matter_id"],
            matter_file=row["matter_file"],
            content_hash=row["content_hash"],
            is_update=bool(row["is_update"]),
            previous_hash=row["previous_hash"],
            previous_headline=row["previous_headline"] if "previous_headline" in keys else None,
            previous_contract_value_usd=(
                row["previous_contract_value_usd"]
                if "previous_contract_value_usd" in keys
                else None
            ),
            previous_summary=row["previous_summary"] if "previous_summary" in keys else None,
            matched_keywords=json.loads(row["matched_keywords_json"] or "[]"),
            source_url=row["source_url"],
            attachments=json.loads(row["attachments_json"] or "[]"),
            category=row["category"],
            signal_score=row["signal_score"],
            headline=row["headline"],
            apns=json.loads(row["apns_json"] or "[]"),
            zoning_change=row["zoning_change"],
            contract_value_usd=row["contract_value_usd"],
            key_entities=json.loads(row["key_entities_json"] or "[]"),
            summary=row["summary"],
            hearing_or_bid_date=row["hearing_or_bid_date"],
            contract_end_date=row["contract_end_date"] if "contract_end_date" in keys else None,
            is_consent_calendar=(
                bool(row["is_consent_calendar"]) if "is_consent_calendar" in keys else False
            ),
            source_quote=row["source_quote"],
            raw_title=row["raw_title"],
            image_url=row["image_url"] if "image_url" in keys else None,
            image_credit=row["image_credit"] if "image_credit" in keys else None,
            reference_url=row["reference_url"] if "reference_url" in keys else None,
            lat=float(row["lat"]) if "lat" in keys and row["lat"] is not None else None,
            lon=float(row["lon"]) if "lon" in keys and row["lon"] is not None else None,
            published_in_issue=row["published_in_issue"] if "published_in_issue" in keys else None,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_signals_since(
        self,
        start_date: str,
        min_score: int = 1,
        latest_per_matter: bool = True,
        include_published: bool = False,
        include_updates: bool = False,
    ) -> list[StoredSignal]:
        """Fetch stored signals with event_date >= start_date, sorted by score then date.

        When `include_published=False` (default), restricts results to unpublished rows
        (`published_in_issue IS NULL`). When `include_updates=True`, includes any `[UPDATE]`
        row regardless of `min_score`.
        """
        where_clauses = ["s.event_date >= ?"]
        params: list[Any] = [start_date]

        if include_updates:
            where_clauses.append("(s.signal_score >= ? OR s.is_update = 1)")
        else:
            where_clauses.append("s.signal_score >= ?")
        params.append(min_score)

        if not include_published:
            where_clauses.append("s.published_in_issue IS NULL")

        if latest_per_matter:
            where_clauses.append(
                """
                (
                    s.matter_id IS NULL
                    OR s.id = (
                        SELECT MAX(s2.id)
                        FROM signals s2
                        WHERE s2.county_slug = s.county_slug
                          AND s2.matter_id = s.matter_id
                    )
                )
                """
            )

        where_sql = "\n  AND ".join(where_clauses)
        query = f"""
        SELECT
            s.*,
            prev.headline AS previous_headline,
            prev.contract_value_usd AS previous_contract_value_usd,
            prev.summary AS previous_summary
        FROM signals s
        LEFT JOIN signals prev
            ON prev.content_hash = s.previous_hash
        WHERE {where_sql}
        ORDER BY s.signal_score DESC, s.is_update DESC, s.event_date DESC, s.id DESC
        """
        rows = self._conn.execute(query, params).fetchall()
        return [self._row_to_signal(r) for r in rows]

    def get_archive_signals(
        self,
        min_score: int = 7,
        latest_per_matter: bool = True,
    ) -> list[StoredSignal]:
        """Fetch all archive signals with signal_score >= min_score, ordered newest first."""
        where_clauses = ["s.signal_score >= ?"]
        if latest_per_matter:
            where_clauses.append(
                """
                (
                    s.matter_id IS NULL
                    OR s.id = (
                        SELECT MAX(s2.id)
                        FROM signals s2
                        WHERE s2.county_slug = s.county_slug
                          AND s2.matter_id = s.matter_id
                    )
                )
                """
            )
        where_sql = "\n  AND ".join(where_clauses)
        query = f"""
        SELECT
            s.*,
            prev.headline AS previous_headline,
            prev.contract_value_usd AS previous_contract_value_usd,
            prev.summary AS previous_summary
        FROM signals s
        LEFT JOIN signals prev
            ON prev.content_hash = s.previous_hash
        WHERE {where_sql}
        ORDER BY s.event_date DESC, s.signal_score DESC, s.id DESC
        """
        rows = self._conn.execute(query, (min_score,)).fetchall()
        return [self._row_to_signal(r) for r in rows]

    def get_chronicle_signals(self, min_score: int = 4) -> list[StoredSignal]:
        """Fetch place-evolution signals (land use, infrastructure, environment, civic facilities) newest first."""
        query = """
        SELECT
            s.*,
            prev.headline AS previous_headline,
            prev.contract_value_usd AS previous_contract_value_usd,
            prev.summary AS previous_summary
        FROM signals s
        LEFT JOIN signals prev
            ON prev.content_hash = s.previous_hash
        WHERE s.signal_score >= ?
          AND (
              s.category IN (
                  'Zoning / Land Use',
                  'Commercial Development',
                  'Public Works / Infrastructure',
                  'Environmental / CEQA'
              )
              OR (
                  s.signal_score >= 7
                  AND (
                      LOWER(s.headline) LIKE '%solar%'
                      OR LOWER(s.headline) LIKE '%building%'
                      OR LOWER(s.headline) LIKE '%housing%'
                      OR LOWER(s.headline) LIKE '%bridge%'
                      OR LOWER(s.headline) LIKE '%road%'
                      OR LOWER(s.headline) LIKE '%park%'
                  )
              )
          )
          AND (
              s.matter_id IS NULL
              OR s.id = (
                  SELECT MAX(s2.id)
                  FROM signals s2
                  WHERE s2.county_slug = s.county_slug
                    AND s2.matter_id = s.matter_id
              )
          )
        ORDER BY s.event_date DESC, s.signal_score DESC, s.id DESC
        """
        rows = self._conn.execute(query, (min_score,)).fetchall()
        return [self._row_to_signal(r) for r in rows]

    def stamp_published(self, signal_ids: list[int], issue_id: str) -> int:
        """Stamp `published_in_issue = issue_id` on the specified unpublished signal IDs."""
        unique_ids = sorted({int(sid) for sid in signal_ids})
        if not unique_ids:
            return 0

        now_iso = datetime.now(timezone.utc).isoformat()
        placeholders = ",".join("?" for _ in unique_ids)
        with self._conn:
            cur = self._conn.execute(
                f"""
                UPDATE signals
                SET published_in_issue = ?, updated_at = ?
                WHERE id IN ({placeholders})
                  AND published_in_issue IS NULL
                """,
                [issue_id, now_iso, *unique_ids],
            )
            return cur.rowcount

    def get_stats(self) -> dict[str, int]:
        """Return aggregate row counts from the SQLite database."""
        row = self._conn.execute(
            """
            SELECT
                COUNT(*) AS total_rows,
                SUM(CASE WHEN is_update = 1 THEN 1 ELSE 0 END) AS update_rows,
                SUM(CASE WHEN signal_score >= 7 THEN 1 ELSE 0 END) AS high_signal_rows,
                SUM(CASE WHEN published_in_issue IS NOT NULL THEN 1 ELSE 0 END) AS published_rows,
                SUM(CASE WHEN published_in_issue IS NULL THEN 1 ELSE 0 END) AS unpublished_rows
            FROM signals
            """
        ).fetchone()
        return {
            "total_rows": int(row["total_rows"] or 0),
            "update_rows": int(row["update_rows"] or 0),
            "high_signal_rows": int(row["high_signal_rows"] or 0),
            "published_rows": int(row["published_rows"] or 0),
            "unpublished_rows": int(row["unpublished_rows"] or 0),
        }

    def upsert_corridor_media(
        self,
        place_key: str,
        county_name: str,
        corridor: str,
        image_url: str,
        commons_page_url: str,
        title: str,
        caption: str | None = None,
        author: str | None = None,
        license_name: str | None = None,
        date_taken: str | None = None,
    ) -> None:
        """Store or update an attributed Wikimedia Commons photo for a county/corridor."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO corridor_media (
                    place_key, county_name, corridor, image_url, commons_page_url,
                    title, caption, author, license_name, date_taken, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(place_key) DO UPDATE SET
                    image_url = excluded.image_url,
                    commons_page_url = excluded.commons_page_url,
                    title = excluded.title,
                    caption = excluded.caption,
                    author = excluded.author,
                    license_name = excluded.license_name,
                    date_taken = excluded.date_taken,
                    fetched_at = excluded.fetched_at
                """,
                (
                    place_key,
                    county_name,
                    corridor,
                    image_url,
                    commons_page_url,
                    title,
                    caption,
                    author,
                    license_name,
                    date_taken,
                    now_iso,
                ),
            )

    def get_all_corridor_media(self) -> dict[str, dict[str, Any]]:
        """Return {place_key: media_dict} for all cached corridor archival photographs."""
        rows = self._conn.execute("SELECT * FROM corridor_media").fetchall()
        return {
            str(r["place_key"]): {
                "place_key": r["place_key"],
                "county_name": r["county_name"],
                "corridor": r["corridor"],
                "image_url": r["image_url"],
                "commons_page_url": r["commons_page_url"],
                "title": r["title"],
                "caption": r["caption"],
                "author": r["author"],
                "license_name": r["license_name"],
                "date_taken": r["date_taken"],
            }
            for r in rows
        }

    def update_signal_coords(self, coords: list[tuple[float, float, int]]) -> int:
        """Batch-update (lat, lon, id) coordinates on existing signals without touching published_in_issue."""
        if not coords:
            return 0
        with self._conn:
            cur = self._conn.executemany(
                "UPDATE signals SET lat = ?, lon = ? WHERE id = ?",
                coords,
            )
            return cur.rowcount

    def upsert_photo_comparison(
        self,
        *,
        slug: str,
        title: str,
        county_name: str,
        corridor: str,
        lat: float | None,
        lon: float | None,
        before_year: str,
        before_label: str,
        before_image_url: str,
        before_credit: str,
        before_source_url: str,
        after_year: str,
        after_label: str,
        after_image_url: str,
        after_credit: str,
        after_source_url: str,
        story: str,
    ) -> None:
        """Store or update a Before/After archival photography comparison pair."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO photo_comparisons (
                    slug, title, county_name, corridor, lat, lon,
                    before_year, before_label, before_image_url, before_credit, before_source_url,
                    after_year, after_label, after_image_url, after_credit, after_source_url,
                    story, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(slug) DO UPDATE SET
                    title = excluded.title,
                    county_name = excluded.county_name,
                    corridor = excluded.corridor,
                    lat = excluded.lat,
                    lon = excluded.lon,
                    before_year = excluded.before_year,
                    before_label = excluded.before_label,
                    before_image_url = excluded.before_image_url,
                    before_credit = excluded.before_credit,
                    before_source_url = excluded.before_source_url,
                    after_year = excluded.after_year,
                    after_label = excluded.after_label,
                    after_image_url = excluded.after_image_url,
                    after_credit = excluded.after_credit,
                    after_source_url = excluded.after_source_url,
                    story = excluded.story,
                    updated_at = excluded.updated_at
                """,
                (
                    slug,
                    title,
                    county_name,
                    corridor,
                    lat,
                    lon,
                    before_year,
                    before_label,
                    before_image_url,
                    before_credit,
                    before_source_url,
                    after_year,
                    after_label,
                    after_image_url,
                    after_credit,
                    after_source_url,
                    story,
                    now_iso,
                ),
            )

    def get_all_photo_comparisons(self) -> list[dict[str, Any]]:
        """Return all Before/After archival photography comparison pairs."""
        rows = self._conn.execute(
            "SELECT * FROM photo_comparisons ORDER BY slug ASC"
        ).fetchall()
        return [dict(r) for r in rows]
