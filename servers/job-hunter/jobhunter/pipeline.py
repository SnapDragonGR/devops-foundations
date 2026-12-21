"""Orchestration for locked ingest, resilient per-job drain, and Telegram delivery."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import html
import json
from pathlib import Path
import sys
from typing import Any

import yaml

from .config import Config
from .db import JobStore, parse_iso_utc
from .jobtech import JobTechAdapter
from .llm_client import LLMHTTPError, LLMOfflineError, OpenAICompatClient
from .models import FilterResult, JobAd, ValidationResult
from .prefilter import prefilter_ad
from .prompts import (
    build_repair_messages,
    build_shorten_messages,
    build_stage1_messages,
    build_stage2_messages,
)
from .renderer import RenderBundleResult, render_application_bundle, write_bundle_artifacts
from .sources import SourceAdapter
from .telegram import (
    TelegramClient,
    TelegramError,
    format_deadline_refresh_ping,
    format_job_card,
    job_card_keyboard,
)
from .validator import validate_stage1, validate_stage2


PROMPT_VERSION_STAGE1 = "stage1-v2"


class LockBusyError(RuntimeError):
    """Raised when another ingest or drain process already holds the lock."""


@contextmanager
def exclusive_lock(lock_path: Path) -> Iterator[None]:
    """Acquire a non-blocking exclusive flock, raising LockBusyError if held."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockBusyError(f"Lock already held: {lock_path}") from exc
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _load_baseline(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Baseline YAML must be a mapping: {path}")
    return data


def _json_list(raw: Any) -> list[str]:
    if not raw:
        return []
    try:
        items = json.loads(str(raw))
        return [str(x) for x in items] if isinstance(items, list) else []
    except json.JSONDecodeError:
        return []


def _row_to_ad_and_filter(row: dict[str, Any]) -> tuple[JobAd, FilterResult]:
    locations = _json_list(row.get("locations_json"))
    primary_city = locations[0] if locations else "Unknown"
    ad = JobAd(
        source="jobtech",
        external_id=str(row["id"]),
        headline=str(row.get("title_raw") or ""),
        employer=str(row.get("employer_raw") or "Unknown"),
        description=str(row.get("description_snapshot") or ""),
        municipality=primary_city,
        apply_url=str(row.get("primary_apply_url") or ""),
        webpage_url=str(row.get("primary_webpage_url") or ""),
        application_email=str(row.get("application_email") or ""),
        application_deadline=str(row.get("latest_deadline") or ""),
        driving_license_required=bool(row.get("driving_license_required_api")),
        raw_must_have_languages=_json_list(row.get("raw_must_have_languages_json")),
        raw_must_have_skills=_json_list(row.get("raw_must_have_skills_json")),
    )
    filt = FilterResult(
        accepted=True,
        reject_reason=None,
        matched_keywords=_json_list(row.get("matched_keywords_json")),
        ad_language_guess=str(row.get("ad_language") or "sv"),
        location_city=primary_city,
        location_tier=str(row.get("location_tier") or "other_sweden"),
        work_mode=str(row.get("work_mode") or "onsite_or_unspecified"),
        fluent_swedish_flag=bool(row.get("fluent_swedish_flag")),
        b_license_required=bool(row.get("b_license_required")),
    )
    return ad, filt


def _score_job_stage1(
    client: OpenAICompatClient,
    model: str,
    ad: JobAd,
    filt: FilterResult,
    baseline: dict[str, Any],
    enable_thinking: bool,
    read_timeout: float,
) -> tuple[ValidationResult, float, int | None, int | None, str]:
    msgs = build_stage1_messages(ad, filt, baseline)
    think_arg: bool | None = False if not enable_thinking else None
    max_tokens = 1536 if not enable_thinking else 2560

    resp1 = client.chat_json(
        messages=msgs,
        model=model,
        max_tokens=max_tokens,
        temperature=0.2,
        read_timeout=read_timeout,
        enable_thinking=think_arg,
    )
    val1 = validate_stage1(resp1.content, baseline)
    total_latency = resp1.latency_s
    prompt_tokens = resp1.prompt_tokens
    completion_tokens = resp1.completion_tokens
    used_model = resp1.model

    if val1.ok:
        return val1, total_latency, prompt_tokens, completion_tokens, used_model

    repair_msgs = build_repair_messages(msgs, resp1.content, val1.errors)
    resp2 = client.chat_json(
        messages=repair_msgs,
        model=model,
        max_tokens=max_tokens,
        temperature=0.1,
        read_timeout=read_timeout,
        enable_thinking=think_arg,
    )
    val2 = validate_stage1(resp2.content, baseline)
    total_latency = round(total_latency + resp2.latency_s, 3)
    p_tok = (prompt_tokens or 0) + (resp2.prompt_tokens or 0) if (prompt_tokens is not None or resp2.prompt_tokens is not None) else None
    c_tok = (completion_tokens or 0) + (resp2.completion_tokens or 0) if (completion_tokens is not None or resp2.completion_tokens is not None) else None
    return val2, total_latency, p_tok, c_tok, resp2.model or used_model


def _maybe_send_stale_queue_alert(
    config: Config,
    store: JobStore,
    tg: TelegramClient | None,
    now_utc: datetime,
) -> bool:
    if tg is None:
        return False
    oldest = store.oldest_queued_score_time()
    if oldest is None:
        return False
    age = now_utc - oldest
    if age < timedelta(hours=config.queue_stale_alert_hours):
        return False
    last_alert = parse_iso_utc(store.get_state("last_stale_alert_at"))
    if last_alert is not None and (now_utc - last_alert) < timedelta(hours=24):
        return False
    hours = int(age.total_seconds() // 3600)
    try:
        tg.send_message(
            f"<b>job-hunter reminder:</b> queued jobs have waited {hours}h for the local LLM. "
            "Start Strata on gleb-fedora when convenient."
        )
        store.set_state("last_stale_alert_at", now_utc.isoformat(timespec="seconds"), now_utc)
        return True
    except TelegramError as exc:
        print(f"drain stale alert failed: {exc}", file=sys.stderr, flush=True)
        return False


def _deliver_notifications(
    store: JobStore,
    tg: TelegramClient | None,
    now_utc: datetime,
) -> tuple[int, int]:
    if tg is None:
        return 0, 0
    notified = 0
    deadline_pings = 0

    for job in store.fetch_unnotified_shortlisted():
        eval_raw = job.get("eval_result_json")
        try:
            eval_data = json.loads(str(eval_raw)) if eval_raw else {}
        except json.JSONDecodeError:
            eval_data = {}
        try:
            card_status = str(job.get("status") or "shortlisted")
            msg_id = tg.send_message(
                format_job_card(job, eval_data),
                reply_markup=job_card_keyboard(int(job["id"]), card_status),
            )
            store.mark_notified(int(job["id"]), msg_id or None, now_utc=now_utc)
            notified += 1
        except TelegramError as exc:
            print(f"notify job #{job['id']} failed: {exc}", file=sys.stderr, flush=True)

    for job in store.fetch_deadline_refreshed_shortlisted():
        try:
            tg.send_message(format_deadline_refresh_ping(job))
            store.clear_deadline_refreshed(int(job["id"]), now_utc=now_utc)
            deadline_pings += 1
        except TelegramError as exc:
            print(f"deadline ping #{job['id']} failed: {exc}", file=sys.stderr, flush=True)

    return notified, deadline_pings


def run_ingest(
    config: Config,
    store: JobStore,
    adapters: list[SourceAdapter] | None = None,
    now_utc: datetime | None = None,
) -> dict[str, int]:
    """Fetch new ads incrementally, pre-filter at 0 tokens, and upsert into SQLite."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    source_list: list[SourceAdapter] = adapters if adapters is not None else [JobTechAdapter()]
    stats: dict[str, int] = {
        "fetched": 0,
        "new_queued": 0,
        "new_filtered_out": 0,
        "seen_exact": 0,
        "merged_applied": 0,
        "merged_shortlisted": 0,
        "merged_deadline_extended": 0,
        "merged_active": 0,
        "suppressed_repost": 0,
        "reopened_repost": 0,
    }

    with exclusive_lock(config.data_dir / "ingest.lock"):
        last_ingest = parse_iso_utc(store.get_state("last_ingest_at"))
        if last_ingest is not None:
            since_utc = last_ingest - timedelta(hours=2)
        else:
            since_utc = now - timedelta(hours=config.ingest_lookback_hours)

        for adapter in source_list:
            ads = adapter.fetch_since(since_utc)
            stats["fetched"] += len(ads)
            for ad in ads:
                filt = prefilter_ad(ad)
                _job_id, outcome = store.upsert_ingested_ad(
                    ad,
                    filt,
                    now_utc=now,
                    suppress_days=config.repost_suppress_days,
                )
                stats[outcome] = stats.get(outcome, 0) + 1

        store.set_state("last_ingest_at", now.isoformat(timespec="seconds"), now_utc=now)
    return stats


def _draft_job_stage2(
    client: OpenAICompatClient,
    model: str,
    job_row: dict[str, Any],
    ad: JobAd,
    eval_data: dict[str, Any],
    baseline: dict[str, Any],
    enable_thinking: bool,
    read_timeout: float,
    today_iso: str,
    html_renderer: Callable[[str, dict[str, Any]], str] | None = None,
    pdf_renderer: Callable[[str], tuple[bytes, int]] | None = None,
) -> tuple[dict[str, Any], RenderBundleResult, str]:
    target_lang = str(eval_data.get("ad_language") or job_row.get("ad_language") or "en")
    if target_lang not in ("en", "sv"):
        target_lang = "en"

    msgs = build_stage2_messages(ad, baseline, target_lang, eval_data)
    think_arg: bool | None = False if not enable_thinking else None
    max_tokens = 2048 if not enable_thinking else 4096

    resp1 = client.chat_json(
        messages=msgs,
        model=model,
        max_tokens=max_tokens,
        temperature=0.2,
        read_timeout=read_timeout,
        enable_thinking=think_arg,
    )
    val = validate_stage2(resp1.content, baseline, target_lang)
    used_model = resp1.model
    raw_for_shorten = resp1.content

    if not val.ok:
        repair_msgs = build_repair_messages(msgs, resp1.content, val.errors)
        resp2 = client.chat_json(
            messages=repair_msgs,
            model=model,
            max_tokens=max_tokens,
            temperature=0.1,
            read_timeout=read_timeout,
            enable_thinking=think_arg,
        )
        val = validate_stage2(resp2.content, baseline, target_lang)
        used_model = resp2.model or used_model
        raw_for_shorten = resp2.content

    if not val.ok or val.data is None:
        raise ValueError(f"Stage 2 validation failed: {'; '.join(val.errors)}")

    data = val.data
    bundle = render_application_bundle(
        baseline=baseline,
        tailored=data,
        job=job_row,
        lang=target_lang,
        today_iso=today_iso,
        html_renderer=html_renderer,
        pdf_renderer=pdf_renderer,
    )

    # Layer 3: 1 automatic shorten retry if .compact CSS still overflows A4 budgets.
    if bundle.overflow:
        shorten_msgs = build_shorten_messages(msgs, raw_for_shorten, bundle.cv_pages, bundle.cl_pages)
        try:
            resp_s = client.chat_json(
                messages=shorten_msgs,
                model=model,
                max_tokens=max_tokens,
                temperature=0.1,
                read_timeout=read_timeout,
                enable_thinking=think_arg,
            )
            val_s = validate_stage2(resp_s.content, baseline, target_lang)
            if val_s.ok and val_s.data is not None:
                bundle_s = render_application_bundle(
                    baseline=baseline,
                    tailored=val_s.data,
                    job=job_row,
                    lang=target_lang,
                    today_iso=today_iso,
                    html_renderer=html_renderer,
                    pdf_renderer=pdf_renderer,
                )
                prev_total = bundle.cv_pages + bundle.cl_pages
                new_total = bundle_s.cv_pages + bundle_s.cl_pages
                if (not bundle_s.overflow) or (new_total < prev_total):
                    data = val_s.data
                    bundle = bundle_s
                    used_model = resp_s.model or used_model
        except LLMHTTPError as exc:
            print(f"shorten retry HTTP error (keeping initial PDF): {exc}", file=sys.stderr, flush=True)

    return data, bundle, used_model


def draft_single_job(
    config: Config,
    store: JobStore,
    job_row: dict[str, Any],
    llm_client: OpenAICompatClient,
    model: str,
    baseline: dict[str, Any],
    tg: TelegramClient | None = None,
    now_utc: datetime | None = None,
    html_renderer: Callable[[str, dict[str, Any]], str] | None = None,
    pdf_renderer: Callable[[str], tuple[bytes, int]] | None = None,
) -> dict[str, Any]:
    """Run Stage 2 tailoring, render PDFs, persist draft row, and optionally send via Telegram."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    job_id = int(job_row["id"])
    ad, _filt = _row_to_ad_and_filter(job_row)
    eval_raw = job_row.get("eval_result_json")
    try:
        eval_data = json.loads(str(eval_raw)) if eval_raw else {}
    except json.JSONDecodeError:
        eval_data = {}

    tailored, bundle, used_model = _draft_job_stage2(
        client=llm_client,
        model=model,
        job_row=job_row,
        ad=ad,
        eval_data=eval_data,
        baseline=baseline,
        enable_thinking=config.llm_enable_thinking,
        read_timeout=config.llm_read_timeout,
        today_iso=now.date().isoformat(),
        html_renderer=html_renderer,
        pdf_renderer=pdf_renderer,
    )

    paths = write_bundle_artifacts(config.artifacts_dir, job_row, tailored, bundle)
    draft_id = store.record_draft_result(
        job_id=job_id,
        language=str(tailored["language"]),
        model=used_model,
        payload_dict=tailored,
        cv_pdf_path=str(paths["cv_pdf"]),
        cl_pdf_path=str(paths["cl_pdf"]),
        cv_pages=bundle.cv_pages,
        cl_pages=bundle.cl_pages,
        overflow_warning=bundle.overflow,
        now_utc=now,
    )

    if tg is not None:
        title_esc = html.escape(str(job_row.get("title_raw") or ""))
        emp_esc = html.escape(str(job_row.get("employer_raw") or ""))
        lang_up = str(tailored["language"]).upper()
        warn_line = (
            "\n⚠️ Page overflow — review before sending"
            if bundle.overflow
            else ""
        )
        cv_cap = (
            f"<b>CV #{job_id} ({lang_up}, {bundle.cv_pages}/2p)</b> — "
            f"{title_esc} ({emp_esc}){warn_line}"
        )
        cl_cap = (
            f"<b>Cover Letter #{job_id} ({lang_up}, {bundle.cl_pages}/1p)</b> — "
            f"{title_esc} ({emp_esc}){warn_line}"
        )
        try:
            tg.send_document(paths["cv_pdf"], caption=cv_cap)
            tg.send_document(paths["cl_pdf"], caption=cl_cap)
            tg_msg_id = job_row.get("tg_message_id")
            if isinstance(tg_msg_id, int) and tg_msg_id > 0:
                tg.edit_message_reply_markup(
                    tg_msg_id,
                    job_card_keyboard(job_id, "drafted"),
                )
        except TelegramError as exc:
            print(f"send draft PDFs #{job_id} failed: {exc}", file=sys.stderr, flush=True)

    return {
        "draft_id": draft_id,
        "job_id": job_id,
        "language": tailored["language"],
        "cv_pages": bundle.cv_pages,
        "cl_pages": bundle.cl_pages,
        "overflow": bundle.overflow,
        "dir": str(paths["dir"]),
    }


def run_drain(
    config: Config,
    store: JobStore,
    llm_client: OpenAICompatClient | None = None,
    tg: TelegramClient | None = None,
    now_utc: datetime | None = None,
    html_renderer: Callable[[str, dict[str, Any]], str] | None = None,
    pdf_renderer: Callable[[str], tuple[bytes, int]] | None = None,
) -> dict[str, Any]:
    """Drain queued_score and queued_draft jobs one-by-one and deliver Telegram updates."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    summary: dict[str, Any] = {
        "paused": False,
        "offline": False,
        "interrupted": False,
        "scored": 0,
        "shortlisted": 0,
        "low_score": 0,
        "failed": 0,
        "auto_draft_queued": 0,
        "drafted": 0,
        "draft_failed": 0,
        "notified": 0,
        "deadline_pings": 0,
        "stale_alert_sent": False,
    }

    with exclusive_lock(config.data_dir / "drain.lock"):
        if store.get_state("paused") == "1":
            summary["paused"] = True
            return summary

        client = llm_client or OpenAICompatClient(config.llm_base_url, config.llm_api_key)
        resolved_model: str | None = None
        baseline: dict[str, Any] | None = None

        def _ensure_llm() -> tuple[str, dict[str, Any]] | None:
            nonlocal resolved_model, baseline
            if resolved_model is not None and baseline is not None:
                return resolved_model, baseline
            try:
                models = client.probe(timeout=config.llm_probe_timeout)
            except LLMOfflineError:
                summary["offline"] = True
                summary["stale_alert_sent"] = _maybe_send_stale_queue_alert(
                    config, store, tg, now
                )
                return None
            except LLMHTTPError as exc:
                print(f"drain probe HTTP error: {exc}", file=sys.stderr, flush=True)
                summary["offline"] = True
                return None
            model = config.llm_model or (models[0] if models else "")
            if not model:
                raise RuntimeError("No LLM model configured and /v1/models returned empty list")
            resolved_model = model
            baseline = _load_baseline(config.baseline_path)
            return resolved_model, baseline

        # Phase A: Stage 1 scoring.
        queued = store.fetch_queued_for_scoring(limit=config.drain_batch_limit)
        if queued:
            ready = _ensure_llm()
            if ready is not None:
                model, base = ready
                drafts_today = store.count_drafts_today(now)
                auto_queued_this_run = 0

                for row in queued:
                    job_id = int(row["id"])
                    ad, filt = _row_to_ad_and_filter(row)
                    try:
                        val, latency_s, p_tok, c_tok, used_model = _score_job_stage1(
                            client=client,
                            model=model,
                            ad=ad,
                            filt=filt,
                            baseline=base,
                            enable_thinking=config.llm_enable_thinking,
                            read_timeout=config.llm_read_timeout,
                        )
                    except LLMOfflineError as exc:
                        print(f"drain LLM went offline mid-batch: {exc}", file=sys.stderr, flush=True)
                        summary["interrupted"] = True
                        break
                    except LLMHTTPError as exc:
                        store.record_score_failure(
                            job_id,
                            str(exc),
                            max_attempts=config.max_score_attempts,
                            now_utc=now,
                        )
                        summary["failed"] += 1
                        continue

                    if val.ok and val.data is not None:
                        new_status = store.record_stage1_result(
                            job_id=job_id,
                            model=used_model,
                            prompt_version=PROMPT_VERSION_STAGE1,
                            data=val.data,
                            warnings=val.warnings,
                            latency_s=latency_s,
                            prompt_tokens=p_tok,
                            completion_tokens=c_tok,
                            shortlist_min_score=config.shortlist_min_score,
                            now_utc=now,
                        )
                        summary["scored"] += 1
                        if new_status == "shortlisted":
                            summary["shortlisted"] += 1
                            score_val = int(val.data["fit_score"])
                            if (
                                score_val >= config.auto_draft_min_score
                                and (drafts_today + auto_queued_this_run) < config.auto_draft_daily_cap
                            ):
                                store.queue_draft(job_id, now_utc=now)
                                auto_queued_this_run += 1
                                summary["auto_draft_queued"] += 1
                        else:
                            summary["low_score"] += 1
                    else:
                        store.record_score_failure(
                            job_id,
                            "; ".join(val.errors),
                            max_attempts=config.max_score_attempts,
                            now_utc=now,
                        )
                        summary["failed"] += 1

        # Deliver cards for shortlisted & auto-queued jobs before Phase B so msg_id is saved.
        notified, deadline_pings = _deliver_notifications(store, tg, now)
        summary["notified"] = notified
        summary["deadline_pings"] = deadline_pings

        # Phase B: Stage 2 tailoring & PDF rendering.
        queued_drafts = store.fetch_queued_for_drafting()
        if queued_drafts and not summary["offline"] and not summary["interrupted"]:
            ready = _ensure_llm()
            if ready is not None:
                model, base = ready
                for job_row in queued_drafts:
                    job_id = int(job_row["id"])
                    try:
                        draft_single_job(
                            config=config,
                            store=store,
                            job_row=job_row,
                            llm_client=client,
                            model=model,
                            baseline=base,
                            tg=tg,
                            now_utc=now,
                            html_renderer=html_renderer,
                            pdf_renderer=pdf_renderer,
                        )
                        summary["drafted"] += 1
                    except LLMOfflineError as exc:
                        print(f"drain LLM went offline during draft: {exc}", file=sys.stderr, flush=True)
                        summary["interrupted"] = True
                        break
                    except (LLMHTTPError, ValueError) as exc:
                        store.record_draft_failure(
                            job_id,
                            str(exc),
                            max_attempts=config.max_draft_attempts,
                            now_utc=now,
                        )
                        summary["draft_failed"] += 1

        store.set_state("last_drain_at", now.isoformat(timespec="seconds"), now_utc=now)

    return summary
