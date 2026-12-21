"""Unit tests for Stage 1/2 validators, OpenAICompatClient, and bench_qwen."""

from __future__ import annotations

import argparse
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
import urllib.error

import yaml

from jobhunter.llm_client import LLMOfflineError, OpenAICompatClient
from jobhunter.models import FilterResult, JobAd, LLMResponse
from jobhunter.prompts import build_stage1_messages, build_stage2_messages
from jobhunter.validator import find_markdown_tokens, validate_stage1, validate_stage2


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BASELINE_PATH = PROJECT_ROOT / "cv_baseline.example.yaml"
BENCH_PATH = PROJECT_ROOT / "scripts" / "bench_qwen.py"


def _load_bench_module():
    spec = importlib.util.spec_from_file_location("bench_qwen", str(BENCH_PATH))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["bench_qwen"] = mod
    spec.loader.exec_module(mod)
    return mod


def _load_baseline() -> dict:
    with BASELINE_PATH.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _valid_stage1_dict(ad_language: str = "en", fit_score: int = 8) -> dict:
    return {
        "fit_score": fit_score,
        "ad_language": ad_language,
        "fit_bullets": [
            "Strong homelab experience with Debian, Docker Compose, and systemd.",
            "Holds B-körkort and EU Long-Term Resident status with no permit needed.",
        ],
        "gap_bullets": ["Limited commercial production years prior to May 2027 graduation."],
        "blockers": [],
        "reasoning_short": "Solid early-career Linux operations match with clear hands-on projects.",
    }


def _en_cover_letter() -> list[str]:
    return [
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


def _sv_cover_letter() -> list[str]:
    return [
        (
            "Jag söker rollen som junior drifttekniker inför min förväntade examen från "
            "Linnéuniversitetet i maj 2027. Jag är varaktigt bosatt i Sverige, har B-körkort "
            "och är flexibel med flytt inom landet. Engelska är mitt flytande arbetsspråk och "
            "min svenska är grundläggande men aktivt under utveckling, vilket jag alltid vill "
            "vara transparent med redan i första kontakten med er."
        ),
        (
            "Vid sidan av studierna driftar jag en headless Debian 13-server med över femton "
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


def _valid_stage2_dict(lang: str = "en") -> dict:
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
                "fact_id": "proj_linux_2",
                "text": "Authored an Ansible hardening playbook for SSH defaults, firewall rules, and Debian setup.",
            },
            {
                "fact_id": "exp_neocortex_1",
                "text": "Supported Linux/IT systems and documented structured troubleshooting steps for team reuse.",
            },
        ],
        "cover_letter_paragraphs": _sv_cover_letter() if lang == "sv" else _en_cover_letter(),
    }


class TestValidators(unittest.TestCase):
    def setUp(self):
        self.baseline = _load_baseline()

    def test_stage1_clean_and_wrapper_stripping(self):
        raw = json.dumps(_valid_stage1_dict())
        res = validate_stage1(raw, self.baseline)
        self.assertTrue(res.ok, res.errors)
        self.assertTrue(res.clean_json)
        self.assertFalse(res.had_think_tags)
        self.assertFalse(res.had_code_fence)

        wrapped = f"<think>internal note</think>\n```json\n{raw}\n```"
        res2 = validate_stage1(wrapped, self.baseline)
        self.assertTrue(res2.ok, res2.errors)
        self.assertTrue(res2.had_think_tags)
        self.assertTrue(res2.had_code_fence)
        self.assertFalse(res2.clean_json)

    def test_stage1_rejects_bool_score_and_warns_false_work_permit_blocker(self):
        bad = _valid_stage1_dict()
        bad["fit_score"] = True
        bad["blockers"] = ["Requires work permit sponsorship"]
        res = validate_stage1(json.dumps(bad), self.baseline)
        self.assertFalse(res.ok)
        self.assertTrue(any("fit_score" in e for e in res.errors))
        self.assertTrue(any("work-permit" in w for w in res.warnings))

    def test_stage2_clean_en_and_sv_pass(self):
        res_en = validate_stage2(json.dumps(_valid_stage2_dict("en")), self.baseline, "en")
        self.assertTrue(res_en.ok, res_en.errors)

        res_sv = validate_stage2(json.dumps(_valid_stage2_dict("sv")), self.baseline, "sv")
        self.assertTrue(res_sv.ok, res_sv.errors)

    def test_stage2_rejects_hallucinated_skill_and_bad_or_duplicate_fact_ids(self):
        bad = _valid_stage2_dict("en")
        bad["selected_skills"].append("Terraform")
        bad["tailored_bullets"].append(
            {"fact_id": "proj_fake_99", "text": "Managed large enterprise Kubernetes clusters daily."}
        )
        bad["tailored_bullets"].append(
            {"fact_id": "proj_mcpc_1", "text": "Duplicate fact ID bullet that should fail cleanly."}
        )
        res = validate_stage2(json.dumps(bad), self.baseline, "en")
        self.assertFalse(res.ok)
        joined = " | ".join(res.errors)
        self.assertIn("unverified skill: 'Terraform'", joined)
        self.assertIn("unknown fact_id: 'proj_fake_99'", joined)
        self.assertIn("duplicate fact_id: 'proj_mcpc_1'", joined)
        self.assertIn("unheld skills: Kubernetes", joined)

    def test_stage2_rejects_markdown_and_ban_phrases_and_allows_csharp(self):
        self.assertEqual(find_markdown_tokens("Familiar with C# basics"), [])
        self.assertIn("**", find_markdown_tokens("Uses **Linux** daily"))
        self.assertIn("leading bullet", find_markdown_tokens("- Linux server admin"))

        bad = _valid_stage2_dict("en")
        bad["cv_summary"] = "I have **5+ years of production experience** and am fluent in Swedish."
        res = validate_stage2(json.dumps(bad), self.baseline, "en")
        self.assertFalse(res.ok)
        joined = " | ".join(res.errors)
        self.assertIn("markdown tokens", joined)
        self.assertIn("banned claim pattern", joined)

    def test_stage2_cover_letter_word_bounds_unheld_warning_and_sv_honesty(self):
        too_short = _valid_stage2_dict("en")
        too_short["cover_letter_paragraphs"] = ["One short.", "Two short.", "Three short."]
        res_short = validate_stage2(json.dumps(too_short), self.baseline, "en")
        self.assertFalse(res_short.ok)
        self.assertTrue(any("160-290" in e for e in res_short.errors))

        sv_no_honesty = _valid_stage2_dict("sv")
        sv_no_honesty["cover_letter_paragraphs"] = [
            p.replace("Engelska", "Kommunikation").replace("engelska", "kommunikation")
            for p in sv_no_honesty["cover_letter_paragraphs"]
        ]
        res_sv = validate_stage2(json.dumps(sv_no_honesty), self.baseline, "sv")
        self.assertFalse(res_sv.ok)
        self.assertTrue(any("engelsk" in e for e in res_sv.errors))

        with_cl_unheld = _valid_stage2_dict("en")
        with_cl_unheld["cover_letter_paragraphs"][0] += " Excited to learn Terraform next."
        res_warn = validate_stage2(json.dumps(with_cl_unheld), self.baseline, "en")
        self.assertTrue(res_warn.ok, res_warn.errors)
        self.assertTrue(any("Terraform" in w for w in res_warn.warnings))


class TestOpenAICompatClient(unittest.TestCase):
    def test_response_format_fallback_on_http_400(self):
        client = OpenAICompatClient(base_url="http://127.0.0.1:8080", api_key="placeholder_key_example")
        seen_bodies: list[dict] = []

        class _FakeResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=0):
            body = json.loads(req.data.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    hdrs=None,
                    fp=io.BytesIO(b'{"error":"unsupported parameter response_format"}'),
                )
            return _FakeResp(
                {
                    "model": "qwen-test",
                    "choices": [{"message": {"content": '{"ok": true}'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            resp = client.chat_json([{"role": "user", "content": "hi"}], model="qwen-test")

        self.assertEqual(len(seen_bodies), 2)
        self.assertIn("response_format", seen_bodies[0])
        self.assertNotIn("response_format", seen_bodies[1])
        self.assertFalse(resp.used_response_format)
        self.assertEqual(resp.content, '{"ok": true}')

    def test_probe_raises_offline_error_on_timeout(self):
        client = OpenAICompatClient(base_url="http://127.0.0.1:8080/v1")
        with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(LLMOfflineError):
                client.probe(timeout=3.0)

    def test_enable_thinking_false_fallback_and_reasoning_chars(self):
        client = OpenAICompatClient(base_url="http://127.0.0.1:8080/v1")
        seen_bodies: list[dict] = []

        class _FakeResp:
            def __init__(self, payload: dict):
                self._raw = json.dumps(payload).encode("utf-8")

            def read(self):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=0):
            body = json.loads(req.data.decode("utf-8"))
            seen_bodies.append(body)
            if len(seen_bodies) == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    hdrs=None,
                    fp=io.BytesIO(b'{"error":"unknown field chat_template_kwargs"}'),
                )
            return _FakeResp(
                {
                    "model": "qwen-test",
                    "choices": [
                        {
                            "message": {
                                "content": '{"ok": true}',
                                "reasoning_content": "hidden chain of thought",
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8},
                }
            )

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            resp = client.chat_json(
                [{"role": "user", "content": "hi"}],
                model="qwen-test",
                enable_thinking=False,
            )

        self.assertEqual(len(seen_bodies), 2)
        self.assertEqual(seen_bodies[0].get("chat_template_kwargs"), {"enable_thinking": False})
        self.assertNotIn("chat_template_kwargs", seen_bodies[1])
        self.assertTrue(resp.used_response_format)
        self.assertEqual(resp.reasoning_chars, len("hidden chain of thought"))

    def test_prompts_enforce_english_stage1_and_swedish_diacritics(self):
        baseline = _load_baseline()
        ad = JobAd(
            source="jobtech",
            external_id="555",
            headline="Junior Drifttekniker",
            employer="Exempel AB",
            description="Linux och Docker.",
            municipality="Växjö",
        )
        filt = FilterResult(
            accepted=True,
            reject_reason=None,
            matched_keywords=["linux", "docker"],
            ad_language_guess="sv",
            location_city="Växjö",
            location_tier="priority",
            work_mode="onsite_or_unspecified",
            fluent_swedish_flag=False,
            b_license_required=False,
        )
        s1_sys = build_stage1_messages(ad, filt, baseline)[0]["content"]
        self.assertIn("ENGLISH even when the job ad is in Swedish", s1_sys)
        self.assertIn("MAXIMUM 3 items", s1_sys)
        self.assertIn("några år", s1_sys)
        self.assertIn("fluent_swedish_phrase_detected is false", s1_sys)

        s2_msgs = build_stage2_messages(ad, baseline, "sv", _valid_stage1_dict("sv", 8))
        s2_sys = s2_msgs[0]["content"]
        s2_user = s2_msgs[1]["content"]
        self.assertIn("å, ä, ö", s2_sys)
        self.assertIn("Swenglish", s2_sys)
        self.assertIn("Driftar en headless Debian 13-server", s2_user)
        self.assertNotIn("Operates a headless Debian 13 server", s2_user)


class TestBenchQwenEndToEnd(unittest.TestCase):
    def test_mocked_benchmark_writes_artifacts_and_handles_mid_batch_offline(self):
        bench = _load_bench_module()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ads_path = tmp_path / "ads.json"
            out_dir = tmp_path / "out"
            ads_payload = [
                {
                    "external_id": "1",
                    "headline": "Junior Drifttekniker",
                    "employer": "Alpha AB",
                    "description": "Vi söker dig som kan Linux, Docker och IT-drift i Växjö.",
                    "municipality": "Växjö",
                    "webpage_url": "https://example.com/1",
                },
                {
                    "external_id": "2",
                    "headline": "Junior Linux Engineer",
                    "employer": "Beta AB",
                    "description": "Work with Linux, Docker Compose, and Ansible remotely.",
                    "municipality": "Stockholm",
                    "webpage_url": "https://example.com/2",
                },
            ]
            ads_path.write_text(json.dumps(ads_payload), encoding="utf-8")

            responses = [
                LLMResponse(json.dumps(_valid_stage1_dict("sv", 8)), "qwen-mock", 1.2, 100, 50, True),
                LLMResponse(json.dumps(_valid_stage2_dict("sv")), "qwen-mock", 3.4, 200, 150, True),
            ]
            call_count = 0

            def fake_chat_json(self, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count <= len(responses):
                    return responses[call_count - 1]
                raise LLMOfflineError("PC went to sleep")

            args = argparse.Namespace(
                baseline=str(BASELINE_PATH),
                base_url="http://127.0.0.1:8080/v1",
                api_key="",
                model="",
                count=2,
                days=14,
                limit=100,
                occupation_field="apaJ_2ja_LuF",
                query=None,
                ads_file=str(ads_path),
                out_dir=str(out_dir),
                filter_only=False,
                stage1_only=False,
                min_stage2_score=0,
                thinking="default",
                read_timeout=180.0,
            )

            with (
                mock.patch.object(OpenAICompatClient, "probe", return_value=["qwen-mock"]),
                mock.patch.object(OpenAICompatClient, "chat_json", fake_chat_json),
            ):
                rc = bench.run_benchmark(args)

            # Exits 2 because the second ad hit LLMOfflineError, yet first ad was preserved.
            self.assertEqual(rc, 2)
            self.assertTrue((out_dir / "selected_ads.json").exists())
            results_lines = (out_dir / "results.jsonl").read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(results_lines), 1)
            first_rec = json.loads(results_lines[0])
            self.assertTrue(first_rec["stage1"]["final_ok"])
            self.assertTrue(first_rec["stage2"]["final_ok"])
            review_md = (out_dir / "review.md").read_text(encoding="utf-8")
            self.assertIn("Junior Drifttekniker", review_md)
            self.assertIn("proj_mcpc_1", review_md)


if __name__ == "__main__":
    unittest.main()
