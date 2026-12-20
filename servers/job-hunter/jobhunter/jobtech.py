"""Arbetsförmedlingen JobTech Search API (Platsbanken) client & normalizer."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
import json
import re
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from .models import JobAd


JOBTECH_SEARCH_URL = "https://jobsearch.api.jobtechdev.se/search"
DATA_IT_OCCUPATION_FIELD = "apaJ_2ja_LuF"
JOBTECH_MAX_WINDOW = 2000
USER_AGENT = "job-hunter/0.1"

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")


def _strip_html(raw: str) -> str:
    text = re.sub(r"(?i)<br\s*/?>|</p>|</li>|</div>", "\n", raw)
    text = _HTML_TAG_RE.sub("", text)
    text = html.unescape(text)
    return _MULTI_NEWLINE_RE.sub("\n\n", text).strip()


def _extract_labels(items: Any) -> list[str]:
    if not isinstance(items, list):
        return []
    labels: list[str] = []
    for item in items:
        if isinstance(item, str) and item.strip():
            labels.append(item.strip())
        elif isinstance(item, dict):
            label = item.get("label") or item.get("name") or item.get("concept_id")
            if isinstance(label, str) and label.strip():
                labels.append(label.strip())
    return labels


def _has_b_driving_license(hit: dict[str, Any]) -> bool:
    if bool(hit.get("driving_license_required")):
        return True
    raw_licenses = hit.get("driving_license")
    if isinstance(raw_licenses, list):
        for entry in raw_licenses:
            if isinstance(entry, str) and entry.strip().upper().startswith("B"):
                return True
            if isinstance(entry, dict):
                label = str(entry.get("label") or "").strip().upper()
                if label == "B" or label.startswith("B ") or label.startswith("B-"):
                    return True
    elif isinstance(raw_licenses, str):
        tok = raw_licenses.strip().upper()
        if tok == "B" or tok.startswith("B ") or tok.startswith("B-"):
            return True
    return False


def normalize_jobtech_hit(hit: dict[str, Any]) -> JobAd:
    """Normalize a single JobTech /search hit dict into a JobAd."""
    desc_obj = hit.get("description") if isinstance(hit.get("description"), dict) else {}
    desc_text = str(desc_obj.get("text") or "").strip()
    if not desc_text and desc_obj.get("text_formatted"):
        desc_text = _strip_html(str(desc_obj["text_formatted"]))

    employer_obj = hit.get("employer") if isinstance(hit.get("employer"), dict) else {}
    employer_name = str(employer_obj.get("name") or "Unknown").strip()

    addr = hit.get("workplace_address") if isinstance(hit.get("workplace_address"), dict) else {}
    municipality = str(addr.get("municipality") or addr.get("city") or "").strip()
    region = str(addr.get("region") or "").strip()

    app_details = (
        hit.get("application_details")
        if isinstance(hit.get("application_details"), dict)
        else {}
    )
    webpage_url = str(hit.get("webpage_url") or "").strip()
    raw_apply_url = str(app_details.get("url") or "").strip()
    apply_url = raw_apply_url or webpage_url
    application_email = str(app_details.get("email") or "").strip()

    must_have = hit.get("must_have") if isinstance(hit.get("must_have"), dict) else {}
    must_langs = _extract_labels(must_have.get("languages"))
    must_skills = _extract_labels(must_have.get("skills"))

    return JobAd(
        source="jobtech",
        external_id=str(hit.get("id") or "").strip(),
        headline=str(hit.get("headline") or "").strip(),
        employer=employer_name,
        description=desc_text,
        municipality=municipality,
        region=region,
        apply_url=apply_url,
        webpage_url=webpage_url,
        application_email=application_email,
        application_deadline=str(hit.get("application_deadline") or "").strip(),
        published_at=str(hit.get("publication_date") or "").strip(),
        driving_license_required=_has_b_driving_license(hit),
        raw_must_have_languages=must_langs,
        raw_must_have_skills=must_skills,
    )


def _fetch_page(
    published_after: str,
    limit: int,
    offset: int,
    occupation_field: str,
    query: str | None,
    timeout: float,
) -> tuple[int, list[JobAd]]:
    params: dict[str, str | int] = {
        "published-after": published_after,
        "sort": "pubdate-desc",
        "limit": limit,
        "offset": offset,
    }
    if occupation_field:
        params["occupation-field"] = occupation_field
    if query:
        params["q"] = query

    url = f"{JOBTECH_SEARCH_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        },
        method="GET",
    )

    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    total_obj = payload.get("total")
    total_hits = int(total_obj.get("value", 0)) if isinstance(total_obj, dict) else 0
    raw_hits = payload.get("hits") if isinstance(payload.get("hits"), list) else []
    ads = [normalize_jobtech_hit(hit) for hit in raw_hits if isinstance(hit, dict)]
    return total_hits, ads


def fetch_recent_ads(
    days: int = 14,
    limit: int = 100,
    occupation_field: str = DATA_IT_OCCUPATION_FIELD,
    query: str | None = None,
    timeout: float = 20.0,
) -> tuple[int, list[JobAd]]:
    """Fetch recent ads from JobTech Search API and return (total_hits, normalized_ads)."""
    if limit < 1 or limit > 100:
        raise ValueError("JobTech API limit must be between 1 and 100")

    published_after = (
        datetime.now(timezone.utc) - timedelta(days=days)
    ).strftime("%Y-%m-%dT%H:%M:%S")
    return _fetch_page(
        published_after=published_after,
        limit=limit,
        offset=0,
        occupation_field=occupation_field,
        query=query,
        timeout=timeout,
    )


def fetch_ads_since(
    since_utc: datetime,
    max_ads: int = 500,
    occupation_field: str = DATA_IT_OCCUPATION_FIELD,
    query: str | None = None,
    timeout: float = 20.0,
    page_delay_s: float = 0.25,
) -> list[JobAd]:
    """Paginate JobTech /search since since_utc, honoring the 2000 offset+limit ceiling."""
    if max_ads < 1:
        return []
    if since_utc.tzinfo is None:
        since_utc = since_utc.replace(tzinfo=timezone.utc)
    published_after = since_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")

    collected: list[JobAd] = []
    seen_ids: set[str] = set()
    offset = 0

    while len(collected) < max_ads and offset < JOBTECH_MAX_WINDOW:
        remaining = min(100, max_ads - len(collected), JOBTECH_MAX_WINDOW - offset)
        if remaining <= 0:
            break
        if offset > 0 and page_delay_s > 0:
            time.sleep(page_delay_s)

        total_hits, page_ads = _fetch_page(
            published_after=published_after,
            limit=remaining,
            offset=offset,
            occupation_field=occupation_field,
            query=query,
            timeout=timeout,
        )
        if not page_ads:
            break
        for ad in page_ads:
            if not ad.external_id or ad.external_id in seen_ids:
                continue
            seen_ids.add(ad.external_id)
            collected.append(ad)
        offset += len(page_ads)
        if offset >= total_hits or len(page_ads) < remaining:
            break

    return collected


class JobTechAdapter:
    """SourceAdapter implementation for Arbetsförmedlingen JobTech Search API."""

    name = "jobtech"

    def __init__(
        self,
        occupation_field: str = DATA_IT_OCCUPATION_FIELD,
        query: str | None = None,
        timeout: float = 20.0,
        page_delay_s: float = 0.25,
    ) -> None:
        self.occupation_field = occupation_field
        self.query = query
        self.timeout = timeout
        self.page_delay_s = page_delay_s

    def fetch_since(self, since_utc: datetime, max_ads: int = 500) -> list[JobAd]:
        return fetch_ads_since(
            since_utc=since_utc,
            max_ads=max_ads,
            occupation_field=self.occupation_field,
            query=self.query,
            timeout=self.timeout,
            page_delay_s=self.page_delay_s,
        )
