"""
tests/test_ledger.py — proof that the conservation mechanism works.

The BUILD-PLAN calls this test non-negotiable: it is the evidence that the
disease which killed v3.1.x (silent job loss) is structurally caught in v4.

Two scenarios:
  1. A balanced run  -> assert_conservation returns ok=True.
  2. A leaking run   -> assert_conservation returns ok=False and names the
     count of unaccounted jobs.

Run:  python -m pytest tests/test_ledger.py -v
or:   python tests/test_ledger.py
"""

import sqlite3
import sys
from pathlib import Path

# make the project root importable when run directly
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.ledger import assert_conservation, funnel_summary, record_event
from core.models import Disposition, Stage

SCHEMA = Path(__file__).resolve().parent.parent / "db" / "schema.sql"


def _fresh_db():
    """An in-memory v4 DB with the canonical schema applied."""
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA.read_text(encoding="utf-8"))
    return conn


def _new_run(conn, raw_scraped):
    cur = conn.execute(
        "INSERT INTO runs (started_at, status, scoring_logic_version, "
        " build_version, raw_scraped) VALUES (?,?,?,?,?)",
        ("2026-05-21 00:00:00", "running", "v4.0.0", "test", raw_scraped),
    )
    return cur.lastrowid


def test_balanced_run_passes():
    """100 scraped, 100 accounted across terminal dispositions -> ok."""
    conn = _fresh_db()
    run_id = _new_run(conn, raw_scraped=100)

    # 30 duplicates, 20 prefiltered, 50 verdicts (12 apply / 31 maybe / 7 reject)
    plan = ([Disposition.DROPPED_DUPLICATE] * 30
            + [Disposition.DROPPED_PREFILTER] * 20
            + [Disposition.APPLY] * 12
            + [Disposition.MAYBE] * 31
            + [Disposition.REJECT] * 7)
    assert len(plan) == 100

    for i, disp in enumerate(plan):
        record_event(conn, run_id, Stage.VERDICT, disp,
                      source="linkedin", external_id=f"job-{i}",
                      reason="test")
    conn.commit()

    ok, detail = assert_conservation(conn, run_id)
    print(f"  balanced run : ok={ok} :: {detail}")
    assert ok is True, detail
    assert "100 scraped" in detail and "100 accounted" in detail


def test_leaking_run_fails():
    """100 scraped, only 90 accounted -> ok=False, names 10 unaccounted."""
    conn = _fresh_db()
    run_id = _new_run(conn, raw_scraped=100)

    # only 90 jobs ever get a terminal event — 10 vanish (the v3.1.x disease)
    for i in range(90):
        record_event(conn, run_id, Stage.VERDICT, Disposition.REJECT,
                      source="linkedin", external_id=f"job-{i}",
                      reason="test")
    conn.commit()

    ok, detail = assert_conservation(conn, run_id)
    print(f"  leaking run  : ok={ok} :: {detail}")
    assert ok is False, "a 10-job leak must fail conservation"
    assert "10 jobs unaccounted" in detail


def test_duplicate_events_counted_once():
    """A job with several events this run is one accounted job, not many."""
    conn = _fresh_db()
    run_id = _new_run(conn, raw_scraped=1)

    # same job touched at three stages — passed, passed, then a verdict
    for stage, disp in ((Stage.SCRAPED, Disposition.PASSED),
                        (Stage.PREFILTER, Disposition.PASSED),
                        (Stage.VERDICT, Disposition.APPLY)):
        record_event(conn, run_id, stage, disp,
                      source="linkedin", external_id="job-x", reason="test")
    conn.commit()

    ok, detail = assert_conservation(conn, run_id)
    print(f"  dedup count  : ok={ok} :: {detail}")
    assert ok is True, detail


def test_funnel_summary_shape():
    """funnel_summary returns per-disposition counts + terminal total."""
    conn = _fresh_db()
    run_id = _new_run(conn, raw_scraped=3)
    for i, disp in enumerate((Disposition.APPLY, Disposition.MAYBE,
                              Disposition.REJECT)):
        record_event(conn, run_id, Stage.VERDICT, disp,
                      source="linkedin", external_id=f"job-{i}")
    conn.commit()

    summary = funnel_summary(conn, run_id)
    print(f"  funnel       : {summary}")
    assert summary["apply"] == 1
    assert summary["maybe"] == 1
    assert summary["reject"] == 1
    assert summary["_terminal_total"] == 3


def _main():
    tests = [test_balanced_run_passes, test_leaking_run_fails,
             test_duplicate_events_counted_once, test_funnel_summary_shape]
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
