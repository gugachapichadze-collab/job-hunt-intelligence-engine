"""
tests/test_hkl_fixes.py — Step 13.5 H/K/L regression test.

H — an aborted run still emits a partial digest of jobs scored before the
    abort, and still writes vault files (results are not discarded).
K — a run scraping fewer than _SCRAPE_FLOOR jobs prints a LOW SCRAPE warning.
L — the circuit breaker also trips on an error RATE over a sliding window,
    not only on a consecutive streak.

Offline, deterministic, zero API cost. Run: python tests/test_hkl_fixes.py
"""
from __future__ import annotations

import io
import re
import sqlite3
import sys
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from config.loader import load_config
import pipeline

PASS = []
def check(label, cond):
    cond = bool(cond)
    PASS.append(cond)
    print(("PASS  " if cond else "FAIL  ") + label)


def _conn():
    c = sqlite3.connect(":memory:")
    c.executescript((ROOT / "db" / "schema.sql").read_text())
    return c


def _rows(n, start=1):
    return [{"id": f"hkl{i:04d}", "title": f"Operations Manager {i}",
             "company": "Acme",
             "job_url": f"https://www.linkedin.com/jobs/view/hkl{i:04d}",
             "location": "Barcelona, Spain", "date_posted": "2026-05-21"}
            for i in range(start, start + n)]


class _R:
    status_code = 200
    text = "<p>A full operations role description with enough body text.</p>"

def _get(u, **kw):
    return _R()


def _good_model(msg):
    return {"language_requirement": "english_only_or_unspecified",
            "all_required_languages": ["english"],
            "location_constraint": "barcelona_or_remote_spain",
            "onsite_days_per_week": 0, "office_city": None,
            "employment_type": "employee_full_time",
            "primary_archetype": "operations_generalist",
            "seniority_actual": "manager_team_2_to_5",
            "team_management_required": False,
            "p_and_l_responsibility_required": False,
            "stem_degree_explicitly_required": False,
            "min_years_experience_required": None,
            "specific_certifications_required": [],
            "specific_tools_deep_mastery_required": [],
            "asymmetric_advantage_signals": ["ai_automation_builder"],
            "applicant_count_visible": None,
            "salary_min_eur_annual": 60000, "salary_max_eur_annual": 80000,
            "fit_score": 88, "realistic_score": 80, "strategic_score": 86,
            "confidence": 0.9, "reasoning_pro": ["strong"],
            "reasoning_con": [], "matched_strengths": ["ops"],
            "flagged_gaps": [], "inferred_industry": "saas",
            "inferred_company_size": "scaleup_50_to_500"}


def test_K_scrape_floor_warning():
    """K: a tiny scrape prints the LOW SCRAPE warning."""
    print("\n=== K: scrape-floor warning ===")
    config = load_config()
    conn = _conn()
    rows = _rows(5)                       # 5 << _SCRAPE_FLOOR (150)
    buf = io.StringIO()
    with redirect_stdout(buf):
        pipeline.run_pipeline(
            conn, config, scrape_jobs_fn=lambda **kw: list(rows),
            get_fn=_get, parse_fn=pipeline.html_to_text,
            call_model=_good_model, send_fn=None, vault_writer=None,
            day_dir=None, sleep_fn=lambda *a: None, max_queries=1)
    out = buf.getvalue()
    check("LOW SCRAPE warning printed for a 5-job run", "LOW SCRAPE" in out)
    conn.close()

    # and the inverse: a normal-size run does NOT warn
    conn = _conn()
    rows = _rows(160)
    buf = io.StringIO()
    with redirect_stdout(buf):
        pipeline.run_pipeline(
            conn, config, scrape_jobs_fn=lambda **kw: list(rows),
            get_fn=_get, parse_fn=pipeline.html_to_text,
            call_model=_good_model, send_fn=None, vault_writer=None,
            day_dir=None, sleep_fn=lambda *a: None, max_queries=1)
    check("no LOW SCRAPE warning for a 160-job run",
          "LOW SCRAPE" not in buf.getvalue())
    conn.close()


def test_L_rate_based_breaker():
    """L: ~half the jobs fault (never 12-in-a-row) still trips on rate."""
    print("\n=== L: rate-based circuit breaker ===")
    config = load_config()
    conn = _conn()
    rows = _rows(200)

    # ~half the JOBS fault deterministically (keyed on the job number in
    # the prompt, so score_job's single retry cannot mask it — the same
    # job faults on every attempt). consecutive never reaches 12, but the
    # error RATE sits near 50% — the rate breaker must abort.
    def flaky_model(msg):
        m = re.search(r"Operations Manager (\d+)", msg)
        n = int(m.group(1)) if m else 1
        if n % 2 == 0:
            return {"garbage": "no axis scores"}   # always faults this job
        return _good_model(msg)

    result = pipeline.run_pipeline(
        conn, config, scrape_jobs_fn=lambda **kw: list(rows),
        get_fn=_get, parse_fn=pipeline.html_to_text,
        call_model=flaky_model, send_fn=None, vault_writer=None,
        day_dir=None, sleep_fn=lambda *a: None, max_queries=1)

    check("alternating-failure run aborts (rate breaker)",
          result.get("aborted") is True)
    check("aborted before processing all 200 jobs",
          result["counts"]["scored"] + result["counts"]["score_errors"] < 200)
    row = pipeline._run_row(conn, result["run_id"])
    check("run status == aborted", row.get("status") == "aborted")
    check("abort reason mentions error rate",
          "rate" in (row.get("error_detail") or "").lower())
    conn.close()


def test_H_partial_digest_on_abort():
    """H: an aborted run emits a partial digest naming the APPLYs found."""
    print("\n=== H: partial digest on abort ===")
    config = load_config()
    conn = _conn()
    rows = _rows(200)

    # first ~20 jobs score as strong APPLY, then the API wall hits and
    # every subsequent job double-faults -> consecutive breaker aborts.
    state = {"i": 0}
    def good_then_wall(msg):
        state["i"] += 1
        if state["i"] <= 20:
            return _good_model(msg)
        return {"garbage": "no axis scores"}

    captured = {}
    def send_fn(text):
        captured["digest"] = text

    result = pipeline.run_pipeline(
        conn, config, scrape_jobs_fn=lambda **kw: list(rows),
        get_fn=_get, parse_fn=pipeline.html_to_text,
        call_model=good_then_wall, send_fn=send_fn, vault_writer=None,
        day_dir=None, sleep_fn=lambda *a: None, max_queries=1)

    check("run aborted", result.get("aborted") is True)
    check("~20 jobs scored before the abort",
          15 <= result["counts"]["scored"] <= 25)
    digest = captured.get("digest", "")
    check("a digest was emitted on abort", bool(digest))
    check("digest carries the ABORTED banner", "ABORTED" in digest)
    check("digest still lists APPLY jobs found before abort",
          "APPLY" in digest and "Operations Manager" in digest)
    check("result exposes apply_records on abort",
          len(result.get("apply_records", [])) > 0)
    conn.close()


def main():
    test_K_scrape_floor_warning()
    test_L_rate_based_breaker()
    test_H_partial_digest_on_abort()
    print()
    print(f"{sum(PASS)}/{len(PASS)} checks passed")
    if all(PASS):
        print("ALL H/K/L CHECKS PASSED")
        return 0
    print("SOME CHECKS FAILED")
    return 1


if __name__ == "__main__":
    sys.exit(main())
