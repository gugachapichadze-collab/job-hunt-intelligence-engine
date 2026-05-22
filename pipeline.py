"""
pipeline.py — the v4 orchestrator (BUILD-PLAN Step 10).

Wires Stages 1-8 (scrape -> normalize -> dedup -> prefilter -> describe ->
score -> gate -> report) into one run with a single conservation guarantee:
every job that enters the pipeline leaves it with exactly one terminal
ledger event, and at the end raw_scraped MUST equal the count of jobs with
a terminal disposition (ledger.assert_conservation). A mismatch flags the
run ERROR and alerts — the silent funnel loss that killed v3.1.x is
structurally impossible here.

Two layers:
  run_pipeline(conn, config, *, deps...) — the pure orchestrator. Every
    external dependency (scraper, HTTP, model, Telegram, clock, vault
    writer) is injected, so it runs fully offline under test.
  main() — wires the production dependencies (jobspy, requests, the
    Anthropic client, the Telegram API) and the CLI flags.

CLI:
  python pipeline.py --dry-run [--max-queries N]
      Run against a scratch COPY of jobs.db. No Telegram, no vault writes.
      Prints the digest. The real database is never touched.
  python pipeline.py [--max-queries N]
      Production run: real DB, Telegram digest, vault projection.

Reference: Job-Hunt-Engine-v4-Architecture.md §5, §6; BUILD-PLAN Step 10.
"""

from __future__ import annotations

import html
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from config.loader import load_config
from core import ledger, persist
from core.dedup import DedupDecision, dedup
from core.gate import gate_job
from core.models import Disposition, ScoreError, Stage
from core.normalize import normalize_all
from core.prefilter import prefilter
from core.report import build_digest, send_chunked, write_vault_files
from core.score import (APIUnavailableError, CreditExhaustedError,
                        build_system_prompt, load_cv, make_anthropic_caller,
                        score_job)
from core.scrape import fetch_descriptions, scrape_listings

CONFIG_DIR = ROOT / "config"
ENV_PATH = Path.home() / ".config" / "guga" / ".env"
BUILD_VERSION = "4.0.0"

# Circuit breaker: if this many jobs in a row come back ScoreError, the
# problem is systemic (API returning malformed responses, a bad config)
# not per-job — abort the run rather than mark all ~1000 remaining jobs
# failed. Transient 529/429 walls are caught separately inside score.py
# (APIUnavailableError); this catches the FAULT-class wall.
_MAX_CONSECUTIVE_SCORE_ERRORS = 12

# Fix L — rate-based circuit breaker. The consecutive counter misses a
# failure that alternates (fail, ok, fail, ok...) — a real rate-limit
# pattern. So also abort if, over a sliding window of the last
# _ERROR_RATE_WINDOW scored+errored jobs, the error fraction exceeds
# _ERROR_RATE_THRESHOLD. The window must fill first (no false trip on a
# tiny sample).
_ERROR_RATE_WINDOW = 40
_ERROR_RATE_THRESHOLD = 0.40

# Fix K — scrape-floor. A run that scrapes far fewer jobs than usual is
# almost always LinkedIn throttling, not a quiet job market. Conservation
# proves nothing was lost, not that enough was found. Warn loudly below
# this absolute floor. (Tunable; the 7-day baseline is ~1,200-1,400.)
_SCRAPE_FLOOR = 150

# DedupDecision -> terminal Disposition. NEW / NEEDS_RESCORE are non-terminal
# (they proceed) and are not in this map.
_DEDUP_TERMINAL = {
    DedupDecision.DROPPED_DUPLICATE: Disposition.DROPPED_DUPLICATE,
    DedupDecision.SKIP_ALREADY_SCORED: Disposition.SKIPPED_ALREADY_SCORED,
}
_VERDICT_DISPOSITION = {
    "APPLY": Disposition.APPLY,
    "MAYBE": Disposition.MAYBE,
    "REJECT": Disposition.REJECT,
}


# ════════════════════════════════════════════════════════════════
# helpers
# ════════════════════════════════════════════════════════════════
def _emit(text: str, send_fn) -> None:
    """Send the digest via send_fn, or print it when there is none (dry-run)."""
    if send_fn is not None:
        send_chunked(text, send_fn)
    else:
        print(text)


def _run_row(conn, run_id: int) -> dict:
    """Read a runs row back as a dict for the digest builder."""
    cur = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,))
    row = cur.fetchone()
    if row is None:
        return {}
    cols = [d[0] for d in cur.description]
    return dict(zip(cols, row))


def _job_record(job, result, gated) -> dict:
    """The dict shape consumed by report.build_digest / write_vault_files."""
    return {
        "verdict": gated.verdict,
        "composite": gated.composite,
        "fit": gated.fit,
        "realistic": gated.realistic,
        "strategic": gated.strategic,
        "confidence": gated.confidence,
        "company": job.company,
        "title": job.title,
        "location": job.location,
        "url": job.url,
        "source": job.source,
        "reasons": list(gated.reasons),
        "description": job.description,
        "reason": (result.reasoning_pro[0] if result.reasoning_pro else ""),
    }


# ════════════════════════════════════════════════════════════════
# the orchestrator — fully injectable, runs offline under test
# ════════════════════════════════════════════════════════════════
def run_pipeline(conn, config, *, scrape_jobs_fn, get_fn, parse_fn,
                 call_model, send_fn=None, vault_writer=None, day_dir=None,
                 sleep_fn=time.sleep, max_queries=None,
                 trigger: str = "manual") -> dict:
    """
    Run one full pipeline against `conn`. Returns a result dict
    (run_id, conservation, digest, counts, ...).

    Conservation contract: raw_scraped is the number of DISTINCT jobs that
    enter the pipeline; every one of them gets exactly one terminal ledger
    event downstream; assert_conservation must then balance.
    """
    t0 = time.time()
    profile = config["profile"]
    rubric = config["rubric"]
    sources = config["sources"]
    logic_version = rubric["scoring_logic_version"]

    queries = config["queries"]
    if max_queries is not None:
        queries = queries[:max_queries]

    run_id = persist.start_run(conn, logic_version, BUILD_VERSION, trigger)
    print(f"run #{run_id} started \u2014 logic {logic_version}, "
          f"{len(queries)} queries, trigger={trigger}", flush=True)

    # ── Stage 1: scrape listings ─────────────────────────────────
    scrape_result = scrape_listings(queries, sources,
                                    scrape_jobs_fn=scrape_jobs_fn,
                                    sleep_fn=sleep_fn)
    print(f"[scrape]    {scrape_result.total_rows} rows from "
          f"{len(queries)} queries "
          f"({scrape_result.failed_queries} failed)", flush=True)

    # ── Stage 2: normalize ───────────────────────────────────────
    canonical = normalize_all(scrape_result.raw_jobs)

    # ── entrance dedup ───────────────────────────────────────────
    # raw_scraped is the count of DISTINCT (source, external_id) jobs that
    # enter the pipeline — the conservation anchor. The ledger counts jobs
    # by distinct key, so same-key duplicates cannot be accounted separately;
    # they are collapsed HERE, before any ledger event, and never become
    # tracked jobs. (Within-run dups are a pre-pipeline stat, not a loss.)
    entered = []
    seen: set = set()
    within_run_dups = 0
    for job in canonical:
        if job.key in seen:
            within_run_dups += 1
            continue
        seen.add(job.key)
        entered.append(job)

    raw_scraped = len(entered)
    for job in entered:
        ledger.record_event(conn, run_id, Stage.SCRAPED, Disposition.PASSED,
                             source=job.source, external_id=job.external_id,
                             reason="scraped")
    conn.commit()
    print(f"[normalize] {raw_scraped} distinct jobs entered "
          f"({within_run_dups} duplicate row(s) dropped)", flush=True)
    # Fix K: a raw_scraped far below baseline is almost certainly
    # LinkedIn throttling, not a quiet market. Flag it loudly.
    scrape_floor_warning = ""
    if raw_scraped < _SCRAPE_FLOOR:
        scrape_floor_warning = (
            f"\u26a0\ufe0f LOW SCRAPE \u2014 only {raw_scraped} jobs "
            f"(floor {_SCRAPE_FLOOR}). Likely LinkedIn throttling; "
            f"results are NOT a complete picture of the market.")
        print(scrape_floor_warning, flush=True)

    # ── Stage 3: dedup against the DB ────────────────────────────
    dd = dedup(entered, conn, logic_version)
    for d in dd.terminal:
        ledger.record_event(conn, run_id, Stage.DEDUP,
                             _DEDUP_TERMINAL[d.decision],
                             source=d.job.source,
                             external_id=d.job.external_id, reason=d.reason)
    for d in dd.proceed:
        ledger.record_event(conn, run_id, Stage.DEDUP, Disposition.PASSED,
                             source=d.job.source,
                             external_id=d.job.external_id, reason=d.reason)
    conn.commit()

    proceed_jobs = [d.job for d in dd.proceed]
    new_jobs = sum(1 for d in dd.proceed if d.decision == DedupDecision.NEW)
    rescored_jobs = sum(1 for d in dd.proceed
                        if d.decision == DedupDecision.NEEDS_RESCORE)
    skipped = sum(1 for d in dd.terminal
                  if d.decision == DedupDecision.SKIP_ALREADY_SCORED)
    print(f"[dedup]     {len(proceed_jobs)} proceed "
          f"({rescored_jobs} re-score), {skipped} already scored", flush=True)

    # ── Stage 4: prefilter ───────────────────────────────────────
    pf = prefilter(proceed_jobs)
    for killed in pf.killed:
        ledger.record_event(conn, run_id, Stage.PREFILTER,
                             Disposition.DROPPED_PREFILTER,
                             source=killed.job.source,
                             external_id=killed.job.external_id,
                             reason=killed.reason)
    for job in pf.survivors:
        ledger.record_event(conn, run_id, Stage.PREFILTER, Disposition.PASSED,
                             source=job.source, external_id=job.external_id,
                             reason="survived prefilter")
    conn.commit()
    survivors = pf.survivors
    print(f"[prefilter] {len(survivors)} survive, "
          f"{len(pf.killed)} killed", flush=True)

    # ── Stage 5b: descriptions for survivors ─────────────────────
    desc_map = fetch_descriptions(survivors, get_fn=get_fn, parse_fn=parse_fn,
                                  sleep_fn=sleep_fn)
    for job in survivors:
        fetched = desc_map.get(job.key)
        if fetched:
            job.description = fetched
    _desc_ok = sum(1 for v in desc_map.values() if v)
    _desc_total = len(survivors)
    _desc_ratio = (_desc_ok / _desc_total) if _desc_total else 1.0
    _desc_flag = ""
    # Bug E: a low fetch ratio means LinkedIn throttled the guest endpoint
    # and scoring quality silently degraded — surface it loudly, do not
    # let it hide inside a number nobody reads.
    if _desc_total >= 20 and _desc_ratio < 0.70:
        _desc_flag = (f"  \u26a0\ufe0f LOW — {(1 - _desc_ratio) * 100:.0f}% of "
                      f"descriptions failed to fetch; scoring quality degraded")
    print(f"[describe]  {_desc_ok}/{_desc_total} descriptions fetched"
          f"{_desc_flag}", flush=True)

    # ── Stages 6 + 7: score + gate each survivor ─────────────────
    scored = score_errors = gated_n = 0
    v_apply = v_maybe = v_reject = 0
    apply_records: list = []
    maybe_records: list = []
    aborted = False
    abort_detail = ""
    consecutive_errors = 0
    from collections import deque
    recent_outcomes: deque = deque(maxlen=_ERROR_RATE_WINDOW)  # True=error

    try:
        for i, job in enumerate(survivors, 1):
            # upsert BEFORE scoring so a SCORE_ERROR still has a job_id and
            # the job is in the DB to be re-scored next run.
            job_id = persist.upsert_job(conn, job, run_id)

            result = score_job(job, call_model)
            if isinstance(result, ScoreError):
                score_errors += 1
                consecutive_errors += 1
                # Bug D: persist the real cause, not just the generic
                # "double-faulted" line — a 3am failure must be diagnosable.
                reason = result.reason
                if result.detail:
                    reason = f"{reason} | {result.detail}"
                ledger.record_event(conn, run_id, Stage.SCORE,
                                     Disposition.SCORE_ERROR, job_id=job_id,
                                     source=job.source,
                                     external_id=job.external_id,
                                     reason=reason[:300])
                conn.commit()
                print(f"  [{i}/{len(survivors)}] ERROR  "
                      f"{(job.title or '')[:46]}", flush=True)
                # Bug F: a wall of per-job faults is systemic, not per-job.
                recent_outcomes.append(True)
                if consecutive_errors >= _MAX_CONSECUTIVE_SCORE_ERRORS:
                    raise APIUnavailableError(
                        f"{consecutive_errors} consecutive score errors "
                        f"\u2014 aborting (systemic scoring failure). "
                        f"Last cause: {result.detail or result.reason}")
                # Fix L: rate-based trip — window full AND error fraction high.
                if len(recent_outcomes) == _ERROR_RATE_WINDOW:
                    rate = sum(recent_outcomes) / _ERROR_RATE_WINDOW
                    if rate >= _ERROR_RATE_THRESHOLD:
                        raise APIUnavailableError(
                            f"score error rate {rate:.0%} over the last "
                            f"{_ERROR_RATE_WINDOW} jobs \u2014 aborting "
                            f"(systemic scoring failure). Last cause: "
                            f"{result.detail or result.reason}")
                continue

            gated = gate_job(result, profile, rubric)
            # write the FINAL (post-penalty) scored result back onto the
            # ScoreResult so the persisted scores row is internally
            # consistent — axes, composite and verdict all agree. The raw AI
            # axes remain available inside structured_fields.
            result.fit_score = gated.fit
            result.realistic_score = gated.realistic
            result.strategic_score = gated.strategic
            result.composite = gated.composite
            result.verdict = gated.verdict
            result.gate_status = "gated" if gated.gated else "passed"
            result.gate_reasons = list(gated.reasons)
            persist.append_score(conn, job_id, run_id, logic_version, result)
            scored += 1
            consecutive_errors = 0   # a success breaks the error streak
            recent_outcomes.append(False)  # Fix L: success in the rate window

            if gated.gated:
                gated_n += 1
                ledger.record_event(conn, run_id, Stage.GATE,
                                     Disposition.GATED, job_id=job_id,
                                     source=job.source,
                                     external_id=job.external_id,
                                     reason="; ".join(gated.reasons)[:300])
            else:
                ledger.record_event(conn, run_id, Stage.VERDICT,
                                     _VERDICT_DISPOSITION[gated.verdict],
                                     job_id=job_id, source=job.source,
                                     external_id=job.external_id,
                                     reason=("; ".join(gated.reasons)[:300]
                                             or gated.verdict))
                rec = _job_record(job, result, gated)
                if gated.verdict == "APPLY":
                    v_apply += 1
                    apply_records.append(rec)
                elif gated.verdict == "MAYBE":
                    v_maybe += 1
                    maybe_records.append(rec)
                else:
                    v_reject += 1
            label = "GATED" if gated.gated else gated.verdict
            print(f"  [{i}/{len(survivors)}] {label:<6} "
                  f"c={gated.composite:>3} {(job.title or '')[:46]}",
                  flush=True)
            conn.commit()
    except CreditExhaustedError as e:
        aborted = True
        abort_detail = f"Anthropic credit exhausted: {e}"
    except APIUnavailableError as e:
        aborted = True
        abort_detail = f"Anthropic API unavailable: {e}"

    runtime = time.time() - t0
    counts = {
        "raw_scraped": raw_scraped,
        "after_source_dedup": raw_scraped,
        "new_jobs": new_jobs,
        "rescored_jobs": rescored_jobs,
        "skipped_already_scored": skipped,
        "prefiltered": len(pf.killed),
        "scored": scored,
        "score_errors": score_errors,
        "gated": gated_n,
        "verdict_apply": v_apply,
        "verdict_maybe": v_maybe,
        "verdict_reject": v_reject,
    }
    persist.update_run_counts(conn, run_id, counts)

    # ── credit-exhaustion / API-wall abort: a run-level failure, not a
    #    per-job one. The un-scored survivors have no terminal event, so
    #    conservation is intentionally NOT asserted — the run is marked
    #    aborted and retried next run.
    if aborted:
        persist.finish_run(conn, run_id, "aborted", runtime_sec=runtime,
                           error_detail=abort_detail)
        # Fix H: an aborted run must still surface what it DID find. The
        # jobs scored before the abort are real, terminal, and in the DB —
        # emit a partial digest of them and write their vault files, exactly
        # as a complete run would, rather than discarding hours of results.
        run_row = _run_row(conn, run_id)
        funnel = ledger.funnel_summary(conn, run_id)
        apply_records.sort(key=lambda r: r["composite"], reverse=True)
        banner = (f"\u26a0\ufe0f Run #{run_id} ABORTED \u2014 {abort_detail} "
                  f"{scored} of {len(survivors)} jobs scored before the "
                  f"abort; the rest retry next run. Partial results below.")
        partial = build_digest(run_row, funnel, apply_records,
                               len(maybe_records), conservation=None)
        digest = banner + "\n\n" + partial
        _emit(digest, send_fn)
        if vault_writer is not None and day_dir is not None:
            write_vault_files(apply_records + maybe_records, day_dir,
                              vault_writer)
        return {"run_id": run_id, "aborted": True, "conservation": None,
                "digest": digest, "counts": counts,
                "apply_records": apply_records,
                "within_run_dups": within_run_dups}

    # ── conservation check (Law 1) ───────────────────────────────
    ok, detail = ledger.assert_conservation(conn, run_id)
    print(f"[conserve]  {detail}", flush=True)
    funnel = ledger.funnel_summary(conn, run_id)
    status = "complete" if ok else "error"
    persist.finish_run(conn, run_id, status, conservation_ok=ok,
                       runtime_sec=runtime,
                       error_detail=None if ok else detail)
    print(f"run #{run_id} {status} in {runtime:.1f}s", flush=True)

    # ── digest + projections ─────────────────────────────────────
    run_row = _run_row(conn, run_id)
    apply_records.sort(key=lambda r: r["composite"], reverse=True)
    digest = build_digest(run_row, funnel, apply_records, len(maybe_records),
                          conservation=(ok, detail))
    _emit(digest, send_fn)

    if vault_writer is not None and day_dir is not None:
        write_vault_files(apply_records + maybe_records, day_dir, vault_writer)

    return {"run_id": run_id, "aborted": False, "conservation": (ok, detail),
            "digest": digest, "counts": counts,
            "within_run_dups": within_run_dups, "funnel": funnel}


# ════════════════════════════════════════════════════════════════
# production wiring
# ════════════════════════════════════════════════════════════════
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t]+")
_BLANKS_RE = re.compile(r"\n\s*\n+")


def html_to_text(raw_html: str) -> str:
    """Minimal HTML -> text for the LinkedIn guest jobPosting fragment."""
    text = re.sub(r"<\s*br\s*/?>", "\n", raw_html, flags=re.I)
    text = re.sub(r"</\s*(p|li|div|ul|ol)\s*>", "\n", text, flags=re.I)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text)
    text = _BLANKS_RE.sub("\n\n", text)
    return text.strip()


def _load_env(env_path: Path) -> dict:
    """Parse ~/.config/guga/.env (file-first), fall back to the environment."""
    vals: dict = {}
    if env_path.is_file():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            name, sep, value = line.partition("=")
            if sep:
                vals[name.strip()] = value.strip().strip('"').strip("'")
    for k in ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID",
              "VAULT_ROOT"):
        if not vals.get(k) and os.environ.get(k):
            vals[k] = os.environ[k]
    return vals


def _telegram_sender(requests_mod, token: str, chat_id: str):
    """Build the production Telegram send function."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"

    def send(text: str) -> None:
        requests_mod.post(url, json={"chat_id": chat_id, "text": text,
                                     "parse_mode": "HTML"}, timeout=20)
    return send


def _fs_writer(path: str, text: str) -> None:
    """Production vault writer — write one markdown note to disk."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Job Hunt Engine v4 — pipeline orchestrator")
    parser.add_argument("--dry-run", action="store_true",
                        help="run against a scratch COPY of the DB; "
                             "no Telegram, no vault writes")
    parser.add_argument("--max-queries", type=int, default=None,
                        help="run only the first N queries (cheap dry-run)")
    args = parser.parse_args(argv)

    try:
        from jobspy import scrape_jobs as scrape_jobs_fn
    except ImportError:
        print("ERROR: python-jobspy not installed "
              "(pip install python-jobspy).")
        return 2
    try:
        import anthropic
    except ImportError:
        print("ERROR: anthropic not installed (pip install anthropic).")
        return 2
    import requests

    env = _load_env(ENV_PATH)
    api_key = env.get("ANTHROPIC_API_KEY", "")
    if not (api_key.startswith("sk-ant-") and len(api_key) >= 40):
        print(f"ERROR: ANTHROPIC_API_KEY missing/invalid in {ENV_PATH}.")
        return 2

    config = load_config()
    cv_text = load_cv(CONFIG_DIR / "cv.md")
    system_prompt = build_system_prompt(cv_text)
    client = anthropic.Anthropic(api_key=api_key)
    call_model = make_anthropic_caller(client, system_prompt)

    # The v4 engine ALWAYS uses its own merged DB at job_hunt_v4/jobs.db.
    # DB_PATH in the shared ~/.config/guga/.env belongs to the OLD v3.1.x
    # engine (different schema, no `runs` table) and is deliberately ignored.
    db_path = ROOT / "jobs.db"
    if not db_path.is_file():
        print(f"ERROR: v4 database not found at {db_path}")
        return 2

    if args.dry_run:
        scratch = ROOT / "_dryrun_scratch.db"
        # Drop any stale scratch + its WAL/SHM sidecars from a prior run.
        for suffix in ("", "-wal", "-shm", "-journal"):
            p = Path(str(scratch) + suffix)
            if p.exists():
                p.unlink()
        # copyfile (not copy) copies CONTENT ONLY — it does not clone the
        # source's permission bits, so the scratch file is created fresh
        # and writable under the normal umask.
        shutil.copyfile(db_path, scratch)
        conn = sqlite3.connect(scratch)
        # The merged jobs.db is in WAL mode; a WAL-mode connection needs to
        # create -wal/-shm sidecars. Force the scratch connection to
        # rollback-journal mode so it is self-contained and writable.
        conn.execute("PRAGMA journal_mode=DELETE")
        send_fn = vault_writer = day_dir = None
        print(f"DRY RUN — scratch DB {scratch} (real DB untouched); "
              f"no Telegram, no vault writes.\n")
    else:
        conn = sqlite3.connect(db_path)
        token = env.get("TELEGRAM_BOT_TOKEN", "")
        chat_id = env.get("TELEGRAM_CHAT_ID", "")
        send_fn = (_telegram_sender(requests, token, chat_id)
                   if token and chat_id else None)
        vault_writer = _fs_writer
        vault_root = (env.get("VAULT_ROOT")
                      or str(Path.home() / "Documents/GugaBrain/GugaBrain"))
        day = datetime.now().strftime("%Y-%m-%d")
        day_dir = str(Path(vault_root) / "01-CAREER" / "Job Search"
                      / "Auto-Screened" / day)

    try:
        result = run_pipeline(conn, config, scrape_jobs_fn=scrape_jobs_fn,
                              get_fn=requests.get, parse_fn=html_to_text,
                              call_model=call_model, send_fn=send_fn,
                              vault_writer=vault_writer, day_dir=day_dir,
                              max_queries=args.max_queries, trigger="manual")
    finally:
        conn.close()

    if result.get("aborted"):
        return 2
    cons = result.get("conservation")
    if cons and not cons[0]:
        print(f"\nCONSERVATION FAILURE: {cons[1]}")
        return 1
    c = result["counts"]
    print(f"\nRun #{result['run_id']} complete — conservation OK. "
          f"{c['raw_scraped']} jobs in, {c['scored']} scored, "
          f"{c['verdict_apply']} APPLY / {c['verdict_maybe']} MAYBE / "
          f"{c['verdict_reject']} REJECT / {c['gated']} gated.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
