"""Unit tests for JobStore SQLite WAL schema, clone merging, and repost rules."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest

from jobhunter.db import JobStore
from jobhunter.models import FilterResult, JobAd


def _ad(
    ext_id: str = "1",
    headline: str = "Junior Linux Drifttekniker - Växjö",
    employer: str = "Nordic Ops AB",
    municipality: str = "Växjö",
    deadline: str = "2027-01-31T23:59:59",
    desc: str | None = None,
) -> JobAd:
    body = desc or (
        "Vi söker dig som vill arbeta med Linux, Docker Compose, systemd, "
        "nätverk, felsökning, övervakning och automatiserad IT-drift tillsammans med vårt team."
    )
    return JobAd(
        source="jobtech",
        external_id=ext_id,
        headline=headline,
        employer=employer,
        description=body,
        municipality=municipality,
        apply_url=f"https://example.com/jobs/{ext_id}",
        webpage_url=f"https://arbetsformedlingen.se/annonser/{ext_id}",
        application_deadline=deadline,
    )


def _filt(accepted: bool = True, city: str = "Växjö", tier: str = "priority", reason: str | None = None) -> FilterResult:
    return FilterResult(
        accepted=accepted,
        reject_reason=reason,
        matched_keywords=["linux", "docker"] if accepted else [],
        ad_language_guess="sv",
        location_city=city,
        location_tier=tier,
        work_mode="onsite_or_unspecified",
        fluent_swedish_flag=False,
        b_license_required=False,
    )


class TestJobStoreAndDedup(unittest.TestCase):
    def test_wal_mode_and_all_tables_exist(self):
        with tempfile.TemporaryDirectory() as tmp:
            with JobStore(Path(tmp) / "test.db") as store:
                mode = store.conn.execute("PRAGMA journal_mode;").fetchone()[0]
                self.assertEqual(str(mode).lower(), "wal")
                tables = {
                    r[0]
                    for r in store.conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                for expected in ("app_state", "jobs", "job_sightings", "evaluations", "drafts"):
                    self.assertIn(expected, tables)

    def test_exact_sighting_and_multicity_clone_merge(self):
        t0 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with JobStore(Path(tmp) / "test.db") as store:
                jid1, out1 = store.upsert_ingested_ad(
                    _ad("101", "Junior Linux Drifttekniker - Umeå", municipality="Umeå"),
                    _filt(city="Umeå", tier="other_sweden"),
                    now_utc=t0,
                )
                self.assertEqual(out1, "new_queued")

                jid_dup, out_dup = store.upsert_ingested_ad(
                    _ad("101", "Junior Linux Drifttekniker - Umeå", municipality="Umeå"),
                    _filt(city="Umeå", tier="other_sweden"),
                    now_utc=t0 + timedelta(hours=2),
                )
                self.assertEqual((jid_dup, out_dup), (jid1, "seen_exact"))

                jid_clone, out_clone = store.upsert_ingested_ad(
                    _ad("102", "Junior Linux Drifttekniker (Stockholm)", employer="Nordic Ops Aktiebolag", municipality="Stockholm"),
                    _filt(city="Stockholm", tier="priority"),
                    now_utc=t0 + timedelta(hours=4),
                )
                self.assertEqual(jid_clone, jid1)
                self.assertEqual(out_clone, "merged_active")

                row = store.conn.execute("SELECT locations_json, location_tier FROM jobs WHERE id = ?", (jid1,)).fetchone()
                locs = json.loads(row["locations_json"])
                self.assertEqual(locs, ["Umeå", "Stockholm"])
                self.assertEqual(row["location_tier"], "priority")

    def test_repost_suppression_reopen_after_60d_and_sticky_applied(self):
        t0 = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with JobStore(Path(tmp) / "test.db") as store:
                # Skipped job suppressed at 30d, reopened at 61d.
                jid, _ = store.upsert_ingested_ad(_ad("201"), _filt(), now_utc=t0)
                store.mark_status(jid, "skipped", now_utc=t0)

                jid_30, out_30 = store.upsert_ingested_ad(
                    _ad("202"), _filt(), now_utc=t0 + timedelta(days=30), suppress_days=60
                )
                self.assertEqual((jid_30, out_30), (jid, "suppressed_repost"))

                jid_61, out_61 = store.upsert_ingested_ad(
                    _ad("203"), _filt(), now_utc=t0 + timedelta(days=61), suppress_days=60
                )
                self.assertEqual((jid_61, out_61), (jid, "reopened_repost"))
                row = store.conn.execute(
                    "SELECT status, attempts, fit_score, notified_at FROM jobs WHERE id = ?", (jid,)
                ).fetchone()
                self.assertEqual(row["status"], "queued_score")
                self.assertEqual(row["attempts"], 0)
                self.assertIsNone(row["fit_score"])
                self.assertIsNone(row["notified_at"])

                # Applied job never reopened even after 90d.
                store.mark_status(jid, "applied", now_utc=t0 + timedelta(days=62))
                jid_160, out_160 = store.upsert_ingested_ad(
                    _ad("204"), _filt(), now_utc=t0 + timedelta(days=160), suppress_days=60
                )
                self.assertEqual((jid_160, out_160), (jid, "merged_applied"))
                status_now = store.conn.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()[0]
                self.assertEqual(status_now, "applied")

    def test_shortlisted_deadline_extension_sets_refreshed_flag(self):
        t0 = datetime(2026, 12, 20, 10, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            with JobStore(Path(tmp) / "test.db") as store:
                jid, _ = store.upsert_ingested_ad(_ad("301", deadline="2027-01-15T23:59:59"), _filt(), now_utc=t0)
                store.record_stage1_result(
                    job_id=jid,
                    model="qwen-mock",
                    prompt_version="stage1-v2",
                    data={
                        "fit_score": 8,
                        "ad_language": "sv",
                        "fit_bullets": ["Good Linux match."],
                        "gap_bullets": [],
                        "blockers": [],
                        "reasoning_short": "Strong fit.",
                    },
                    warnings=[],
                    latency_s=1.0,
                    prompt_tokens=100,
                    completion_tokens=50,
                    shortlist_min_score=7,
                    now_utc=t0,
                )
                store.mark_notified(jid, tg_message_id=77, now_utc=t0)

                jid2, out2 = store.upsert_ingested_ad(
                    _ad("302", deadline="2027-02-01T23:59:59"), _filt(), now_utc=t0 + timedelta(days=2)
                )
                self.assertEqual((jid2, out2), (jid, "merged_deadline_extended"))
                refreshed = store.fetch_deadline_refreshed_shortlisted()
                self.assertEqual([r["id"] for r in refreshed], [jid])
                store.clear_deadline_refreshed(jid, now_utc=t0 + timedelta(days=2))
                self.assertEqual(store.fetch_deadline_refreshed_shortlisted(), [])


if __name__ == "__main__":
    unittest.main()
