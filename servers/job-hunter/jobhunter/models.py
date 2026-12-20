"""Shared dataclasses for job ingestion, filtering, LLM calls, and validation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class JobAd:
    source: str
    external_id: str
    headline: str
    employer: str
    description: str
    municipality: str = ""
    region: str = ""
    apply_url: str = ""
    webpage_url: str = ""
    application_email: str = ""
    application_deadline: str = ""
    published_at: str = ""
    driving_license_required: bool = False
    raw_must_have_languages: list[str] = field(default_factory=list)
    raw_must_have_skills: list[str] = field(default_factory=list)


@dataclass
class FilterResult:
    accepted: bool
    reject_reason: str | None
    matched_keywords: list[str]
    ad_language_guess: str
    location_city: str
    location_tier: str
    work_mode: str
    fluent_swedish_flag: bool
    b_license_required: bool


@dataclass
class LLMResponse:
    content: str
    model: str
    latency_s: float
    prompt_tokens: int | None
    completion_tokens: int | None
    used_response_format: bool
    reasoning_chars: int = 0


@dataclass
class ValidationResult:
    ok: bool
    data: dict[str, Any] | None
    errors: list[str]
    warnings: list[str]
    had_think_tags: bool
    had_code_fence: bool
    clean_json: bool
