"""
core/models.py — the typed spine of v4.

Pure data structures shared by every stage module. No logic lives here:
scrape/normalize/dedup/prefilter/score/gate/persist/report all speak these
types, so the pipeline is type-consistent end to end.

Reference: Job-Hunt-Engine-v4-Architecture.md §3, §4, §5.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional


# ════════════════════════════════════════════════════════════════
# Disposition — every terminal/non-terminal fate a job can have in
# the pipeline_events ledger. The conservation law (§5) sums the
# TERMINAL ones and asserts they equal raw_scraped.
# ════════════════════════════════════════════════════════════════
class Disposition(str, Enum):
    # non-terminal — the job continues down the pipeline
    PASSED = "passed"                              # scraped / survived a stage

    # terminal — the job's fate is sealed for this run
    DROPPED_DUPLICATE = "dropped_duplicate"        # dedup: seen already
    SKIPPED_ALREADY_SCORED = "skipped_already_scored"  # dedup: scored, current version
    DROPPED_PREFILTER = "dropped_prefilter"        # prefilter: unambiguous non-job
    SCORE_ERROR = "score_error"                    # scoring double-faulted; retried next run
    GATED = "gated"                                # hard gate -> forced REJECT
    APPLY = "apply"
    MAYBE = "maybe"
    REJECT = "reject"

    @classmethod
    def terminal(cls) -> set["Disposition"]:
        """The dispositions that close a job's account for a run (§5)."""
        return {
            cls.DROPPED_DUPLICATE, cls.SKIPPED_ALREADY_SCORED,
            cls.DROPPED_PREFILTER, cls.SCORE_ERROR, cls.GATED,
            cls.APPLY, cls.MAYBE, cls.REJECT,
        }

    def is_terminal(self) -> bool:
        return self in Disposition.terminal()


# ════════════════════════════════════════════════════════════════
# Pipeline stage names — used as pipeline_events.stage values.
# ════════════════════════════════════════════════════════════════
class Stage(str, Enum):
    SCRAPED = "scraped"
    DEDUP = "dedup"
    PREFILTER = "prefilter"
    SCORE = "score"
    GATE = "gate"
    VERDICT = "verdict"


# ════════════════════════════════════════════════════════════════
# RawJob — Stage 1 output. A listing as the scraper returned it,
# before any normalization. external_id may be missing here.
# ════════════════════════════════════════════════════════════════
@dataclass
class RawJob:
    source: str                          # 'linkedin' | 'remotive'
    title: str
    company: str
    url: Optional[str] = None
    external_id: Optional[str] = None
    location: Optional[str] = None
    posted_date: Optional[str] = None
    description: Optional[str] = None     # usually None until Stage 5b
    raw: dict[str, Any] = field(default_factory=dict)   # full source payload


# ════════════════════════════════════════════════════════════════
# CanonicalJob — Stage 2 output. Normalized; external_id always set
# (synthetic if the source omitted it, Bug 14); workplace_type
# parsed exactly once here.
# ════════════════════════════════════════════════════════════════
@dataclass
class CanonicalJob:
    source: str
    external_id: str                     # never empty after normalize
    title: str
    company: str
    url: Optional[str] = None
    location: Optional[str] = None
    workplace_type: str = "unknown"      # remote | hybrid | onsite | unknown
    posted_date: Optional[str] = None
    description: Optional[str] = None
    raw_json: Optional[str] = None
    synthetic_id: bool = False           # True if external_id was hashed (Bug 14)

    @property
    def key(self) -> tuple[str, str]:
        """The dedup key — (source, external_id) ONLY (Bug 16)."""
        return (self.source, self.external_id)


# ════════════════════════════════════════════════════════════════
# ScoreResult — Stage 6 success. The AI-produced axis scores plus
# the structured extraction. composite/verdict are filled by the
# gate+verdict stage (Stage 7/8), not the scorer.
# ════════════════════════════════════════════════════════════════
@dataclass
class ScoreResult:
    fit_score: int
    realistic_score: int
    strategic_score: int
    confidence: float
    primary_archetype: Optional[str] = None
    structured_fields: dict[str, Any] = field(default_factory=dict)
    reasoning_pro: list[str] = field(default_factory=list)
    reasoning_con: list[str] = field(default_factory=list)
    # filled downstream by gate.py / verdict logic:
    composite: Optional[int] = None
    verdict: Optional[str] = None         # APPLY | MAYBE | REJECT
    gate_status: str = "passed"           # passed | gated
    gate_reasons: list[str] = field(default_factory=list)


# ════════════════════════════════════════════════════════════════
# ScoreError — Stage 6 failure. score_job() returns THIS on a
# double-fault, never None (Bug 13). Ledgered as score_error and
# retried next run.
# ════════════════════════════════════════════════════════════════
@dataclass
class ScoreError:
    reason: str                          # what failed
    detail: Optional[str] = None         # exception text / API body, if any

    @property
    def is_error(self) -> bool:
        return True


# ════════════════════════════════════════════════════════════════
# StageResult — what a stage hands back to the orchestrator: the
# jobs that survive to the next stage, plus the count it dropped
# (every drop already has its own ledger row).
# ════════════════════════════════════════════════════════════════
@dataclass
class StageResult:
    stage: Stage
    survivors: list = field(default_factory=list)
    dropped: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def survivor_count(self) -> int:
        return len(self.survivors)
