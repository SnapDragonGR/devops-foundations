"""Normalization and Jaccard similarity helpers for multi-city clone & repost dedup."""

from __future__ import annotations

import hashlib
import re


_LEGAL_SUFFIX_RE = re.compile(
    r"\b(?:aktiebolag|ab|hb|kb|inc|ltd|gmbh|oy|as|sweden|sverige)\b",
    re.IGNORECASE,
)
_NON_WORD_RE = re.compile(r"[^a-zåäö0-9\s]+", re.IGNORECASE)
_MULTI_SPACE_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[a-zåäö0-9]{3,}", re.IGNORECASE)

_COMMON_CITIES = (
    "stockholm",
    "göteborg",
    "gothenburg",
    "malmö",
    "lund",
    "växjö",
    "uppsala",
    "linköping",
    "örebro",
    "västerås",
    "helsingborg",
    "norrköping",
    "jönköping",
    "umeå",
    "luleå",
    "karlstad",
    "karlskrona",
    "kalmar",
    "borås",
    "gävle",
    "sundsvall",
    "remote",
    "distans",
    "hybrid",
)


def _collapse_spaces(text: str) -> str:
    return _MULTI_SPACE_RE.sub(" ", text).strip()


def normalize_employer(name: str) -> str:
    """Normalize employer name by lowercasing and stripping common legal suffixes."""
    cleaned = _NON_WORD_RE.sub(" ", (name or "").lower())
    stripped = _collapse_spaces(_LEGAL_SUFFIX_RE.sub(" ", cleaned))
    if stripped:
        return stripped
    return _collapse_spaces(cleaned) or "unknown"


def strip_city_from_title(title: str, municipality: str = "") -> str:
    """Strip municipality and common Swedish city/remote tags from a job headline."""
    out = (title or "").lower().strip()
    candidates = list(_COMMON_CITIES)
    muni_low = (municipality or "").strip().lower()
    if muni_low and muni_low not in candidates:
        candidates.insert(0, muni_low)

    for city in candidates:
        esc = re.escape(city)
        # Parenthesized location tags: "Drifttekniker (Växjö)"
        out = re.sub(rf"\(\s*{esc}\s*\)", " ", out)
        # Trailing location suffix: "Drifttekniker - Stockholm", "IT-tekniker till Malmö"
        out = re.sub(rf"(?:\s*(?:[-–—,/|]|\bi\b|\btill\b|\bpå\b|\bin\b|\bat\b)\s*){esc}\s*$", " ", out)
        # Bare trailing city token when title has multiple words: "Pooltekniker Växjö"
        out = re.sub(rf"(\S)\s+{esc}\s*$", r"\1", out)

    out = _NON_WORD_RE.sub(" ", out)
    return _collapse_spaces(out) or _collapse_spaces((title or "").lower())


def tokenize_body(text: str) -> frozenset[str]:
    """Extract lowercase alphanumeric tokens (length >= 3) for Jaccard comparison."""
    return frozenset(_TOKEN_RE.findall((text or "").lower()))


def jaccard_similarity(tokens_a: frozenset[str], tokens_b: frozenset[str]) -> float:
    """Compute Jaccard similarity between two token sets."""
    if not tokens_a or not tokens_b:
        return 0.0
    union_len = len(tokens_a | tokens_b)
    if union_len == 0:
        return 0.0
    return len(tokens_a & tokens_b) / union_len


def canonical_fingerprint(employer_norm: str, title_norm: str, body_text: str) -> str:
    """Deterministic SHA-256 fingerprint for a normalized canonical role."""
    sorted_tokens = " ".join(sorted(tokenize_body(body_text)))
    blob = f"{employer_norm}\n{title_norm}\n{sorted_tokens}".encode("utf-8")
    return hashlib.sha256(blob).hexdigest()
