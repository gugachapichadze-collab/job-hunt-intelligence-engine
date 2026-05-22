"""
tests/test_pipeline_conservation.py — offline integration test for pipeline.py.

Runs the REAL orchestrator (pipeline.run_pipeline) over the REAL stage
modules with only the three external dependencies mocked (the jobspy
scraper, the HTTP description fetch, the AI model). Asserts the conservation
law: raw_scraped == the count of jobs with a terminal disposition, on a
fresh DB AND on a re-run. Costs no API credits — safe to run in CI.

The mock job set deliberately exercises every terminal class:
  - a within-run duplicate  -> collapsed at entrance (not a ledger event)
  - a prefilter kill        -> dropped_prefilter
  - a STEM-gated role       -> gated
  - a scorer double-fault   -> score_error
  - two clean roles         -> verdict (apply/maybe/reject)
Run 2 on the same DB additionally exercises skipped_already_scored and
needs_rescore.

Run:  python tests/test_pipeline_conservation.py
"""
from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.loader import load_config
from core import ledger
import pipeline


# ── mock external dependencies ──────────────────────────────────
_ROWS = [
    {"id": "40000001", "title": "Operations Manager", "company": "Acme",
     "job_url": "https://www.linkedin.com/jobs/view/40000001",
     "location": "Berlin, Germany", "date_posted": "2026-05-20"},
    {"id": "40000002", "title": "Strategy and Operations Lead", "company": "Bolt",
     "job_url": "https://www.linkedin.com/jobs/view/40000002",
     "location": "Remote", "date_posted": "2026-05-20"},
    {"id": "40000003", "title": "Gated STEM Role", "company": "Cogix",
     "job_url": "https://www.linkedin.com/jobs/view/40000003",
     "location": "Madrid, Spain", "date_posted": "2026-05-20"},
    {"id": "40000004", "title": "Crash Test Role", "company": "Delta",
     "job_url": "https://www.linkedin.com/jobs/view/40000004",
     "location": "Remote", "date_posted": "2026-05-20"},
    {"id": "40000005", "title": "Warehouse Operative", "company": "Echo",
     "job_url": "https://www.linkedin.com/jobs/view/40000005",
     "location": "Lyon, France", "date_posted": "2026-05-20"},
    # within-run duplicate of 40000001 — must be collapsed at entrance
    {"id": "40000001", "title": "Operations Manager", "company": "Acme",
     "job_url": "https://www.linkedin.com/jobs/view/40000001",
     "location": "Berlin, Germany", "date_posted": "2026-05-20"},
]


def mock_scrape_jobs(**kwargs):
    """Stand-in for jobspy.scrape_jobs — ignores the query, returns _ROWS."""
    return list(_ROWS)


class _Resp:
    status_code = 200
    text = "<p>This is a full job description for an operations role.</p>"


def mock_get(url, **kwargs):
    return _Resp()


def _valid_score(**overrides):
    """A complete SCORE_JOB_TOOL input dict (all 24 required fields)."""
    base = {
        "language_requirement": "english_only_or_unspecified",
        "all_required_languages": ["english"],
        "location_constraint": "remote_eu_no_constraint",
        "onsite_days_per_week": 0,
        "office_city": None,
        "employment_type": "employee_full_time",
        "primary_archetype": "operations_generalist",
        "seniority_actual": "manager_team_2_to_5",
        "team_management_required": False,
        "p_and_l_responsibility_required": False,
        "stem_degree_explicitly_required": False,
        "specific_certifications_required": [],
        "specific_tools_deep_mastery_required": [],
        "asymmetric_advantage_signals": [],
        "fit_score": 78,
        "realistic_score": 70,
        "strategic_score": 80,
        "confidence": 0.85,
        "reasoning_pro": ["Strong ops fit"],
        "reasoning_con": ["minor gap"],
        "matched_strengths": ["DMAIC"],
        "flagged_gaps": [],
        "inferred_industry": "saas",
        "inferred_company_size": "scaleup_50_to_500",
    }
    base.update(overrides)
    return base


def mock_call_model(user_message: str) -> dict:
    """Dispatch on the job title embedded in the user message."""
    if "Crash Test Role" in user_message:
        raise RuntimeError("simulated transient API failure")
    if "Gated STEM Role" in user_message:
        return _valid_score(stem_degree_explicitly_required=True)
    return _valid_score()


def _terminal_total(conn, run_id):
    return ledger.funnel_summary(conn, run_id)["_terminal_total"]


def _check(label, cond):
    print(f"{'PASS' if cond else 'FAIL'}  {label}")
    return cond


def main() -> int:
    config = load_config()
    conn = sqlite3.connect(":memory:")
    conn.executescript((ROOT / "db" / "schema.sql").read_text())

    common = dict(scrape_jobs_fn=mock_scrape_jobs, get_fn=mock_get,
                  parse_fn=pipeline.html_to_text, call_model=mock_call_model,
                  send_fn=None, vault_writer=None, day_dir=None,
                  sleep_fn=lambda *a: None, max_queries=1)

    ok = True

    # ── RUN 1 — fresh DB ─────────────────────────────────────────
    print("\n=== RUN 1 (fresh DB) ===")
    r1 = pipeline.run_pipeline(conn, config, **common)
    c1 = r1["counts"]
    cons1_ok, cons1_detail = r1["conservation"]
    term1 = _terminal_total(conn, r1["run_id"])
    print(f"counts: {c1}")
    print(f"within_run_dups={r1['within_run_dups']}  terminal_total={term1}")
    print(f"conservation: {cons1_detail}")
    ok &= _check("run 1 completed, not aborted", not r1["aborted"])
    ok &= _check("run 1 conservation OK", cons1_ok)
    ok &= _check("run 1 raw_scraped == 5 (6 rows, 1 within-run dup)",
                 c1["raw_scraped"] == 5)
    ok &= _check("run 1 within_run_dups == 1", r1["within_run_dups"] == 1)
    ok &= _check("run 1 raw_scraped == terminal_total",
                 c1["raw_scraped"] == term1)
    ok &= _check("run 1 prefiltered == 1 (warehouse)", c1["prefiltered"] == 1)
    ok &= _check("run 1 score_errors == 1 (crash)", c1["score_errors"] == 1)
    ok &= _check("run 1 gated == 1 (STEM)", c1["gated"] == 1)
    ok &= _check("run 1 verdict total == 2 scored-and-gated-through",
                 c1["verdict_apply"] + c1["verdict_maybe"]
                 + c1["verdict_reject"] == 2)
    ok &= _check("run 1 scored == 3 (2 verdicts + 1 gated)", c1["scored"] == 3)
    row1 = pipeline._run_row(conn, r1["run_id"])
    ok &= _check("run 1 run row status == complete",
                 row1["status"] == "complete")
    ok &= _check("run 1 run row conservation_ok == 1",
                 bool(row1["conservation_ok"]))

    # ── RUN 2 — same DB, jobs now scored ─────────────────────────
    print("\n=== RUN 2 (same DB — exercises skip / rescore) ===")
    r2 = pipeline.run_pipeline(conn, config, **common)
    c2 = r2["counts"]
    cons2_ok, cons2_detail = r2["conservation"]
    term2 = _terminal_total(conn, r2["run_id"])
    print(f"counts: {c2}")
    print(f"conservation: {cons2_detail}")
    ok &= _check("run 2 conservation OK", cons2_ok)
    ok &= _check("run 2 raw_scraped == terminal_total",
                 c2["raw_scraped"] == term2)
    ok &= _check("run 2 skipped_already_scored == 3 (2 verdicts + gated)",
                 c2["skipped_already_scored"] == 3)
    ok &= _check("run 2 score_errors == 1 (crash re-scored, fails again)",
                 c2["score_errors"] == 1)
    ok &= _check("run 2 prefiltered == 1 (warehouse, never persisted)",
                 c2["prefiltered"] == 1)

    # ── digest sanity ────────────────────────────────────────────
    print("\n=== digest (run 1) ===")
    print(r1["digest"])
    ok &= _check("digest contains the funnel arrow", "\u2192" in r1["digest"])

    conn.close()
    print()
    print("ALL CONSERVATION CHECKS PASSED" if ok
          else "SOME CHECKS FAILED — see above")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
