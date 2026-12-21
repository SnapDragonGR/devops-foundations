"""Strict deterministic validators for Stage 1 and Stage 2 LLM JSON outputs."""

from __future__ import annotations

import json
import re
from typing import Any

from .models import ValidationResult


_THINK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.IGNORECASE | re.DOTALL)
_LEADING_BULLET_RE = re.compile(r"^\s*(?:[-*•]\s+)")
_MD_HEADING_RE = re.compile(r"(?:^|\n|\s)#{1,6}\s")
_NESTED_PARENS_RE = re.compile(r"\([^()]*\([^()]*\)[^()]*\)")
_WORK_PERMIT_BLOCKER_RE = re.compile(
    r"(?i)(?:work\s*permit|visa|sponsorship|arbetstillstånd|uppehållstillstånd)"
)


def extract_json_object(
    raw_text: str,
) -> tuple[dict[str, Any] | None, dict[str, bool], list[str]]:
    """Strip <think> tags and outer code fences, then parse a single JSON object."""
    errors: list[str] = []
    text = raw_text or ""

    had_think_tags = bool(_THINK_RE.search(text))
    if had_think_tags:
        text = _THINK_RE.sub("", text)

    stripped = text.strip()
    had_code_fence = False
    fence_m = _CODE_FENCE_RE.match(stripped)
    if fence_m:
        had_code_fence = True
        stripped = fence_m.group(1).strip()

    clean_json = (not had_think_tags) and (not had_code_fence) and (stripped == (raw_text or "").strip())

    if not stripped:
        return None, {
            "had_think_tags": had_think_tags,
            "had_code_fence": had_code_fence,
            "clean_json": False,
        }, ["Empty model response"]

    parsed: Any = None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError as exc:
        # Fallback: extract outermost {...} only to surface structure issues, marking clean_json=False.
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(stripped[start : end + 1])
                clean_json = False
                errors.append("Response included extra text outside the JSON object")
            except json.JSONDecodeError:
                return None, {
                    "had_think_tags": had_think_tags,
                    "had_code_fence": had_code_fence,
                    "clean_json": False,
                }, [f"Invalid JSON: {exc.msg} at pos {exc.pos}"]
        else:
            return None, {
                "had_think_tags": had_think_tags,
                "had_code_fence": had_code_fence,
                "clean_json": False,
            }, [f"Invalid JSON: {exc.msg} at pos {exc.pos}"]

    if not isinstance(parsed, dict):
        return None, {
            "had_think_tags": had_think_tags,
            "had_code_fence": had_code_fence,
            "clean_json": False,
        }, ["Top-level JSON value must be an object"]

    return parsed, {
        "had_think_tags": had_think_tags,
        "had_code_fence": had_code_fence,
        "clean_json": clean_json,
    }, errors


def find_markdown_tokens(text: str) -> list[str]:
    """Detect forbidden Markdown artifacts in generated plain-text strings."""
    found: list[str] = []
    if "**" in text:
        found.append("**")
    if "__" in text:
        found.append("__")
    if "`" in text:
        found.append("`")
    if _MD_HEADING_RE.search(text):
        found.append("# heading")
    if "|" in text:
        found.append("|")
    if "](" in text:
        found.append("](")
    if _LEADING_BULLET_RE.match(text):
        found.append("leading bullet")
    return found


def _has_nested_parens(text: str) -> bool:
    return ("((" in text) or ("))" in text) or bool(_NESTED_PARENS_RE.search(text))


def _check_ban_phrases(text: str, baseline: dict[str, Any], field_name: str, errors: list[str]) -> None:
    for raw_pat in baseline.get("ban_phrases") or []:
        try:
            if re.search(str(raw_pat), text):
                errors.append(f"{field_name} matched banned claim pattern: {raw_pat}")
        except re.error:
            continue


def _active_unheld_terms(baseline: dict[str, Any]) -> list[str]:
    allowed_low = [str(s).lower() for s in (baseline.get("allowed_skills") or [])]
    terms: list[str] = []
    for raw_term in baseline.get("unheld_tech_watch") or []:
        term = str(raw_term).strip()
        if not term:
            continue
        if any(term.lower() in skill for skill in allowed_low):
            continue
        terms.append(term)
    return terms


def _find_terms(text: str, terms: list[str]) -> list[str]:
    hits: list[str] = []
    for term in terms:
        pat = re.compile(rf"(?<![a-zåäö0-9]){re.escape(term)}(?![a-zåäö0-9])", re.IGNORECASE)
        if pat.search(text):
            hits.append(term)
    return hits


def _valid_fact_ids(baseline: dict[str, Any]) -> set[str]:
    ids: set[str] = set()
    for section_key in ("experience", "projects"):
        for entry in baseline.get(section_key) or []:
            for fact in entry.get("facts") or []:
                fid = str(fact.get("fact_id") or "").strip()
                if fid:
                    ids.add(fid)
    return ids


def validate_stage1(raw_text: str, baseline: dict[str, Any]) -> ValidationResult:
    """Validate Stage 1 scoring JSON output."""
    data, flags, errors = extract_json_object(raw_text)
    warnings: list[str] = []
    if data is None:
        return ValidationResult(
            ok=False,
            data=None,
            errors=errors,
            warnings=warnings,
            had_think_tags=flags["had_think_tags"],
            had_code_fence=flags["had_code_fence"],
            clean_json=flags["clean_json"],
        )

    score = data.get("fit_score")
    if not isinstance(score, int) or isinstance(score, bool) or not (1 <= score <= 10):
        errors.append("fit_score must be an integer between 1 and 10")

    ad_lang = data.get("ad_language")
    if ad_lang not in ("sv", "en"):
        errors.append("ad_language must be 'sv' or 'en'")

    def _validate_str_list(key: str, min_len: int, max_len: int, max_chars: int) -> list[str]:
        val = data.get(key)
        if not isinstance(val, list):
            errors.append(f"{key} must be a list of strings")
            return []
        if not (min_len <= len(val) <= max_len):
            errors.append(f"{key} must contain {min_len} to {max_len} items (got {len(val)})")
        out: list[str] = []
        for idx, item in enumerate(val):
            if not isinstance(item, str) or not item.strip():
                errors.append(f"{key}[{idx}] must be a non-empty string")
                continue
            if len(item) > max_chars:
                errors.append(f"{key}[{idx}] exceeds {max_chars} chars (got {len(item)})")
            md_hits = find_markdown_tokens(item)
            if md_hits:
                errors.append(f"{key}[{idx}] contains markdown tokens: {', '.join(md_hits)}")
            out.append(item)
        return out

    _validate_str_list("fit_bullets", 1, 3, 220)
    _validate_str_list("gap_bullets", 0, 3, 220)
    blockers = _validate_str_list("blockers", 0, 5, 220)

    for b in blockers:
        if _WORK_PERMIT_BLOCKER_RE.search(b):
            warnings.append(f"Possible false work-permit blocker flagged: {b}")

    reasoning = data.get("reasoning_short")
    if not isinstance(reasoning, str) or not reasoning.strip():
        errors.append("reasoning_short must be a non-empty string")
    else:
        if len(reasoning) > 400:
            errors.append(f"reasoning_short exceeds 400 chars (got {len(reasoning)})")
        md_hits = find_markdown_tokens(reasoning)
        if md_hits:
            errors.append(f"reasoning_short contains markdown tokens: {', '.join(md_hits)}")

    return ValidationResult(
        ok=(len(errors) == 0),
        data=data,
        errors=errors,
        warnings=warnings,
        had_think_tags=flags["had_think_tags"],
        had_code_fence=flags["had_code_fence"],
        clean_json=flags["clean_json"],
    )


def validate_stage2(
    raw_text: str,
    baseline: dict[str, Any],
    expected_lang: str,
) -> ValidationResult:
    """Validate Stage 2 locked-facts CV & cover letter JSON output."""
    data, flags, errors = extract_json_object(raw_text)
    warnings: list[str] = []
    if data is None:
        return ValidationResult(
            ok=False,
            data=None,
            errors=errors,
            warnings=warnings,
            had_think_tags=flags["had_think_tags"],
            had_code_fence=flags["had_code_fence"],
            clean_json=flags["clean_json"],
        )

    if data.get("language") != expected_lang:
        errors.append(f"language must be '{expected_lang}' (got {data.get('language')!r})")

    unheld_terms = _active_unheld_terms(baseline)

    # cv_summary
    summary = data.get("cv_summary")
    if not isinstance(summary, str) or not summary.strip():
        errors.append("cv_summary must be a non-empty string")
        summary_str = ""
    else:
        summary_str = summary.strip()
        if not (60 <= len(summary_str) <= 420):
            errors.append(f"cv_summary must be 60-420 chars (got {len(summary_str)})")
        md_hits = find_markdown_tokens(summary_str)
        if md_hits:
            errors.append(f"cv_summary contains markdown tokens: {', '.join(md_hits)}")
        if _has_nested_parens(summary_str):
            errors.append("cv_summary contains nested or double parentheses")
        _check_ban_phrases(summary_str, baseline, "cv_summary", errors)
        unheld_hits = _find_terms(summary_str, unheld_terms)
        if unheld_hits:
            errors.append(f"cv_summary mentions unheld skills: {', '.join(unheld_hits)}")

    # selected_skills (strict case-insensitive subset of allowed_skills)
    allowed_map = {
        str(s).strip().lower(): str(s).strip()
        for s in (baseline.get("allowed_skills") or [])
        if str(s).strip()
    }
    raw_skills = data.get("selected_skills")
    if not isinstance(raw_skills, list):
        errors.append("selected_skills must be a list of strings")
    else:
        if not (4 <= len(raw_skills) <= 16):
            errors.append(f"selected_skills must contain 4 to 16 items (got {len(raw_skills)})")
        seen_skills: set[str] = set()
        for idx, skill in enumerate(raw_skills):
            if not isinstance(skill, str) or not skill.strip():
                errors.append(f"selected_skills[{idx}] must be a non-empty string")
                continue
            key = skill.strip().lower()
            if key in seen_skills:
                errors.append(f"selected_skills contains duplicate entry: '{skill}'")
            seen_skills.add(key)
            if key not in allowed_map:
                errors.append(f"selected_skills contains unverified skill: '{skill}'")

    # tailored_bullets (bound strictly to unique fact_ids from baseline)
    valid_ids = _valid_fact_ids(baseline)
    raw_bullets = data.get("tailored_bullets")
    if not isinstance(raw_bullets, list):
        errors.append("tailored_bullets must be a list of {fact_id, text} objects")
    else:
        if not (3 <= len(raw_bullets) <= 12):
            errors.append(f"tailored_bullets must contain 3 to 12 items (got {len(raw_bullets)})")
        seen_ids: set[str] = set()
        for idx, item in enumerate(raw_bullets):
            if not isinstance(item, dict):
                errors.append(f"tailored_bullets[{idx}] must be an object")
                continue
            fid = str(item.get("fact_id") or "").strip()
            text = item.get("text")
            if not fid or fid not in valid_ids:
                errors.append(f"tailored_bullets[{idx}] has unknown fact_id: '{fid}'")
            elif fid in seen_ids:
                errors.append(f"tailored_bullets contains duplicate fact_id: '{fid}'")
            else:
                seen_ids.add(fid)
            if not isinstance(text, str) or not text.strip():
                errors.append(f"tailored_bullets[{idx}].text must be a non-empty string")
                continue
            t = text.strip()
            if not (20 <= len(t) <= 155):
                errors.append(f"tailored_bullets[{idx}].text must be 20-155 chars (got {len(t)})")
            md_hits = find_markdown_tokens(t)
            if md_hits:
                errors.append(f"tailored_bullets[{idx}].text contains markdown tokens: {', '.join(md_hits)}")
            if _has_nested_parens(t):
                errors.append(f"tailored_bullets[{idx}].text contains nested or double parentheses")
            _check_ban_phrases(t, baseline, f"tailored_bullets[{idx}].text", errors)
            unheld_hits = _find_terms(t, unheld_terms)
            if unheld_hits:
                errors.append(
                    f"tailored_bullets[{idx}].text mentions unheld skills: {', '.join(unheld_hits)}"
                )

    # cover_letter_paragraphs
    raw_paras = data.get("cover_letter_paragraphs")
    paras: list[str] = []
    if not isinstance(raw_paras, list):
        errors.append("cover_letter_paragraphs must be a list of strings")
    else:
        if not (3 <= len(raw_paras) <= 4):
            errors.append(f"cover_letter_paragraphs must contain 3 or 4 items (got {len(raw_paras)})")
        for idx, para in enumerate(raw_paras):
            if not isinstance(para, str) or not para.strip():
                errors.append(f"cover_letter_paragraphs[{idx}] must be a non-empty string")
                continue
            p = para.strip()
            md_hits = find_markdown_tokens(p)
            if md_hits:
                errors.append(
                    f"cover_letter_paragraphs[{idx}] contains markdown tokens: {', '.join(md_hits)}"
                )
            if _has_nested_parens(p):
                errors.append(f"cover_letter_paragraphs[{idx}] contains nested or double parentheses")
            _check_ban_phrases(p, baseline, f"cover_letter_paragraphs[{idx}]", errors)
            paras.append(p)

        full_cl = "\n\n".join(paras)
        word_count = len(full_cl.split())
        if not (160 <= word_count <= 290):
            errors.append(f"cover_letter_paragraphs total words must be 160-290 (got {word_count})")

        cl_unheld_hits = _find_terms(full_cl, unheld_terms)
        if cl_unheld_hits:
            warnings.append(
                f"Cover letter mentions unheld tech (review manually): {', '.join(cl_unheld_hits)}"
            )

        if expected_lang == "sv":
            low_cl = full_cl.lower()
            if "engelsk" not in low_cl or "svensk" not in low_cl:
                errors.append(
                    "Swedish cover letter must honestly mention both English and Swedish levels "
                    "(expected substrings 'engelsk' and 'svensk')"
                )

    return ValidationResult(
        ok=(len(errors) == 0),
        data=data,
        errors=errors,
        warnings=warnings,
        had_think_tags=flags["had_think_tags"],
        had_code_fence=flags["had_code_fence"],
        clean_json=flags["clean_json"],
    )
