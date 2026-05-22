"""
tests/test_scrape.py — Stage 1 + Stage 5b, fully offline.

BUILD-PLAN 8a acceptance: mock jobspy, assert N queries -> N×rows, a failing
query is logged not fatal. Plus: description fetch caps length, a bad fetch
returns None (job not dropped).

Run:  python tests/test_scrape.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.scrape import (DESCRIPTION_MAX_CHARS, fetch_description,
                         fetch_descriptions, scrape_listings)
from core.models import RawJob

SOURCES = {"linkedin": {"results_wanted": 50, "hours_old": 168}}
NOSLEEP = lambda *_: None


def _fake_row(i):
    return {"id": f"ln-{i}", "title": f"Operations Manager {i}",
            "company": f"Co{i}", "job_url": f"https://linkedin.com/jobs/view/{i}",
            "location": "Barcelona, Spain", "date_posted": "2026-05-20"}


def test_n_queries_yield_n_times_rows():
    """3 queries x 5 rows each -> 15 RawJobs, 3 query reports all ok."""
    queries = [{"group": "g", "term": f"t{i}", "location": "Madrid, Spain"}
               for i in range(3)]

    def fake_jobspy(**kwargs):
        return [_fake_row(i) for i in range(5)]

    res = scrape_listings(queries, SOURCES,
                          scrape_jobs_fn=fake_jobspy, sleep_fn=NOSLEEP)
    print(f"  {len(queries)} queries -> {res.total_rows} rows, "
          f"{len(res.query_reports)} reports, {res.failed_queries} failed")
    assert res.total_rows == 15, "3 queries x 5 rows must give 15 raw jobs"
    assert len(res.query_reports) == 3
    assert res.failed_queries == 0
    assert all(isinstance(j, RawJob) for j in res.raw_jobs)
    assert res.raw_jobs[0].source == "linkedin"
    assert res.raw_jobs[0].description is None      # no descriptions in Stage 1


def test_failing_query_is_logged_not_fatal():
    """A query that raises is recorded as failed; the run continues."""
    queries = [{"group": "g", "term": "ok1", "location": "Madrid, Spain"},
               {"group": "g", "term": "boom", "location": "Berlin, Germany"},
               {"group": "g", "term": "ok2", "location": "Lisbon, Portugal"}]

    def flaky_jobspy(**kwargs):
        if kwargs["search_term"] == "boom":
            raise RuntimeError("jobspy exploded")
        return [_fake_row(1), _fake_row(2)]

    res = scrape_listings(queries, SOURCES,
                          scrape_jobs_fn=flaky_jobspy, sleep_fn=NOSLEEP)
    failed = [q for q in res.query_reports if not q.ok]
    print(f"  3 queries, 1 explodes -> rows={res.total_rows}, "
          f"failed={res.failed_queries}, error={failed[0].error!r}")
    assert res.total_rows == 4, "the 2 good queries still yield 4 rows"
    assert res.failed_queries == 1
    assert "jobspy exploded" in failed[0].error
    assert failed[0].term == "boom"


def test_empty_query_is_not_an_error():
    """A query returning zero rows is ok=True with rows=0."""
    queries = [{"group": "g", "term": "nothing", "location": "Vienna, Austria"}]
    res = scrape_listings(queries, SOURCES,
                          scrape_jobs_fn=lambda **k: [], sleep_fn=NOSLEEP)
    print(f"  empty query -> rows={res.total_rows}, "
          f"ok={res.query_reports[0].ok}")
    assert res.total_rows == 0
    assert res.query_reports[0].ok is True


class _Resp:
    def __init__(self, status, text):
        self.status_code, self.text = status, text


def test_description_fetch_caps_length():
    """A very long description is truncated to DESCRIPTION_MAX_CHARS."""
    long_html = "<html>" + ("x" * 20000) + "</html>"
    desc = fetch_description(
        "https://linkedin.com/jobs/view/4412687258",
        get_fn=lambda *a, **k: _Resp(200, long_html),
        parse_fn=lambda html: html)
    print(f"  long description -> {len(desc)} chars "
          f"(cap {DESCRIPTION_MAX_CHARS})")
    assert len(desc) == DESCRIPTION_MAX_CHARS


def test_description_fetch_failure_returns_none():
    """A non-200 / blocked fetch returns None — the job is NOT dropped."""
    blocked = fetch_description(
        "https://linkedin.com/jobs/view/4412687258",
        get_fn=lambda *a, **k: _Resp(999, ""),
        parse_fn=lambda html: html)
    no_id = fetch_description("https://example.com/no-job-id-here",
                              get_fn=lambda *a, **k: _Resp(200, "x"),
                              parse_fn=lambda html: html)
    print(f"  blocked fetch -> {blocked!r}, no-id url -> {no_id!r}")
    assert blocked is None
    assert no_id is None


def test_fetch_descriptions_maps_by_key():
    """Stage 5b returns {(source, external_id): description|None}."""
    jobs = [RawJob(source="linkedin", title="t", company="c",
                   external_id="111",
                   url="https://linkedin.com/jobs/view/111"),
            RawJob(source="linkedin", title="t", company="c",
                   external_id="222", url="https://example.com/bad")]
    out = fetch_descriptions(
        jobs,
        get_fn=lambda *a, **k: _Resp(200, "<p>real description text</p>"),
        parse_fn=lambda html: "real description text",
        sleep_fn=NOSLEEP)
    print(f"  fetch_descriptions -> {out}")
    assert out[("linkedin", "111")] == "real description text"
    assert out[("linkedin", "222")] is None         # bad url -> None, not dropped


def _main():
    tests = [test_n_queries_yield_n_times_rows,
             test_failing_query_is_logged_not_fatal,
             test_empty_query_is_not_an_error,
             test_description_fetch_caps_length,
             test_description_fetch_failure_returns_none,
             test_fetch_descriptions_maps_by_key]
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
