"""
tests/test_score_resilience.py — Step 12+ hardening regression test.

Covers the API-failure handling added after the 2026-05-22 529 incident:
  - score.py: _classify_error, transient backoff/retry, the transient wall
    -> APIUnavailableError, per-job fault -> ScoreError, credit -> abort.
  - pipeline.py: a sustained scoring failure aborts the run cleanly
    (status 'aborted', conservation NOT falsely failed) instead of marking
    every remaining job a failure.

Offline, deterministic, zero API cost. Run: python tests/test_score_resilience.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.loader import load_config
from core import ledger
from core.models import CanonicalJob
from core.score import (APIUnavailableError, CreditExhaustedError,
                        TransientAPIError, _RETRY_BACKOFF, _classify_error,
                        score_job)
import pipeline

PASS = []
def check(label, cond):
    cond = bool(cond)
    PASS.append(cond)
    print(("PASS  " if cond else "FAIL  ") + label)


def _job(i=1):
    return CanonicalJob(source="linkedin", external_id=str(i),
                        url=f"http://x/{i}", title="Ops Manager",
                        company="Acme", location="Berlin",
                        description="desc", workplace_type="hybrid")

def _ok_response():
    return {"fit_score": 78, "realistic_score": 70, "strategic_score": 80,
            "confidence": 0.85, "primary_archetype": "operations_generalist",
            "reasoning_pro": ["good"], "reasoning_con": []}


def test_classifier():
    print("\n=== _classify_error ===")
    class S(Exception):
        def __init__(s, m, st): super().__init__(m); s.status_code = st
    check("529 status -> transient", _classify_error(S("err", 529)) == "transient")
    check("503 status -> transient", _classify_error(S("err", 503)) == "transient")
    check("'Overloaded' -> transient", _classify_error(Exception("Overloaded")) == "transient")
    check("'timed out' -> transient", _classify_error(Exception("Request timed out")) == "transient")
    check("'credit balance' -> credit", _classify_error(Exception("credit balance too low")) == "credit")
    check("'billing' -> credit", _classify_error(Exception("a billing error")) == "credit")
    check("malformed -> fault", _classify_error(Exception("bad tool schema")) == "fault")


def test_score_job_paths():
    print("\n=== score_job failure paths ===")
    slept = []
    sleep = lambda s: slept.append(s)

    r = score_job(_job(), lambda m: _ok_response(), sleep_fn=sleep)
    check("clean call -> ScoreResult", type(r).__name__ == "ScoreResult")

    r = score_job(_job(), lambda m: {"junk": 1}, sleep_fn=sleep)
    check("per-job fault -> ScoreError", type(r).__name__ == "ScoreError")
    check("ScoreError has a cause in detail",
          getattr(r, "detail", None) and "ValueError" in r.detail)

    slept.clear()
    n = {"i": 0}
    def transient_recover(m):
        n["i"] += 1
        if n["i"] <= 2:
            raise TransientAPIError("529 overloaded")
        return _ok_response()
    r = score_job(_job(), transient_recover, sleep_fn=sleep)
    check("transient then recover -> ScoreResult", type(r).__name__ == "ScoreResult")
    check("backoff slept twice", len(slept) == 2)

    slept.clear()
    def always_529(m):
        raise TransientAPIError("529 overloaded")
    try:
        score_job(_job(), always_529, sleep_fn=sleep)
        check("transient wall -> APIUnavailableError", False)
    except APIUnavailableError:
        check("transient wall -> APIUnavailableError", True)
    check("wall exhausted the backoff schedule",
          len(slept) == len(_RETRY_BACKOFF))

    def credit(m):
        raise CreditExhaustedError("credit balance too low")
    try:
        score_job(_job(), credit, sleep_fn=sleep)
        check("credit -> CreditExhaustedError", False)
    except CreditExhaustedError:
        check("credit -> CreditExhaustedError", True)


def test_pipeline_aborts_on_fault_wall():
    """A wall of per-job faults must abort the run, not mark all jobs failed."""
    print("\n=== pipeline circuit breaker (fault wall) ===")
    config = load_config()
    conn = sqlite3.connect(":memory:")
    conn.executescript((ROOT / "db" / "schema.sql").read_text())

    rows = [{"id": f"700{i:03d}", "title": f"Operations Manager {i}",
             "company": "Acme", "job_url": f"https://www.linkedin.com/jobs/view/700{i:03d}",
             "location": "Berlin, Germany", "date_posted": "2026-05-21"}
            for i in range(40)]

    def scrape(**kw): return list(rows)
    class R:
        status_code = 200
        text = "<p>desc</p>"
    def get(u, **kw): return R()
    # every model call returns junk -> every job is a per-job fault
    def bad_model(msg): return {"nothing": "useful"}

    result = pipeline.run_pipeline(
        conn, config, scrape_jobs_fn=scrape, get_fn=get,
        parse_fn=pipeline.html_to_text, call_model=bad_model,
        send_fn=None, vault_writer=None, day_dir=None,
        sleep_fn=lambda *a: None, max_queries=1)

    check("run aborted on the fault wall", result.get("aborted") is True)
    row = pipeline._run_row(conn, result["run_id"])
    check("run row status == aborted", row.get("status") == "aborted")
    check("aborted before scoring all 40 jobs",
          (result["counts"]["score_errors"]
           < len([r for r in rows])) )
    check("error cause persisted to ledger",
          conn.execute("SELECT COUNT(*) FROM pipeline_events "
                        "WHERE disposition='score_error' "
                        "AND reason LIKE '%ValueError%'").fetchone()[0] > 0)
    conn.close()


def test_pipeline_clean_run_still_works():
    """The hardening must not break a normal clean run."""
    print("\n=== pipeline clean run (regression) ===")
    config = load_config()
    conn = sqlite3.connect(":memory:")
    conn.executescript((ROOT / "db" / "schema.sql").read_text())

    rows = [{"id": "800001", "title": "Strategy and Operations Lead",
             "company": "Bolt", "job_url": "https://www.linkedin.com/jobs/view/800001",
             "location": "Remote", "date_posted": "2026-05-21"}]
    def scrape(**kw): return list(rows)
    class R:
        status_code = 200
        text = "<p>A full operations role description.</p>"
    def get(u, **kw): return R()
    def good_model(msg):
        return {"language_requirement": "english_only_or_unspecified",
                "all_required_languages": ["english"],
                "location_constraint": "remote_eu_no_constraint",
                "onsite_days_per_week": 0, "office_city": None,
                "employment_type": "employee_full_time",
                "primary_archetype": "operations_generalist",
                "seniority_actual": "manager_team_2_to_5",
                "team_management_required": False,
                "p_and_l_responsibility_required": False,
                "stem_degree_explicitly_required": False,
                "specific_certifications_required": [],
                "specific_tools_deep_mastery_required": [],
                "asymmetric_advantage_signals": [],
                "fit_score": 80, "realistic_score": 72, "strategic_score": 82,
                "confidence": 0.9, "reasoning_pro": ["strong"],
                "reasoning_con": [], "matched_strengths": ["ops"],
                "flagged_gaps": [], "inferred_industry": "saas",
                "inferred_company_size": "scaleup_50_to_500"}

    result = pipeline.run_pipeline(
        conn, config, scrape_jobs_fn=scrape, get_fn=get,
        parse_fn=pipeline.html_to_text, call_model=good_model,
        send_fn=None, vault_writer=None, day_dir=None,
        sleep_fn=lambda *a: None, max_queries=1)

    check("clean run not aborted", result.get("aborted") is False)
    check("clean run conservation OK", result["conservation"][0] is True)
    check("clean run scored the job", result["counts"]["scored"] == 1)
    conn.close()


def main():
    test_classifier()
    test_score_job_paths()
    test_pipeline_aborts_on_fault_wall()
    test_pipeline_clean_run_still_works()
    print()
    print(f"{sum(PASS)}/{len(PASS)} checks passed")
    if all(PASS):
        print("ALL RESILIENCE CHECKS PASSED")
        return 0
    print("SOME CHECKS FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
