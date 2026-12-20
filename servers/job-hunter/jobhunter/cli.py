"""CLI entrypoint for ingest, drain, bot, status, list, mark, pause, and resume."""

from __future__ import annotations

import argparse
import json
import sys

from .config import load_config
from .db import HUMAN_MARKABLE_STATUSES, JobStore
from .llm_client import LLMHTTPError, LLMOfflineError, OpenAICompatClient
from .pipeline import LockBusyError, run_drain, run_ingest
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

    sub.add_parser("pause", help="Pause LLM scoring during drain")
    sub.add_parser("resume", help="Resume LLM scoring during drain")
    return parser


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
