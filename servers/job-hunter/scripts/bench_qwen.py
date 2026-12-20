#!/usr/bin/env python3
"""Step 0 local-Qwen benchmark against real Arbetsförmedlingen JobTech ads."""

from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import asdict
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
from typing import Any

import yaml

# Allow direct execution: python3 -B servers/job-hunter/scripts/bench_qwen.py
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from jobhunter.jobtech import DATA_IT_OCCUPATION_FIELD, fetch_recent_ads  # noqa: E402
from jobhunter.llm_client import LLMHTTPError, LLMOfflineError, OpenAICompatClient  # noqa: E402
from jobhunter.models import FilterResult, JobAd, LLMResponse, ValidationResult  # noqa: E402
from jobhunter.prefilter import prefilter_ad  # noqa: E402
from jobhunter.prompts import (  # noqa: E402
    build_repair_messages,
    build_stage1_messages,
    build_stage2_messages,
)
from jobhunter.validator import validate_stage1, validate_stage2  # noqa: E402


def load_baseline(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"Baseline YAML must be a mapping: {path}")
    return data


def _baseline_fact_map(baseline: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for section_key in ("experience", "projects"):
        for entry in baseline.get(section_key) or []:
            for fact in entry.get("facts") or []:
                fid = str(fact.get("fact_id") or "").strip()
                txt = str(fact.get("text_en") or "").strip()
                if fid and txt:
                    out[fid] = txt
    return out


def load_ads_file(path: Path) -> list[JobAd]:
    with path.open("r", encoding="utf-8") as fh:
        raw = json.load(fh)
    items = raw.get("ads") if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError(f"Ads file must be a JSON list or {{'ads': [...]}}: {path}")
    ads: list[JobAd] = []
    for entry in items:
        if not isinstance(entry, dict):
            continue
        ad_data = entry.get("ad") if isinstance(entry.get("ad"), dict) else entry
        ads.append(
            JobAd(
                source=str(ad_data.get("source") or "file"),
                external_id=str(ad_data.get("external_id") or ""),
                headline=str(ad_data.get("headline") or ""),
                employer=str(ad_data.get("employer") or "Unknown"),
                description=str(ad_data.get("description") or ""),
                municipality=str(ad_data.get("municipality") or ""),
                region=str(ad_data.get("region") or ""),
                apply_url=str(ad_data.get("apply_url") or ""),
                webpage_url=str(ad_data.get("webpage_url") or ""),
                application_email=str(ad_data.get("application_email") or ""),
                application_deadline=str(ad_data.get("application_deadline") or ""),
                published_at=str(ad_data.get("published_at") or ""),
                driving_license_required=bool(ad_data.get("driving_license_required")),
                raw_must_have_languages=list(ad_data.get("raw_must_have_languages") or []),
                raw_must_have_skills=list(ad_data.get("raw_must_have_skills") or []),
            )
        )
    return ads


def select_diverse_ads(
    survivors: list[tuple[JobAd, FilterResult]],
    count: int,
) -> list[tuple[JobAd, FilterResult]]:
    """Select diverse surviving ads, prioritizing Swedish ads (~4 SV + 1 EN for count=5)."""
    if count <= 0 or not survivors:
        return []

    def _sort_key(pair: tuple[JobAd, FilterResult]) -> tuple[int, int, str]:
        ad, filt = pair
        tier_rank = 0 if filt.location_tier == "priority" else 1
        kw_rank = -len(filt.matched_keywords)
        return (tier_rank, kw_rank, ad.published_at)

    sv_pool = sorted(
        [p for p in survivors if p[1].ad_language_guess == "sv"],
        key=_sort_key,
    )
    en_pool = sorted(
        [p for p in survivors if p[1].ad_language_guess == "en"],
        key=_sort_key,
    )

    target_sv = count if count == 1 else max(1, count - max(1, round(count * 0.25)))
    target_en = count - target_sv

    selected: list[tuple[JobAd, FilterResult]] = []
    seen_ids: set[str] = set()
    seen_employers: set[str] = set()

    def _pick_from(pool: list[tuple[JobAd, FilterResult]], limit: int) -> None:
        picked = 0
        # First pass: unique employers.
        for pair in pool:
            if picked >= limit:
                break
            ad = pair[0]
            emp_key = ad.employer.strip().lower()
            if ad.external_id in seen_ids or emp_key in seen_employers:
                continue
            selected.append(pair)
            seen_ids.add(ad.external_id)
            seen_employers.add(emp_key)
            picked += 1
        # Second pass: allow repeated employers if needed.
        for pair in pool:
            if picked >= limit:
                break
            ad = pair[0]
            if ad.external_id in seen_ids:
                continue
            selected.append(pair)
            seen_ids.add(ad.external_id)
            picked += 1

    _pick_from(sv_pool, target_sv)
    _pick_from(en_pool, target_en)

    if len(selected) < count:
        remainder = sorted(
            [p for p in survivors if p[0].external_id not in seen_ids],
            key=_sort_key,
        )
        _pick_from(remainder, count - len(selected))

    return selected[:count]


def print_prefilter_audit(
    total_api: int | None,
    results: list[tuple[JobAd, FilterResult]],
) -> None:
    survivors = [(ad, r) for ad, r in results if r.accepted]
    rejected = [(ad, r) for ad, r in results if not r.accepted]
    reason_counts = Counter(
        (r.reject_reason or "unknown").split(":", 1)[0] for _ad, r in rejected
    )

    print("=== Pre-Filter Audit ===")
    if total_api is not None:
        print(f"API total matches : {total_api}")
    print(f"Fetched & checked : {len(results)}")
    print(f"Survived          : {len(survivors)}")
    print(f"Rejected          : {len(rejected)}")
    if reason_counts:
        print("Reject breakdown  :")
        for reason, cnt in reason_counts.most_common():
            print(f"  - {reason}: {cnt}")
    if rejected:
        print("Sample rejected   :")
        for ad, r in rejected[:8]:
            print(f"  - [{r.reject_reason}] {ad.headline} ({ad.employer})")
    print()


def _attempt_record(resp: LLMResponse, val: ValidationResult) -> dict[str, Any]:
    return {
        "latency_s": resp.latency_s,
        "prompt_tokens": resp.prompt_tokens,
        "completion_tokens": resp.completion_tokens,
        "used_response_format": resp.used_response_format,
        "model": resp.model,
        "ok": val.ok,
        "errors": val.errors,
        "warnings": val.warnings,
        "had_think_tags": val.had_think_tags,
        "had_code_fence": val.had_code_fence,
        "clean_json": val.clean_json,
        "reasoning_chars": resp.reasoning_chars,
        "raw_preview": resp.content[:500] if not val.ok else "",
    }


def run_stage_with_repair(
    client: OpenAICompatClient,
    model: str,
    messages: list[dict[str, str]],
    validator_fn: Any,
    max_tokens: int,
    read_timeout: float,
    enable_thinking: bool | None = None,
) -> dict[str, Any]:
    """Run one LLM stage with up to 1 automatic validation-repair retry."""
    resp1 = client.chat_json(
        messages=messages,
        model=model,
        max_tokens=max_tokens,
        temperature=0.2,
        read_timeout=read_timeout,
        enable_thinking=enable_thinking,
    )
    val1: ValidationResult = validator_fn(resp1.content)
    attempts = [_attempt_record(resp1, val1)]
    final_val = val1

    if not val1.ok:
        repair_msgs = build_repair_messages(messages, resp1.content, val1.errors)
        resp2 = client.chat_json(
            messages=repair_msgs,
            model=model,
            max_tokens=max_tokens,
            temperature=0.1,
            read_timeout=read_timeout,
            enable_thinking=enable_thinking,
        )
        val2: ValidationResult = validator_fn(resp2.content)
        attempts.append(_attempt_record(resp2, val2))
        final_val = val2

    return {
        "first_pass_ok": val1.ok,
        "final_ok": final_val.ok,
        "attempts": attempts,
        "data": final_val.data if final_val.ok else None,
        "final_errors": final_val.errors,
        "final_warnings": final_val.warnings,
        "total_latency_s": round(sum(a["latency_s"] for a in attempts), 3),
    }


def _save_selected_ads(
    out_dir: Path,
    selected: list[tuple[JobAd, FilterResult]],
) -> Path:
    out_path = out_dir / "selected_ads.json"
    payload = {
        "saved_at": datetime.now(timezone.utc).isoformat(),
        "ads": [
            {"ad": asdict(ad), "filter": asdict(filt)}
            for ad, filt in selected
        ],
    }
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return out_path


def _stage_stats(records: list[dict[str, Any]], stage_key: str) -> dict[str, Any]:
    stages = [r[stage_key] for r in records if isinstance(r.get(stage_key), dict)]
    if not stages:
        return {"ran": 0}
    first_ok = sum(1 for s in stages if s.get("first_pass_ok"))
    final_ok = sum(1 for s in stages if s.get("final_ok"))
    all_attempts = [a for s in stages for a in s.get("attempts") or []]
    latencies = [a["latency_s"] for a in all_attempts]
    think_hits = sum(1 for a in all_attempts if a.get("had_think_tags"))
    reasoning_hits = sum(1 for a in all_attempts if (a.get("reasoning_chars") or 0) > 0)
    fence_hits = sum(1 for a in all_attempts if a.get("had_code_fence"))
    no_rf = sum(1 for a in all_attempts if not a.get("used_response_format", True))
    err_counter: Counter[str] = Counter()
    for s in stages:
        for a in s.get("attempts") or []:
            for err in a.get("errors") or []:
                err_counter[err.split(":", 1)[0]] += 1
    return {
        "ran": len(stages),
        "first_ok": first_ok,
        "final_ok": final_ok,
        "attempts": len(all_attempts),
        "avg_latency_s": round(sum(latencies) / len(latencies), 2) if latencies else 0.0,
        "max_latency_s": round(max(latencies), 2) if latencies else 0.0,
        "think_hits": think_hits,
        "reasoning_hits": reasoning_hits,
        "fence_hits": fence_hits,
        "rf_fallbacks": no_rf,
        "top_errors": err_counter.most_common(6),
    }


def _print_scorecard(records: list[dict[str, Any]], interrupted: bool) -> None:
    print("=== Benchmark Scorecard ===")
    print(f"Completed ads     : {len(records)}{' (interrupted mid-batch)' if interrupted else ''}")
    for label, key in (("Stage 1 (Scorer)", "stage1"), ("Stage 2 (Tailor)", "stage2")):
        st = _stage_stats(records, key)
        if st["ran"] == 0:
            print(f"{label:17}: not run")
            continue
        print(
            f"{label:17}: first-pass {st['first_ok']}/{st['ran']}, "
            f"final {st['final_ok']}/{st['ran']}, "
            f"avg {st['avg_latency_s']}s, max {st['max_latency_s']}s, "
            f"think {st['think_hits']}/{st['attempts']}, "
            f"hidden-reason {st['reasoning_hits']}/{st['attempts']}, "
            f"fence {st['fence_hits']}/{st['attempts']}, "
            f"rf-fallback {st['rf_fallbacks']}/{st['attempts']}"
        )
        if st["top_errors"]:
            errs = "; ".join(f"{k} ({v})" for k, v in st["top_errors"])
            print(f"  top errors      : {errs}")
    print()


def _write_review_markdown(
    out_dir: Path,
    records: list[dict[str, Any]],
    baseline: dict[str, Any],
    model: str,
) -> Path:
    fact_map = _baseline_fact_map(baseline)
    lines: list[str] = [
        "# Qwen Step 0 Benchmark Review",
        "",
        f"- Generated: {datetime.now(timezone.utc).isoformat()}",
        f"- Model: {model}",
        f"- Ads evaluated: {len(records)}",
        "",
    ]

    for idx, rec in enumerate(records, start=1):
        ad = rec["ad"]
        filt = rec["filter"]
        lines.extend([
            f"## {idx}. {ad['headline']} — {ad['employer']}",
            "",
            f"- ID: {ad['external_id']}",
            f"- Location: {filt['location_city']} ({filt['location_tier']}, {filt['work_mode']})",
            f"- Lang guess: {filt['ad_language_guess']} | Fluent SV phrase: {filt['fluent_swedish_flag']} | B-körkort: {filt['b_license_required']}",
            f"- Deadline: {ad['application_deadline'] or 'Not specified'}",
            f"- Apply URL: {ad['apply_url'] or ad['webpage_url'] or 'N/A'}",
            f"- Matched keywords: {', '.join(filt['matched_keywords'])}",
            "",
        ])

        s1 = rec.get("stage1")
        if isinstance(s1, dict):
            lines.append(
                f"### Stage 1 (first_pass={s1['first_pass_ok']}, final={s1['final_ok']}, {s1['total_latency_s']}s)"
            )
            if s1.get("data"):
                d1 = s1["data"]
                lines.append(f"- Fit score: {d1['fit_score']}/10 | Ad language: {d1['ad_language']}")
                lines.append(f"- Reasoning: {d1['reasoning_short']}")
                if d1.get("fit_bullets"):
                    lines.append("- Fit:")
                    for b in d1["fit_bullets"]:
                        lines.append(f"  - {b}")
                if d1.get("gap_bullets"):
                    lines.append("- Gaps:")
                    for b in d1["gap_bullets"]:
                        lines.append(f"  - {b}")
                if d1.get("blockers"):
                    lines.append("- Blockers:")
                    for b in d1["blockers"]:
                        lines.append(f"  - {b}")
            else:
                lines.append("- Validation errors:")
                for err in s1.get("final_errors") or []:
                    lines.append(f"  - {err}")
            for warn in s1.get("final_warnings") or []:
                lines.append(f"- Warning: {warn}")
            lines.append("")

        s2 = rec.get("stage2")
        if isinstance(s2, dict):
            lines.append(
                f"### Stage 2 (first_pass={s2['first_pass_ok']}, final={s2['final_ok']}, {s2['total_latency_s']}s)"
            )
            if s2.get("data"):
                d2 = s2["data"]
                lines.append(f"- Language: {d2['language']}")
                lines.append(f"- Selected skills: {', '.join(d2['selected_skills'])}")
                lines.append("")
                lines.append("#### CV Summary")
                lines.append(d2["cv_summary"])
                lines.append("")
                lines.append("#### Tailored Bullets vs Baseline Facts")
                for b in d2["tailored_bullets"]:
                    fid = b["fact_id"]
                    lines.append(f"- [{fid}] {b['text']}")
                    if fid in fact_map:
                        lines.append(f"  - Baseline: {fact_map[fid]}")
                lines.append("")
                cl_paras = d2["cover_letter_paragraphs"]
                cl_words = len("\n\n".join(cl_paras).split())
                lines.append(f"#### Cover Letter ({cl_words} words)")
                for para in cl_paras:
                    lines.append(para)
                    lines.append("")
            else:
                lines.append("- Validation errors:")
                for err in s2.get("final_errors") or []:
                    lines.append(f"  - {err}")
            for warn in s2.get("final_warnings") or []:
                lines.append(f"- Warning: {warn}")
            lines.append("")

    review_path = out_dir / "review.md"
    review_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return review_path


def run_benchmark(args: argparse.Namespace) -> int:
    baseline_path = Path(args.baseline)
    baseline = load_baseline(baseline_path)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    total_api: int | None = None
    if args.ads_file:
        ads = load_ads_file(Path(args.ads_file))
    else:
        total_api, ads = fetch_recent_ads(
            days=args.days,
            limit=args.limit,
            occupation_field=args.occupation_field,
            query=args.query,
        )

    evaluated = [(ad, prefilter_ad(ad)) for ad in ads]
    print_prefilter_audit(total_api, evaluated)

    survivors = [(ad, r) for ad, r in evaluated if r.accepted]
    selected = select_diverse_ads(survivors, args.count)
    selected_path = _save_selected_ads(out_dir, selected)
    print(f"Saved {len(selected)} selected ad(s) to {selected_path}")

    if not selected:
        print("No ads survived pre-filtering.")
        return 0 if args.filter_only else 1

    if args.filter_only:
        return 0

    client = OpenAICompatClient(base_url=args.base_url, api_key=args.api_key)
    try:
        models = client.probe(timeout=3.0)
    except (LLMOfflineError, LLMHTTPError) as exc:
        print(f"LLM probe failed: {exc}", file=sys.stderr)
        print(f"Selected ads are saved at {selected_path} for later --ads-file replay.", file=sys.stderr)
        return 2

    model = args.model or (models[0] if models else "")
    if not model:
        print("No model specified and /v1/models returned no model IDs.", file=sys.stderr)
        return 2
    print(f"Using model: {model} (endpoint: {client.base_url})\n")

    results_path = out_dir / "results.jsonl"
    records: list[dict[str, Any]] = []
    interrupted = False

    with results_path.open("w", encoding="utf-8") as log_fh:
        for idx, (ad, filt) in enumerate(selected, start=1):
            print(
                f"[{idx}/{len(selected)}] {ad.headline} — {ad.employer} "
                f"({filt.ad_language_guess}, {filt.location_city})"
            )
            rec: dict[str, Any] = {
                "ad": asdict(ad),
                "filter": asdict(filt),
                "stage1": None,
                "stage2": None,
            }
            try:
                s1_think = False if args.thinking in ("off", "stage2-only") else None
                s2_think = False if args.thinking == "off" else None
                s1_msgs = build_stage1_messages(ad, filt, baseline)
                s1 = run_stage_with_repair(
                    client=client,
                    model=model,
                    messages=s1_msgs,
                    validator_fn=lambda raw: validate_stage1(raw, baseline),
                    max_tokens=1536,
                    read_timeout=args.read_timeout,
                    enable_thinking=s1_think,
                )
                rec["stage1"] = s1
                status1 = "OK" if s1["final_ok"] else "FAIL"
                score_txt = f"{s1['data']['fit_score']}/10" if s1.get("data") else "n/a"
                print(
                    f"  Stage 1: {status1} (first_pass={s1['first_pass_ok']}, "
                    f"score={score_txt}, {s1['total_latency_s']}s)"
                )

                should_run_s2 = (
                    not args.stage1_only
                    and s1["final_ok"]
                    and s1["data"]["fit_score"] >= args.min_stage2_score
                )
                if should_run_s2:
                    target_lang = s1["data"]["ad_language"]
                    s2_msgs = build_stage2_messages(ad, baseline, target_lang, s1["data"])
                    s2 = run_stage_with_repair(
                        client=client,
                        model=model,
                        messages=s2_msgs,
                        validator_fn=lambda raw, lang=target_lang: validate_stage2(
                            raw, baseline, lang
                        ),
                        max_tokens=2048 if s2_think is False else 4096,
                        read_timeout=args.read_timeout,
                        enable_thinking=s2_think,
                    )
                    rec["stage2"] = s2
                    status2 = "OK" if s2["final_ok"] else "FAIL"
                    print(
                        f"  Stage 2 ({target_lang}): {status2} "
                        f"(first_pass={s2['first_pass_ok']}, {s2['total_latency_s']}s)"
                    )
            except LLMOfflineError as exc:
                print(f"  LLM went offline mid-batch: {exc}", file=sys.stderr)
                interrupted = True
                break
            except LLMHTTPError as exc:
                print(f"  LLM HTTP error: {exc}", file=sys.stderr)
                rec["http_error"] = str(exc)

            records.append(rec)
            log_fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            log_fh.flush()

    print()
    _print_scorecard(records, interrupted=interrupted)
    review_path = _write_review_markdown(out_dir, records, baseline, model)
    print(f"Results JSONL : {results_path}")
    print(f"Review report : {review_path}")
    return 2 if interrupted else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark local Qwen/OpenAI-compatible LLM on real Platsbanken ads."
    )
    parser.add_argument(
        "--baseline",
        default=str(PROJECT_ROOT / "cv_baseline.example.yaml"),
        help="Path to CV baseline YAML (default: cv_baseline.example.yaml)",
    )
    parser.add_argument(
        "--base-url",
        default=os.environ.get("LLM_BASE_URL", "http://127.0.0.1:8080/v1"),
        help="OpenAI-compatible base URL (default: $LLM_BASE_URL or http://127.0.0.1:8080/v1)",
    )
    parser.add_argument(
        "--api-key",
        default=os.environ.get("LLM_API_KEY", ""),
        help="Optional bearer API key (default: $LLM_API_KEY)",
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("LLM_MODEL", ""),
        help="Model ID (auto-discovered from /v1/models when omitted)",
    )
    parser.add_argument("--count", type=int, default=5, help="Ads to benchmark (default: 5)")
    parser.add_argument("--days", type=int, default=14, help="Lookback window in days (default: 14)")
    parser.add_argument("--limit", type=int, default=100, help="JobTech fetch limit, 1-100")
    parser.add_argument(
        "--occupation-field",
        default=DATA_IT_OCCUPATION_FIELD,
        help="JobTech occupation-field concept ID (default: Data/IT)",
    )
    parser.add_argument("--query", default=None, help="Optional JobTech search query string")
    parser.add_argument(
        "--ads-file",
        default=None,
        help="Replay ads from a previously saved selected_ads.json instead of calling JobTech",
    )
    parser.add_argument(
        "--out-dir",
        default=str(PROJECT_ROOT / "bench_out"),
        help="Output directory for selected_ads.json, results.jsonl, and review.md",
    )
    parser.add_argument(
        "--filter-only",
        action="store_true",
        help="Only fetch ads, run pre-filter audit, and save selected_ads.json",
    )
    parser.add_argument(
        "--stage1-only",
        action="store_true",
        help="Skip Stage 2 tailoring and benchmark Stage 1 scoring only",
    )
    parser.add_argument(
        "--min-stage2-score",
        type=int,
        default=0,
        help="Minimum Stage 1 score required to run Stage 2 (default: 0 = test all)",
    )
    parser.add_argument(
        "--thinking",
        choices=("default", "off", "stage2-only"),
        default="off",
        help="Control chat_template_kwargs.enable_thinking (default: off)",
    )
    parser.add_argument(
        "--read-timeout",
        type=float,
        default=180.0,
        help="Per-request LLM read timeout in seconds (default: 180)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return run_benchmark(args)


if __name__ == "__main__":
    raise SystemExit(main())
