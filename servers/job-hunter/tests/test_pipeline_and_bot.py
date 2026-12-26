"""Unit tests for ingest/drain pipeline locking, offline resilience, and Telegram bot."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

from jobhunter.config import Config
from jobhunter.db import JobStore
from jobhunter.llm_client import LLMOfflineError, OpenAICompatClient
from jobhunter.models import FilterResult, JobAd, LLMResponse
from jobhunter.pipeline import LockBusyError, exclusive_lock, run_drain, run_ingest
from jobhunter.telegram import (
    TelegramClient,
    TelegramError,
    _DRAIN_THREAD_LOCK,
    _scrub_token,
    _trigger_drain,
    format_job_card,
    handle_update,
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = PROJECT_ROOT / "cv_baseline.example.yaml"


def _make_config(tmp_dir: Path, chat_id: str = "123456") -> Config:
    return Config(
        data_dir=tmp_dir,
        db_path=tmp_dir / "jobhunter.db",
        baseline_path=BASELINE_PATH,
        artifacts_dir=tmp_dir / "artifacts",
        llm_base_url="http://127.0.0.1:8080/v1",
        llm_api_key="",
        llm_model="qwen-mock",
        llm_enable_thinking=False,
        llm_probe_timeout=3.0,
        llm_read_timeout=180.0,
        shortlist_min_score=7,
        ingest_lookback_hours=36,
        repost_suppress_days=60,
        queue_stale_alert_hours=48,
        drain_batch_limit=40,
        max_score_attempts=3,
        tg_bot_token="placeholder_bot_token_example",
        tg_chat_id=chat_id,
        tz="Europe/Stockholm",
    )


def _valid_eval(score: int = 8) -> str:
    return json.dumps({
        "fit_score": score,
        "ad_language": "en",
        "fit_bullets": ["Strong Linux and Docker match."],
        "gap_bullets": ["No Windows AD yet."],
        "blockers": [],
        "reasoning_short": "Solid junior ops role.",
    })


class _FakeAdapter:
    name = "fake"

    def __init__(self, ads: list[JobAd]):
        self.ads = ads
        self.seen_since: datetime | None = None

    def fetch_since(self, since_utc: datetime, max_ads: int = 500) -> list[JobAd]:
        self.seen_since = since_utc
        return list(self.ads)


class _FakeTelegram:
    def __init__(self):
        self.sent: list[tuple[str, dict | None]] = []
        self.answers: list[tuple[str, str]] = []
        self.edits: list[tuple[int, dict | None]] = []

    def send_message(self, text: str, reply_markup: dict | None = None, **kwargs) -> int:
        self.sent.append((text, reply_markup))
        return 100 + len(self.sent)

    def answer_callback_query(self, callback_id: str, text: str) -> None:
        self.answers.append((callback_id, text))

    def edit_message_reply_markup(self, message_id: int, reply_markup: dict | None) -> None:
        self.edits.append((message_id, reply_markup))


class TestPipeline(unittest.TestCase):
    def test_ingest_incremental_lookback_and_lock_busy(self):
        t0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = _make_config(tmp_path)
            adapter = _FakeAdapter([
                JobAd(
                    source="jobtech",
                    external_id="a1",
                    headline="Junior Linux Technician",
                    employer="Ops AB",
                    description="Linux, Docker, systemd and backups in Växjö.",
                    municipality="Växjö",
                    webpage_url="https://example.com/a1",
                )
            ])
            with JobStore(cfg.db_path) as store:
                store.set_state("last_ingest_at", t0.isoformat(timespec="seconds"))
                stats = run_ingest(cfg, store, adapters=[adapter], now_utc=t0 + timedelta(hours=6))
                self.assertEqual(stats["new_queued"], 1)
                self.assertEqual(adapter.seen_since, t0 - timedelta(hours=2))

                with exclusive_lock(cfg.data_dir / "ingest.lock"):
                    with self.assertRaises(LockBusyError):
                        run_ingest(cfg, store, adapters=[adapter], now_utc=t0 + timedelta(hours=7))

    def test_drain_mid_batch_offline_preserves_job_and_sends_already_scored_card(self):
        t0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = _make_config(tmp_path)
            tg = _FakeTelegram()
            with JobStore(cfg.db_path) as store:
                ad1 = JobAd("jobtech", "1", "Junior Linux Admin", "A AB", "Linux and Docker ops.", municipality="Växjö")
                ad2 = JobAd("jobtech", "2", "Junior DevOps Tech", "B AB", "Linux, Ansible, Docker.", municipality="Malmö")
                filt = FilterResult(True, None, ["linux"], "en", "Växjö", "priority", "onsite_or_unspecified", False, False)
                jid1, _ = store.upsert_ingested_ad(ad1, filt, now_utc=t0)
                jid2, _ = store.upsert_ingested_ad(ad2, filt, now_utc=t0 - timedelta(seconds=5))

                calls = 0

                def fake_chat_json(self, **kwargs):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        return LLMResponse(_valid_eval(8), "qwen-mock", 1.1, 100, 40, True)
                    raise LLMOfflineError("PC went to sleep")

                with (
                    mock.patch.object(OpenAICompatClient, "probe", return_value=["qwen-mock"]),
                    mock.patch.object(OpenAICompatClient, "chat_json", fake_chat_json),
                ):
                    summary = run_drain(cfg, store, tg=tg, now_utc=t0)

                self.assertTrue(summary["interrupted"])
                self.assertEqual(summary["scored"], 1)
                self.assertEqual(summary["shortlisted"], 1)
                self.assertEqual(summary["notified"], 1)
                self.assertEqual(len(tg.sent), 1)

                r1 = store.conn.execute("SELECT status, notified_at FROM jobs WHERE id = ?", (jid1,)).fetchone()
                r2 = store.conn.execute("SELECT status, attempts FROM jobs WHERE id = ?", (jid2,)).fetchone()
                self.assertEqual(r1["status"], "shortlisted")
                self.assertIsNotNone(r1["notified_at"])
                # Interrupted job remains queued with 0 failed attempts burned.
                self.assertEqual(r2["status"], "queued_score")
                self.assertEqual(r2["attempts"], 0)

    def test_drain_paused_skips_llm_and_stale_alert_throttles_24h(self):
        t0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = _make_config(tmp_path)
            tg = _FakeTelegram()
            with JobStore(cfg.db_path) as store:
                ad = JobAd("jobtech", "1", "Linux Admin", "A AB", "Linux and Docker.", municipality="Växjö")
                filt = FilterResult(True, None, ["linux"], "en", "Växjö", "priority", "onsite_or_unspecified", False, False)
                store.upsert_ingested_ad(ad, filt, now_utc=t0 - timedelta(hours=60))

                store.set_state("paused", "1")
                res_paused = run_drain(cfg, store, tg=tg, now_utc=t0)
                self.assertTrue(res_paused["paused"])
                self.assertEqual(tg.sent, [])

                store.set_state("paused", "0")
                with mock.patch.object(OpenAICompatClient, "probe", side_effect=LLMOfflineError("offline")):
                    r1 = run_drain(cfg, store, tg=tg, now_utc=t0)
                    r2 = run_drain(cfg, store, tg=tg, now_utc=t0 + timedelta(hours=2))
                self.assertTrue(r1["offline"])
                self.assertTrue(r1["stale_alert_sent"])
                self.assertFalse(r2["stale_alert_sent"])
                self.assertEqual(len(tg.sent), 1)


class TestTelegramBot(unittest.TestCase):
    def test_telegram_drain_command_states_and_lock(self):
        t0 = datetime(2026, 12, 26, 17, 30, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = _make_config(tmp_path, chat_id="999")
            tg = _FakeTelegram()
            with JobStore(cfg.db_path) as store:
                ad = JobAd("jobtech", "1", "Linux Admin", "A AB", "Linux and Docker.", municipality="Växjö")
                filt = FilterResult(True, None, ["linux"], "en", "Växjö", "priority", "onsite_or_unspecified", False, False)
                store.upsert_ingested_ad(ad, filt, now_utc=t0)

                # 1. Paused -> refuses without calling LLM.
                store.set_state("paused", "1")
                with mock.patch.object(OpenAICompatClient, "probe") as mock_probe:
                    self.assertTrue(
                        handle_update(
                            {"message": {"chat": {"id": 999}, "text": "/drain"}},
                            store, tg, cfg, drain_in_background=False,
                        )
                    )
                    mock_probe.assert_not_called()
                self.assertIn("Scoring is paused", tg.sent[-1][0])
                store.set_state("paused", "0")

                # 2. Offline -> notifies start + offline message.
                with mock.patch.object(OpenAICompatClient, "probe", side_effect=LLMOfflineError("offline")):
                    handle_update(
                        {"message": {"chat": {"id": 999}, "text": "/drain"}},
                        store, tg, cfg, drain_in_background=False,
                    )
                self.assertIn("Starting drain", tg.sent[-2][0])
                self.assertIn("LLM is offline", tg.sent[-1][0])

                # 3. Online with 1 queued job -> scores, sends lead card, sends summary.
                with (
                    mock.patch.object(OpenAICompatClient, "probe", return_value=["qwen-mock"]),
                    mock.patch.object(
                        OpenAICompatClient,
                        "chat_json",
                        return_value=LLMResponse(_valid_eval(8), "qwen-mock", 1.0, 80, 40, True),
                    ),
                ):
                    handle_update(
                        {"message": {"chat": {"id": 999}, "text": "/drain"}},
                        store, tg, cfg, drain_in_background=False,
                    )
                self.assertEqual(
                    tg.sent[-1][0],
                    "Drain done: scored 1 (shortlisted 1, low_score 0, failed 0). Remaining queued: 0.",
                )
                self.assertEqual(store.status_counts().get("shortlisted"), 1)

                # 4. drain.lock already held -> reports already running.
                with exclusive_lock(cfg.data_dir / "drain.lock"):
                    handle_update(
                        {"message": {"chat": {"id": 999}, "text": "/drain"}},
                        store, tg, cfg, drain_in_background=False,
                    )
                self.assertEqual(tg.sent[-1][0], "A drain is already running.")

                # 5. Background thread completes with its own SQLite connection and releases lock.
                with mock.patch.object(OpenAICompatClient, "probe", return_value=["qwen-mock"]):
                    thread = _trigger_drain(cfg, store, tg, background=True)
                    self.assertIsNotNone(thread)
                    assert thread is not None
                    thread.join(timeout=5.0)
                    self.assertFalse(thread.is_alive())
                self.assertFalse(_DRAIN_THREAD_LOCK.locked())
                self.assertIn("Remaining queued: 0.", tg.sent[-1][0])

    def test_html_escape_and_unsafe_url_dropped(self):
        job = {
            "id": 42,
            "title_raw": "Linux <Admin> & Ops",
            "employer_raw": "Bad<Corp>",
            "locations_json": '["Växjö", "Malmö"]',
            "work_mode": "hybrid",
            "ad_language": "en",
            "fluent_swedish_flag": 1,
            "b_license_required": 1,
            "latest_deadline": "2027-01-31T23:59:59",
            "primary_apply_url": "javascript:alert(1)",
            "primary_webpage_url": "https://example.com/safe?a=1&b=2",
            "application_email": "hr@example.com",
            "fit_score": 8,
        }
        ev = {
            "fit_score": 8,
            "ad_language": "en",
            "fit_bullets": ["<script>x</script>"],
            "gap_bullets": [],
            "blockers": [],
        }
        card = format_job_card(job, ev)
        self.assertNotIn("<script>", card)
        self.assertNotIn("javascript:", card)
        self.assertIn("&lt;Admin&gt; &amp; Ops", card)
        self.assertIn("https://example.com/safe?a=1&amp;b=2", card)
        self.assertIn("Fluent SV", card)
        self.assertIn("B-körkort", card)

    def test_allowlist_callbacks_and_commands(self):
        t0 = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg = _make_config(tmp_path, chat_id="999")
            tg = _FakeTelegram()
            with JobStore(cfg.db_path) as store:
                ad = JobAd("jobtech", "1", "Linux Admin", "A AB", "Linux and Docker.", municipality="Växjö")
                filt = FilterResult(True, None, ["linux"], "en", "Växjö", "priority", "onsite_or_unspecified", False, False)
                jid, _ = store.upsert_ingested_ad(ad, filt, now_utc=t0)
                store.mark_status(jid, "shortlisted", now_utc=t0)

                # Stranger chat ignored.
                stranger = {"message": {"chat": {"id": 111}, "text": "/pause"}}
                self.assertFalse(handle_update(stranger, store, tg, cfg))
                self.assertNotEqual(store.get_state("paused"), "1")

                # Authorized /pause, /resume, /status.
                self.assertTrue(handle_update({"message": {"chat": {"id": 999}, "text": "/pause"}}, store, tg, cfg))
                self.assertEqual(store.get_state("paused"), "1")
                self.assertTrue(handle_update({"message": {"chat": {"id": 999}, "text": "/resume"}}, store, tg, cfg))
                self.assertEqual(store.get_state("paused"), "0")
                with mock.patch.object(OpenAICompatClient, "probe", side_effect=LLMOfflineError("down")):
                    self.assertTrue(handle_update({"message": {"chat": {"id": 999}, "text": "/status"}}, store, tg, cfg))
                self.assertIn("LLM (Stage 1): offline", tg.sent[-1][0])

                # Inline button: mark applied, then undo back to shortlisted.
                cb_applied = {
                    "callback_query": {
                        "id": "cb1",
                        "data": f"mark:{jid}:applied",
                        "message": {"message_id": 55, "chat": {"id": 999}},
                    }
                }
                self.assertTrue(handle_update(cb_applied, store, tg, cfg))
                self.assertEqual(store.conn.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()[0], "applied")
                self.assertEqual(tg.answers[-1], ("cb1", f"Marked #{jid} as applied"))
                self.assertEqual(tg.edits[-1][0], 55)

                cb_undo = {
                    "callback_query": {
                        "id": "cb2",
                        "data": f"mark:{jid}:shortlisted",
                        "message": {"message_id": 55, "chat": {"id": 999}},
                    }
                }
                self.assertTrue(handle_update(cb_undo, store, tg, cfg))
                self.assertEqual(store.conn.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()[0], "shortlisted")

    def test_token_redacted_in_telegram_errors(self):
        secret = "123456:placeholder_fake_token_example"
        self.assertNotIn(secret, _scrub_token(f"GET https://api.telegram.org/bot{secret}/getUpdates", secret))
        client = TelegramClient(bot_token=secret, allowed_chat_id="999")

        def fake_urlopen(req, timeout=0):
            raise urllib.error.HTTPError(
                req.full_url,
                401,
                "Unauthorized",
                hdrs=None,
                fp=io.BytesIO(f"bad token {secret}".encode("utf-8")),
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(TelegramError) as ctx:
                client.get_updates()
        self.assertNotIn(secret, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
