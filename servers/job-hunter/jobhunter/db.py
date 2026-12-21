"""SQLite WAL state store for jobs, sightings, evaluations, drafts, and app_state."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from .dedup import (
    canonical_fingerprint,
    jaccard_similarity,
    normalize_employer,
    strip_city_from_title,
    tokenize_body,
)
from .models import FilterResult, JobAd


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS app_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint TEXT NOT NULL,
    employer_raw TEXT NOT NULL,
    employer_norm TEXT NOT NULL,
    title_raw TEXT NOT NULL,
    title_norm TEXT NOT NULL,
    description_snapshot TEXT NOT NULL,
    locations_json TEXT NOT NULL,
    location_tier TEXT NOT NULL,
    work_mode TEXT NOT NULL,
    ad_language TEXT NOT NULL,
    matched_keywords_json TEXT NOT NULL,
    fluent_swedish_flag INTEGER NOT NULL DEFAULT 0,
    b_license_required INTEGER NOT NULL DEFAULT 0,
    driving_license_required_api INTEGER NOT NULL DEFAULT 0,
    raw_must_have_languages_json TEXT NOT NULL DEFAULT '[]',
    raw_must_have_skills_json TEXT NOT NULL DEFAULT '[]',
    primary_apply_url TEXT NOT NULL DEFAULT '',
    primary_webpage_url TEXT NOT NULL DEFAULT '',
    application_email TEXT NOT NULL DEFAULT '',
    latest_deadline TEXT NOT NULL DEFAULT '',
    deadline_refreshed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    reject_reason TEXT,
    fit_score INTEGER,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    tg_message_id INTEGER,
    notified_at TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    applied_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_emp_title
    ON jobs (employer_norm, title_norm);

CREATE INDEX IF NOT EXISTS idx_jobs_status_updated
    ON jobs (status, updated_at);

CREATE TABLE IF NOT EXISTS job_sightings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    headline TEXT NOT NULL,
    description TEXT NOT NULL,
    municipality TEXT NOT NULL DEFAULT '',
    region TEXT NOT NULL DEFAULT '',
    apply_url TEXT NOT NULL DEFAULT '',
    webpage_url TEXT NOT NULL DEFAULT '',
    application_email TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    deadline_at TEXT NOT NULL DEFAULT '',
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS evaluations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    stage TEXT NOT NULL,
    model TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    fit_score INTEGER NOT NULL,
    ad_language TEXT NOT NULL,
    result_json TEXT NOT NULL,
    warnings_json TEXT NOT NULL DEFAULT '[]',
    latency_s REAL NOT NULL DEFAULT 0.0,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_evaluations_job_id
    ON evaluations (job_id, id DESC);

CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    language TEXT NOT NULL,
    model TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    cv_pdf_path TEXT,
    cl_pdf_path TEXT,
    cv_pages INTEGER,
    cl_pages INTEGER,
    overflow_warning INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""

HUMAN_MARKABLE_STATUSES = frozenset({"applied", "skipped", "shortlisted"})
SUPPRESSIBLE_STATUSES = frozenset({"skipped", "filtered_out", "low_score"})
ACTIVE_STATUSES = frozenset({"queued_score", "queued_draft", "drafted", "error"})
CLONE_JACCARD_THRESHOLD = 0.80


def _iso_utc(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    val = raw.strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(val)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_deadline_extended(old_raw: str, new_raw: str) -> bool:
    if not new_raw.strip():
        return False
    if not old_raw.strip():
        return False
    old_dt = parse_iso_utc(old_raw)
    new_dt = parse_iso_utc(new_raw)
    if old_dt is not None and new_dt is not None:
        return new_dt > old_dt
    return new_raw.strip() > old_raw.strip()


def _merge_locations(existing_json: str, city: str) -> list[str]:
    try:
        items = json.loads(existing_json)
        locations = [str(x) for x in items if str(x).strip()] if isinstance(items, list) else []
    except json.JSONDecodeError:
        locations = []
    cleaned = city.strip()
    if cleaned and cleaned.lower() not in {loc.lower() for loc in locations}:
        locations.append(cleaned)
    return locations


class JobStore:
    """Thin WAL-mode SQLite persistence wrapper for job-hunter."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL;")
        self.conn.execute("PRAGMA busy_timeout=10000;")
        self.conn.execute("PRAGMA foreign_keys=ON;")
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "JobStore":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def get_state(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM app_state WHERE key = ?",
            (key,),
        ).fetchone()
        return str(row["value"]) if row is not None else default

    def set_state(self, key: str, value: str, now_utc: datetime | None = None) -> None:
        ts = _iso_utc(now_utc or datetime.now(timezone.utc))
        self.conn.execute(
            """
            INSERT INTO app_state (key, value, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, str(value), ts),
        )
        self.conn.commit()

    def _insert_sighting(
        self,
        job_id: int,
        ad: JobAd,
        ts: str,
    ) -> None:
        self.conn.execute(
            """
            INSERT INTO job_sightings (
                job_id, source, external_id, headline, description,
                municipality, region, apply_url, webpage_url, application_email,
                published_at, deadline_at, first_seen_at, last_seen_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                ad.source,
                ad.external_id,
                ad.headline,
                ad.description,
                ad.municipality,
                ad.region,
                ad.apply_url,
                ad.webpage_url,
                ad.application_email,
                ad.published_at,
                ad.application_deadline,
                ts,
                ts,
            ),
        )

    def upsert_ingested_ad(
        self,
        ad: JobAd,
        filt: FilterResult,
        now_utc: datetime | None = None,
        suppress_days: int = 60,
    ) -> tuple[int, str]:
        """Insert or merge an ingested job ad, returning (job_id, outcome_tag)."""
        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        ts = _iso_utc(now)

        # 1. Exact (source, external_id) hit.
        existing = self.conn.execute(
            "SELECT id, job_id FROM job_sightings WHERE source = ? AND external_id = ?",
            (ad.source, ad.external_id),
        ).fetchone()
        if existing is not None:
            job_id = int(existing["job_id"])
            self.conn.execute(
                "UPDATE job_sightings SET last_seen_at = ? WHERE id = ?",
                (ts, int(existing["id"])),
            )
            self.conn.execute(
                "UPDATE jobs SET last_seen_at = ?, updated_at = ? WHERE id = ?",
                (ts, ts, job_id),
            )
            self.conn.commit()
            return job_id, "seen_exact"

        # 2. Candidate canonical role match (multi-city clone or repost).
        employer_norm = normalize_employer(ad.employer)
        title_norm = strip_city_from_title(ad.headline, ad.municipality)
        new_tokens = tokenize_body(ad.description)
        city_label = ad.municipality or filt.location_city

        candidates = self.conn.execute(
            """
            SELECT * FROM jobs
            WHERE employer_norm = ? AND title_norm = ?
            ORDER BY last_seen_at DESC
            LIMIT 10
            """,
            (employer_norm, title_norm),
        ).fetchall()

        matched: sqlite3.Row | None = None
        for cand in candidates:
            sim = jaccard_similarity(new_tokens, tokenize_body(cand["description_snapshot"]))
            if sim >= CLONE_JACCARD_THRESHOLD:
                matched = cand
                break

        if matched is not None:
            job_id = int(matched["id"])
            self._insert_sighting(job_id, ad, ts)
            merged_locs = _merge_locations(matched["locations_json"], city_label)
            new_tier = (
                "priority"
                if matched["location_tier"] == "priority" or filt.location_tier == "priority"
                else "other_sweden"
            )
            old_deadline = str(matched["latest_deadline"] or "")
            new_deadline = ad.application_deadline.strip()
            deadline_ext = _is_deadline_extended(old_deadline, new_deadline)
            best_deadline = new_deadline if (deadline_ext or not old_deadline) else old_deadline
            status = str(matched["status"])
            prev_last_seen = parse_iso_utc(matched["last_seen_at"]) or now

            if status == "applied":
                self.conn.execute(
                    """
                    UPDATE jobs
                    SET locations_json = ?, location_tier = ?, latest_deadline = ?,
                        last_seen_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (json.dumps(merged_locs, ensure_ascii=False), new_tier, best_deadline, ts, ts, job_id),
                )
                self.conn.commit()
                return job_id, "merged_applied"

            if status == "shortlisted":
                refreshed = 1 if (matched["deadline_refreshed"] or deadline_ext) else 0
                self.conn.execute(
                    """
                    UPDATE jobs
                    SET locations_json = ?, location_tier = ?, latest_deadline = ?,
                        deadline_refreshed = ?, last_seen_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        json.dumps(merged_locs, ensure_ascii=False),
                        new_tier,
                        best_deadline,
                        refreshed,
                        ts,
                        ts,
                        job_id,
                    ),
                )
                self.conn.commit()
                return job_id, ("merged_deadline_extended" if deadline_ext else "merged_shortlisted")

            if status in ACTIVE_STATUSES:
                self.conn.execute(
                    """
                    UPDATE jobs
                    SET locations_json = ?, location_tier = ?, latest_deadline = ?,
                        last_seen_at = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (json.dumps(merged_locs, ensure_ascii=False), new_tier, best_deadline, ts, ts, job_id),
                )
                self.conn.commit()
                return job_id, "merged_active"

            if status in SUPPRESSIBLE_STATUSES:
                elapsed = now - prev_last_seen
                if elapsed >= timedelta(days=suppress_days) and filt.accepted:
                    fp = canonical_fingerprint(employer_norm, title_norm, ad.description)
                    self.conn.execute(
                        """
                        UPDATE jobs
                        SET fingerprint = ?, title_raw = ?, description_snapshot = ?,
                            locations_json = ?, location_tier = ?, work_mode = ?,
                            ad_language = ?, matched_keywords_json = ?,
                            fluent_swedish_flag = ?, b_license_required = ?,
                            driving_license_required_api = ?,
                            raw_must_have_languages_json = ?, raw_must_have_skills_json = ?,
                            primary_apply_url = ?, primary_webpage_url = ?,
                            application_email = ?, latest_deadline = ?,
                            deadline_refreshed = 0, status = 'queued_score',
                            reject_reason = NULL, fit_score = NULL, attempts = 0,
                            last_error = NULL, tg_message_id = NULL, notified_at = NULL,
                            last_seen_at = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            fp,
                            ad.headline,
                            ad.description,
                            json.dumps(merged_locs, ensure_ascii=False),
                            filt.location_tier if filt.location_tier == "priority" else new_tier,
                            filt.work_mode,
                            filt.ad_language_guess,
                            json.dumps(filt.matched_keywords, ensure_ascii=False),
                            1 if filt.fluent_swedish_flag else 0,
                            1 if filt.b_license_required else 0,
                            1 if ad.driving_license_required else 0,
                            json.dumps(ad.raw_must_have_languages, ensure_ascii=False),
                            json.dumps(ad.raw_must_have_skills, ensure_ascii=False),
                            ad.apply_url,
                            ad.webpage_url,
                            ad.application_email,
                            best_deadline,
                            ts,
                            ts,
                            job_id,
                        ),
                    )
                    self.conn.commit()
                    return job_id, "reopened_repost"

                # Keep jobs.last_seen_at anchored to the previous decision cycle so
                # suppressed reposts do not perpetually reset the 60-day suppression clock.
                self.conn.execute(
                    """
                    UPDATE jobs
                    SET locations_json = ?, location_tier = ?, latest_deadline = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (json.dumps(merged_locs, ensure_ascii=False), new_tier, best_deadline, ts, job_id),
                )
                self.conn.commit()
                return job_id, "suppressed_repost"

        # 3. Brand-new canonical job.
        fp = canonical_fingerprint(employer_norm, title_norm, ad.description)
        initial_status = "queued_score" if filt.accepted else "filtered_out"
        locations = [city_label] if city_label else ["Unknown"]
        cur = self.conn.execute(
            """
            INSERT INTO jobs (
                fingerprint, employer_raw, employer_norm, title_raw, title_norm,
                description_snapshot, locations_json, location_tier, work_mode,
                ad_language, matched_keywords_json, fluent_swedish_flag,
                b_license_required, driving_license_required_api,
                raw_must_have_languages_json, raw_must_have_skills_json,
                primary_apply_url, primary_webpage_url, application_email,
                latest_deadline, deadline_refreshed, status, reject_reason,
                first_seen_at, last_seen_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
            """,
            (
                fp,
                ad.employer,
                employer_norm,
                ad.headline,
                title_norm,
                ad.description,
                json.dumps(locations, ensure_ascii=False),
                filt.location_tier,
                filt.work_mode,
                filt.ad_language_guess,
                json.dumps(filt.matched_keywords, ensure_ascii=False),
                1 if filt.fluent_swedish_flag else 0,
                1 if filt.b_license_required else 0,
                1 if ad.driving_license_required else 0,
                json.dumps(ad.raw_must_have_languages, ensure_ascii=False),
                json.dumps(ad.raw_must_have_skills, ensure_ascii=False),
                ad.apply_url,
                ad.webpage_url,
                ad.application_email,
                ad.application_deadline,
                initial_status,
                filt.reject_reason,
                ts,
                ts,
                ts,
            ),
        )
        job_id = int(cur.lastrowid)
        self._insert_sighting(job_id, ad, ts)
        self.conn.commit()
        return job_id, ("new_queued" if filt.accepted else "new_filtered_out")

    def fetch_queued_for_scoring(self, limit: int = 40) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'queued_score'
            ORDER BY
                CASE WHEN location_tier = 'priority' THEN 0 ELSE 1 END ASC,
                first_seen_at DESC,
                id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def oldest_queued_score_time(self) -> datetime | None:
        row = self.conn.execute(
            "SELECT MIN(updated_at) AS oldest FROM jobs WHERE status IN ('queued_score', 'queued_draft')"
        ).fetchone()
        if row is None or not row["oldest"]:
            return None
        return parse_iso_utc(str(row["oldest"]))

    def record_stage1_result(
        self,
        job_id: int,
        model: str,
        prompt_version: str,
        data: dict[str, Any],
        warnings: list[str],
        latency_s: float,
        prompt_tokens: int | None,
        completion_tokens: int | None,
        shortlist_min_score: int,
        now_utc: datetime | None = None,
    ) -> str:
        ts = _iso_utc(now_utc or datetime.now(timezone.utc))
        fit_score = int(data["fit_score"])
        ad_lang = str(data["ad_language"])
        new_status = "shortlisted" if fit_score >= shortlist_min_score else "low_score"

        self.conn.execute(
            """
            INSERT INTO evaluations (
                job_id, stage, model, prompt_version, fit_score, ad_language,
                result_json, warnings_json, latency_s, prompt_tokens,
                completion_tokens, created_at
            )
            VALUES (?, 'stage1', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                model,
                prompt_version,
                fit_score,
                ad_lang,
                json.dumps(data, ensure_ascii=False),
                json.dumps(warnings, ensure_ascii=False),
                latency_s,
                prompt_tokens,
                completion_tokens,
                ts,
            ),
        )
        self.conn.execute(
            """
            UPDATE jobs
            SET fit_score = ?, ad_language = ?, status = ?,
                last_error = NULL, updated_at = ?
            WHERE id = ?
            """,
            (fit_score, ad_lang, new_status, ts, job_id),
        )
        self.conn.commit()
        return new_status

    def record_score_failure(
        self,
        job_id: int,
        error_msg: str,
        max_attempts: int = 3,
        now_utc: datetime | None = None,
    ) -> str:
        ts = _iso_utc(now_utc or datetime.now(timezone.utc))
        row = self.conn.execute(
            "SELECT attempts FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        attempts = (int(row["attempts"]) if row is not None else 0) + 1
        new_status = "error" if attempts >= max_attempts else "queued_score"
        self.conn.execute(
            """
            UPDATE jobs
            SET attempts = ?, last_error = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (attempts, error_msg[:1000], new_status, ts, job_id),
        )
        self.conn.commit()
        return new_status

    def fetch_unnotified_shortlisted(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT j.*, e.result_json AS eval_result_json
            FROM jobs j
            LEFT JOIN evaluations e
              ON e.id = (
                  SELECT MAX(id) FROM evaluations
                  WHERE job_id = j.id AND stage = 'stage1'
              )
            WHERE j.status IN ('shortlisted', 'queued_draft') AND j.notified_at IS NULL
            ORDER BY j.fit_score DESC, j.id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def queue_draft(
        self,
        job_id: int,
        now_utc: datetime | None = None,
    ) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        ts = _iso_utc(now_utc or datetime.now(timezone.utc))
        self.conn.execute(
            """
            UPDATE jobs
            SET status = 'queued_draft', attempts = 0, last_error = NULL, updated_at = ?
            WHERE id = ?
            """,
            (ts, job_id),
        )
        self.conn.commit()
        updated = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(updated) if updated is not None else None

    def count_drafts_today(self, now_utc: datetime | None = None) -> int:
        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        day_start = now.astimezone(timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        row = self.conn.execute(
            "SELECT COUNT(*) AS cnt FROM drafts WHERE created_at >= ?",
            (_iso_utc(day_start),),
        ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def fetch_queued_for_drafting(self, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT j.*, e.result_json AS eval_result_json
            FROM jobs j
            LEFT JOIN evaluations e
              ON e.id = (
                  SELECT MAX(id) FROM evaluations
                  WHERE job_id = j.id AND stage = 'stage1'
              )
            WHERE j.status = 'queued_draft'
            ORDER BY COALESCE(j.fit_score, 0) DESC, j.id ASC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    def fetch_job_with_eval(self, job_id: int) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT j.*, e.result_json AS eval_result_json
            FROM jobs j
            LEFT JOIN evaluations e
              ON e.id = (
                  SELECT MAX(id) FROM evaluations
                  WHERE job_id = j.id AND stage = 'stage1'
              )
            WHERE j.id = ?
            """,
            (job_id,),
        ).fetchone()
        return dict(row) if row is not None else None

    def record_draft_result(
        self,
        job_id: int,
        language: str,
        model: str,
        payload_dict: dict[str, Any],
        cv_pdf_path: str,
        cl_pdf_path: str,
        cv_pages: int,
        cl_pages: int,
        overflow_warning: bool,
        now_utc: datetime | None = None,
    ) -> int:
        ts = _iso_utc(now_utc or datetime.now(timezone.utc))
        cur = self.conn.execute(
            """
            INSERT INTO drafts (
                job_id, language, model, payload_json,
                cv_pdf_path, cl_pdf_path, cv_pages, cl_pages,
                overflow_warning, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                job_id,
                language,
                model,
                json.dumps(payload_dict, ensure_ascii=False),
                cv_pdf_path,
                cl_pdf_path,
                cv_pages,
                cl_pages,
                1 if overflow_warning else 0,
                ts,
            ),
        )
        draft_id = int(cur.lastrowid)
        self.conn.execute(
            """
            UPDATE jobs
            SET status = 'drafted', attempts = 0, last_error = NULL, updated_at = ?
            WHERE id = ?
            """,
            (ts, job_id),
        )
        self.conn.commit()
        return draft_id

    def record_draft_failure(
        self,
        job_id: int,
        error_msg: str,
        max_attempts: int = 2,
        now_utc: datetime | None = None,
    ) -> str:
        ts = _iso_utc(now_utc or datetime.now(timezone.utc))
        row = self.conn.execute(
            "SELECT attempts FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        attempts = (int(row["attempts"]) if row is not None else 0) + 1
        new_status = "shortlisted" if attempts >= max_attempts else "queued_draft"
        self.conn.execute(
            """
            UPDATE jobs
            SET attempts = ?, last_error = ?, status = ?, updated_at = ?
            WHERE id = ?
            """,
            (attempts, error_msg[:1000], new_status, ts, job_id),
        )
        self.conn.commit()
        return new_status

    def mark_notified(
        self,
        job_id: int,
        tg_message_id: int | None,
        now_utc: datetime | None = None,
    ) -> None:
        ts = _iso_utc(now_utc or datetime.now(timezone.utc))
        self.conn.execute(
            """
            UPDATE jobs
            SET notified_at = ?, tg_message_id = ?, updated_at = ?
            WHERE id = ?
            """,
            (ts, tg_message_id, ts, job_id),
        )
        self.conn.commit()

    def fetch_deadline_refreshed_shortlisted(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM jobs
            WHERE status = 'shortlisted'
              AND deadline_refreshed = 1
              AND notified_at IS NOT NULL
            ORDER BY id ASC
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def clear_deadline_refreshed(self, job_id: int, now_utc: datetime | None = None) -> None:
        ts = _iso_utc(now_utc or datetime.now(timezone.utc))
        self.conn.execute(
            "UPDATE jobs SET deadline_refreshed = 0, updated_at = ? WHERE id = ?",
            (ts, job_id),
        )
        self.conn.commit()

    def mark_status(
        self,
        job_id: int,
        status: str,
        now_utc: datetime | None = None,
    ) -> dict[str, Any] | None:
        if status not in HUMAN_MARKABLE_STATUSES:
            raise ValueError(
                f"Status must be one of {sorted(HUMAN_MARKABLE_STATUSES)}, got {status!r}"
            )
        row = self.conn.execute("SELECT id FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            return None
        ts = _iso_utc(now_utc or datetime.now(timezone.utc))
        if status == "applied":
            self.conn.execute(
                "UPDATE jobs SET status = ?, applied_at = ?, updated_at = ? WHERE id = ?",
                (status, ts, ts, job_id),
            )
        else:
            self.conn.execute(
                "UPDATE jobs SET status = ?, applied_at = NULL, updated_at = ? WHERE id = ?",
                (status, ts, job_id),
            )
        self.conn.commit()
        updated = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return dict(updated) if updated is not None else None

    def status_counts(self) -> dict[str, int]:
        rows = self.conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status"
        ).fetchall()
        return {str(r["status"]): int(r["cnt"]) for r in rows}

    def list_jobs(self, status: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        if status:
            rows = self.conn.execute(
                """
                SELECT id, status, fit_score, ad_language, location_tier,
                       employer_raw, title_raw, locations_json, latest_deadline,
                       reject_reason, last_seen_at
                FROM jobs
                WHERE status = ?
                ORDER BY COALESCE(fit_score, -1) DESC, id DESC
                LIMIT ?
                """,
                (status, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT id, status, fit_score, ad_language, location_tier,
                       employer_raw, title_raw, locations_json, latest_deadline,
                       reject_reason, last_seen_at
                FROM jobs
                ORDER BY id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]
