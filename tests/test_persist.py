"""
tests/test_persist.py — proof the persistence layer is append-only and
that a re-score cannot destroy application-tracking data (Bug 9).

The Bug 9 regression test is non-negotiable (BUILD-PLAN Step 7): it is the
evidence that the data-destruction class of failure cannot recur.

Run:  python tests/test_persist.py
or:   python -m pytest tests/test_persist.py -v
"""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.models import CanonicalJob, ScoreResult
from core.persist import (append_score, finish_run, get_application,
                          get_latest_score, set_application_status,
                          start_run, upsert_job)

SCHEMA = Path(__file__).resolve().parent.parent / "db" / "schema.sql"


def _fresh_db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    return conn


def _job(ext="job-1"):
    return CanonicalJob(source="linkedin", external_id=ext,
                        title="Operations Manager", company="Acme")


def _score(fit, verdict="MAYBE"):
    return ScoreResult(fit_score=fit, realistic_score=60, strategic_score=70,
                       confidence=0.8, composite=fit, verdict=verdict)


def test_three_scores_one_latest():
    """Append 3 scores for one job -> 3 rows, exactly one is_latest=1."""
    conn = _fresh_db()
    run_id = start_run(conn, "v4.0.0", "test")
    job_id = upsert_job(conn, _job(), run_id)

    append_score(conn, job_id, run_id, "v3.9", _score(50))
    append_score(conn, job_id, run_id, "v4.0.0", _score(70))
    append_score(conn, job_id, run_id, "v4.0.0", _score(85, "APPLY"))

    total = conn.execute(
        "SELECT COUNT(*) FROM scores WHERE job_id = ?", (job_id,)).fetchone()[0]
    latest_rows = conn.execute(
        "SELECT COUNT(*) FROM scores WHERE job_id = ? AND is_latest = 1",
        (job_id,)).fetchone()[0]
    latest = get_latest_score(conn, job_id)
    print(f"  scores total={total}, is_latest=1 count={latest_rows}, "
          f"latest composite={latest['composite']}")
    assert total == 3, "all three scores must be retained (append-only)"
    assert latest_rows == 1, "exactly one score may be is_latest=1"
    assert latest["composite"] == 85, "latest must be the most recent score"
    assert latest["verdict"] == "APPLY"


def test_upsert_job_is_immutable():
    """upsert_job on an existing key returns the id, never a new row."""
    conn = _fresh_db()
    run_id = start_run(conn, "v4.0.0", "test")
    id1 = upsert_job(conn, _job("dup"), run_id)
    id2 = upsert_job(conn, _job("dup"), run_id)
    count = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    print(f"  upsert twice -> id1={id1}, id2={id2}, job rows={count}")
    assert id1 == id2, "same key must return the same id"
    assert count == 1, "upsert must not create a duplicate job row"


def test_bug9_rescore_preserves_application_status():
    """
    THE BUG 9 REGRESSION TEST.
    Set an application status, then re-score the job. The status MUST be
    unchanged — scores and applications are separate tables and append_score
    never touches applications.
    """
    conn = _fresh_db()
    run_id = start_run(conn, "v4.0.0", "test")
    job_id = upsert_job(conn, _job(), run_id)

    append_score(conn, job_id, run_id, "v4.0.0", _score(70))
    set_application_status(conn, job_id, "interview", notes="2nd round booked")

    before = get_application(conn, job_id)
    print(f"  before re-score : status={before['status']}, "
          f"notes={before['notes']!r}")

    # re-score the job several times — the v3.1.x INSERT OR REPLACE bug
    # would have wiped application_status on each of these
    append_score(conn, job_id, run_id, "v4.0.0", _score(85, "APPLY"))
    append_score(conn, job_id, run_id, "v4.1.0", _score(40, "REJECT"))

    after = get_application(conn, job_id)
    print(f"  after  re-score : status={after['status']}, "
          f"notes={after['notes']!r}")

    assert after is not None, "application row vanished — Bug 9 NOT fixed"
    assert after["status"] == "interview", \
        "re-scoring changed application status — Bug 9 NOT fixed"
    assert after["notes"] == "2nd round booked", \
        "re-scoring wiped application notes — Bug 9 NOT fixed"
    # and the scores themselves still updated correctly
    assert get_latest_score(conn, job_id)["verdict"] == "REJECT"


def test_run_lifecycle():
    """start_run -> finish_run writes status, counts, conservation flag."""
    conn = _fresh_db()
    run_id = start_run(conn, "v4.0.0", "test", trigger="manual")
    finish_run(conn, run_id, "complete",
               counts={"raw_scraped": 64, "verdict_apply": 3},
               conservation_ok=True, runtime_sec=1080.5)
    row = dict(zip(
        [d[0] for d in conn.execute("SELECT * FROM runs WHERE id=?",
                                    (run_id,)).description],
        conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()))
    print(f"  run : status={row['status']}, raw_scraped={row['raw_scraped']}, "
          f"conservation_ok={row['conservation_ok']}")
    assert row["status"] == "complete"
    assert row["raw_scraped"] == 64
    assert row["conservation_ok"] == 1


def _main():
    tests = [test_three_scores_one_latest, test_upsert_job_is_immutable,
             test_bug9_rescore_preserves_application_status,
             test_run_lifecycle]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {t.__name__} :: {e}")
    print(f"\n{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    _main()
