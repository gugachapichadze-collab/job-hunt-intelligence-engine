"""
tests/test_report.py — Stage 8, fully offline (no network, no DB, no FS).

BUILD-PLAN 8g acceptance:
  - the digest leads with the funnel line
  - APPLY roles are listed with composite + reason; MAYBE as a count
  - a message over the Telegram limit is split into multiple chunks
  - the vault projection renders one markdown note per APPLY/MAYBE job

Every external effect (Telegram send, file write) is an injected callable,
so this test needs nothing but the interpreter.

Run:  python tests/test_report.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.report import (build_digest, build_funnel_line, chunk_message,
                         render_job_markdown, send_chunked, vault_filename,
                         write_vault_files)

NL = chr(10)


def _run(**overrides):
    base = {
        "raw_scraped": 535, "after_source_dedup": 421, "new_jobs": 88,
        "scored": 71, "verdict_apply": 12, "verdict_maybe": 31,
        "verdict_reject": 28, "gated": 17, "score_errors": 0,
    }
    base.update(overrides)
    return base


def _funnel():
    return {"apply": 12, "maybe": 31, "reject": 28, "gated": 17,
            "dropped_duplicate": 114, "_terminal_total": 202}


def _apply_job(n=1):
    return {
        "title": f"Operations Manager {n}", "company": f"Scaleup{n}",
        "composite": 80 + n, "fit": 85, "realistic": 70, "strategic": 80,
        "confidence": 0.86, "location": "Barcelona, Spain",
        "url": f"https://linkedin.com/jobs/view/{4400000000 + n}",
        "verdict": "APPLY", "source": "linkedin",
        "reason": "Strong ops/process fit; Barcelona-based scaleup",
        "reasons": ["boost: asymmetric advantage +4 (1 signals)"],
        "description": "We are hiring an Operations Manager...",
    }


def test_funnel_line_shape():
    """The funnel line carries every stage count in order."""
    line = build_funnel_line(_run(), _funnel())
    print(f"  funnel: {line}")
    assert "535 raw" in line
    assert "421 dedup" in line
    assert "88 fresh" in line
    assert "71 scored" in line
    assert "12 APPLY" in line and "31 MAYBE" in line
    assert "28 REJECT" in line and "17 gated" in line


def test_digest_leads_with_funnel():
    """The funnel line appears before any job listing in the digest."""
    digest = build_digest(_run(), _funnel(), [_apply_job(1)], maybe_count=31)
    head = NL.join(digest.split(NL)[:3])
    print(f"  digest first 3 lines:{NL}    " + head.replace(NL, NL + "    "))
    funnel_pos = digest.index("535 raw")
    job_pos = digest.index("Operations Manager 1")
    assert funnel_pos < job_pos, "funnel line must come before job listings"
    assert "535 raw" in digest.split(NL)[1]


def test_digest_lists_apply_and_counts_maybe():
    """APPLY roles are listed individually; MAYBE is a bare count."""
    jobs = [_apply_job(1), _apply_job(2)]
    digest = build_digest(_run(), _funnel(), jobs, maybe_count=31)
    print(f"  digest has {digest.count('Operations Manager')} APPLY rows")
    assert "Operations Manager 1" in digest
    assert "Operations Manager 2" in digest
    assert "[81]" in digest and "[82]" in digest          # composite shown
    assert "31 MAYBE in vault" in digest                  # maybe as count
    assert "Scaleup1" in digest


def test_digest_empty_apply():
    """A run with no APPLY roles says so, still shows the funnel + MAYBE count."""
    digest = build_digest(_run(verdict_apply=0), _funnel(), [], maybe_count=5)
    print(f"  empty-apply digest mentions: "
          f"{'No APPLY' if 'No APPLY' in digest else '??'}")
    assert "No APPLY roles" in digest
    assert "535 raw" in digest
    assert "5 MAYBE in vault" in digest


def test_digest_surfaces_conservation_failure():
    """A failed conservation check is shown loudly at the top of the digest."""
    digest = build_digest(_run(), _funnel(), [_apply_job(1)], maybe_count=31,
                          conservation=(False, "12 jobs unaccounted."))
    print(f"  conservation line present: "
          f"{'CONSERVATION FAILURE' in digest}")
    assert "CONSERVATION FAILURE" in digest
    assert "12 jobs unaccounted" in digest
    # it must appear before the funnel line
    assert digest.index("CONSERVATION FAILURE") < digest.index("535 raw")


def test_digest_surfaces_score_errors():
    """A non-zero score_errors count is surfaced in the digest."""
    digest = build_digest(_run(score_errors=3), _funnel(),
                          [_apply_job(1)], maybe_count=31)
    print(f"  score-error line present: {'score error' in digest}")
    assert "3 score error" in digest


def test_short_message_one_chunk():
    """A message under the limit is a single chunk."""
    chunks = chunk_message("a short digest", limit=3800)
    print(f"  short message -> {len(chunks)} chunk(s)")
    assert len(chunks) == 1


def test_long_message_splits():
    """A message over the limit splits into multiple chunks, each within it."""
    big = NL.join(f"line {i} " + "x" * 80 for i in range(300))
    print(f"  big message length = {len(big)} chars")
    chunks = chunk_message(big, limit=3800)
    print(f"  -> {len(chunks)} chunks; max chunk = {max(len(c) for c in chunks)}")
    assert len(chunks) > 1, "an oversized message must split"
    assert all(len(c) <= 3800 for c in chunks), "every chunk within the limit"
    # nothing lost: rejoining reproduces the lines
    assert sum(c.count("line ") for c in chunks) == 300


def test_pathological_long_line_hard_split():
    """A single line longer than the limit is hard-split, never dropped."""
    one_line = "z" * 9000
    chunks = chunk_message(one_line, limit=3800)
    print(f"  9000-char single line -> {len(chunks)} chunks")
    assert len(chunks) == 3
    assert all(len(c) <= 3800 for c in chunks)
    assert "".join(chunks) == one_line, "hard-split must lose nothing"


def test_send_chunked_calls_send_per_chunk():
    """send_chunked hands every chunk to the injected send function."""
    big = NL.join(f"row {i} " + "y" * 80 for i in range(300))
    sent: list[str] = []
    n = send_chunked(big, send=sent.append, limit=3800)
    print(f"  send_chunked -> {n} chunks, {len(sent)} send() calls")
    assert n == len(sent), "send called exactly once per chunk"
    assert n > 1


def test_vault_filename_is_safe():
    """The per-job filename is filesystem-safe and carries verdict+composite."""
    job = {"verdict": "APPLY", "company": "bsport / Paris!!",
           "title": "Senior Ops Manager (Remote)", "composite": 90}
    fname = vault_filename(job)
    print(f"  vault filename: {fname}")
    assert fname.startswith("apply_")
    assert fname.endswith("_90.md")
    assert "/" not in fname and "!" not in fname and "(" not in fname


def test_render_job_markdown_has_frontmatter_and_body():
    """A vault note has YAML frontmatter, a heading, and the verdict line."""
    md = render_job_markdown(_apply_job(1))
    print(f"  markdown note length = {len(md)} chars")
    assert md.startswith("---" + NL)
    assert "verdict: APPLY" in md
    assert "# Operations Manager 1 @ Scaleup1" in md
    assert "81/100 \u2014 APPLY" in md
    assert "## Description" in md


def test_write_vault_files_one_per_job():
    """write_vault_files writes one note per APPLY/MAYBE job via the writer."""
    jobs = [_apply_job(1), _apply_job(2)]
    written: list[tuple[str, str]] = []
    names = write_vault_files(jobs, day_dir="Auto-Screened/2026-05-21",
                              writer=lambda p, t: written.append((p, t)))
    print(f"  wrote {len(names)} vault files: {names}")
    assert len(names) == 2
    assert len(written) == 2
    assert all(p.startswith("Auto-Screened/2026-05-21/") for p, _ in written)
    assert all(t.startswith("---" + NL) for _, t in written)


def _main():
    tests = [
        test_funnel_line_shape,
        test_digest_leads_with_funnel,
        test_digest_lists_apply_and_counts_maybe,
        test_digest_empty_apply,
        test_digest_surfaces_conservation_failure,
        test_digest_surfaces_score_errors,
        test_short_message_one_chunk,
        test_long_message_splits,
        test_pathological_long_line_hard_split,
        test_send_chunked_calls_send_per_chunk,
        test_vault_filename_is_safe,
        test_render_job_markdown_has_frontmatter_and_body,
        test_write_vault_files_one_per_job,
    ]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"PASS  {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"FAIL  {t.__name__} :: {e}")
    print(f"{NL}{len(tests) - failed}/{len(tests)} passed")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    _main()
