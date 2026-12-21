"""Jinja2 + WeasyPrint A4 CV/cover-letter renderer with locked facts & pagination guard."""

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
        "summary": "Summary",
        "skills": "Technical Skills",
        "experience": "Experience",
        "projects": "Selected Projects",
        "education": "Education",
        "coursework": "Relevant coursework",
        "languages": "Languages",
        "driving_license": "Driving License",
        "cover_letter_title": "Cover Letter",
        "subject_prefix": "Application",
        "greeting": "Dear Recruitment Team at",
        "signoff": "Sincerely",
    },
    "sv": {
        "summary": "Sammanfattning",
        "skills": "Tekniska färdigheter",
        "experience": "Erfarenhet",
        "projects": "Utvalda projekt",
        "education": "Utbildning",
        "coursework": "Relevanta kurser",
        "languages": "Språk",
        "driving_license": "Körkort",
        "cover_letter_title": "Personligt brev",
        "subject_prefix": "Ansökan",
        "greeting": "Hej rekryteringsteamet på",
        "signoff": "Vänliga hälsningar",
    },
}

_NON_SLUG_RE = re.compile(r"[^a-z0-9]+")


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


def _candidate_context(baseline: dict[str, Any], lang: str) -> dict[str, str]:
    cand = baseline.get("candidate") or {}
    loc_key = "location_sv" if lang == "sv" else "location_en"
    gh_raw = str(cand.get("github") or "")
    li_raw = str(cand.get("linkedin") or "")
    return {
        "full_name": str(cand.get("full_name") or ""),
        "email": str(cand.get("email") or ""),
        "phone": str(cand.get("phone") or ""),
        "location": str(cand.get(loc_key) or cand.get("location_en") or ""),
        "github_url": _safe_http_url(gh_raw),
        "github_display": _display_url(gh_raw),
        "linkedin_url": _safe_http_url(li_raw),
        "linkedin_display": _display_url(li_raw),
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


def build_cv_context(
    baseline: dict[str, Any],
    tailored: dict[str, Any],
    lang: str,
    compact: bool = False,
) -> dict[str, Any]:
    """Assemble locked-facts CV template context from baseline + validated Stage 2 JSON."""
    use_lang = "sv" if lang == "sv" else "en"
    bullets_by_fid = _bullet_map_by_fact_id(tailored)

    experience_entries: list[dict[str, Any]] = []
    for entry in baseline.get("experience") or []:
        matched = [
            bullets_by_fid[str(f.get("fact_id") or "").strip()]
            for f in (entry.get("facts") or [])
            if str(f.get("fact_id") or "").strip() in bullets_by_fid
        ]
        if not matched:
            continue
        experience_entries.append({
            "employer": str(entry.get("employer") or ""),
            "title": str(
                entry.get(f"title_{use_lang}") or entry.get("title_en") or ""
            ),
            "period": str(
                entry.get(f"period_{use_lang}") or entry.get("period_en") or ""
            ),
            "bullets": matched,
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
        project_entries.append({
            "name": str(entry.get(f"name_{use_lang}") or entry.get("name_en") or ""),
            "period": str(
                entry.get(f"period_{use_lang}") or entry.get("period_en") or ""
            ),
            "bullets": matched,
        })

    education_entries: list[dict[str, Any]] = []
    for edu in baseline.get("education") or []:
        meta_parts: list[str] = []
        if edu.get("credits"):
            meta_parts.append(str(edu["credits"]))
        if edu.get("gpa"):
            gpa_label = "Snitt" if use_lang == "sv" else "GPA"
            meta_parts.append(f"{gpa_label}: {edu['gpa']}")
        cw = edu.get("coursework") or []
        cw_str = ", ".join(str(x) for x in cw if str(x).strip()) if isinstance(cw, list) else ""
        education_entries.append({
            "institution": str(edu.get("institution") or ""),
            "program": str(
                edu.get(f"program_{use_lang}") or edu.get("program_en") or ""
            ),
            "period": str(
                edu.get(f"period_{use_lang}") or edu.get("period_en") or ""
            ),
            "meta": " · ".join(meta_parts),
            "coursework": cw_str,
        })

    languages: list[dict[str, str]] = []
    for item in baseline.get("languages") or []:
        languages.append({
            "name": str(item.get(f"name_{use_lang}") or item.get("name_en") or ""),
            "level": str(item.get(f"level_{use_lang}") or item.get("level_en") or ""),
        })

    work_auth = baseline.get("work_authorization") or {}
    driving = baseline.get("driving_license") or {}

    return {
        "lang": use_lang,
        "compact": compact,
        "labels": LABELS[use_lang],
        "candidate": _candidate_context(baseline, use_lang),
        "work_authorization": str(work_auth.get(use_lang) or work_auth.get("en") or ""),
        "driving_license": str(driving.get(use_lang) or driving.get("en") or ""),
        "summary": str(tailored.get("cv_summary") or "").strip(),
        "skills": [str(s) for s in (tailored.get("selected_skills") or [])],
        "experience_entries": experience_entries,
        "project_entries": project_entries,
        "education_entries": education_entries,
        "languages": languages,
    }


def build_cover_letter_context(
    baseline: dict[str, Any],
    tailored: dict[str, Any],
    job: dict[str, Any],
    lang: str,
    today_iso: str,
    compact: bool = False,
) -> dict[str, Any]:
    """Assemble locked-facts cover letter template context."""
    use_lang = "sv" if lang == "sv" else "en"
    job_location = ""
    raw_locs = job.get("locations_json")
    if raw_locs:
        try:
            items = json.loads(str(raw_locs))
            if isinstance(items, list) and items:
                job_location = ", ".join(str(x) for x in items if str(x).strip())
        except json.JSONDecodeError:
            job_location = ""
    elif job.get("municipality"):
        job_location = str(job["municipality"])

    return {
        "lang": use_lang,
        "compact": compact,
        "labels": LABELS[use_lang],
        "candidate": _candidate_context(baseline, use_lang),
        "date_iso": today_iso,
        "employer": str(job.get("employer_raw") or job.get("employer") or ""),
        "job_title": str(job.get("title_raw") or job.get("headline") or ""),
        "job_location": job_location,
        "paragraphs": [str(p).strip() for p in (tailored.get("cover_letter_paragraphs") or []) if str(p).strip()],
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

    # Layer 1: standard spacing.
    cv_compact = False
    cv_html = render_html("cv.html.j2", build_cv_context(baseline, tailored, lang, compact=False))
    cv_pdf, cv_pages = render_pdf(cv_html)

    # Layer 2: automatic .compact CSS pass on CV overflow.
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
) -> dict[str, Path]:
    """Write editable JSON/HTML and rendered PDFs into a sanitized job subfolder."""
    folder = Path(artifacts_root) / slugify_artifact_dir(
        int(job["id"]),
        str(job.get("employer_raw") or job.get("employer") or ""),
        str(job.get("title_raw") or job.get("headline") or ""),
    )
    folder.mkdir(parents=True, exist_ok=True)

    json_path = folder / "tailored.json"
    cv_html_path = folder / "cv.html"
    cv_pdf_path = folder / "cv.pdf"
    cl_html_path = folder / "cover_letter.html"
    cl_pdf_path = folder / "cover_letter.pdf"

    json_path.write_text(json.dumps(tailored, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    cv_html_path.write_text(bundle.cv_html, encoding="utf-8")
    cv_pdf_path.write_bytes(bundle.cv_pdf)
    cl_html_path.write_text(bundle.cl_html, encoding="utf-8")
    cl_pdf_path.write_bytes(bundle.cl_pdf)

    return {
        "dir": folder,
        "json": json_path,
        "cv_html": cv_html_path,
        "cv_pdf": cv_pdf_path,
        "cl_html": cl_html_path,
        "cl_pdf": cl_pdf_path,
    }
