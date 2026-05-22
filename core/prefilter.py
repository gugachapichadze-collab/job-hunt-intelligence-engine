"""
core/prefilter.py — Stage 4: kill ONLY unambiguous non-jobs.

This stage is deliberately the narrowest in v4. v3.1.x's prefilter was a
funnel leak: it title-killed ops-adjacent roles ("Customer Experience
Manager", "Program Manager") before the AI ever saw them (Bugs 2, 20).

v4's rule: a title is killed ONLY if it could not plausibly be an
operations / strategy / chief-of-staff role under ANY reading. If there is
any ambiguity, it is NOT killed — it goes to the scorer, which is the thing
qualified to judge it.

Every kill produces a PrefilterResult with the matched pattern as the
reason, so the orchestrator can ledger it (Bug 20 — no invisible kills).

Reference: Job-Hunt-Engine-v4-Architecture.md §6 Stage 4.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from core.models import CanonicalJob

# ── the kill list — UNAMBIGUOUS non-jobs only ───────────────────
# Each entry is a whole-word pattern. If you are tempted to add a title
# that "is usually not ops" — don't. "Usually not" is the scorer's call.
# This list is only for titles that are NEVER an ops role.
_KILL_PATTERNS = [
    r"warehouse (operative|associate|worker|picker)",
    r"forklift (driver|operator)",
    r"\b(truck|delivery|van|bus|taxi) driver\b",
    r"\b(registered |staff )?nurse\b",
    r"\bcaregiver\b",
    r"\bwelder\b",
    r"\bplumber\b",
    r"\belectrician\b",
    r"\bcarpenter\b",
    r"\b(line |sous |head )?cook\b",
    r"\bchef\b",
    r"\bbarista\b",
    r"\bwaiter\b|\bwaitress\b|\bserver\b",
    r"\bdishwasher\b",
    r"\bcleaner\b|\bjanitor\b|\bhousekeeping\b",
    r"\bsecurity guard\b",
    r"\bcashier\b",
    r"\bbartender\b",
    r"\bmechanic\b",
    r"\bpharmacist\b",
    r"\bphysician\b|\bsurgeon\b|\bdentist\b",
    r"\bsoftware (engineer|developer)\b",
    r"\bfrontend\b|\bbackend\b|\bfull[ -]?stack\b",
    r"\bdata scientist\b",
    r"\bdevops engineer\b",
]
_KILL_RE = [(p, re.compile(p, re.I)) for p in _KILL_PATTERNS]

# ── titles that v3.1.x wrongly killed — kept here ONLY as an explicit
#    regression guard. These must NEVER match the kill list. ──────
PROTECTED_TITLES = [
    "Customer Experience Manager",
    "Program Manager",
    "Transformation Manager",
    "Product Operations Manager",
    "Customer Operations Lead",
    "Chief of Staff",
    "Implementation Manager",
]


@dataclass
class PrefilterResult:
    job: CanonicalJob
    killed: bool
    reason: str = ""


@dataclass
class PrefilterBatch:
    survivors: list[CanonicalJob] = field(default_factory=list)
    killed: list[PrefilterResult] = field(default_factory=list)

    @property
    def kill_count(self) -> int:
        return len(self.killed)


def prefilter_one(job: CanonicalJob) -> PrefilterResult:
    """Kill the job only if its title matches an unambiguous non-job."""
    title = job.title or ""
    for pattern, rx in _KILL_RE:
        if rx.search(title):
            return PrefilterResult(job, killed=True,
                                   reason=f"title matched non-job pattern: {pattern}")
    return PrefilterResult(job, killed=False)


def prefilter(jobs: list[CanonicalJob]) -> PrefilterBatch:
    """
    Stage 4 over a batch. Survivors proceed to Stage 5b; killed jobs are
    terminal here — the orchestrator ledgers each with its reason.
    """
    batch = PrefilterBatch()
    for job in jobs:
        res = prefilter_one(job)
        if res.killed:
            batch.killed.append(res)
        else:
            batch.survivors.append(job)
    return batch
