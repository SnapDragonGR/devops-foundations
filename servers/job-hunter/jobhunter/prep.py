"""Build compact, AI-ready Gemini Notebook Prep Packets for shortlisted jobs."""

from __future__ import annotations

import json
from typing import Any


TELEGRAM_INLINE_PREP_MAX = 3800


def _short(text: str, max_len: int = 95) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 3].rstrip() + "..."


def _fact_catalog(baseline: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for section_key, label in (("experience", "EXP"), ("projects", "PROJ")):
        for entry in baseline.get(section_key) or []:
            owner = str(entry.get("employer") or entry.get("name_en") or entry.get("id") or "")
            for fact in entry.get("facts") or []:
                fid = str(fact.get("fact_id") or "").strip()
                desc = str(fact.get("text_en") or "").strip()
                if fid and desc:
                    lines.append(f"- {fid} [{label}: {_short(owner, 28)}] {_short(desc, 92)}")
    return lines


def build_prep_packet(
    job_row: dict[str, Any],
    eval_data: dict[str, Any],
    baseline: dict[str, Any],
) -> str:
    """Build a ready-to-paste Gemini Notebook prompt packet including full ad text."""
    job_id = int(job_row["id"])
    title = str(job_row.get("title_raw") or job_row.get("headline") or "Untitled")
    employer = str(job_row.get("employer_raw") or job_row.get("employer") or "Unknown")

    try:
        raw_locs = json.loads(str(job_row.get("locations_json") or "[]"))
        locs = ", ".join(str(x) for x in raw_locs if str(x).strip()) if isinstance(raw_locs, list) else ""
    except json.JSONDecodeError:
        locs = ""
    work_mode = str(job_row.get("work_mode") or "onsite_or_unspecified")
    deadline = (str(job_row.get("latest_deadline") or "").split("T", 1)[0]) or "Not specified"
    ad_lang = str(eval_data.get("ad_language") or job_row.get("ad_language") or "sv")
    apply_url = str(job_row.get("primary_apply_url") or job_row.get("primary_webpage_url") or "N/A")
    email = str(job_row.get("application_email") or "").strip()
    fit_score = eval_data.get("fit_score") or job_row.get("fit_score") or "?"

    unheld = ", ".join(str(x) for x in (baseline.get("unheld_tech_watch") or []))
    allowed_skills = ", ".join(
        str(s).strip() for s in (baseline.get("allowed_skills") or []) if str(s).strip()
    )
    facts_lines = _fact_catalog(baseline)

    lines = [
        f"=== JOB-HUNTER PREP PACKET (#job-{job_id}) ===",
        f"Title: {title}",
        f"Employer: {employer}",
        f"Location: {locs or 'Sweden'} ({work_mode})",
        f"Deadline: {deadline} | Ad language: {ad_lang.upper()} | Stage 1 score: {fit_score}/10",
        f"Apply URL: {apply_url}",
    ]
    if email:
        lines.append(f"Email: {email}")

    fit_bullets = eval_data.get("fit_bullets") or []
    gap_bullets = eval_data.get("gap_bullets") or []
    blockers = eval_data.get("blockers") or []
    if fit_bullets:
        lines.append("Stage 1 fit: " + " | ".join(str(b) for b in fit_bullets[:3]))
    if gap_bullets:
        lines.append("Stage 1 gaps: " + " | ".join(str(b) for b in gap_bullets[:3]))
    if blockers:
        lines.append("Stage 1 blockers: " + " | ".join(str(b) for b in blockers[:3]))

    lines.extend([
        "",
        "--- INSTRUCTIONS FOR GEMINI NOTEBOOK ---",
        "Use my Notebook context (my network-engineering study plan, references, personal tone).",
        "Keep my plain, direct, zero-fluff style. Match the ad language (en or simple, natural sv).",
        "Rules:",
        "- Set include_gpa to false unless the ad explicitly asks for GPA, grades, or transcripts.",
        f"- NEVER claim unheld skills ({unheld or 'Terraform, Kubernetes, AWS, Azure, GCP'}) in cv_summary or bullet_overrides.",
        "- Honest Swedish phrasing if language is 'sv': English fluent working language, Swedish basic and improving.",
        '- Do NOT start cover_letter_paragraphs[0] with \'Hej ...\' / \'Dear ...\' or end with a sign-off. Use optional "greeting" only when the Platsbanken employer name is awkward (e.g., "Lastname, Firstname" -> "Hej Pontus och Numera,"); otherwise leave "greeting": "".',
        '- Set optional "company_name" to the clean short company name for PDF filenames (e.g., "Numera", "Satcube") — especially when Platsbanken lists a person or long legal name.',
        "- Keep work hours and part-time vs full-time strictly accurate to the baseline facts (never write full-time/heltid for part-time roles).",
        "- No Markdown (** __ ` # |), no ((double)) or nested parentheses.",
        "- Keep bullet_overrides to 0-3 tweaked bullets max; untouched fact_ids render my exact baseline verbatim.",
        "- Reply with ONE valid JSON object ONLY matching the schema below:",
        "",
        "{",
        f'  "language": "{ad_lang if ad_lang in ("en", "sv") else "en"}",',
        '  "include_gpa": false,',
        '  "company_name": "",',
        '  "greeting": "",',
        '  "cv_summary": "3-4 plain sentences tailored to this role.",',
        '  "prioritize_skills": ["skill1", "skill2", "skill3"],',
        '  "include_fact_ids": ["exp_neocortex_1", "proj_mcpc_1"],',
        '  "bullet_overrides": {},',
        '  "cover_letter_paragraphs": ["Paragraph 1.", "Paragraph 2.", "Paragraph 3."]',
        "}",
        "",
        *(
            [f"Allowed skills (use exact names in prioritize_skills): {allowed_skills}", ""]
            if allowed_skills
            else []
        ),
        "--- AVAILABLE FACT IDS ---",
        *facts_lines,
        "",
        "--- JOB DESCRIPTION ---",
        str(job_row.get("description_snapshot") or "").strip(),
    ])
    return "\n".join(lines)
