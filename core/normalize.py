"""
core/normalize.py — Stage 2: RawJob -> CanonicalJob.

Two responsibilities, each a v3.1.x bug fix:

  - workplace_type is parsed HERE, exactly once, into one of
    remote | hybrid | onsite | unknown. No downstream module re-derives it.

  - A RawJob with a missing/empty external_id is NOT dropped (Bug 14). It
    gets a synthetic deterministic id — sha1(source|url|title) — so the same
    posting always hashes to the same key and dedup still works. The
    CanonicalJob is flagged synthetic_id=True for visibility.

Reference: Job-Hunt-Engine-v4-Architecture.md §6 Stage 2.
"""

from __future__ import annotations

import hashlib
import json
import re

from core.models import CanonicalJob, RawJob

# ── workplace_type parsing ──────────────────────────────────────
_HYBRID = re.compile(r"\bhybrid\b", re.I)
_REMOTE = re.compile(r"\b(remote|work[ -]?from[ -]?home|wfh|fully remote|"
                     r"100% remote|distributed)\b", re.I)
_ONSITE = re.compile(r"\b(on[ -]?site|in[ -]?office|on premise|in person)\b", re.I)


def parse_workplace_type(raw: RawJob) -> str:
    """
    Decide remote | hybrid | onsite | unknown from the raw fields.
    Order matters: hybrid is checked before remote (a 'hybrid remote'
    posting is hybrid), and an explicit boolean flag is the strongest
    signal when present.

    Bug 5 note: a truthy is_remote flag means remote, but a falsy one is
    NOT treated as 'onsite' — absence of the flag is just unknown, so
    hybrid/onsite postings are not mislabelled.
    """
    fields = raw.raw or {}
    haystack = " ".join(str(x) for x in (
        raw.title or "", raw.location or "",
        fields.get("job_type") or "", fields.get("work_type") or "",
        fields.get("location_type") or "", raw.description or "",
    ))

    if _HYBRID.search(haystack):
        return "hybrid"

    is_remote = fields.get("is_remote")
    if is_remote is True or (isinstance(is_remote, str)
                             and is_remote.strip().lower() in ("true", "1", "yes")):
        return "remote"

    if _REMOTE.search(haystack):
        return "remote"
    if _ONSITE.search(haystack):
        return "onsite"
    return "unknown"


# ── synthetic id (Bug 14) ───────────────────────────────────────
def synthetic_external_id(raw: RawJob) -> str:
    """Deterministic id for a posting the source gave no external_id."""
    basis = f"{raw.source}|{raw.url or ''}|{raw.title or ''}|{raw.company or ''}"
    digest = hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]
    return f"syn-{digest}"


def _clean(text):
    return text.strip() if isinstance(text, str) else text


def normalize(raw: RawJob) -> CanonicalJob:
    """Map one RawJob to a CanonicalJob. external_id is always set."""
    ext = (raw.external_id or "").strip()
    synthetic = not ext
    if synthetic:
        ext = synthetic_external_id(raw)

    return CanonicalJob(
        source=raw.source,
        external_id=ext,
        title=_clean(raw.title) or "",
        company=_clean(raw.company) or "",
        url=raw.url,
        location=_clean(raw.location),
        workplace_type=parse_workplace_type(raw),
        posted_date=raw.posted_date,
        description=raw.description,
        raw_json=json.dumps(raw.raw, default=str) if raw.raw else None,
        synthetic_id=synthetic,
    )


def normalize_all(raws) -> list[CanonicalJob]:
    """Stage 2 over a batch."""
    return [normalize(r) for r in raws]
