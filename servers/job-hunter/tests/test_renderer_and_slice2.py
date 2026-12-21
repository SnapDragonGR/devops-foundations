"""Unit tests for Hybrid v2: diff renderer, default-off GPA, Prep Packets, and reply-to-render."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import tempfile
import unittest
from unittest import mock
import urllib.error

import yaml

from jobhunter.config import Config
from jobhunter.db import JobStore
from jobhunter.llm_client import OpenAICompatClient
from jobhunter.models import FilterResult, JobAd, LLMResponse
from jobhunter.pipeline import RenderValidationError, render_job_from_json, run_drain
from jobhunter.prep import TELEGRAM_INLINE_PREP_MAX, build_prep_packet
from jobhunter.renderer import (
    build_cover_letter_context,
    build_cv_context,
    build_pdf_filenames,
    deny_url_fetcher,
    render_application_bundle,
    slugify_artifact_dir,
    write_bundle_artifacts,
)
from jobhunter.telegram import TelegramClient, TelegramError, handle_update, send_prep_for_job
from jobhunter.validator import validate_render_payload


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = PROJECT_ROOT / "cv_baseline.example.yaml"


def _load_baseline() -> dict:
    with BASELINE_PATH.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _make_config(tmp_dir: Path) -> Config:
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
        tg_chat_id="999",
        tz="Europe/Stockholm",
    )


def _valid_diff_dict(lang: str = "en", include_gpa: bool = False) -> dict:
    return {
        "language": lang,
        "include_gpa": include_gpa,
        "cv_summary": (
            "Final-year Software Engineering student graduating May 2027 with hands-on "
            "Debian Linux, Docker Compose, Ansible, and networking experience."
        ),
        "prioritize_skills": ["systemd", "Bash", "Docker"],
        "include_fact_ids": ["exp_neocortex_1", "proj_mcpc_1", "proj_mcpc_2"],
        "bullet_overrides": {
            "exp_neocortex_1": "Supported Linux staging systems and wrote practical troubleshooting notes.",
        },
        "cover_letter_paragraphs": [
            (
                "I am applying for the Junior Linux Operations role while finishing my degree "
                "at Linnaeus University, expected May 2027. I live in Sweden with EU Long-Term "
                "Resident status, hold a B driving license, and can relocate anywhere in Sweden."
            ),
            (
                "I operate a Debian 13 server running Docker Compose services behind firewalld, "
                "WireGuard, and Tailscale, backed up nightly with Restic and SQLite snapshots. "
                "My work at Neocortex AB focuses on clear troubleshooting and PR-reviewed configs."
            ),
            (
                "English is my fluent working language and my Swedish is basic but actively "
                "improving. I would be glad to discuss how I can help keep your systems reliable "
                "and keep learning alongside your team."
            ),
        ],
    }


def _fake_html_renderer(template_name: str, context: dict) -> str:
    mode = "compact" if context.get("compact") else "normal"
    return f"{template_name}:{mode}:{context['lang']}:{len(context.get('experience_entries', []))}"


class _FakeTelegram:
    def __init__(self, file_text: str = ""):
        self.sent: list[tuple[str, dict | None, str | None]] = []
        self.docs: list[tuple[Path, str, str]] = []
        self.doc_markups: list[dict | None] = []
        self.answers: list[tuple[str, str]] = []
        self.edits: list[tuple[int, dict | None]] = []
        self.file_text = file_text

    def send_message(self, text: str, reply_markup: dict | None = None, parse_mode: str | None = "HTML", **kwargs) -> int:
        self.sent.append((text, reply_markup, parse_mode))
        return 200 + len(self.sent)

    def send_document(self, file_path: Path, caption: str = "", content_type: str = "application/pdf", **kwargs) -> int:
        self.docs.append((Path(file_path), caption, content_type))
        self.doc_markups.append(kwargs.get("reply_markup"))
        return 300 + len(self.docs)

    def download_file_text(self, file_id: str, max_bytes: int = 524288) -> str:
        return self.file_text

    def answer_callback_query(self, callback_id: str, text: str) -> None:
        self.answers.append((callback_id, text))

    def edit_message_reply_markup(self, message_id: int, reply_markup: dict | None) -> None:
        self.edits.append((message_id, reply_markup))


class TestHybridRendererAndValidator(unittest.TestCase):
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

    def test_templates_avoid_jinja_dict_method_collisions(self):
        tpl_dir = PROJECT_ROOT / "jobhunter" / "templates"
        tag_re = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)
        method_re = re.compile(
            r"\.(?:items|keys|values|get|pop|popitem|copy|clear|update|setdefault|fromkeys)\b"
        )
        for tpl_path in sorted(tpl_dir.glob("*.j2")):
            content = tpl_path.read_text(encoding="utf-8")
            with self.subTest(template=tpl_path.name):
                hits = [
                    match.group(0)
                    for tag in tag_re.findall(content)
                    for match in method_re.finditer(tag)
                ]
                self.assertEqual(hits, [], f"Jinja dict-method collision in {tpl_path.name}: {hits}")

    def test_diff_mode_verbatim_baseline_and_default_off_gpa(self):
        baseline = _load_baseline()
        baseline["education"][0]["credits"] = "115.5 / 180 ECTS"
        baseline["languages"][1]["level_sv"] = "Grundläggande (aktivt under utveckling)"

        # include_gpa=False omits BOTH GPA and ECTS.
        ctx_no_gpa = build_cv_context(baseline, _valid_diff_dict("sv", include_gpa=False), "sv")
        edu_bullets = " ".join(ctx_no_gpa["education_entries"][0]["bullets"])
        self.assertNotIn("3.47", edu_bullets)
        self.assertNotIn("ECTS", edu_bullets)

        # include_gpa=True renders credits and GPA.
        ctx_gpa = build_cv_context(baseline, _valid_diff_dict("en", include_gpa=True), "en")
        edu_bullets_gpa = " ".join(ctx_gpa["education_entries"][0]["bullets"])
        self.assertIn("3.47", edu_bullets_gpa)
        self.assertIn("115.5 / 180 ECTS", edu_bullets_gpa)

        # Override applied to exp_neocortex_1; proj_mcpc_1 uses verbatim Swedish baseline text.
        self.assertEqual(
            ctx_no_gpa["experience_entries"][0]["bullets"],
            ["Supported Linux staging systems and wrote practical troubleshooting notes."],
        )
        proj_bullets = ctx_no_gpa["project_entries"][0]["bullets"]
        self.assertEqual(len(proj_bullets), 2)
        self.assertIn("Driftar en headless Debian 13-server", proj_bullets[0])
        # proj_linux omitted because none of its fact_ids are in include_fact_ids.
        self.assertEqual(len(ctx_no_gpa["project_entries"]), 1)
        # No nested parens and skill priority floats systemd to front.
        self.assertIn("Svenska (Grundläggande, aktivt under utveckling)", ctx_no_gpa["languages_line"])
        self.assertEqual(ctx_no_gpa["skill_groups"][0]["items"][0], "systemd")

        # Duplicate greeting + sign-off stripped in cover letter context.
        diff_dup = _valid_diff_dict("sv")
        diff_dup["cover_letter_paragraphs"] = [
            "Hej Exempel AB, jag söker rollen som junior drifttekniker.",
            "Jag jobbar med Linux och Docker.",
            "Med vänliga hälsningar,",
        ]
        cl_ctx = build_cover_letter_context(
            baseline, diff_dup, {"id": 7, "employer_raw": "Exempel AB"}, "sv", "2026-12-21"
        )
        self.assertEqual(cl_ctx["greeting"], "Hej Exempel AB,")
        self.assertEqual(cl_ctx["paragraphs"], ["Jag söker rollen som junior drifttekniker.", "Jag jobbar med Linux och Docker."])

    def test_validate_render_payload_hard_errors_vs_soft_warnings(self):
        baseline = _load_baseline()
        # Code-fenced valid JSON with soft warnings (unverified prioritize_skill, long CL, unheld tech in CL).
        soft = _valid_diff_dict("en")
        soft["prioritize_skills"].append("ImaginaryTool")
        soft["cover_letter_paragraphs"].append(" ".join(["linux"] * 220) + " Eager to learn Kubernetes next.")
        fenced = f"```json\n{json.dumps(soft)}\n```"
        res_ok = validate_render_payload(fenced, baseline)
        self.assertTrue(res_ok.ok, res_ok.errors)
        joined_warn = " | ".join(res_ok.warnings)
        self.assertIn("ImaginaryTool", joined_warn)
        self.assertIn("words", joined_warn)
        self.assertIn("Kubernetes", joined_warn)

        # Hard errors: bad fact_id, nested parens, unheld skill in CV summary, markdown, bad include_gpa.
        bad = _valid_diff_dict("en")
        bad["include_gpa"] = "yes"
        bad["cv_summary"] = "Runs **Terraform** clusters ((daily))."
        bad["include_fact_ids"].append("proj_fake_99")
        bad["bullet_overrides"]["exp_neocortex_1"] = "I have 5+ years of production experience."
        res_bad = validate_render_payload(json.dumps(bad), baseline)
        self.assertFalse(res_bad.ok)
        joined_err = " | ".join(res_bad.errors)
        self.assertIn("include_gpa", joined_err)
        self.assertIn("Terraform", joined_err)
        self.assertIn("markdown tokens", joined_err)
        self.assertIn("nested or double parentheses", joined_err)
        self.assertIn("unknown fact_id: 'proj_fake_99'", joined_err)
        self.assertIn("banned claim pattern", joined_err)

    def test_deny_url_fetcher_slugify_and_bundle_artifacts(self):
        for url in ("http://example.com/a.png", "https://evil.test/x", "file:///etc/passwd"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    deny_url_fetcher(url)
        slug = slugify_artifact_dir(12, "Göteborgs Drift AB", "../../Junior / Ärende!")
        self.assertTrue(slug.startswith("job-12-goteborgs-drift-ab"))
        self.assertNotIn("..", slug)

        baseline = _load_baseline()
        job = {"id": 9, "employer_raw": "Alpha AB", "title_raw": "Linux Tech"}

        def fake_pdf(html_str: str) -> tuple[bytes, int]:
            if html_str.startswith("cv.html.j2:normal"):
                return b"%PDF-cv-3", 3
            if html_str.startswith("cv.html.j2:compact"):
                return b"%PDF-cv-2", 2
            if html_str.startswith("cover_letter.html.j2:normal"):
                return b"%PDF-cl-2", 2
            return b"%PDF-cl-1", 1

        bundle = render_application_bundle(
            baseline, _valid_diff_dict("en"), job, "en", "2026-12-21",
            html_renderer=_fake_html_renderer, pdf_renderer=fake_pdf,
        )
        self.assertTrue(bundle.cv_compact)
        self.assertTrue(bundle.cl_compact)
        self.assertFalse(bundle.overflow)
        with tempfile.TemporaryDirectory() as tmp:
            paths = write_bundle_artifacts(Path(tmp), job, _valid_diff_dict("en"), bundle)
            for key in ("json", "cv_html", "cv_pdf", "cl_html", "cl_pdf"):
                self.assertTrue(paths[key].exists())

    def test_greeting_override_sole_prop_flip_validation_and_prep_packet(self):
        baseline = _load_baseline()

        # Custom greeting override kept verbatim, auto-comma when trailing punctuation omitted.
        d_custom = _valid_diff_dict("sv")
        d_custom["greeting"] = "Hej Pontus och Numera,"
        ctx1 = build_cover_letter_context(
            baseline, d_custom, {"id": 6, "employer_raw": "Magnusson, Pontus"}, "sv", "2026-12-21"
        )
        self.assertEqual(ctx1["greeting"], "Hej Pontus och Numera,")

        d_nocomma = _valid_diff_dict("sv")
        d_nocomma["greeting"] = "Hej Numera"
        ctx2 = build_cover_letter_context(
            baseline, d_nocomma, {"id": 6, "employer_raw": "Magnusson, Pontus"}, "sv", "2026-12-21"
        )
        self.assertEqual(ctx2["greeting"], "Hej Numera,")

        # Sole-proprietor flip fallback when greeting is omitted/empty; AB unchanged.
        d_empty = _valid_diff_dict("sv")
        d_empty["greeting"] = ""
        ctx_flip = build_cover_letter_context(
            baseline, d_empty, {"id": 6, "employer_raw": "Magnusson, Pontus"}, "sv", "2026-12-21"
        )
        self.assertEqual(ctx_flip["greeting"], "Hej Pontus Magnusson,")

        ctx_ab = build_cover_letter_context(
            baseline, d_empty, {"id": 7, "employer_raw": "Exempel AB"}, "sv", "2026-12-21"
        )
        self.assertEqual(ctx_ab["greeting"], "Hej Exempel AB,")

        # validate_render_payload greeting validation.
        res_ok = validate_render_payload(json.dumps(d_custom), baseline)
        self.assertTrue(res_ok.ok, res_ok.errors)

        for label, bad_val, expect_sub in (
            ("non_string", 123, "greeting must be a string"),
            ("multiline", "Hej\nPontus", "greeting must be a single line"),
            ("markdown", "Hej **Pontus**", "greeting contains markdown tokens"),
            ("too_long", "Hej " + ("A" * 125), "greeting exceeds 120 chars"),
        ):
            with self.subTest(case=label):
                bad = _valid_diff_dict("sv")
                bad["greeting"] = bad_val
                res_bad = validate_render_payload(json.dumps(bad), baseline)
                self.assertFalse(res_bad.ok)
                self.assertIn(expect_sub, " | ".join(res_bad.errors))

        # build_prep_packet includes greeting field, Allowed skills, and part-time accuracy rule.
        pkt = build_prep_packet(
            {
                "id": 6,
                "title_raw": "Driftansvarig",
                "employer_raw": "Magnusson, Pontus",
                "description_snapshot": "Linux och Docker.",
            },
            {},
            baseline,
        )
        self.assertIn('"greeting": ""', pkt)
        self.assertIn("Allowed skills (use exact names in prioritize_skills):", pkt)
        self.assertIn("part-time", pkt)

    def test_validate_render_payload_unwraps_terminal_wrapped_newlines(self):
        baseline = _load_baseline()
        wrapped = (
            '{\n'
            '  "language": "sv",\n'
            '  "include_gpa": false,\n'
            '  "greeting": "Hej Pontus och Numera,",\n'
            '  "cv_summary": "Sistaårsstudent med fokus på\n'
            '      Linux-drift, nätverk och säkerhet i Debian 13.",\n'
            '  "prioritize_skills": ["Debian Linux", "Docker"],\n'
            '  "include_fact_ids": ["exp_neocortex_1", "proj_mcpc_1"],\n'
            '  "bullet_overrides": {},\n'
            '  "cover_letter_paragraphs": [\n'
            '    "Jag söker tjänsten hos\n'
            '      Numera och arbetar med Linux och Docker.",\n'
            '    "Engelska är mitt flytande arbetsspråk och min svenska är\n'
            '      grundläggande men förbättras varje dag."\n'
            '  ]\n'
            '}'
        )
        res = validate_render_payload(wrapped, baseline)
        self.assertTrue(res.ok, res.errors)
        assert res.data is not None
        self.assertNotIn("\n", res.data["cv_summary"])
        self.assertIn("på Linux-drift", res.data["cv_summary"])
        self.assertNotIn("\n", res.data["cover_letter_paragraphs"][0])
        self.assertIn("hos Numera", res.data["cover_letter_paragraphs"][0])

    def test_pdf_filenames_company_name_and_exports_mirror(self):
        baseline = _load_baseline()
        self.assertEqual(
            build_pdf_filenames(baseline, {"employer_raw": "SATCUBE AB"}, {}, "en"),
            (
                "SATCUBE",
                "Your_Full_Name_CV_SATCUBE.pdf",
                "Your_Full_Name_Cover_Letter_SATCUBE.pdf",
            ),
        )
        self.assertEqual(
            build_pdf_filenames(
                baseline,
                {"employer_raw": "Magnusson, Pontus"},
                {"company_name": "Numera"},
                "sv",
            ),
            (
                "Numera",
                "Your_Full_Name_CV_Numera.pdf",
                "Your_Full_Name_Personligt_Brev_Numera.pdf",
            ),
        )
        self.assertEqual(
            build_pdf_filenames(baseline, {"employer_raw": "Magnusson, Pontus"}, {}, "sv"),
            (
                "Pontus_Magnusson",
                "Your_Full_Name_CV_Pontus_Magnusson.pdf",
                "Your_Full_Name_Personligt_Brev_Pontus_Magnusson.pdf",
            ),
        )

        # validate_render_payload company_name rules.
        good = _valid_diff_dict("sv")
        good["company_name"] = "Numera"
        self.assertTrue(validate_render_payload(json.dumps(good), baseline).ok)
        for label, bad_val, expect_sub in (
            ("non_string", 42, "company_name must be a string"),
            ("multiline", "Num\nera", "company_name must be a single line"),
            ("traversal", "../etc", "forbidden path characters"),
            ("slash", "a/b", "forbidden path characters"),
        ):
            with self.subTest(case=label):
                bad = _valid_diff_dict("sv")
                bad["company_name"] = bad_val
                res_bad = validate_render_payload(json.dumps(bad), baseline)
                self.assertFalse(res_bad.ok)
                self.assertIn(expect_sub, " | ".join(res_bad.errors))

        # build_prep_packet advertises company_name field.
        pkt = build_prep_packet(
            {"id": 6, "title_raw": "Drift", "employer_raw": "Magnusson, Pontus", "description_snapshot": "Linux."},
            {},
            baseline,
        )
        self.assertIn('"company_name": ""', pkt)


class TestHybridPrepAndTelegramRoundTrip(unittest.TestCase):
    def test_prep_inline_vs_txt_attachment_and_reply_to_render(self):
        t0 = datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            tg = _FakeTelegram()
            with JobStore(cfg.db_path) as store:
                filt = FilterResult(True, None, ["linux"], "sv", "Växjö", "priority", "onsite_or_unspecified", False, False)
                jid_short, _ = store.upsert_ingested_ad(
                    JobAd(
                        "jobtech",
                        "1",
                        "Junior Linux Admin",
                        "A AB",
                        "Kort annons om Linux och Docker.",
                        municipality="Växjö",
                        apply_url="https://example.se/apply/1",
                        application_deadline="2027-03-31T23:59:59",
                        application_email="jobs@example.se",
                    ),
                    filt, now_utc=t0,
                )
                jid_long, _ = store.upsert_ingested_ad(
                    JobAd("jobtech", "2", "Linux Drift", "B AB", "Linux Docker " * 400, municipality="Stockholm"),
                    filt, now_utc=t0,
                )
                store.mark_status(jid_short, "shortlisted", now_utc=t0)
                store.mark_status(jid_long, "shortlisted", now_utc=t0)

                # Short ad -> inline plain text (parse_mode=None), prep_msg saved.
                cb_prep = {
                    "callback_query": {
                        "id": "cb_prep",
                        "data": f"prep:{jid_short}",
                        "message": {"message_id": 50, "chat": {"id": 999}},
                    }
                }
                self.assertTrue(handle_update(cb_prep, store, tg, cfg))
                self.assertEqual(tg.answers[-1][0], "cb_prep")
                self.assertIsNone(tg.sent[-1][2])
                self.assertIn('"include_gpa": false', tg.sent[-1][0])
                self.assertIn("Kort annons om Linux", tg.sent[-1][0])
                prep_msg_id = 200 + len(tg.sent)
                self.assertEqual(store.get_state(f"prep_msg:{prep_msg_id}"), str(jid_short))

                # Long ad (>3800 chars) -> .txt document attachment.
                long_row = store.fetch_job_with_eval(jid_long)
                assert long_row is not None
                pkt_long = build_prep_packet(long_row, {}, _load_baseline())
                self.assertGreater(len(pkt_long), TELEGRAM_INLINE_PREP_MAX)
                sent_doc_id = send_prep_for_job(jid_long, cfg, store, tg)
                self.assertEqual(tg.docs[-1][2], "text/plain; charset=utf-8")
                self.assertEqual(store.get_state(f"prep_msg:{sent_doc_id}"), str(jid_long))

                # Direct reply to short Prep message with valid Gemini JSON -> renders PDFs!
                reply_ok = {
                    "message": {
                        "chat": {"id": 999},
                        "text": json.dumps(_valid_diff_dict("sv")),
                        "reply_to_message": {"message_id": prep_msg_id},
                    }
                }
                self.assertTrue(
                    handle_update(
                        reply_ok, store, tg, cfg,
                        html_renderer=_fake_html_renderer,
                        pdf_renderer=lambda h: (b"%PDF-ok", 2 if "cv.html" in h else 1),
                    )
                )
                self.assertEqual(store.conn.execute("SELECT status FROM jobs WHERE id = ?", (jid_short,)).fetchone()[0], "drafted")
                self.assertEqual(tg.docs[-2][0].name, "Your_Full_Name_CV_A.pdf")
                self.assertEqual(tg.docs[-1][0].name, "Your_Full_Name_Personligt_Brev_A.pdf")
                self.assertTrue((cfg.exports_dir / "A" / "Your_Full_Name_CV_A.pdf").exists())
                self.assertTrue((cfg.exports_dir / "A" / "Your_Full_Name_Personligt_Brev_A.pdf").exists())
                cl_caption = tg.docs[-1][1]
                self.assertIn('<a href="https://example.se/apply/1">Apply / View Ad</a>', cl_caption)
                self.assertIn("Deadline: 2027-03-31", cl_caption)
                self.assertIn("Email: jobs@example.se", cl_caption)
                cl_markup = tg.doc_markups[-1]
                self.assertIsNotNone(cl_markup)
                self.assertEqual(cl_markup["inline_keyboard"][0][0]["text"], "✅ Applied")
                self.assertEqual(cl_markup["inline_keyboard"][0][0]["callback_data"], f"mark:{jid_short}:applied")

                # Invalid reply -> clean error message back in Telegram.
                reply_bad = {
                    "message": {
                        "chat": {"id": 999},
                        "text": "not valid json",
                        "reply_to_message": {"message_id": prep_msg_id},
                    }
                }
                handle_update(reply_bad, store, tg, cfg)
                self.assertIn("Could not render", tg.sent[-1][0])

                # /render <id> via uploaded .json document.
                tg_doc = _FakeTelegram(file_text=json.dumps(_valid_diff_dict("en")))
                doc_cmd = {
                    "message": {
                        "chat": {"id": 999},
                        "caption": f"/render {jid_long}",
                        "document": {"file_id": "file_abc", "file_name": "gemini.json"},
                    }
                }
                handle_update(
                    doc_cmd, store, tg_doc, cfg,
                    html_renderer=_fake_html_renderer,
                    pdf_renderer=lambda h: (b"%PDF-doc", 2 if "cv.html" in h else 1),
                )
                self.assertEqual(store.conn.execute("SELECT status FROM jobs WHERE id = ?", (jid_long,)).fetchone()[0], "drafted")
                self.assertEqual(len(tg_doc.docs), 2)

    def test_drain_is_stage1_only_no_local_stage2(self):
        t0 = datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _make_config(Path(tmp))
            tg = _FakeTelegram()
            with JobStore(cfg.db_path) as store:
                filt = FilterResult(True, None, ["linux"], "en", "Växjö", "priority", "onsite_or_unspecified", False, False)
                jid, _ = store.upsert_ingested_ad(
                    JobAd("jobtech", "1", "Junior Linux Admin", "A AB", "Linux and Docker.", municipality="Växjö"),
                    filt, now_utc=t0,
                )
                calls = 0

                def fake_chat(self, **kwargs):
                    nonlocal calls
                    calls += 1
                    return LLMResponse(
                        json.dumps({
                            "fit_score": 9,
                            "ad_language": "en",
                            "fit_bullets": ["Great match."],
                            "gap_bullets": [],
                            "blockers": [],
                            "reasoning_short": "Strong junior fit.",
                        }),
                        "qwen-mock", 1.0, 50, 30, True,
                    )

                with (
                    mock.patch.object(OpenAICompatClient, "probe", return_value=["qwen-mock"]),
                    mock.patch.object(OpenAICompatClient, "chat_json", fake_chat),
                ):
                    summary = run_drain(cfg, store, tg=tg, now_utc=t0)

                # Even a 9/10 makes exactly 1 LLM call (Stage 1 only) and shows [Prep] button.
                self.assertEqual(calls, 1)
                self.assertEqual(summary["shortlisted"], 1)
                self.assertEqual(store.conn.execute("SELECT status FROM jobs WHERE id = ?", (jid,)).fetchone()[0], "shortlisted")
                self.assertEqual(tg.sent[0][1]["inline_keyboard"][0][0]["text"], "📋 Prep")
                self.assertEqual(tg.docs, [])

    def test_send_document_token_redaction(self):
        secret = "123456:placeholder_fake_token_example"
        client = TelegramClient(bot_token=secret, allowed_chat_id="999")
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / "cv.pdf"
            f.write_bytes(b"%PDF-1.7")

            def fake_err(req, timeout=0):
                raise urllib.error.HTTPError(
                    req.full_url, 401, "Unauthorized", hdrs=None,
                    fp=io.BytesIO(f"bad {secret}".encode("utf-8")),
                )

            with mock.patch("urllib.request.urlopen", side_effect=fake_err):
                with self.assertRaises(TelegramError) as ctx:
                    client.send_document(f)
            self.assertNotIn(secret, str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
