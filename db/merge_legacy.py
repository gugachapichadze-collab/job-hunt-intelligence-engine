#!/usr/bin/env python3
"""
db/merge_legacy.py - Job Hunt Engine v4, Step 3.

Merges the two legacy v3.1.x databases into one v4-schema database.

  --local   job_hunt/jobs.db            (the launchd engine's DB)
  --github  _job-hunt-state/jobs.db     (the GitHub Actions engine's DB)
  --out     a v4 DB already created by db/migrate.py (must be empty)

Safety (BUILD-PLAN Step 3): the two legacy DBs are COPIED to a temp dir and
opened READ-ONLY. The originals are never opened for writing.

Logic:
  - Union of jobs by (source, external_id).
  - A job present in both DBs: keep the copy whose score is most recent.
  - Each legacy job's single score -> one v4 `scores` row, is_latest=1,
    scoring_logic_version='legacy', pointing at a synthetic legacy_merge run.
  - legacy `score` -> v4 `composite`; `primary_disqualifier` -> gate_status +
    gate_reasons; legacy-only fields preserved as JSON in structured_fields.
  - `applications` left EMPTY (backfilled manually at Step 14).

Acceptance (BUILD-PLAN Step 3):
  - reconciliation  count(A) + count(B) - overlap == count(out)  prints & balances.
  - 5 known jobs (Personio, Chubb, ...) spot-checked post-merge.

Usage:
  python db/migrate.py --db jobs.db
  python db/merge_legacy.py \\
      --local  ~/Documents/GugaBrain/job_hunt/jobs.db \\
      --github ~/Documents/GugaBrain/GugaBrain/_job-hunt-state/jobs.db \\
      --out    jobs.db
"""

import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

V4_TABLES = {"runs", "jobs", "scores", "applications", "pipeline_events"}

# light query for phase 1 — just enough to resolve which DB wins each key
RESOLVE_SQL = """
SELECT j.id AS j_id, j.source AS source, j.external_id AS external_id,
       s.scored_at AS scored_at
FROM jobs j LEFT JOIN scores s ON s.job_id = j.id
"""

# full row fetched one at a time in phase 2 — keeps memory small
FETCH_ONE_SQL = """
SELECT j.source, j.external_id, j.url, j.title, j.company, j.location,
       j.posted_date, j.description, j.raw_json, j.fetched_at, j.created_at,
       s.score, s.verdict, s.reasoning_pro, s.reasoning_con,
       s.matched_strengths, s.flagged_gaps, s.inferred_industry,
       s.inferred_company_size, s.is_stale, s.primary_disqualifier,
       s.scored_at, s.priority_rank, s.confidence, s.fit_score,
       s.realistic_score, s.strategic_score, s.language_requirement,
       s.primary_archetype, s.application_status, s.response_received,
       s.status_updated_at, s.rubric_version
FROM jobs j LEFT JOIN scores s ON s.job_id = j.id
WHERE j.id = ?
"""


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def open_ro(path):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def check_out_db(path):
    if not Path(path).is_file():
        sys.exit(f"ERROR: --out DB not found: {path}\n"
                 f"Create it first:  python db/migrate.py --db {path}")
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA foreign_keys = ON")
    tables = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    missing = V4_TABLES - tables
    if missing:
        conn.close()
        sys.exit(f"ERROR: --out is not a v4 database (missing: {missing})")
    njobs = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    if njobs:
        conn.close()
        sys.exit(f"ERROR: --out already has {njobs} jobs. Merge needs an EMPTY "
                 f"v4 DB.\nDelete it and re-create:  rm {path} && "
                 f"python db/migrate.py --db {path}")
    return conn


def resolve(conns):
    """Phase 1: union by (source, external_id); keep most-recent-scored copy."""
    chosen = {}          # key -> {"tag", "j_id"}
    best_at = {}         # key -> scored_at string used for the comparison
    counts = {}
    overlap = 0
    for tag, conn in conns.items():
        n = 0
        for row in conn.execute(RESOLVE_SQL):
            n += 1
            key = (row["source"], row["external_id"])
            sa = row["scored_at"] or ""
            if key not in chosen:
                chosen[key] = {"tag": tag, "j_id": row["j_id"]}
                best_at[key] = sa
            else:
                overlap += 1
                if sa > best_at[key]:
                    chosen[key] = {"tag": tag, "j_id": row["j_id"]}
                    best_at[key] = sa
        counts[tag] = n
    return chosen, counts, overlap


def legacy_blob(r):
    """Preserve v3.1.x score fields that have no direct v4 column."""
    return json.dumps({"legacy": {
        "inferred_industry": r["inferred_industry"],
        "inferred_company_size": r["inferred_company_size"],
        "language_requirement": r["language_requirement"],
        "matched_strengths": r["matched_strengths"],
        "flagged_gaps": r["flagged_gaps"],
        "primary_disqualifier": r["primary_disqualifier"],
        "priority_rank": r["priority_rank"],
        "is_stale": r["is_stale"],
        "application_status": r["application_status"],
        "response_received": r["response_received"],
        "status_updated_at": r["status_updated_at"],
        "rubric_version": r["rubric_version"],
    }})


def write_merged(out_conn, conns, chosen):
    """Phase 2: insert one run, then every unique job + its legacy score."""
    ts = now_iso()
    run_id = out_conn.execute(
        "INSERT INTO runs (started_at, finished_at, status, trigger, "
        " scoring_logic_version, build_version, raw_scraped) "
        "VALUES (?,?,?,?,?,?,?)",
        (ts, ts, "complete", "legacy_merge", "legacy", "legacy-merge",
         len(chosen))).lastrowid

    ins_jobs = ins_scores = scoreless = 0
    app_status_kept = response_kept = 0

    for key, pick in chosen.items():
        r = conns[pick["tag"]].execute(FETCH_ONE_SQL, (pick["j_id"],)).fetchone()
        first_seen = r["created_at"] or r["fetched_at"] or ts

        new_job_id = out_conn.execute(
            "INSERT INTO jobs (source, external_id, url, title, company, "
            " location, workplace_type, posted_date, description, "
            " first_seen_run_id, first_seen_at, raw_json) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (r["source"], r["external_id"], r["url"], r["title"], r["company"],
             r["location"], "unknown", r["posted_date"], r["description"],
             run_id, first_seen, r["raw_json"])).lastrowid
        ins_jobs += 1

        if r["verdict"] is None and r["score"] is None:
            scoreless += 1
            continue

        disq = r["primary_disqualifier"]
        gated = disq not in (None, "")
        if r["application_status"] not in (None, "", "not_applied"):
            app_status_kept += 1
        if r["response_received"]:
            response_kept += 1

        out_conn.execute(
            "INSERT INTO scores (job_id, run_id, scoring_logic_version, "
            " scored_at, fit_score, realistic_score, strategic_score, "
            " composite, verdict, confidence, primary_archetype, gate_status, "
            " gate_reasons, structured_fields, reasoning_pro, reasoning_con, "
            " is_latest) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (new_job_id, run_id, "legacy", r["scored_at"] or ts,
             r["fit_score"], r["realistic_score"], r["strategic_score"],
             r["score"], r["verdict"], r["confidence"], r["primary_archetype"],
             "gated" if gated else "passed",
             json.dumps([disq]) if gated else None,
             legacy_blob(r), r["reasoning_pro"], r["reasoning_con"], 1))
        ins_scores += 1

    out_conn.execute(
        "UPDATE runs SET "
        " verdict_apply  = (SELECT COUNT(*) FROM scores WHERE UPPER(verdict)='APPLY'), "
        " verdict_maybe  = (SELECT COUNT(*) FROM scores WHERE UPPER(verdict)='MAYBE'), "
        " verdict_reject = (SELECT COUNT(*) FROM scores WHERE UPPER(verdict)='REJECT') "
        "WHERE id = ?", (run_id,))
    out_conn.commit()
    return {"run_id": run_id, "ins_jobs": ins_jobs, "ins_scores": ins_scores,
            "scoreless": scoreless, "app_status_kept": app_status_kept,
            "response_kept": response_kept}


def reconcile_and_check(out_conn, counts, overlap, chosen, w):
    a, b = counts["local"], counts["github"]
    expected = a + b - overlap
    db_jobs = out_conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
    db_scores = out_conn.execute("SELECT COUNT(*) FROM scores").fetchone()[0]

    print("\n" + "=" * 62)
    print("RECONCILIATION")
    print("=" * 62)
    print(f"  local  job_hunt/jobs.db              : {a}")
    print(f"  github _job-hunt-state/jobs.db       : {b}")
    print(f"  overlap (same source+external_id)    : {overlap}")
    print(f"  expected unique (a + b - overlap)    : {expected}")
    print(f"  unique keys resolved                 : {len(chosen)}")
    print(f"  jobs inserted / in v4 DB             : {w['ins_jobs']} / {db_jobs}")
    print(f"  scores inserted / in v4 DB           : {w['ins_scores']} / {db_scores}")
    print(f"  legacy jobs with no score            : {w['scoreless']}")
    print(f"  legacy application_status preserved  : {w['app_status_kept']}")
    print(f"  legacy response_received preserved   : {w['response_kept']}")

    ok = (expected == len(chosen) == w["ins_jobs"] == db_jobs
          and w["ins_scores"] == db_scores
          and w["ins_scores"] + w["scoreless"] == w["ins_jobs"])
    print(f"\n  RECONCILIATION: {'OK' if ok else 'FAILED'}")

    dist = out_conn.execute(
        "SELECT UPPER(verdict), COUNT(*) FROM scores GROUP BY UPPER(verdict) "
        "ORDER BY 2 DESC").fetchall()
    print("  merged verdict distribution          : "
          + ", ".join(f"{v}={c}" for v, c in dist))

    print("\n" + "=" * 62)
    print("SPOT-CHECK - known jobs")
    print("=" * 62)
    for needle in ("Personio", "Chubb", "bsport", "Legora", "RobCo"):
        rows = out_conn.execute(
            "SELECT j.title, s.composite, s.verdict FROM jobs j "
            "LEFT JOIN scores s ON s.job_id = j.id "
            "WHERE j.company LIKE ? ORDER BY s.composite DESC LIMIT 3",
            (f"%{needle}%",)).fetchall()
        if not rows:
            print(f"  {needle:9} : (no jobs found)")
        for t, comp, verdict in rows:
            print(f"  {needle:9} : {(t or '')[:46]:46} {str(comp):>4}  {verdict}")

    if not ok:
        sys.exit("\nMERGE FAILED - reconciliation did not balance.")
    print("\nMerge complete. v4 database is ready.")


def main():
    ap = argparse.ArgumentParser(description="v4 legacy DB merge (Step 3)")
    ap.add_argument("--local", required=True, help="path to job_hunt/jobs.db")
    ap.add_argument("--github", required=True,
                    help="path to _job-hunt-state/jobs.db")
    ap.add_argument("--out", required=True,
                    help="v4 DB created by migrate.py (must be empty)")
    args = ap.parse_args()

    for label, p in (("--local", args.local), ("--github", args.github)):
        if not Path(p).is_file():
            sys.exit(f"ERROR: {label} not found: {p}")

    out_conn = check_out_db(args.out)
    tmp = tempfile.mkdtemp(prefix="merge_legacy_")
    conns = {}
    try:
        for tag, src in (("local", args.local), ("github", args.github)):
            dst = Path(tmp) / f"{tag}.db"
            shutil.copy2(src, dst)
            conns[tag] = open_ro(str(dst))
        print(f"  copied both legacy DBs to {tmp} (originals untouched)")

        for tag, c in conns.items():
            nj = c.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            ns = c.execute("SELECT COUNT(*) FROM scores").fetchone()[0]
            print(f"  {tag:6}: {nj} jobs, {ns} scores")

        chosen, counts, overlap = resolve(conns)
        print(f"  resolved {len(chosen)} unique jobs - writing merged DB...")
        w = write_merged(out_conn, conns, chosen)
        reconcile_and_check(out_conn, counts, overlap, chosen, w)
    finally:
        for c in conns.values():
            c.close()
        out_conn.close()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
