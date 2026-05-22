"""
tests/test_cli.py — Step 11 acceptance test for cli.py.

Exercises the four operator commands against an in-memory v4 database:
applied / status / funnel / calibration. Also re-verifies the Bug-9
separation at the CLI level — setting an application status, then
appending a new score, must leave the application status untouched.

Run:  python tests/test_cli.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cli
from core.persist import append_score
from core.models import ScoreResult


def _seed(conn):
    """A run, two jobs, two latest scores — minimal realistic fixture."""
    conn.executescript((ROOT / "db" / "schema.sql").read_text())
    conn.execute(
        "INSERT INTO runs (id, started_at, status, trigger, "
        " scoring_logic_version, build_version, raw_scraped, "
        " after_source_dedup, new_jobs, scored, verdict_apply, "
        " verdict_maybe, verdict_reject, gated, score_errors, "
        " conservation_ok, runtime_sec) "
        "VALUES (1,'2026-05-21 07:30:00','complete','scheduled','v4.0.0',"
        " '4.0.0',30,30,18,30,1,1,10,18,0,1,372.4)")
    for jid, title, verdict in ((1, "Operations Manager", "APPLY"),
                                (2, "Process Excellence Lead", "MAYBE")):
        conn.execute(
            "INSERT INTO jobs (id, source, external_id, url, title, company, "
            " location, workplace_type, first_seen_run_id, first_seen_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (jid, "linkedin", f"ext{jid}", f"http://x/{jid}", title, "Acme",
             "Barcelona", "hybrid", 1, "2026-05-21 07:30:00"))
        conn.execute(
            "INSERT INTO scores (job_id, run_id, scoring_logic_version, "
            " scored_at, fit_score, realistic_score, strategic_score, "
            " composite, verdict, confidence, gate_status, is_latest) "
            "VALUES (?,1,'v4.0.0','2026-05-21 07:35:00',78,70,80,76,?,0.85,"
            " 'passed',1)",
            (jid, verdict))
    conn.commit()


def _check(label, cond):
    cond = bool(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {label}")
    return cond


def main() -> int:
    conn = sqlite3.connect(":memory:")
    _seed(conn)
    ok = True

    # ── applied ──────────────────────────────────────────────────
    print("\n=== applied ===")
    rc = cli.cmd_applied(conn, 1)
    ok &= _check("applied returns 0", rc == 0)
    row = conn.execute(
        "SELECT status, applied_at FROM applications WHERE job_id = 1"
    ).fetchone()
    ok &= _check("job 1 application status == applied",
                 row is not None and row[0] == "applied")
    ok &= _check("job 1 applied_at is set", row is not None and row[1])

    rc = cli.cmd_applied(conn, 9999)
    ok &= _check("applied on unknown job returns 1", rc == 1)

    # ── status ───────────────────────────────────────────────────
    print("\n=== status ===")
    rc = cli.cmd_status(conn, 1, "interview")
    ok &= _check("status interview returns 0", rc == 0)
    st = conn.execute(
        "SELECT status FROM applications WHERE job_id = 1").fetchone()[0]
    ok &= _check("job 1 status == interview", st == "interview")

    rc = cli.cmd_status(conn, 1, "bogus_state")
    ok &= _check("status with invalid state returns 1", rc == 1)
    rc = cli.cmd_status(conn, 9999, "applied")
    ok &= _check("status on unknown job returns 1", rc == 1)

    # ── Bug-9 separation: a re-score must not touch application status
    print("\n=== re-score safety ===")
    append_score(conn, 1, 1, "v4.0.0",
                 ScoreResult(fit_score=80, realistic_score=72,
                             strategic_score=82, confidence=0.9,
                             composite=78, verdict="APPLY"))
    st_after = conn.execute(
        "SELECT status FROM applications WHERE job_id = 1").fetchone()[0]
    ok &= _check("application status survives a re-score (still interview)",
                 st_after == "interview")

    # ── funnel ───────────────────────────────────────────────────
    print("\n=== funnel ===")
    rc = cli.cmd_funnel(conn, 10)
    ok &= _check("funnel returns 0", rc == 0)

    # ── calibration ──────────────────────────────────────────────
    print("\n=== calibration ===")
    rc = cli.cmd_calibration(conn)
    ok &= _check("calibration returns 0", rc == 0)

    conn.close()
    print()
    print("ALL CLI CHECKS PASSED" if ok else "SOME CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
