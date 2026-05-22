"""
core/scrape.py — Stage 1 (listings) and Stage 5b (descriptions).

Stage 1: run every query from queries.yaml through jobspy, listings only
(linkedin_fetch_description=False — the spike measured 0.48s/job this way).
Every raw job is yielded; the orchestrator ledgers each as scraped/passed.

Stage 5b: for the jobs that survive dedup + prefilter, fetch the full
description via a direct request to LinkedIn's guest job-posting endpoint
(spike: 0.36s/job, 10/10 success — faster and more reliable than jobspy's
own description fetch).

Network dependencies (jobspy, the description fetcher, sleep) are injected
so the unit test runs fully offline. A query that errors or returns nothing
is recorded in QueryReport and never aborts the run (Law: fail loud, but a
single bad query is an expected event, not a crash).

Reference: Job-Hunt-Engine-v4-Architecture.md §6 Stage 1 / 5b, §7.
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from core.models import RawJob

LINKEDIN_GUEST_ENDPOINT = (
    "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/{job_id}"
)
_DEFAULT_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
               "AppleWebKit/537.36 (KHTML, like Gecko) "
               "Chrome/124.0 Safari/537.36")
DESCRIPTION_MAX_CHARS = 8000          # Bug 4 fix — full JD, not 2500


@dataclass
class QueryReport:
    """Outcome of one query — recorded in run stats, never fatal."""
    group: str
    term: str
    location: str
    rows: int = 0
    ok: bool = True
    error: Optional[str] = None


@dataclass
class ScrapeResult:
    raw_jobs: list[RawJob] = field(default_factory=list)
    query_reports: list[QueryReport] = field(default_factory=list)

    @property
    def total_rows(self) -> int:
        return len(self.raw_jobs)

    @property
    def failed_queries(self) -> int:
        return sum(1 for q in self.query_reports if not q.ok)


# ════════════════════════════════════════════════════════════════
# Stage 1 — listings
# ════════════════════════════════════════════════════════════════
def _row_to_rawjob(row: dict) -> RawJob:
    """Map one jobspy result row (dict) to a RawJob. No descriptions here."""
    ext = row.get("id") or row.get("job_id") or None
    return RawJob(
        source="linkedin",
        title=str(row.get("title") or "").strip(),
        company=str(row.get("company") or "").strip(),
        url=row.get("job_url") or row.get("url"),
        external_id=str(ext) if ext is not None else None,
        location=row.get("location"),
        posted_date=str(row.get("date_posted")) if row.get("date_posted") else None,
        description=None,
        raw=row,
    )


def scrape_listings(queries: Iterable[dict], sources_cfg: dict, *,
                    scrape_jobs_fn: Callable,
                    sleep_fn: Callable[[float], None] = time.sleep) -> ScrapeResult:
    """
    Stage 1. Run each query through jobspy (listings only) and collect
    RawJobs. `scrape_jobs_fn` is jobspy.scrape_jobs in production, a mock
    in tests. Each call returns something iterable as dict-like rows.
    """
    li = sources_cfg["linkedin"]
    result = ScrapeResult()

    for q in queries:
        report = QueryReport(group=q["group"], term=q["term"],
                             location=q["location"])
        try:
            df = scrape_jobs_fn(
                site_name=["linkedin"],
                search_term=q["term"],
                location=q["location"],
                results_wanted=li["results_wanted"],
                hours_old=li["hours_old"],
                is_remote=bool(q.get("remote", False)),
                linkedin_fetch_description=False,
            )
            rows = _iter_rows(df)
            for row in rows:
                result.raw_jobs.append(_row_to_rawjob(row))
                report.rows += 1
        except Exception as e:                       # one query failing
            report.ok = False                        # is logged, not fatal
            report.error = f"{type(e).__name__}: {e}"
        result.query_reports.append(report)
        sleep_fn(random.uniform(2.0, 4.0))           # polite, randomized

    return result


def _iter_rows(df) -> list[dict]:
    """
    Normalize jobspy's return into a list of dict rows. jobspy returns a
    pandas DataFrame in production; tests pass a plain list of dicts.
    """
    if df is None:
        return []
    if hasattr(df, "to_dict"):                       # pandas DataFrame
        return df.to_dict("records")
    return list(df)                                  # already a list of dicts


# ════════════════════════════════════════════════════════════════
# Stage 5b — descriptions for survivors
# ════════════════════════════════════════════════════════════════
def _job_id_from_url(url: Optional[str]) -> Optional[str]:
    if not url:
        return None
    m = re.search(r"/jobs/view/(\d+)", url) or re.search(r"(\d{8,})", url)
    return m.group(1) if m else None


def fetch_description(url: Optional[str], *, get_fn: Callable,
                      parse_fn: Callable[[str], str]) -> Optional[str]:
    """
    Fetch one job description via the LinkedIn guest endpoint.
    Returns the description text (capped at DESCRIPTION_MAX_CHARS), or None
    if the URL has no job id, the request fails, or the body is empty.
    `get_fn` is requests.get in production; `parse_fn` extracts text from
    HTML. Both injected so the test stays offline.
    """
    job_id = _job_id_from_url(url)
    if not job_id:
        return None
    try:
        resp = get_fn(
            LINKEDIN_GUEST_ENDPOINT.format(job_id=job_id),
            headers={"User-Agent": _DEFAULT_UA}, timeout=15,
        )
    except Exception:
        return None
    if getattr(resp, "status_code", None) != 200 or not (resp.text or "").strip():
        return None
    text = parse_fn(resp.text)
    return (text or "")[:DESCRIPTION_MAX_CHARS] or None


def fetch_descriptions(jobs: Iterable, *, get_fn: Callable,
                       parse_fn: Callable[[str], str],
                       sleep_fn: Callable[[float], None] = time.sleep) -> dict:
    """
    Stage 5b. Fetch descriptions for the survivor jobs. Returns
    {(source, external_id): description_or_None}. A failed fetch maps to
    None — the job still proceeds to scoring (confidence capped low),
    it is never dropped.
    """
    out: dict[tuple[str, str], Optional[str]] = {}
    for job in jobs:
        key = (job.source, job.external_id)
        out[key] = fetch_description(job.url, get_fn=get_fn, parse_fn=parse_fn)
        sleep_fn(random.uniform(1.0, 2.5))
    return out
