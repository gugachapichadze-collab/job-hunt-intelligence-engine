"""
cli.py — Job Hunt Engine v4 operator CLI (BUILD-PLAN Step 11).

Four commands over the v4 database (job_hunt_v4/jobs.db):

  applied <job_id>             mark a job applied — opens the feedback loop
  status  <job_id> <state>     set a job's application status
  funnel  [--last N]           the last N runs' funnel counts (default 10)
  calibration                  engine verdict vs real application outcome

The `applications` table is written ONLY by this CLI — never by the scoring
pipeline. That separation (Architecture §4, §9) is what makes a re-score
structurally unable to wipe an application status. funnel and calibration
read `runs` / `scores` strictly read-only.

Reference: Job-Hunt-Engine-v4-Architecture.md §9; BUILD-PLAN Step 11.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from core.persist import set_application_status

DB_PATH = ROOT / "jobs.db"

# The application lifecycle states — mirrors schema.sql applications.status.
APPLICATION_STATES = [
    "not_applied", "applied", "screening", "interview",
    "offer", "rejected", "withdrawn",
]


# ── helpers ──────────────────────────────────────────────────────
def _job_row(conn, job_id: int):
    """(id, title, company) for a job, or None if no such job."""
    return conn.execute(
        "SELECT id, title, company FROM jobs WHERE id = ?", (job_id,)
    ).fetchone()


# ── commands ─────────────────────────────────────────────────────
def cmd_applied(conn, job_id: int) -> int:
    """Mark a job applied."""
    job = _job_row(conn, job_id)
    if job is None:
        print(f"error: no job with id {job_id} in the v4 database.")
        return 1
    set_application_status(conn, job_id, "applied")
    print(f"job #{job_id} '{job[1]} @ {job[2]}' \u2014 status set to APPLIED.")
    return 0


def cmd_status(conn, job_id: int, state: str) -> int:
    """Set a job's application status to any valid lifecycle state."""
    if state not in APPLICATION_STATES:
        print(f"error: invalid state '{state}'. "
              f"Valid: {', '.join(APPLICATION_STATES)}.")
        return 1
    job = _job_row(conn, job_id)
    if job is None:
        print(f"error: no job with id {job_id} in the v4 database.")
        return 1
    set_application_status(conn, job_id, state)
    print(f"job #{job_id} '{job[1]} @ {job[2]}' \u2014 status set to "
          f"{state.upper()}.")
    return 0


def cmd_funnel(conn, last: int) -> int:
    """Print the last N runs' funnel counts."""
    from core.report import build_funnel_line

    cur = conn.execute(
        "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (last,))
    cols = [d[0] for d in cur.description]
    rows = cur.fetchall()
    if not rows:
        print("no runs recorded yet.")
        return 0

    print(f"last {len(rows)} run(s):")
    for row in rows:
        run = dict(zip(cols, row))
        cons = run.get("conservation_ok")
        cons_str = ("OK" if cons else "FAIL") if cons is not None else "?"
        runtime = run.get("runtime_sec")
        rt = f"{runtime:.0f}s" if runtime else "-"
        started = (run.get("started_at") or "")[:16]
        print(f"  #{run['id']:<4} {started}  [{str(run.get('status')):<8}] "
              f"cons={cons_str:<4} {rt:>8}")
        print(f"       {build_funnel_line(run, {})}")
        errors = run.get("score_errors") or 0
        if errors:
            print(f"       {errors} score error(s)")
    return 0


def cmd_calibration(conn) -> int:
    """Engine verdict vs real application outcome — the feedback loop."""
    rows = conn.execute(
        "SELECT s.verdict, a.status, COUNT(*) "
        "FROM scores s "
        "LEFT JOIN applications a ON a.job_id = s.job_id "
        "WHERE s.is_latest = 1 "
        "GROUP BY s.verdict, a.status"
    ).fetchall()
    if not rows:
        print("no scored jobs in the database yet.")
        return 0

    # verdict -> {application_status -> count}
    by_verdict: dict = {}
    tracked = 0
    for verdict, status, count in rows:
        v = verdict or "(none)"
        key = status or "not_tracked"
        by_verdict.setdefault(v, {})
        by_verdict[v][key] = by_verdict[v].get(key, 0) + count
        if status is not None:
            tracked += count

    print("engine verdict  \u2192  application outcome")
    print("\u2500" * 44)
    ordered = [v for v in ("APPLY", "MAYBE", "REJECT") if v in by_verdict]
    ordered += [v for v in by_verdict if v not in ("APPLY", "MAYBE", "REJECT")]
    for verdict in ordered:
        buckets = by_verdict[verdict]
        total = sum(buckets.values())
        print(f"{verdict:<8} ({total} scored)")
        for state in APPLICATION_STATES + ["not_tracked"]:
            n = buckets.get(state, 0)
            if n:
                print(f"   {state:<14} {n}")

    if tracked == 0:
        print()
        print("No application outcomes recorded yet \u2014 the feedback loop "
              "is empty.")
        print("Use  cli.py applied <job_id>  and  cli.py status <job_id> "
              "<state>  to populate it.")
    return 0


# ── entry point ──────────────────────────────────────────────────
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="cli.py", description="Job Hunt Engine v4 — operator CLI.")
    sub = p.add_subparsers(dest="command", required=True)

    a = sub.add_parser("applied", help="mark a job applied")
    a.add_argument("job_id", type=int)

    s = sub.add_parser("status", help="set a job's application status")
    s.add_argument("job_id", type=int)
    s.add_argument("state", choices=APPLICATION_STATES)

    f = sub.add_parser("funnel", help="last N runs' funnel counts")
    f.add_argument("--last", type=int, default=10)

    sub.add_parser("calibration", help="verdict vs application outcome")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    if not DB_PATH.is_file():
        print(f"error: v4 database not found at {DB_PATH}")
        return 2

    conn = sqlite3.connect(DB_PATH)
    try:
        if args.command == "applied":
            return cmd_applied(conn, args.job_id)
        if args.command == "status":
            return cmd_status(conn, args.job_id, args.state)
        if args.command == "funnel":
            return cmd_funnel(conn, args.last)
        if args.command == "calibration":
            return cmd_calibration(conn)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
