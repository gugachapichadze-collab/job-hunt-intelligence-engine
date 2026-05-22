"""
core/persist.py — the persistence layer. The ONLY module that writes
`jobs`, `scores`, `runs`, `applications`.

Design rules it enforces (Architecture §2, §4):
  - Law 4, append never destroy. A re-score INSERTs a new `scores` row and
    flips the prior row's is_latest to 0. Never INSERT OR REPLACE (Bug 9).
  - `jobs` rows are immutable: upsert_job inserts if new, else returns the
    existing id — it never updates a job row (Bug 10).
  - Scores and application-tracking live in separate tables. The score
    functions here NEVER touch `applications`; the application functions
    are never called by scoring code. That separation is what makes a
    re-score unable to wipe application_status.

Reference: Job-Hunt-Engine-v4-Architecture.md §4, §9.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Optional

from core.models import CanonicalJob, ScoreResult


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _json_or_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    return json.dumps(value)


# ════════════════════════════════════════════════════════════════
# runs
# ════════════════════════════════════════════════════════════════
def start_run(conn, scoring_logic_version: str, build_version: str,
              trigger: str = "scheduled") -> int:
    """Open a run row, status='running'. Returns run_id."""
    cur = conn.execute(
        "INSERT INTO runs (started_at, status, trigger, "
        " scoring_logic_version, build_version) VALUES (?,?,?,?,?)",
        (_now(), "running", trigger, scoring_logic_version, build_version),
    )
    conn.commit()
    return cur.lastrowid


def finish_run(conn, run_id: int, status: str, *,
               counts: Optional[dict[str, int]] = None,
               conservation_ok: Optional[bool] = None,
               runtime_sec: Optional[float] = None,
               error_detail: Optional[str] = None) -> None:
    """
    Close a run: set status, funnel counts, conservation result, runtime.
    `counts` keys are runs-table column names (raw_scraped, new_jobs, ...).
    """
    fields: dict[str, Any] = {
        "status": status,
        "finished_at": _now(),
        "conservation_ok": conservation_ok,
        "runtime_sec": runtime_sec,
        "error_detail": error_detail,
    }
    if counts:
        fields.update(counts)
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE runs SET {cols} WHERE id = ?",
                 (*fields.values(), run_id))
    conn.commit()


def update_run_counts(conn, run_id: int, counts: dict[str, int]) -> None:
    """
    Write funnel counts onto an in-progress run row.

    The orchestrator calls this after scoring and BEFORE
    ledger.assert_conservation(), which reads runs.raw_scraped. finish_run()
    is then called to set the terminal status. This is the middle phase of
    the run lifecycle: start_run -> update_run_counts -> finish_run.

    `counts` keys must be runs-table column names (raw_scraped, new_jobs,
    scored, verdict_apply, ...).
    """
    if not counts:
        return
    cols = ", ".join(f"{k} = ?" for k in counts)
    conn.execute(f"UPDATE runs SET {cols} WHERE id = ?",
                 (*counts.values(), run_id))
    conn.commit()


# ════════════════════════════════════════════════════════════════
# jobs — immutable. Insert if new, else return existing id.
# ════════════════════════════════════════════════════════════════
def job_exists(conn, source: str, external_id: str) -> Optional[int]:
    row = conn.execute(
        "SELECT id FROM jobs WHERE source = ? AND external_id = ?",
        (source, external_id),
    ).fetchone()
    return row[0] if row else None


def upsert_job(conn, job: CanonicalJob, run_id: int) -> int:
    """
    Return the job's id. Insert it if new; if it already exists, return the
    existing id WITHOUT modifying the row (jobs are immutable, Bug 10).
    """
    existing = job_exists(conn, job.source, job.external_id)
    if existing is not None:
        return existing
    cur = conn.execute(
        "INSERT INTO jobs (source, external_id, url, title, company, "
        " location, workplace_type, posted_date, description, "
        " first_seen_run_id, first_seen_at, raw_json) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (job.source, job.external_id, job.url, job.title, job.company,
         job.location, job.workplace_type, job.posted_date, job.description,
         run_id, _now(), job.raw_json),
    )
    return cur.lastrowid


# ════════════════════════════════════════════════════════════════
# scores — APPEND ONLY. Never INSERT OR REPLACE (Bug 9).
# ════════════════════════════════════════════════════════════════
def append_score(conn, job_id: int, run_id: int,
                 scoring_logic_version: str, result: ScoreResult) -> int:
    """
    INSERT a new score row for a job and flip every prior score for that
    job to is_latest=0, so exactly one row per job stays is_latest=1.

    This NEVER touches the `applications` table. Re-scoring a job 50 times
    cannot affect its application status — they are different tables.
    """
    conn.execute(
        "UPDATE scores SET is_latest = 0 WHERE job_id = ? AND is_latest = 1",
        (job_id,),
    )
    cur = conn.execute(
        "INSERT INTO scores (job_id, run_id, scoring_logic_version, "
        " scored_at, fit_score, realistic_score, strategic_score, composite, "
        " verdict, confidence, primary_archetype, gate_status, gate_reasons, "
        " structured_fields, reasoning_pro, reasoning_con, is_latest) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
        (job_id, run_id, scoring_logic_version, _now(),
         result.fit_score, result.realistic_score, result.strategic_score,
         result.composite, result.verdict, result.confidence,
         result.primary_archetype, result.gate_status,
         _json_or_none(result.gate_reasons),
         _json_or_none(result.structured_fields),
         _json_or_none(result.reasoning_pro),
         _json_or_none(result.reasoning_con)),
    )
    conn.commit()
    return cur.lastrowid


def get_latest_score(conn, job_id: int) -> Optional[dict[str, Any]]:
    """The current score row for a job (is_latest=1), or None."""
    cur = conn.execute(
        "SELECT * FROM scores WHERE job_id = ? AND is_latest = 1", (job_id,)
    )
    row = cur.fetchone()
    if row is None:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))


# ════════════════════════════════════════════════════════════════
# applications — the feedback loop. SCORING CODE NEVER CALLS THESE.
# ════════════════════════════════════════════════════════════════
def set_application_status(conn, job_id: int, status: str, *,
                           outcome: Optional[str] = None,
                           notes: Optional[str] = None) -> None:
    """
    Create or update a job's application-tracking row. Called only by
    cli.py — never by the scoring pipeline.
    """
    now = _now()
    existing = conn.execute(
        "SELECT job_id FROM applications WHERE job_id = ?", (job_id,)
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO applications (job_id, status, applied_at, "
            " last_update_at, outcome, notes) VALUES (?,?,?,?,?,?)",
            (job_id, status,
             now if status == "applied" else None, now, outcome, notes),
        )
    else:
        conn.execute(
            "UPDATE applications SET status = ?, last_update_at = ?, "
            " outcome = COALESCE(?, outcome), notes = COALESCE(?, notes), "
            " applied_at = COALESCE(applied_at, ?) "
            "WHERE job_id = ?",
            (status, now, outcome, notes,
             now if status == "applied" else None, job_id),
        )
    conn.commit()


def get_application(conn, job_id: int) -> Optional[dict[str, Any]]:
    cur = conn.execute(
        "SELECT * FROM applications WHERE job_id = ?", (job_id,)
    )
    row = cur.fetchone()
    if row is None:
        return None
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))
