"""Jinja2 + WeasyPrint A4 CV/cover-letter renderer matching Gleb's monochrome baseline."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import Any


TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

LABELS: dict[str, dict[str, str]] = {
    "en": {
        "summary": "SUMMARY",
        "education": "EDUCATION",
        "skills": "TECHNICAL SKILLS",
        "projects": "TECHNICAL PROJECTS",
        "experience": "WORK EXPERIENCE",
        "languages": "LANGUAGES",
        "coursework": "Relevant coursework",
        "repo_prefix": "Public GitHub Monorepo",
        "cover_letter_title": "Cover Letter",
        "greeting_tpl": "Dear {employer} Recruitment Team,",
        "signoff": "Sincerely,",
    },
    "sv": {
        "summary": "SAMMANFATTNING",
        "education": "UTBILDNING",
        "skills": "TEKNISKA FÄRDIGHETER",
        "projects": "TEKNISKA PROJEKT",
        "experience": "ARBETSLIVSERFARENHET",
        "languages": "SPRÅK",
        "coursework": "Relevanta kurser",
        "repo_prefix": "Publikt GitHub-repo",
        "cover_letter_title": "Personligt brev",
        "greeting_tpl": "Hej {employer},",
        "signoff": "Med vänliga hälsningar,",
    },
}

_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")
_NON_FILE_PART_RE = re.compile(r"[^A-Za-z0-9]+")
_SOLE_PROP_EMPLOYER_RE = re.compile(r"^([A-ZÅÄÖ][a-zåäö-]+),\s*([A-ZÅÄÖ][a-zåäö-]+)$")
_CORP_SUFFIX_RE = re.compile(
    r"(?:\s+(?:sweden|sverige|group|nordic|nordics|europe|international))?"
    r"\s+(?:ab|aktiebolag|inc\.?|ltd\.?|gmbh|aps|as|oy)\s*$",
    re.IGNORECASE,
)
_MULTI_SPACE_RE = re.compile(r"\s+")
_LEADING_GREETING_RE = re.compile(
    r"^(?:hej(?:\s+[^,!\n]{1,60})?|dear(?:\s+[^,!\n]{1,60})?|hello(?:\s+[^,!\n]{1,60})?|hi(?:\s+[^,!\n]{1,60})?)[,!]\s*",
    re.IGNORECASE,
)
_SIGNOFF_ONLY_RE = re.compile(
    r"^(?:sincerely|best\s+regards|kind\s+regards|regards|yours\s+sincerely|"
    r"med\s+vänliga\s+hälsningar|vänliga\s+hälsningar|hälsningar|mvh)"
    r"[,.\s]*(?:\n.*)?$",
    re.IGNORECASE,
)


@dataclass
class RenderBundleResult:
    cv_html: str
    cv_pdf: bytes
    cv_pages: int
    cv_compact: bool
    cl_html: str
    cl_pdf: bytes
    cl_pages: int
    cl_compact: bool
    overflow: bool


def deny_url_fetcher(url: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Fail-closed WeasyPrint url_fetcher blocking all SSRF and local file:// reads."""
    raise ValueError(f"Blocked WeasyPrint URL fetch: {url}")


def slugify_artifact_dir(job_id: int, employer: str, title: str) -> str:
    """Create a safe filesystem folder name: job-<id>-<ascii-slug> (max 60 chars)."""
    raw = f"{employer} {title}".lower()
    raw = (
        raw.replace("å", "a")
        .replace("ä", "a")
        .replace("ö", "o")
        .replace("é", "e")
    )
    slug = _NON_SLUG_RE.sub("-", raw).strip("-")
    prefix = f"job-{int(job_id)}-"
    max_slug = max(8, 60 - len(prefix))
    slug = slug[:max_slug].rstrip("-") or "role"
    return f"{prefix}{slug}"


def _normalize_employer_for_greeting(employer: str) -> str:
    m = _SOLE_PROP_EMPLOYER_RE.match((employer or "").strip())
    if m:
        return f"{m.group(2)} {m.group(1)}"
    return (employer or "").strip()


def _clean_filename_part(raw: str, max_len: int = 36, fallback: str = "Document") -> str:
    val = (
        (raw or "")
        .replace("å", "a")
        .replace("ä", "a")
        .replace("ö", "o")
        .replace("é", "e")
        .replace("Å", "A")
        .replace("Ä", "A")
        .replace("Ö", "O")
        .replace("É", "E")
    )
    cleaned = _NON_FILE_PART_RE.sub("_", val).strip("_")
    cleaned = cleaned[:max_len].rstrip("_")
    return cleaned or fallback


def clean_company_name(job: dict[str, Any], tailored: dict[str, Any]) -> str:
    """Return a clean ASCII filename segment for the employer/company."""
    override = str(tailored.get("company_name") or "").strip()
    if override:
        return _clean_filename_part(override, max_len=36, fallback="Company")
    raw_emp = _normalize_employer_for_greeting(
        str(job.get("employer_raw") or job.get("employer") or "").strip()
    )
    for _ in range(2):
        stripped = _CORP_SUFFIX_RE.sub("", raw_emp).strip()
        if stripped == raw_emp:
            break
        raw_emp = stripped
    return _clean_filename_part(raw_emp, max_len=36, fallback="Company")


def build_pdf_filenames(
    baseline: dict[str, Any] | None,
    job: dict[str, Any],
    tailored: dict[str, Any],
    lang: str,
) -> tuple[str, str, str]:
    """Return (company_folder, cv_filename, cover_letter_filename)."""
    full_name = str(((baseline or {}).get("candidate") or {}).get("full_name") or "").strip()
    cand_part = _clean_filename_part(full_name, max_len=36, fallback="Candidate")
    company_part = clean_company_name(job, tailored)
    cl_kind = "Personligt_Brev" if lang == "sv" else "Cover_Letter"
    return (
        company_part,
        f"{cand_part}_CV_{company_part}.pdf",
        f"{cand_part}_{cl_kind}_{company_part}.pdf",
    )


def _safe_http_url(raw: str) -> str:
    val = (raw or "").strip()
    if val.startswith("https://") or val.startswith("http://"):
        return val
    return ""


def _display_url(raw: str) -> str:
    val = (raw or "").strip()
    for pfx in ("https://", "http://", "www."):
        if val.lower().startswith(pfx):
            val = val[len(pfx) :]
    return val.rstrip("/")


def _flatten_nested_parens(text: str) -> str:
    """Strip inner parentheses so values wrapped in '(...)' never render '((...))'."""
    val = (text or "").replace("((", "").replace("))", "")
    val = val.replace("(", ", ").replace(")", "")
    val = re.sub(r"\s*,\s*", ", ", val)
    val = _MULTI_SPACE_RE.sub(" ", val).strip(" ,")
    return val


def _strip_duplicate_greeting(paragraphs: list[str]) -> list[str]:
    if not paragraphs:
        return []
    out = list(paragraphs)
    first = out[0].strip()
    m = _LEADING_GREETING_RE.match(first)
    if m:
        rest = first[m.end() :].strip()
        if not rest:
            out.pop(0)
        else:
            out[0] = rest[0].upper() + rest[1:]
    return out


def _strip_duplicate_signoff(paragraphs: list[str]) -> list[str]:
    out = list(paragraphs)
    while out and _SIGNOFF_ONLY_RE.match(out[-1].strip()):
        out.pop()
    return out


def _candidate_context(baseline: dict[str, Any], lang: str) -> dict[str, Any]:
    cand = baseline.get("candidate") or {}
    loc_key = "location_sv" if lang == "sv" else "location_en"
    location = str(cand.get(loc_key) or cand.get("location_en") or "").strip()
    phone = str(cand.get("phone") or "").strip()
    email = str(cand.get("email") or "").strip()
    li_raw = str(cand.get("linkedin") or "").strip()
    gh_raw = str(cand.get("github") or "").strip()

    contact_parts: list[dict[str, str]] = []
    if location:
        contact_parts.append({"label": location, "url": ""})
    if phone:
        contact_parts.append({"label": phone, "url": ""})
    if email:
        contact_parts.append({"label": email, "url": f"mailto:{email}"})
    if li_raw:
        contact_parts.append({
            "label": _display_url(li_raw),
            "url": _safe_http_url(li_raw),
        })
    if gh_raw:
        contact_parts.append({
            "label": _display_url(gh_raw),
            "url": _safe_http_url(gh_raw),
        })

    return {
        "full_name": str(cand.get("full_name") or "").strip(),
        "email": email,
        "phone": phone,
        "location": location,
        "github_url": _safe_http_url(gh_raw),
        "github_display": _display_url(gh_raw),
        "linkedin_url": _safe_http_url(li_raw),
        "linkedin_display": _display_url(li_raw),
        "contact_parts": contact_parts,
    }


def _bullet_map_by_fact_id(tailored: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in tailored.get("tailored_bullets") or []:
        if not isinstance(item, dict):
            continue
        fid = str(item.get("fact_id") or "").strip()
        txt = str(item.get("text") or "").strip()
        if fid and txt:
            out[fid] = txt
    return out


def _build_skill_groups(
    baseline: dict[str, Any],
    selected_skills: list[str],
    use_lang: str,
) -> list[dict[str, Any]]:
    raw_groups = baseline.get("skill_groups")
    if not isinstance(raw_groups, list) or not raw_groups:
        return []
    selected_order = {
        str(s).strip().lower(): idx
        for idx, s in enumerate(selected_skills)
        if str(s).strip()
    }
    groups_out: list[dict[str, Any]] = []
    for grp in raw_groups:
        if not isinstance(grp, dict):
            continue
        label = str(grp.get(f"label_{use_lang}") or grp.get("label_en") or "").strip()
        items = [str(x).strip() for x in (grp.get("items") or []) if str(x).strip()]
        if not label or not items:
            continue
        prioritized = sorted(
            enumerate(items),
            key=lambda pair: (
                0 if pair[1].lower() in selected_order else 1,
                selected_order.get(pair[1].lower(), pair[0]),
            ),
        )
        groups_out.append({
            "label": label,
            "items": [val for _i, val in prioritized],
        })
    return groups_out


def _resolve_bullet_map(
    baseline: dict[str, Any],
    tailored: dict[str, Any],
    use_lang: str,
) -> dict[str, str]:
    """Resolve final bullet text per fact_id supporting diff mode and legacy mode."""
    fact_defaults: dict[str, str] = {}
    for section_key in ("experience", "projects"):
        for entry in baseline.get(section_key) or []:
            for fact in entry.get("facts") or []:
                fid = str(fact.get("fact_id") or "").strip()
                txt = str(
                    fact.get(f"text_{use_lang}") or fact.get("text_en") or ""
                ).strip()
                if fid and txt:
                    fact_defaults[fid] = txt

    # Legacy mode: explicit tailored_bullets list without include_fact_ids.
    if "include_fact_ids" not in tailored and tailored.get("tailored_bullets"):
        return _bullet_map_by_fact_id(tailored)

    raw_include = tailored.get("include_fact_ids")
    if isinstance(raw_include, list):
        include_ids = [
            str(fid).strip()
            for fid in raw_include
            if str(fid).strip() in fact_defaults
        ]
    else:
        include_ids = list(fact_defaults.keys())

    raw_overrides = tailored.get("bullet_overrides")
    overrides: dict[str, str] = {}
    if isinstance(raw_overrides, dict):
        for k, v in raw_overrides.items():
            fk = str(k).strip()
            tv = str(v).strip()
            if fk in fact_defaults and tv:
                overrides[fk] = tv

    return {fid: overrides.get(fid, fact_defaults[fid]) for fid in include_ids}


def build_cv_context(
    baseline: dict[str, Any],
    tailored: dict[str, Any],
    lang: str,
    compact: bool = False,
) -> dict[str, Any]:
    """Assemble locked-facts CV template context matching Gleb's monochrome layout."""
    use_lang = "sv" if lang == "sv" else "en"
    labels = LABELS[use_lang]
    bullets_by_fid = _resolve_bullet_map(baseline, tailored, use_lang)
    include_gpa = bool(tailored.get("include_gpa", False))

    raw_priority = (
        tailored.get("prioritize_skills")
        or tailored.get("selected_skills")
        or []
    )
    allowed_map = {
        str(s).strip().lower(): str(s).strip()
        for s in (baseline.get("allowed_skills") or [])
        if str(s).strip()
    }
    selected_skills = [
        allowed_map[str(s).strip().lower()]
        for s in raw_priority
        if str(s).strip().lower() in allowed_map
    ] if allowed_map else [str(s) for s in raw_priority]

    education_entries: list[dict[str, Any]] = []
    for edu in baseline.get("education") or []:
        program = str(edu.get(f"program_{use_lang}") or edu.get("program_en") or "").strip()
        institution = str(
            edu.get(f"institution_{use_lang}") or edu.get("institution") or ""
        ).strip()
        period = str(edu.get(f"period_{use_lang}") or edu.get("period_en") or "").strip()
        header_line = " | ".join(p for p in (program, institution, period) if p)

        bullets: list[str] = []
        if include_gpa:
            meta_parts: list[str] = []
            if edu.get("credits"):
                meta_parts.append(str(edu["credits"]))
            if edu.get("gpa"):
                gpa_label = "betygssnitt" if use_lang == "sv" else "GPA"
                meta_parts.append(f"{gpa_label}: {edu['gpa']}")
            if meta_parts:
                bullets.append(", ".join(meta_parts) + ".")
        cw = edu.get("coursework") or []
        if isinstance(cw, list) and cw:
            cw_str = ", ".join(str(x).strip() for x in cw if str(x).strip())
            if cw_str:
                bullets.append(f"{labels['coursework']}: {cw_str}.")

        education_entries.append({
            "institution": institution,
            "program": program,
            "period": period,
            "header_line": header_line,
            "bullets": bullets,
        })

    project_entries: list[dict[str, Any]] = []
    for entry in baseline.get("projects") or []:
        matched = [
            bullets_by_fid[str(f.get("fact_id") or "").strip()]
            for f in (entry.get("facts") or [])
            if str(f.get("fact_id") or "").strip() in bullets_by_fid
        ]
        if not matched:
            continue
        name = str(entry.get(f"name_{use_lang}") or entry.get("name_en") or "").strip()
        period = str(entry.get(f"period_{use_lang}") or entry.get("period_en") or "").strip()
        repo_raw = str(entry.get("repo") or "").strip()
        project_entries.append({
            "name": name,
            "period": period,
            "header_line": " | ".join(p for p in (name, period) if p),
            "repo_url": _safe_http_url(repo_raw),
            "repo_display": _display_url(repo_raw),
            "bullets": matched,
        })

    experience_entries: list[dict[str, Any]] = []
    for entry in baseline.get("experience") or []:
        matched = [
            bullets_by_fid[str(f.get("fact_id") or "").strip()]
            for f in (entry.get("facts") or [])
            if str(f.get("fact_id") or "").strip() in bullets_by_fid
        ]
        if not matched:
            continue
        employer = str(entry.get("employer") or "").strip()
        title = str(entry.get(f"title_{use_lang}") or entry.get("title_en") or "").strip()
        period = str(entry.get(f"period_{use_lang}") or entry.get("period_en") or "").strip()
        experience_entries.append({
            "employer": employer,
            "title": title,
            "period": period,
            "header_line": " | ".join(p for p in (title, employer, period) if p),
            "bullets": matched,
        })

    languages_parts: list[str] = []
    for item in baseline.get("languages") or []:
        name = str(item.get(f"name_{use_lang}") or item.get("name_en") or "").strip()
        raw_level = str(item.get(f"level_{use_lang}") or item.get("level_en") or "").strip()
        level = _flatten_nested_parens(raw_level)
        if name and level:
            languages_parts.append(f"{name} ({level})")
        elif name:
            languages_parts.append(name)

    return {
        "lang": use_lang,
        "compact": compact,
        "labels": labels,
        "candidate": _candidate_context(baseline, use_lang),
        "summary": str(tailored.get("cv_summary") or "").strip(),
        "skills": selected_skills,
        "skill_groups": _build_skill_groups(baseline, selected_skills, use_lang),
        "education_entries": education_entries,
        "project_entries": project_entries,
        "experience_entries": experience_entries,
        "languages_line": ", ".join(languages_parts),
    }


def build_cover_letter_context(
    baseline: dict[str, Any],
    tailored: dict[str, Any],
    job: dict[str, Any],
    lang: str,
    today_iso: str,
    compact: bool = False,
) -> dict[str, Any]:
    """Assemble locked-facts cover letter context matching Gleb's baseline layout."""
    use_lang = "sv" if lang == "sv" else "en"
    labels = LABELS[use_lang]
    employer = str(job.get("employer_raw") or job.get("employer") or "").strip() or (
        "er" if use_lang == "sv" else "your team"
    )
    raw_paras = [
        str(p).strip()
        for p in (tailored.get("cover_letter_paragraphs") or [])
        if str(p).strip()
    ]
    cleaned_paras = _strip_duplicate_signoff(_strip_duplicate_greeting(raw_paras))
    custom_greeting = str(tailored.get("greeting") or "").strip()
    if custom_greeting:
        if custom_greeting[-1] not in ",!:":
            custom_greeting += ","
        greeting = custom_greeting
    else:
        greeting = labels["greeting_tpl"].format(
            employer=_normalize_employer_for_greeting(employer)
        )

    return {
        "lang": use_lang,
        "compact": compact,
        "labels": labels,
        "candidate": _candidate_context(baseline, use_lang),
        "date_iso": today_iso,
        "employer": employer,
        "greeting": greeting,
        "paragraphs": cleaned_paras,
    }


def render_template_html(template_name: str, context: dict[str, Any]) -> str:
    """Render a Jinja2 HTML template with autoescape enabled (lazy import)."""
    from jinja2 import Environment, FileSystemLoader

    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=True,
        trim_blocks=True,
        lstrip_blocks=True,
    )
    return env.get_template(template_name).render(**context)


def render_html_to_pdf_weasyprint(html_str: str) -> tuple[bytes, int]:
    """Render HTML to PDF bytes using WeasyPrint with fail-closed URL fetching."""
    from weasyprint import HTML

    doc = HTML(string=html_str, url_fetcher=deny_url_fetcher).render()
    return doc.write_pdf(), len(doc.pages)


def render_application_bundle(
    baseline: dict[str, Any],
    tailored: dict[str, Any],
    job: dict[str, Any],
    lang: str,
    today_iso: str,
    html_renderer: Callable[[str, dict[str, Any]], str] | None = None,
    pdf_renderer: Callable[[str], tuple[bytes, int]] | None = None,
) -> RenderBundleResult:
    """Render CV (<=2p) and Cover Letter (==1p) with automatic .compact fallback pass."""
    render_html = html_renderer or render_template_html
    render_pdf = pdf_renderer or render_html_to_pdf_weasyprint

    cv_compact = False
    cv_html = render_html("cv.html.j2", build_cv_context(baseline, tailored, lang, compact=False))
    cv_pdf, cv_pages = render_pdf(cv_html)

    if cv_pages > 2:
        cv_compact = True
        cv_html = render_html("cv.html.j2", build_cv_context(baseline, tailored, lang, compact=True))
        cv_pdf, cv_pages = render_pdf(cv_html)

    cl_compact = False
    cl_html = render_html(
        "cover_letter.html.j2",
        build_cover_letter_context(baseline, tailored, job, lang, today_iso, compact=False),
    )
    cl_pdf, cl_pages = render_pdf(cl_html)

    if cl_pages > 1:
        cl_compact = True
        cl_html = render_html(
            "cover_letter.html.j2",
            build_cover_letter_context(baseline, tailored, job, lang, today_iso, compact=True),
        )
        cl_pdf, cl_pages = render_pdf(cl_html)

    overflow = (cv_pages > 2) or (cl_pages > 1)
    return RenderBundleResult(
        cv_html=cv_html,
        cv_pdf=cv_pdf,
        cv_pages=cv_pages,
        cv_compact=cv_compact,
        cl_html=cl_html,
        cl_pdf=cl_pdf,
        cl_pages=cl_pages,
        cl_compact=cl_compact,
        overflow=overflow,
    )


def write_bundle_artifacts(
    artifacts_root: Path,
    job: dict[str, Any],
    tailored: dict[str, Any],
    bundle: RenderBundleResult,
    baseline: dict[str, Any] | None = None,
    exports_root: Path | None = None,
) -> dict[str, Path]:
    """Write editable JSON/HTML and cleanly named PDFs, optionally mirroring to exports_root."""
    lang = "sv" if str(tailored.get("language") or "en") == "sv" else "en"
    company_part, cv_name, cl_name = build_pdf_filenames(baseline, job, tailored, lang)
    folder = Path(artifacts_root) / slugify_artifact_dir(
        int(job["id"]),
        str(tailored.get("company_name") or job.get("employer_raw") or job.get("employer") or ""),
        str(job.get("title_raw") or job.get("headline") or ""),
    )
    folder.mkdir(parents=True, exist_ok=True)

    json_path = folder / "tailored.json"
    cv_html_path = folder / "cv.html"
    cv_pdf_path = folder / cv_name
    cl_html_path = folder / "cover_letter.html"
    cl_pdf_path = folder / cl_name

    json_path.write_text(json.dumps(tailored, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cv_html_path.write_text(bundle.cv_html, encoding="utf-8")
    cv_pdf_path.write_bytes(bundle.cv_pdf)
    cl_html_path.write_text(bundle.cl_html, encoding="utf-8")
    cl_pdf_path.write_bytes(bundle.cl_pdf)

    out = {
        "dir": folder,
        "json": json_path,
        "cv_html": cv_html_path,
        "cv_pdf": cv_pdf_path,
        "cl_html": cl_html_path,
        "cl_pdf": cl_pdf_path,
    }
    if exports_root is not None:
        exp_dir = Path(exports_root) / company_part
        exp_dir.mkdir(parents=True, exist_ok=True)
        (exp_dir / cv_name).write_bytes(bundle.cv_pdf)
        (exp_dir / cl_name).write_bytes(bundle.cl_pdf)
        out["export_dir"] = exp_dir
    return out
