"""CLI entrypoint for ingest, drain, bot, status, list, mark, pause, and resume."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import sys

import yaml

from .config import load_config
from .db import HUMAN_MARKABLE_STATUSES, JobStore
from .llm_client import LLMHTTPError, LLMOfflineError, OpenAICompatClient
from .pipeline import LockBusyError, draft_single_job, run_drain, run_ingest
from .renderer import render_application_bundle, write_bundle_artifacts
from .telegram import TelegramClient, run_bot_loop


def _optional_tg(config) -> TelegramClient | None:
    if config.tg_bot_token and config.tg_chat_id:
        return TelegramClient(config.tg_bot_token, config.tg_chat_id)
    return None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jobhunter", description="Swedish IT job-hunter CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("ingest", help="Fetch JobTech ads, pre-filter at 0 tokens, and upsert to SQLite")
    sub.add_parser("drain", help="Score queued jobs via LLM and send Telegram cards")
    sub.add_parser("bot", help="Run outbound Telegram long-polling bot")

    p_status = sub.add_parser("status", help="Show pipeline counts and timestamps")
    p_status.add_argument("--check-llm", action="store_true", help="Probe LLM /v1/models (3s)")

    p_list = sub.add_parser("list", help="List tracked jobs")
    p_list.add_argument("--status", default=None, help="Filter by status")
    p_list.add_argument("--limit", type=int, default=20, help="Max rows (default: 20)")

    p_mark = sub.add_parser("mark", help="Mark a job as applied, skipped, or shortlisted")
    p_mark.add_argument("job_id", type=int, help="Canonical job ID")
    p_mark.add_argument("status", choices=sorted(HUMAN_MARKABLE_STATUSES))

    p_draft = sub.add_parser("draft", help="Queue a job for drafting or run Stage 2 immediately")
    p_draft.add_argument("job_id", type=int, help="Canonical job ID")
    p_draft.add_argument("--now", action="store_true", help="Draft immediately instead of queueing")

    p_smoke = sub.add_parser("render-smoke", help="Render EN+SV smoke-test PDFs via Jinja2+WeasyPrint")
    p_smoke.add_argument("--baseline", default=None, help="Override baseline YAML path")
    p_smoke.add_argument("--out-dir", default="/tmp/jobhunter-render-smoke", help="Output directory")

    sub.add_parser("pause", help="Pause LLM scoring during drain")
    sub.add_parser("resume", help="Resume LLM scoring during drain")
    return parser


def _build_synthetic_tailored(baseline: dict, lang: str) -> dict:
    skills = [str(s) for s in (baseline.get("allowed_skills") or [])[:8]]
    bullets: list[dict[str, str]] = []
    for section in ("experience", "projects"):
        for entry in baseline.get(section) or []:
            for fact in entry.get("facts") or []:
                fid = str(fact.get("fact_id") or "").strip()
                key = "text_sv" if lang == "sv" else "text_en"
                txt = str(fact.get(key) or fact.get("text_en") or "").strip()
                if fid and txt and len(bullets) < 6:
                    bullets.append({"fact_id": fid, "text": txt[:150]})
    if lang == "sv":
        summary = (
            "Sistaårsstudent i mjukvaruteknik med praktisk erfarenhet av Linux, Docker, "
            "Ansible, nätverk och automatiserad drift. Förväntad examen maj 2027."
        )
        paras = [
            (
                "Jag söker rollen som junior drifttekniker inför min förväntade examen i maj 2027. "
                "Jag är varaktigt bosatt i Sverige, har B-körkort och är öppen för flytt."
            ),
            (
                "Jag arbetar deltid med Linux-staging, Ansible, Docker Compose, nätverk, "
                "övervakning och tydlig dokumentation via Git pull requests."
            ),
            (
                "Engelska är mitt flytande arbetsspråk och min svenska är grundläggande men "
                "aktivt under utveckling. Tack för att ni läser min ansökan."
            ),
        ]
    else:
        summary = (
            "Final-year Software Engineering student graduating May 2027 with hands-on "
            "Linux, Docker Compose, Ansible, networking, and automated operations experience."
        )
        paras = [
            (
                "I am applying for the Junior Linux Operations role while completing my degree "
                "at Linnaeus University (expected May 2027). I am an EU Long-Term Resident with "
                "a B driving license and open to relocating across Sweden."
            ),
            (
                "My background combines PR-reviewed staging infrastructure work with operating "
                "a Debian 13 server using Docker Compose, Ansible, firewalld, WireGuard, and "
                "automated Restic backups with restore checks."
            ),
            (
                "I work fluently in English and am actively improving my Swedish. Thank you for "
                "your time and consideration."
            ),
        ]
    return {
        "language": lang,
        "cv_summary": summary,
        "selected_skills": skills,
        "tailored_bullets": bullets,
        "cover_letter_paragraphs": paras,
    }


def _run_render_smoke(baseline_path: Path, out_dir: Path) -> int:
    with baseline_path.open("r", encoding="utf-8") as fh:
        baseline = yaml.safe_load(fh)
    today_iso = datetime.now(timezone.utc).date().isoformat()
    report: dict[str, object] = {}
    ok = True
    for idx, lang in enumerate(("en", "sv"), start=1):
        tailored = _build_synthetic_tailored(baseline, lang)
        job = {
            "id": idx,
            "employer_raw": "Smoke Test AB",
            "title_raw": "Junior Linux Operations Technician",
            "locations_json": json.dumps(["Växjö"]),
        }
        bundle = render_application_bundle(baseline, tailored, job, lang, today_iso)
        paths = write_bundle_artifacts(out_dir, job, tailored, bundle)
        cv_magic = bundle.cv_pdf[:5] == b"%PDF-"
        cl_magic = bundle.cl_pdf[:5] == b"%PDF-"
        lang_ok = cv_magic and cl_magic and bundle.cv_pages <= 2 and bundle.cl_pages == 1
        ok = ok and lang_ok
        report[lang] = {
            "ok": lang_ok,
            "cv_pages": bundle.cv_pages,
            "cv_compact": bundle.cv_compact,
            "cl_pages": bundle.cl_pages,
            "cl_compact": bundle.cl_compact,
            "dir": str(paths["dir"]),
        }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    config = load_config()

    try:
        with JobStore(config.db_path) as store:
            if args.command == "ingest":
                stats = run_ingest(config, store)
                print(json.dumps(stats, ensure_ascii=False))
                return 0

            if args.command == "drain":
                tg = _optional_tg(config)
                summary = run_drain(config, store, tg=tg)
                print(json.dumps(summary, ensure_ascii=False))
                return 0

            if args.command == "bot":
                if not config.tg_bot_token or not config.tg_chat_id:
                    print(
                        "JOBHUNTER_TG_BOT_TOKEN and JOBHUNTER_TG_CHAT_ID are required for bot mode",
                        file=sys.stderr,
                    )
                    return 2
                tg = TelegramClient(config.tg_bot_token, config.tg_chat_id)
                run_bot_loop(config, store, tg)
                return 0

            if args.command == "status":
                out: dict[str, object] = {
                    "paused": store.get_state("paused") == "1",
                    "last_ingest_at": store.get_state("last_ingest_at"),
                    "last_drain_at": store.get_state("last_drain_at"),
                    "counts": store.status_counts(),
                }
                if args.check_llm:
                    client = OpenAICompatClient(config.llm_base_url, config.llm_api_key)
                    try:
                        models = client.probe(timeout=config.llm_probe_timeout)
                        out["llm"] = {"online": True, "models": models}
                    except (LLMOfflineError, LLMHTTPError) as exc:
                        out["llm"] = {"online": False, "error": str(exc)}
                print(json.dumps(out, ensure_ascii=False, indent=2))
                return 0

            if args.command == "list":
                rows = store.list_jobs(status=args.status, limit=args.limit)
                if not rows:
                    print("(no matching jobs)")
                    return 0
                for row in rows:
                    score = "-" if row["fit_score"] is None else f"{row['fit_score']}/10"
                    deadline = (row["latest_deadline"] or "").split("T", 1)[0] or "-"
                    reason = f" [{row['reject_reason']}]" if row["reject_reason"] else ""
                    print(
                        f"#{row['id']:>4} {row['status']:<12} {score:<5} "
                        f"{row['ad_language']:<2} dl:{deadline:<10} "
                        f"{row['title_raw']} — {row['employer_raw']}{reason}"
                    )
                return 0

            if args.command == "render-smoke":
                b_path = Path(args.baseline) if args.baseline else config.baseline_path
                return _run_render_smoke(b_path, Path(args.out_dir))

            if args.command == "draft":
                if not args.now:
                    updated = store.queue_draft(args.job_id)
                    if updated is None:
                        print(f"Job #{args.job_id} not found", file=sys.stderr)
                        return 1
                    print(f"Queued #{args.job_id} for drafting")
                    return 0
                job_row = store.fetch_job_with_eval(args.job_id)
                if job_row is None:
                    print(f"Job #{args.job_id} not found", file=sys.stderr)
                    return 1
                client = OpenAICompatClient(config.llm_base_url, config.llm_api_key)
                models = client.probe(timeout=config.llm_probe_timeout)
                model = config.llm_model or (models[0] if models else "")
                if not model:
                    print("No LLM model available", file=sys.stderr)
                    return 2
                with config.baseline_path.open("r", encoding="utf-8") as fh:
                    baseline = yaml.safe_load(fh)
                res = draft_single_job(
                    config=config,
                    store=store,
                    job_row=job_row,
                    llm_client=client,
                    model=model,
                    baseline=baseline,
                    tg=_optional_tg(config),
                )
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0

            if args.command == "mark":
                updated = store.mark_status(args.job_id, args.status)
                if updated is None:
                    print(f"Job #{args.job_id} not found", file=sys.stderr)
                    return 1
                print(f"Marked #{args.job_id} as {args.status}")
                return 0

            if args.command == "pause":
                store.set_state("paused", "1")
                print("Drain paused.")
                return 0

            if args.command == "resume":
                store.set_state("paused", "0")
                print("Drain resumed.")
                return 0

    except LockBusyError as exc:
        print(str(exc), file=sys.stderr)
        return 75

    return 2
