"""
core/report.py — Stage 8: the digest + the vault projection.

Two outputs, both pure projections of the database (Law 3 — the DB is the
single system of record; Telegram and vault files are derived views).

  build_digest()  -> the Telegram message text. Leads with the funnel line
                     so pipeline health is visible every morning (§10):
                     535 raw -> 421 dedup -> 88 fresh -> 71 scored
                       -> 12 APPLY * 31 MAYBE * 28 REJECT * 17 gated
                     Then APPLY roles with composite + one-line reason;
                     MAYBE as a count.

  send_chunked()  -> splits the digest at the Telegram 4096-char limit
                     (split threshold 3800, the v3.1.x value) and hands
                     each chunk to an injected send function. The send
                     function is a parameter, so tests run fully offline.

  write_vault_files() -> per-job markdown for APPLY/MAYBE roles into
                     Job Search/Auto-Screened/{date}/, one file per job.

report.py never writes the database. It reads run/score rows the caller
supplies and renders them.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Callable, Optional

# Telegram hard limit is 4096 chars/message; 3800 leaves headroom for the
# HTML the digest uses (v3.1.x send_chunked used the same threshold).
TELEGRAM_CHUNK_LIMIT = 3800


# ── funnel line ──────────────────────────────────────────────────────────────

def build_funnel_line(run: dict, funnel: dict[str, int]) -> str:
    """One line: the pipeline's shape for this run.

    `run` is a runs-table row as a dict. `funnel` is ledger.funnel_summary()
    output (per-disposition event counts + _terminal_total). The verdict
    counts come from the runs row, which the orchestrator has already filled.
    """
    raw = run.get("raw_scraped", 0) or 0
    dedup = run.get("after_source_dedup", 0) or 0
    fresh = run.get("new_jobs", 0) or 0
    scored = run.get("scored", 0) or 0
    apply_n = run.get("verdict_apply", 0) or 0
    maybe_n = run.get("verdict_maybe", 0) or 0
    reject_n = run.get("verdict_reject", 0) or 0
    gated_n = run.get("gated", 0) or 0
    return (
        f"{raw} raw \u2192 {dedup} dedup \u2192 {fresh} fresh \u2192 "
        f"{scored} scored \u2192 {apply_n} APPLY \u00b7 {maybe_n} MAYBE \u00b7 "
        f"{reject_n} REJECT \u00b7 {gated_n} gated"
    )


# ── digest ───────────────────────────────────────────────────────────────────

def _job_line(job: dict) -> list[str]:
    """Render one APPLY job: title/company, composite + one-line reason."""
    title = job.get("title", "?")
    company = job.get("company", "?")
    composite = job.get("composite", "?")
    location = job.get("location") or ""
    url = job.get("url") or ""
    reason = job.get("reason") or ""
    lines = [f"<b>[{composite}] {title}</b> \u2014 {company}"]
    meta = location if location else ""
    if meta:
        lines.append(f"   {meta}")
    if reason:
        lines.append(f"   {reason}")
    if url:
        lines.append(f"   {url}")
    return lines


def build_digest(run: dict, funnel: dict[str, int],
                 apply_jobs: list[dict], maybe_count: int,
                 conservation: Optional[tuple[bool, str]] = None) -> str:
    """Assemble the full Telegram digest text.

    apply_jobs: list of dicts (title, company, composite, location, url,
                reason) — already sorted by the caller, best first.
    maybe_count: how many MAYBE roles this run (listed as a count only).
    conservation: optional (ok, detail) from ledger.assert_conservation();
                  a failure is surfaced loudly at the top.
    """
    today = datetime.now().strftime("%d %b %Y (%a)")
    lines: list[str] = [f"\U0001f3af <b>Job Hunt \u2014 {today}</b>"]

    # conservation failure is the most important thing the run can say
    if conservation is not None and not conservation[0]:
        lines.append(f"\u26a0\ufe0f <b>CONSERVATION FAILURE</b> \u2014 {conservation[1]}")

    # the funnel line — always present, always second
    lines.append(build_funnel_line(run, funnel))
    lines.append("\u2501" * 16)

    if apply_jobs:
        lines.append(f"<b>{len(apply_jobs)} APPLY</b>")
        for job in apply_jobs:
            lines.append("")
            lines.extend(_job_line(job))
    else:
        lines.append("No APPLY roles this run.")

    lines.append("")
    lines.append(f"\u2501 {maybe_count} MAYBE in vault.")

    # score-error visibility — a non-zero count is a thing to notice
    errors = run.get("score_errors", 0) or 0
    if errors:
        lines.append(f"\u26a0\ufe0f {errors} score error(s) \u2014 will retry next run.")

    return "\n".join(lines)


# ── chunked send ─────────────────────────────────────────────────────────────

def chunk_message(text: str, limit: int = TELEGRAM_CHUNK_LIMIT) -> list[str]:
    """Split `text` into <=limit-char chunks, breaking on newlines.

    A single line longer than the limit is hard-split as a last resort so a
    pathological input can never produce an un-sendable chunk.
    """
    if len(text) <= limit:
        return [text]
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.split("\n"):
        # +1 for the newline that will rejoin this line
        if current and current_len + len(line) + 1 > limit:
            chunks.append("\n".join(current))
            current, current_len = [], 0
        if len(line) > limit:
            # flush whatever is buffered, then hard-split the long line
            if current:
                chunks.append("\n".join(current))
                current, current_len = [], 0
            for i in range(0, len(line), limit):
                chunks.append(line[i:i + limit])
            continue
        current.append(line)
        current_len += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


def send_chunked(text: str, send: Callable[[str], Any],
                 limit: int = TELEGRAM_CHUNK_LIMIT) -> int:
    """Chunk `text` and hand each chunk to `send`. Returns the chunk count.

    `send` is injected — in production it posts to the Telegram API; in
    tests it is a list-collector, so report.py needs no network to verify.
    """
    chunks = chunk_message(text, limit)
    for chunk in chunks:
        send(chunk)
    return len(chunks)


# ── vault projection ─────────────────────────────────────────────────────────

def _safe(value: str, length: int = 40) -> str:
    """Filename-safe slug of a company/title string."""
    slug = re.sub(r"[^A-Za-z0-9]+", "-", (value or "unknown")).strip("-")
    return (slug or "unknown")[:length]


def render_job_markdown(job: dict) -> str:
    """The per-job vault note for one APPLY/MAYBE role."""
    verdict = job.get("verdict", "?")
    composite = job.get("composite", "?")
    fm = [
        "---",
        f"verdict: {verdict}",
        f"composite: {composite}",
        f"fit: {job.get('fit', '?')}",
        f"realistic: {job.get('realistic', '?')}",
        f"strategic: {job.get('strategic', '?')}",
        f"confidence: {job.get('confidence', '?')}",
        f"company: {job.get('company', '?')}",
        f"title: {job.get('title', '?')}",
        f"location: {job.get('location', '?')}",
        f"url: {job.get('url', '?')}",
        f"source: {job.get('source', '?')}",
        "application_status: pending",
        "---",
        "",
        f"# {job.get('title', '?')} @ {job.get('company', '?')}",
        "",
        f"**{composite}/100 \u2014 {verdict}**",
    ]
    reasons = job.get("reasons") or []
    if reasons:
        fm.append("")
        fm.append("## Gate / penalty notes")
        for r in reasons:
            fm.append(f"- {r}")
    desc = job.get("description") or ""
    if desc:
        fm.append("")
        fm.append("## Description")
        fm.append(desc[:2000])
    return "\n".join(fm) + "\n"


def vault_filename(job: dict) -> str:
    """The per-job note filename: verdict_company_title_composite.md"""
    verdict = (job.get("verdict") or "job").lower()
    company = _safe(job.get("company", ""))
    title = _safe(job.get("title", ""))
    composite = job.get("composite", 0)
    return f"{verdict}_{company}_{title}_{composite}.md"


def write_vault_files(jobs: list[dict], day_dir,
                      writer: Callable[[Any, str], Any]) -> list[str]:
    """Write one markdown note per APPLY/MAYBE job into day_dir.

    `writer` is injected: writer(path, text). In production it is a real
    filesystem write; in tests it collects (path, text) pairs. Returns the
    list of filenames written.
    """
    written: list[str] = []
    for job in jobs:
        fname = vault_filename(job)
        writer(f"{day_dir}/{fname}", render_job_markdown(job))
        written.append(fname)
    return written
