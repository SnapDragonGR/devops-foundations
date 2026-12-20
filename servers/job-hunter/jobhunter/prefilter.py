"""Deterministic zero-token pre-filter and metadata tagger for Swedish IT ads."""

from __future__ import annotations

import re

from .models import FilterResult, JobAd


# Clearance & citizenship hard-reject rules (applied to headline + description).
_CLEARANCE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("svenskt_medborgarskap", re.compile(r"\bsvenskt?\s+medborgarskap\b", re.IGNORECASE)),
    ("svensk_medborgare", re.compile(r"\bsvensk\s+medborgare\b", re.IGNORECASE)),
    ("medborgarskap_i_sverige", re.compile(r"\bmedborgarskap\s+i\s+sverige\b", re.IGNORECASE)),
    ("sakerhetsklass", re.compile(r"\bsäkerhetsklass(?:ad|ning|er)?\b", re.IGNORECASE)),
    (
        "sakerhetsskydd",
        re.compile(r"\bsäkerhetsskydd(?:s(?:lag(?:en)?|avtal|prövning|klass))?\b", re.IGNORECASE),
    ),
    ("sakerhetsprovning", re.compile(r"\bsäkerhetsprövning\b", re.IGNORECASE)),
    ("registerkontroll", re.compile(r"\bregisterkontroll\b", re.IGNORECASE)),
    ("SUA", re.compile(r"\bSUA\b")),
    ("krigsplacerad", re.compile(r"\bkrigsplacer(?:ad|ing)\b", re.IGNORECASE)),
    (
        "3kap_sakerhetsskydd",
        re.compile(r"\b3\s*kap\.?.{0,40}säkerhetsskydd", re.IGNORECASE | re.DOTALL),
    ),
]

# Seniority hard-reject rules (STRICTLY normalized headline only, NEVER body).
_SENIOR_TITLE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(
        r"(?:^|[\s\-/,(])(senior(?:a)?|lead|principal|staff|manager|head\s+of|director)(?=$|[\s\-/,)])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|[\s\-/,(])((?:it-?|drift|team|avdelnings|projekt|teknik|system)?chef(?:er)?)(?=$|[\s\-/,)])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|[\s\-/,(])(architect(?:s)?)(?=$|[\s\-/,)])",
        re.IGNORECASE,
    ),
    re.compile(
        r"(?:^|[\s\-/,(])([a-zåäö0-9-]*arkitekt(?:er)?)(?=$|[\s\-/,)])",
        re.IGNORECASE,
    ),
]

CORE_INFRA_KEYWORDS: tuple[str, ...] = (
    "linux",
    "docker",
    "ansible",
    "bash",
    "terraform",
    "kubernetes",
    "noc",
    "network",
    "nätverk",
    "systemadministratör",
    "sysadmin",
    "infrastructure",
    "infrastruktur",
    "devops",
    "cloud",
    "moln",
    "drifttekniker",
    "systemtekniker",
    "nätverkstekniker",
    "it-tekniker",
    "supporttekniker",
    "servicedesk",
    "service desk",
    "it-drift",
    "operations",
    "datacenter",
    "data center",
    "platform",
    "plattform",
)

EARLY_CAREER_KEYWORDS: tuple[str, ...] = (
    "junior",
    "graduate",
    "trainee",
    "nyexaminerad",
)


def _compile_keyword(keyword: str) -> re.Pattern[str]:
    escaped = r"\s+".join(re.escape(part) for part in keyword.split())
    return re.compile(rf"(?<![a-zåäö0-9]){escaped}(?![a-zåäö0-9])", re.IGNORECASE)


_CORE_KEYWORD_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (kw, _compile_keyword(kw)) for kw in CORE_INFRA_KEYWORDS
]
_EARLY_KEYWORD_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (kw, _compile_keyword(kw)) for kw in EARLY_CAREER_KEYWORDS
]

_REMOTE_RE = re.compile(
    r"\b(?:remote|100%\s*distans|helt\s+på\s+distans|distansarbete)\b",
    re.IGNORECASE,
)
_HYBRID_RE = re.compile(
    r"\b(?:hybrid|delvis\s+(?:på\s+)?distans)\b",
    re.IGNORECASE,
)
_PRIORITY_LOC_RE = re.compile(
    r"\b(?:växjö|malmö|lund|göteborg|gothenburg|stockholm)\b",
    re.IGNORECASE,
)
_FLUENT_SV_RE = re.compile(
    r"\b(?:flytande\s+svenska|mycket\s+god(?:a)?\s+(?:kunskaper\s+i\s+)?svenska|"
    r"obehindrat\s+(?:på\s+|i\s+)?svenska|svenska\s+i\s+tal\s+och\s+skrift)\b",
    re.IGNORECASE,
)
_B_LICENSE_RE = re.compile(r"\bb-?körkort\b", re.IGNORECASE)

_SV_STOPWORDS = frozenset({
    "och", "att", "det", "som", "för", "med", "till", "den", "har", "vi",
    "är", "av", "på", "ett", "om", "du", "vår", "kan", "ska", "hos", "en",
    "dig", "dina", "mer", "söker", "rollen", "erfarenhet", "arbeta",
})
_EN_STOPWORDS = frozenset({
    "the", "and", "to", "of", "in", "for", "with", "that", "on", "is",
    "are", "we", "you", "will", "our", "your", "as", "be", "or", "an",
    "from", "this", "have", "role", "experience", "work", "team",
})
_WORD_RE = re.compile(r"[a-zåäö]+", re.IGNORECASE)


def guess_language(text: str) -> str:
    """Heuristically classify ad text as 'sv' or 'en'."""
    sv_hits = 0
    en_hits = 0
    for word in _WORD_RE.findall(text.lower()):
        if word in _SV_STOPWORDS:
            sv_hits += 1
        if word in _EN_STOPWORDS:
            en_hits += 1
    if sv_hits == 0 and en_hits == 0:
        if any(ch in text.lower() for ch in ("å", "ä", "ö")):
            return "sv"
        return "en"
    return "sv" if sv_hits >= en_hits else "en"


def _normalize_whitespace(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _detect_tags(ad: JobAd, full_text: str) -> tuple[str, str, str, str, bool, bool]:
    ad_lang = guess_language(full_text)
    location_city = ad.municipality or ad.region or "Unknown"

    if _REMOTE_RE.search(full_text):
        work_mode = "remote"
    elif _HYBRID_RE.search(full_text):
        work_mode = "hybrid"
    else:
        work_mode = "onsite_or_unspecified"

    loc_blob = f"{ad.municipality} {ad.region}"
    if work_mode == "remote" or _PRIORITY_LOC_RE.search(loc_blob):
        location_tier = "priority"
    else:
        location_tier = "other_sweden"

    fluent_sv = bool(_FLUENT_SV_RE.search(full_text))
    b_license = ad.driving_license_required or bool(_B_LICENSE_RE.search(full_text))
    return ad_lang, location_city, location_tier, work_mode, fluent_sv, b_license


def prefilter_ad(ad: JobAd) -> FilterResult:
    """Evaluate a JobAd deterministically with zero LLM tokens."""
    norm_title = _normalize_whitespace(ad.headline)
    full_text = f"{norm_title}\n{ad.description}".strip()
    (
        ad_lang,
        location_city,
        location_tier,
        work_mode,
        fluent_sv,
        b_license,
    ) = _detect_tags(ad, full_text)

    def _reject(reason: str, matched: list[str] | None = None) -> FilterResult:
        return FilterResult(
            accepted=False,
            reject_reason=reason,
            matched_keywords=matched or [],
            ad_language_guess=ad_lang,
            location_city=location_city,
            location_tier=location_tier,
            work_mode=work_mode,
            fluent_swedish_flag=fluent_sv,
            b_license_required=b_license,
        )

    # 1. Clearance / citizenship hard-reject (headline + description).
    for _label, pattern in _CLEARANCE_PATTERNS:
        m = pattern.search(full_text)
        if m:
            matched_str = _normalize_whitespace(m.group(0)).lower()
            return _reject(f"clearance:{matched_str}")

    # 2. Seniority hard-reject STRICTLY on normalized headline only.
    for pattern in _SENIOR_TITLE_PATTERNS:
        m = pattern.search(norm_title)
        if m:
            matched_str = _normalize_whitespace(m.group(1)).lower()
            return _reject(f"senior_title:{matched_str}")

    # 3. Positive keyword match (>= 1 core infra/ops term required).
    core_matches = [kw for kw, pat in _CORE_KEYWORD_PATTERNS if pat.search(full_text)]
    early_matches = [kw for kw, pat in _EARLY_KEYWORD_PATTERNS if pat.search(full_text)]
    all_matches = core_matches + early_matches

    if not core_matches:
        return _reject("no_positive_keyword", matched=all_matches)

    return FilterResult(
        accepted=True,
        reject_reason=None,
        matched_keywords=all_matches,
        ad_language_guess=ad_lang,
        location_city=location_city,
        location_tier=location_tier,
        work_mode=work_mode,
        fluent_swedish_flag=fluent_sv,
        b_license_required=b_license,
    )
