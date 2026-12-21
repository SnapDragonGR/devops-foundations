"""Unit tests for Slice 2 renderer, 3-layer pagination guard, drafting, and Telegram PDFs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import urllib.error

import yaml

from jobhunter.config import Config
from jobhunter.db import JobStore
from jobhunter.llm_client import LLMOfflineError, OpenAICompatClient
from jobhunter.models import FilterResult, JobAd, LLMResponse
from jobhunter.pipeline import draft_single_job, run_drain
from jobhunter.renderer import (
    build_cover_letter_context,
    build_cv_context,
    deny_url_fetcher,
    render_application_bundle,
    slugify_artifact_dir,
    write_bundle_artifacts,
)
from jobhunter.telegram import TelegramClient, TelegramError, handle_update


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = PROJECT_ROOT / "cv_baseline.example.yaml"


def _load_baseline() -> dict:
    with BASELINE_PATH.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _make_config(tmp_dir: Path, auto_cap: int = 3) -> Config:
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
        auto_draft_min_score=8,
        auto_draft_daily_cap=auto_cap,
        ingest_lookback_hours=36,
        repost_suppress_days=60,
        queue_stale_alert_hours=48,
        drain_batch_limit=40,
        max_score_attempts=3,
        max_draft_attempts=2,
        tg_bot_token="placeholder_bot_token_example",
        tg_chat_id="999",
        tz="Europe/Stockholm",
    )


def _valid_stage1_json(score: int = 8, lang: str = "en") -> str:
    return json.dumps({
        "fit_score": score,
        "ad_language": lang,
        "fit_bullets": ["Strong Linux and Docker match."],
        "gap_bullets": [],
        "blockers": [],
        "reasoning_short": "Great fit.",
    })


def _valid_stage2_dict(lang: str = "en") -> dict:
    en_paras = [
        (
            "I am applying for the Junior Linux Operations role while completing my degree at "
            "Linnaeus University, with expected graduation in May 2027. I live in Sweden with EU "
            "Long-Term Resident status, hold a Swedish/EU B driving license, and am open to "
            "relocating nationwide for the right infrastructure team where I can contribute from "
            "day one while continuing to grow alongside experienced engineers."
        ),
        (
            "Outside coursework I operate a headless Debian 13 server running more than fifteen "
            "Docker Compose services behind firewalld hardening, isolated bridge networks, WireGuard "
            "kill-switch routing, and Tailscale remote access. I also built automated nightly Restic "
            "backups with consistent SQLite snapshots, systemd timers, weekly update smoke tests, "
            "and rollback tooling so failures are detected early and recovered reliably."
        ),
        (
            "My background at Neocortex AB strengthened my troubleshooting and documentation habits, "
            "and my personal Bash, Python, and Ansible lab focuses on repeatable host baselines and "
            "clear runbooks. I work fluently in English, am actively improving my Swedish, and would "
            "welcome the chance to discuss how my practical Linux discipline fits your operations team."
        ),
    ]
    sv_paras = [
        (
            "Jag söker rollen som junior drifttekniker inför min förväntade examen från "
            "Linnéuniversitetet i maj 2027. Jag är varaktigt bosatt i Sverige, har B-körkort "
            "och är flexibel med flytt inom landet. Engelska är mitt flytande arbetsspråk och "
            "min svenska är grundläggande men aktivt under utveckling, vilket jag alltid vill "
            "vara transparent med redan i första kontakten med er."
        ),
        (
            "Vid sidan av studierna driftar jag en Debian 13-server med över femton "
            "Docker Compose-tjänster, isolerade bryggnätverk, firewalld-härdning, WireGuard och "
            "Tailscale för säker åtkomst. Jag har byggt automatiska nattliga Restic-backuper med "
            "säkra SQLite-kopior, systemd-timers, veckovisa smoke-tester, rollback-verktyg och "
            "tydliga Telegram-larm när ett jobb inte går som planerat i driften."
        ),
        (
            "Min erfarenhet från Neocortex AB samt mina egna Bash-, Python- och Ansible-projekt "
            "har gett mig god vana vid felsökning, logganalys och repeterbar serverkonfiguration. "
            "Jag trivs med strukturerat arbete, tydlig dokumentation och att lära snabbt i ett "
            "erfaret team. Jag ser fram emot att berätta mer om hur jag kan stötta er IT-drift "
            "i vardagen och utvecklas tillsammans med er."
        ),
    ]
    return {
        "language": lang,
        "cv_summary": (
            "Early-career Linux and Docker enthusiast graduating in May 2027 with hands-on "
            "Debian 13 administration, Restic backups, systemd automation, and Ansible playbooks."
        ),
        "selected_skills": [
            "Linux (Debian, Fedora)",
            "Docker",
            "Docker Compose",
            "Ansible",
            "Bash",
            "systemd",
        ],
        "tailored_bullets": [
            {
                "fact_id": "proj_mcpc_1",
                "text": "Operates a Debian 13 server with 15+ Docker Compose services, isolated bridges, and firewalld.",
            },
            {
                "fact_id": "proj_mcpc_2",
                "text": "Built nightly Restic backups with SQLite staging, systemd timers, and off-host verification.",
            },
            {
                "fact_id": "exp_neocortex_1",
                "text": "Supported Linux/IT systems and documented structured troubleshooting steps for team reuse.",
            },
            {
                "fact_id": "exp_neocortex_2",
                "text": "Collaborated with colleagues on testing, configuration, and routine operations tasks.",
            },
        ],
        "cover_letter_paragraphs": sv_paras if lang == "sv" else en_paras,
    }


def _fake_html_renderer(template_name: str, context: dict) -> str:
    mode = "compact" if context.get("compact") else "normal"
    return f"{template_name}:{mode}:{context['lang']}:{len(context.get('experience_entries', []))}"


class _FakeTelegram:
    def __init__(self):
        self.sent: list[tuple[str, dict | None]] = []
        self.docs: list[tuple[Path, str]] = []
        self.answers: list[tuple[str, str]] = []
        self.edits: list[tuple[int, dict | None]] = []

    def send_message(self, text: str, reply_markup: dict | None = None, **kwargs) -> int:
        self.sent.append((text, reply_markup))
        return 200 + len(self.sent)

    def send_document(self, file_path: Path, caption: str = "", **kwargs) -> int:
        self.docs.append((Path(file_path), caption))
        return 300 + len(self.docs)

    def answer_callback_query(self, callback_id: str, text: str) -> None:
        self.answers.append((callback_id, text))

    def edit_message_reply_markup(self, message_id: int, reply_markup: dict | None) -> None:
        self.edits.append((message_id, reply_markup))


class TestRenderer(unittest.TestCase):
    def test_templates_are_monochrome_and_match_baseline_structure(self):
        tpl_dir = PROJECT_ROOT / "jobhunter" / "templates"
        cv_tpl = (tpl_dir / "cv.html.j2").read_text(encoding="utf-8")
        cl_tpl = (tpl_dir / "cover_letter.html.j2").read_text(encoding="utf-8")
        for name, txt in (("cv", cv_tpl), ("cover_letter", cl_tpl)):
            with self.subTest(template=name):
                self.assertNotIn("#0f3a63", txt)
                self.assertNotIn("border-bottom", txt)
                self.assertIn("#000000", txt)
                self.assertIn("#1155cc", txt)
        self.assertNotIn("subject_prefix", cl_tpl)
        self.assertNotIn("date_iso", cl_tpl)

    def test_cv_and_cover_letter_context_locks_facts_and_omits_unused_projects(self):
        baseline = _load_baseline()
        # Inject inner parens in a language level to confirm renderer never emits ((...)).
        baseline["languages"][1]["level_sv"] = "Grundläggande (aktivt under utveckling)"
        tailored = _valid_stage2_dict("sv")
        ctx = build_cv_context(baseline, tailored, "sv", compact=True)
        self.assertEqual(ctx["labels"]["experience"], "ARBETSLIVSERFARENHET")
        self.assertEqual(ctx["labels"]["projects"], "TEKNISKA PROJEKT")
        self.assertTrue(ctx["compact"])
        self.assertEqual(len(ctx["experience_entries"]), 1)
        self.assertEqual(ctx["experience_entries"][0]["employer"], "Neocortex AB")
        # proj_linux has no selected fact_id, so it must be omitted cleanly.
        self.assertEqual(len(ctx["project_entries"]), 1)
        self.assertIn("Debian 13", ctx["project_entries"][0]["name"])
        self.assertIn("Förväntad examen maj 2027", ctx["education_entries"][0]["header_line"])
        # Zero nested/double parentheses in languages_line.
        self.assertNotIn("((", ctx["languages_line"])
        self.assertNotIn("))", ctx["languages_line"])
        self.assertIn("Svenska (Grundläggande, aktivt under utveckling)", ctx["languages_line"])
        # skill_groups keeps 5 groups and moves selected_skills (e.g. systemd) to front.
        tailored["selected_skills"] = ["systemd", "Bash", "Docker", "Ansible"]
        ctx2 = build_cv_context(baseline, tailored, "sv", compact=True)
        self.assertEqual(len(ctx2["skill_groups"]), 5)
        self.assertEqual(ctx2["skill_groups"][0]["items"][0], "systemd")

        # Duplicate greeting + sign-off from LLM are stripped cleanly.
        tailored_dup = _valid_stage2_dict("sv")
        tailored_dup["cover_letter_paragraphs"] = [
            "Hej Exempel AB, jag söker rollen som junior drifttekniker.",
            "Jag gillar Linux och Docker.",
            "Med vänliga hälsningar,",
        ]
        job = {
            "id": 7,
            "employer_raw": "Exempel AB",
            "title_raw": "Junior Drifttekniker",
            "locations_json": '["Växjö", "Malmö"]',
        }
        cl_ctx = build_cover_letter_context(baseline, tailored_dup, job, "sv", "2026-12-21")
        self.assertEqual(cl_ctx["greeting"], "Hej Exempel AB,")
        self.assertEqual(len(cl_ctx["paragraphs"]), 2)
        self.assertEqual(cl_ctx["paragraphs"][0], "Jag söker rollen som junior drifttekniker.")

    def test_stage2_validator_rejects_double_and_nested_parentheses(self):
        from jobhunter.validator import validate_stage2

        baseline = _load_baseline()
        bad = _valid_stage2_dict("en")
        bad["cv_summary"] += " Runs services ((Docker)) daily."
        bad["tailored_bullets"][0]["text"] = "Operates a server (Debian 13 (headless)) with Docker and firewalld."
        res = validate_stage2(json.dumps(bad), baseline, "en")
        self.assertFalse(res.ok)
        joined = " | ".join(res.errors)
        self.assertIn("cv_summary contains nested or double parentheses", joined)
        self.assertIn("tailored_bullets[0].text contains nested or double parentheses", joined)

    def test_deny_url_fetcher_and_slugify(self):
        for url in ("http://example.com/a.png", "https://evil.test/x", "file:///etc/passwd"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    deny_url_fetcher(url)
        slug = slugify_artifact_dir(12, "Göteborgs Drift AB", "../../Junior / Ärende!")
        self.assertTrue(slug.startswith("job-12-goteborgs-drift-ab"))
        self.assertNotIn("..", slug)
        self.assertNotIn("/", slug)
        self.assertLessEqual(len(slug), 60)

    def test_render_bundle_compact_recovery_and_write_artifacts(self):
        baseline = _load_baseline()
        tailored = _valid_stage2_dict("en")
        job = {"id": 9, "employer_raw": "Alpha AB", "title_raw": "Linux Tech", "locations_json": '["Växjö"]'}

        def fake_pdf(html_str: str) -> tuple[bytes, int]:
            if html_str.startswith("cv.html.j2:normal"):
                return b"%PDF-cv-3", 3
            if html_str.startswith("cv.html.j2:compact"):
                return b"%PDF-cv-2", 2
            if html_str.startswith("cover_letter.html.j2:normal"):
                return b"%PDF-cl-2", 2
            return b"%PDF-cl-1", 1

        bundle = render_application_bundle(
            baseline, tailored, job, "en", "2026-12-21",
            html_renderer=_fake_html_renderer,
            pdf_renderer=fake_pdf,
        )
        self.assertTrue(bundle.cv_compact)
        self.assertEqual(bundle.cv_pages, 2)
        self.assertTrue(bundle.cl_compact)
        self.assertEqual(bundle.cl_pages, 1)
        self.assertFalse(bundle.overflow)

        with tempfile.TemporaryDirectory() as tmp:
            paths = write_bundle_artifacts(Path(tmp), job, tailored, bundle)
            for key in ("json", "cv_html", "cv_pdf", "cl_html", "cl_pdf"):
                self.assertTrue(paths[key].exists())
            self.assertEqual(paths["cv_pdf"].read_bytes(), b"%PDF-cv-2")


class TestSlice2PipelineAndTelegram(unittest.TestCase):
    def test_shorten_retry_recovers_and_persistent_overflow_warns(self):
        t0 = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
        baseline = _load_baseline()
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            tg = _FakeTelegram()
            with JobStore(cfg.db_path) as store:
                ad = JobAd("jobtech", "1", "Junior Linux Admin", "A AB", "Linux and Docker.", municipality="Växjö")
                filt = FilterResult(True, None, ["linux"], "en", "Växjö", "priority", "onsite_or_unspecified", False, False)
                jid, _ = store.upsert_ingested_ad(ad, filt, now_utc=t0)
                store.record_stage1_result(
                    jid, "qwen-mock", "stage1-v2", json.loads(_valid_stage1_json(8, "en")),
                    [], 1.0, 50, 30, 7, now_utc=t0,
                )
                store.queue_draft(jid, now_utc=t0)
                job_row = store.fetch_job_with_eval(jid)
                assert job_row is not None

                # Case A: first draft overflows even in compact, shorten retry fits in 2p / 1p.
                call_num = 0
                payload_json = json.dumps(_valid_stage2_dict("en"))
                short_payload = _valid_stage2_dict("en")
                short_payload["cv_summary"] = "Shortened summary for May 2027 graduation with Linux, Docker, Ansible, and systemd."
                short_json = json.dumps(short_payload)

                def fake_chat_a(self, **kwargs):
                    nonlocal call_num
                    call_num += 1
                    return LLMResponse(payload_json if call_num == 1 else short_json, "qwen-mock", 1.0, 100, 80, True)

                pdf_calls = 0

                def fake_pdf_a(html_str: str) -> tuple[bytes, int]:
                    nonlocal pdf_calls
                    pdf_calls += 1
                    if pdf_calls <= 4:
                        return b"%PDF-big", 3 if "cv.html" in html_str else 2
                    return b"%PDF-fit", 2 if "cv.html" in html_str else 1

                client = OpenAICompatClient(cfg.llm_base_url)
                with mock.patch.object(OpenAICompatClient, "chat_json", fake_chat_a):
                    res_a = draft_single_job(
                        cfg, store, job_row, client, "qwen-mock", baseline, tg=tg, now_utc=t0,
                        html_renderer=_fake_html_renderer, pdf_renderer=fake_pdf_a,
                    )
                self.assertEqual(call_num, 2)
                self.assertFalse(res_a["overflow"])
                self.assertEqual(len(tg.docs), 2)
                self.assertNotIn("Page overflow", tg.docs[0][1])

                # Case B: persistent overflow sets overflow_warning=1 and warns in Telegram caption.
                tg2 = _FakeTelegram()
                store.queue_draft(jid, now_utc=t0)
                job_row2 = store.fetch_job_with_eval(jid)
                assert job_row2 is not None
                with mock.patch.object(
                    OpenAICompatClient, "chat_json",
                    return_value=LLMResponse(payload_json, "qwen-mock", 1.0, 100, 80, True),
                ):
                    res_b = draft_single_job(
                        cfg, store, job_row2, client, "qwen-mock", baseline, tg=tg2, now_utc=t0,
                        html_renderer=_fake_html_renderer,
                        pdf_renderer=lambda h: (b"%PDF-over", 3 if "cv.html" in h else 1),
                    )
                self.assertTrue(res_b["overflow"])
                self.assertIn("Page overflow", tg2.docs[0][1])
                ov_flag = store.conn.execute(
                    "SELECT overflow_warning FROM drafts WHERE id = ?", (res_b["draft_id"],)
                ).fetchone()[0]
                self.assertEqual(ov_flag, 1)

    def test_drain_auto_draft_cap_and_mid_batch_offline_during_stage2(self):
        t0 = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp), auto_cap=1)
            tg = _FakeTelegram()
            with JobStore(cfg.db_path) as store:
                filt = FilterResult(True, None, ["linux"], "en", "Växjö", "priority", "onsite_or_unspecified", False, False)
                j1, _ = store.upsert_ingested_ad(JobAd("jobtech", "1", "Linux A", "A AB", "Linux Docker.", municipality="Växjö"), filt, now_utc=t0)
                j2, _ = store.upsert_ingested_ad(JobAd("jobtech", "2", "Linux B", "B AB", "Linux Ansible.", municipality="Malmö"), filt, now_utc=t0 - timedelta(seconds=10))

                seq = [
                    LLMResponse(_valid_stage1_json(8, "en"), "qwen-mock", 1.0, 50, 30, True),
                    LLMResponse(_valid_stage1_json(9, "en"), "qwen-mock", 1.0, 50, 30, True),
                    LLMResponse(json.dumps(_valid_stage2_dict("en")), "qwen-mock", 2.0, 100, 120, True),
                ]
                idx = 0

                def fake_chat(self, **kwargs):
                    nonlocal idx
                    resp = seq[idx]
                    idx += 1
                    return resp

                with (
                    mock.patch.object(OpenAICompatClient, "probe", return_value=["qwen-mock"]),
                    mock.patch.object(OpenAICompatClient, "chat_json", fake_chat),
                ):
                    summary = run_drain(
                        cfg, store, tg=tg, now_utc=t0,
                        html_renderer=_fake_html_renderer,
                        pdf_renderer=lambda h: (b"%PDF-ok", 2 if "cv.html" in h else 1),
                    )
                self.assertEqual(summary["scored"], 2)
                self.assertEqual(summary["auto_draft_queued"], 1)
                self.assertEqual(summary["drafted"], 1)
                self.assertEqual(len(tg.docs), 2)
                self.assertEqual(store.conn.execute("SELECT status FROM jobs WHERE id = ?", (j1,)).fetchone()[0], "drafted")
                self.assertEqual(store.conn.execute("SELECT status FROM jobs WHERE id = ?", (j2,)).fetchone()[0], "shortlisted")

                # Queue j2 manually, then simulate LLM going offline during Stage 2.
                store.queue_draft(j2, now_utc=t0)
                with (
                    mock.patch.object(OpenAICompatClient, "probe", return_value=["qwen-mock"]),
                    mock.patch.object(OpenAICompatClient, "chat_json", side_effect=LLMOfflineError("asleep")),
                ):
                    s2 = run_drain(
                        cfg, store, tg=tg, now_utc=t0 + timedelta(minutes=30),
                        html_renderer=_fake_html_renderer,
                        pdf_renderer=lambda h: (b"%PDF-ok", 1),
                    )
                self.assertTrue(s2["interrupted"])
                row2 = store.conn.execute("SELECT status, attempts FROM jobs WHERE id = ?", (j2,)).fetchone()
                self.assertEqual(row2["status"], "queued_draft")
                self.assertEqual(row2["attempts"], 0)

    def test_telegram_draft_button_register_commands_and_send_document(self):
        t0 = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            tg = _FakeTelegram()
            with JobStore(cfg.db_path) as store:
                filt = FilterResult(True, None, ["linux"], "en", "Växjö", "priority", "onsite_or_unspecified", False, False)
                jid, _ = store.upsert_ingested_ad(JobAd("jobtech", "1", "Linux Tech", "A AB", "Linux Docker.", municipality="Växjö"), filt, now_utc=t0)
                store.mark_status(jid, "shortlisted", now_utc=t0)

                cb = {
                    "callback_query": {
                        "id": "cb_draft",
                        "data": f"draft:{jid}",
                        "message": {"message_id": 88, "chat": {"id": 999}},
                    }
                }
                self.assertTrue(handle_update(cb, store, tg, cfg))
                self.assertEqual(store.conn.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()[0], "queued_draft")
                self.assertEqual(tg.answers[-1], ("cb_draft", "Queued — drafts on next drain (<= 30m)"))
                self.assertEqual(tg.edits[-1][1]["inline_keyboard"][0][0]["text"], "⏳ Queued")

            # Verify send_document multipart payload & register_commands & token redaction.
            pdf_file = Path(tmp) / "cv.pdf"
            pdf_file.write_bytes(b"%PDF-1.7-test")
            secret = "123456:placeholder_fake_token_example"
            client = TelegramClient(bot_token=secret, allowed_chat_id="999")
            seen_requests: list[tuple[str, bytes, str]] = []

            class _FakeResp:
                def read(self):
                    return b'{"ok": true, "result": {"message_id": 777}}'

                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    return False

            def fake_urlopen(req, timeout=0):
                seen_requests.append((req.full_url, req.data, req.headers.get("Content-type", "")))
                return _FakeResp()

            with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
                mid = client.send_document(pdf_file, caption="<b>CV</b>")
                client.register_commands()

            self.assertEqual(mid, 777)
            self.assertIn("sendDocument", seen_requests[0][0])
            self.assertIn("multipart/form-data; boundary=", seen_requests[0][2])
            self.assertIn(b"%PDF-1.7-test", seen_requests[0][1])
            self.assertIn("setMyCommands", seen_requests[1][0])

            def fake_err(req, timeout=0):
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Unauthorized", hdrs=None,
                    fp=io.BytesIO(f"bad {secret}".encode("utf-8")),
                )

            with mock.patch("urllib.request.urlopen", side_effect=fake_err):
                with self.assertRaises(TelegramError) as ctx:
                    client.send_document(pdf_file)
            self.assertNotIn(secret, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
