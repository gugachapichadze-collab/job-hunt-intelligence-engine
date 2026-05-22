"""
core/ledger.py — the conservation ledger. THE anti-mess mechanism of v4.

Every job, at every stage, has its fate written to pipeline_events as one
row with a reason (Law 2 — no silent failure). At the end of a run the
orchestrator calls assert_conservation(): raw_scraped must equal the count
of jobs with a terminal disposition, or the run is flagged ERROR (Law 1).

The May 18 disaster — 331 jobs vanishing untraced — is impossible here:
a job that is dropped without a ledger row simply makes the conservation
sum fail loud.

Reference: Job-Hunt-Engine-v4-Architecture.md §5.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from core.models import Disposition, Stage

# Dispositions that close a job's account for a run. Mirrors
# Disposition.terminal() — kept as the canonical string set for SQL.
TERMINAL = {d.value for d in Disposition.terminal()}


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def record_event(
    conn,
    run_id: int,
    stage: Stage | str,
    disposition: Disposition | str,
    *,
    job_id: Optional[int] = None,
    source: Optional[str] = None,
    external_id: Optional[str] = None,
    reason: Optional[str] = None,
) -> None:
    """
    Write ONE pipeline_events row. This is the ONLY way a stage records
    what happened to a job. If a stage cannot call this, it is not allowed
    to drop the job (Law 2).

    job_id may be None only before the job is inserted (e.g. a job dropped
    at scrape/dedup before it ever got a jobs row); source+external_id then
    identify it instead.
    """
    stage_val = stage.value if isinstance(stage, Stage) else stage
    disp_val = (disposition.value if isinstance(disposition, Disposition)
                else disposition)
    conn.execute(
        "INSERT INTO pipeline_events "
        "(run_id, job_id, source, external_id, stage, disposition, reason, "
        " created_at) VALUES (?,?,?,?,?,?,?,?)",
        (run_id, job_id, source, external_id, stage_val, disp_val, reason,
         _now()),
    )


def _terminal_disposition_count(conn, run_id: int) -> int:
    """
    Count DISTINCT jobs that reached a terminal disposition this run.

    A job is identified by COALESCE(job_id, source||'\\x1f'||external_id) so
    that jobs dropped before insertion (no job_id) are still counted, and a
    job that legitimately has several events this run is counted once.
    """
    placeholders = ",".join("?" for _ in TERMINAL)
    row = conn.execute(
        f"SELECT COUNT(DISTINCT COALESCE("
        f"  CAST(job_id AS TEXT), source || X'1f' || external_id)) "
        f"FROM pipeline_events "
        f"WHERE run_id = ? AND disposition IN ({placeholders})",
        (run_id, *sorted(TERMINAL)),
    ).fetchone()
    return row[0] or 0


def assert_conservation(conn, run_id: int) -> tuple[bool, str]:
    """
    The Law 1 check. Returns (ok, detail).

    ok is True iff  raw_scraped == count(distinct jobs with terminal fate).
    On failure the detail string names the discrepancy for the Telegram
    alert. The orchestrator flags the run ERROR when ok is False.
    """
    row = conn.execute(
        "SELECT raw_scraped FROM runs WHERE id = ?", (run_id,)
    ).fetchone()
    if row is None:
        return False, f"run {run_id} not found"
    raw_scraped = row[0] or 0

    accounted = _terminal_disposition_count(conn, run_id)
    diff = raw_scraped - accounted

    if diff == 0:
        return True, (f"conservation OK — {raw_scraped} scraped, "
                      f"{accounted} accounted for")
    if diff > 0:
        return False, (f"CONSERVATION FAILURE — run #{run_id} scraped "
                       f"{raw_scraped} jobs, accounted for {accounted}. "
                       f"{diff} jobs unaccounted.")
    return False, (f"CONSERVATION FAILURE — run #{run_id} scraped "
                   f"{raw_scraped} jobs but accounted for {accounted} "
                   f"({-diff} more than scraped — double-counting).")


def funnel_summary(conn, run_id: int) -> dict[str, int]:
    """
    Per-disposition counts for this run — the numbers the digest funnel
    line is built from. Counts events, grouped by disposition.
    """
    rows = conn.execute(
        "SELECT disposition, COUNT(*) FROM pipeline_events "
        "WHERE run_id = ? GROUP BY disposition",
        (run_id,),
    ).fetchall()
    summary = {disp: count for disp, count in rows}
    summary["_terminal_total"] = _terminal_disposition_count(conn, run_id)
    return summary
