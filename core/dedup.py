"""
core/dedup.py — Stage 3: deduplication and the re-score decision.

This is the fix for the bug that ate 79% of the funnel (Bug 16). The dedup
key is (source, external_id) ONLY — never company+title, never a 14-day
window, never an unbounded blacklist (Bugs 3, 16, 19).

Each canonical job is classified into exactly one DedupDecision:

  DROPPED_DUPLICATE      seen earlier in THIS run's batch       -> terminal
  SKIP_ALREADY_SCORED    in the DB, latest score is current     -> terminal
                         scoring_logic_version (reuse it)
  NEEDS_RESCORE          in the DB, latest score is an older     -> proceeds
                         logic version (re-score it)
  NEW                    not in the DB at all                   -> proceeds

NEW and NEEDS_RESCORE proceed to prefilter; the two terminal classes are
ledgered and stop here. The orchestrator records every decision.

Reference: Job-Hunt-Engine-v4-Architecture.md §6 Stage 3.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum

from core.models import CanonicalJob


class DedupDecision(str, Enum):
    NEW = "new"
    NEEDS_RESCORE = "needs_rescore"
    SKIP_ALREADY_SCORED = "skip_already_scored"
    DROPPED_DUPLICATE = "dropped_duplicate"

    def proceeds(self) -> bool:
        """True if the job continues to prefilter; False if terminal here."""
        return self in (DedupDecision.NEW, DedupDecision.NEEDS_RESCORE)


@dataclass
class DedupedJob:
    job: CanonicalJob
    decision: DedupDecision
    reason: str


@dataclass
class DedupResult:
    proceed: list[DedupedJob] = field(default_factory=list)   # NEW + NEEDS_RESCORE
    terminal: list[DedupedJob] = field(default_factory=list)  # dup + skip
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def all(self) -> list[DedupedJob]:
        return self.proceed + self.terminal


def _latest_logic_version(conn, source: str, external_id: str):
    """
    scoring_logic_version of a job's current (is_latest=1) score, or None
    if the job is not in the DB or has no score yet.
    """
    row = conn.execute(
        "SELECT s.scoring_logic_version "
        "FROM jobs j JOIN scores s ON s.job_id = j.id "
        "WHERE j.source = ? AND j.external_id = ? AND s.is_latest = 1",
        (source, external_id),
    ).fetchone()
    return row[0] if row else None


def _job_in_db(conn, source: str, external_id: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM jobs WHERE source = ? AND external_id = ?",
        (source, external_id),
    ).fetchone() is not None


def dedup(jobs: list[CanonicalJob], conn,
          current_logic_version: str) -> DedupResult:
    """
    Classify a batch of canonical jobs (Stage 3).

    `conn` is the v4 database connection — read-only use here. The dedup key
    is the CanonicalJob.key tuple (source, external_id) and nothing else.
    """
    result = DedupResult()
    seen_this_run: set[tuple[str, str]] = set()

    for job in jobs:
        key = job.key

        # 1. within-run exact duplicate
        if key in seen_this_run:
            result.terminal.append(DedupedJob(
                job, DedupDecision.DROPPED_DUPLICATE,
                "duplicate of an earlier job in this run"))
            continue
        seen_this_run.add(key)

        # 2. against the DB
        if not _job_in_db(conn, *key):
            result.proceed.append(DedupedJob(
                job, DedupDecision.NEW, "not seen before"))
            continue

        latest = _latest_logic_version(conn, *key)
        if latest == current_logic_version:
            result.terminal.append(DedupedJob(
                job, DedupDecision.SKIP_ALREADY_SCORED,
                f"already scored under current logic {current_logic_version}"))
        else:
            result.proceed.append(DedupedJob(
                job, DedupDecision.NEEDS_RESCORE,
                f"scored under {latest or 'no score'}, "
                f"current is {current_logic_version}"))

    for d in result.all:
        result.counts[d.decision.value] = result.counts.get(
            d.decision.value, 0) + 1
    return result
