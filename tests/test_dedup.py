"""
tests/test_dedup.py — Stage 3.

BUILD-PLAN 8c acceptance: same external_id twice -> one dropped; a job
scored under an old logic version -> needs_rescore; under the current
version -> skipped. Plus the load-bearing one: same company+title but
different external_id are TWO jobs (Bug 16 — company+title is NOT a key).

Run:  python tests/test_dedup.py
"""

import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.dedup import DedupDecision, dedup
from core.models import CanonicalJob

SCHEMA = Path(__file__).resolve().parent.parent / "db" / "schema.sql"
CURRENT = "v4.0.0"


def _fresh_db():
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    return conn


def _job(ext, title="Operations Manager", company="Acme"):
    return CanonicalJob(source="linkedin", external_id=ext,
                        title=title, company=company)


def _seed_scored_job(conn, ext, logic_version):
    """Insert a job + a current score under the given logic version."""
    run = conn.execute(
        "INSERT INTO runs (started_at, status, scoring_logic_version, "
        " build_version) VALUES (?,?,?,?)",
        ("2026-05-01 00:00:00", "complete", logic_version, "seed")).lastrowid
    job_id = conn.execute(
        "INSERT INTO jobs (source, external_id, title, company, "
        " first_seen_at) VALUES ('linkedin', ?, 'X', 'Y', ?)",
        (ext, "2026-05-01 00:00:00")).lastrowid
    conn.execute(
        "INSERT INTO scores (job_id, run_id, scoring_logic_version, "
        " scored_at, verdict, is_latest) VALUES (?,?,?,?,?,1)",
        (job_id, run, logic_version, "2026-05-01 00:00:00", "MAYBE"))
    conn.commit()


def test_within_run_duplicate_dropped_once():
    """Same (source, external_id) twice in a batch -> one dropped_duplicate."""
    conn = _fresh_db()
    res = dedup([_job("dup"), _job("dup")], conn, CURRENT)
    print(f"  counts: {res.counts}")
    assert res.counts.get("new") == 1
    assert res.counts.get("dropped_duplicate") == 1
    assert len(res.proceed) == 1


def test_old_version_triggers_rescore():
    """A job last scored under an older logic version -> needs_rescore."""
    conn = _fresh_db()
    _seed_scored_job(conn, "job-old", "v3.9.0")
    res = dedup([_job("job-old")], conn, CURRENT)
    d = res.all[0]
    print(f"  {d.decision.value} :: {d.reason}")
    assert d.decision == DedupDecision.NEEDS_RESCORE
    assert d.decision.proceeds() is True


def test_current_version_is_skipped():
    """A job already scored under the current logic version -> skip."""
    conn = _fresh_db()
    _seed_scored_job(conn, "job-cur", CURRENT)
    res = dedup([_job("job-cur")], conn, CURRENT)
    d = res.all[0]
    print(f"  {d.decision.value} :: {d.reason}")
    assert d.decision == DedupDecision.SKIP_ALREADY_SCORED
    assert d.decision.proceeds() is False


def test_new_job_proceeds():
    """A job not in the DB at all -> new, proceeds."""
    conn = _fresh_db()
    res = dedup([_job("brand-new")], conn, CURRENT)
    d = res.all[0]
    print(f"  {d.decision.value} :: {d.reason}")
    assert d.decision == DedupDecision.NEW
    assert d.decision.proceeds() is True


def test_same_company_title_different_id_are_two_jobs():
    """
    THE BUG 16 GUARD.
    Identical company AND title, different external_id -> TWO distinct jobs.
    company+title must never be treated as a dedup key.
    """
    conn = _fresh_db()
    a = _job("id-A", title="Operations Manager", company="Acme")
    b = _job("id-B", title="Operations Manager", company="Acme")
    res = dedup([a, b], conn, CURRENT)
    print(f"  identical company+title, diff id -> counts={res.counts}")
    assert res.counts.get("new") == 2, \
        "company+title collision must NOT dedup — Bug 16 regression"
    assert res.counts.get("dropped_duplicate", 0) == 0
    assert len(res.proceed) == 2


def _main():
    tests = [test_within_run_duplicate_dropped_once,
             test_old_version_triggers_rescore,
             test_current_version_is_skipped,
             test_new_job_proceeds,
             test_same_company_title_different_id_are_two_jobs]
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
