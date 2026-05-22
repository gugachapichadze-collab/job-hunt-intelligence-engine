"""
tests/test_golden.py — Step 9 calibration gate.

Runs the REAL v4 scorer (core.score.score_job -> core.gate.gate_job) against
the golden-set fixtures and asserts the engine still produces the
hand-verified verdicts. This is the gate every future rubric change must
pass: a golden-set miss is a real scoring bug, not noise.

The set is 18 fixtures (Option A, 2026-05-21):
  - 12 real JDs, full descriptions, hand-verified verdicts.
  - 6 synthetic gate-isolation JDs, each expecting REJECT via one hard gate.

Two assertions, BOTH must hold for the suite to pass:
  (a) verdict match >= 90% of fixtures.
  (b) ZERO false-REJECTs — no fixture whose accepted verdicts are APPLY/MAYBE
      may come back REJECT. A false REJECT is the catastrophic error: the
      engine killing a real match. (the candidate's overriding golden-set principle.)

COST: this calls the live Anthropic API once per fixture (18 calls — Haiku,
prompt-cached). Top up API credits before running.

Run:  python tests/test_golden.py
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

GOLDEN_DIR = Path(__file__).resolve().parent / "golden_set"
CONFIG_DIR = ROOT / "config"
ENV_PATH = Path.home() / ".config" / "jobhunt" / ".env"
DESC_MARKER = "# --- FULL DESCRIPTION BELOW ---"
MATCH_THRESHOLD = 0.90


# ── the answer key ──────────────────────────────────────────────
# slug -> (expected_verdict, accepted_verdicts)
# accepted_verdicts is the set that counts as a match. Most fixtures have a
# crisp single verdict. Three are genuinely APPLY/MAYBE-ambiguous and accept
# either (REJECT is never acceptable for any of them):
#   persona — US-business-hours role; that gate is now disabled, scores on merit.
#   maltego — Senior Partner Manager; adjacent archetype for an ops profile.
#   msig    — Operational Excellence Consultant; core-fit archetype, insurance
#             domain pulls it down — composite lands ~72, on the APPLY/MAYBE line.
# (golden runs #1-2, 2026-05-21.)
ANSWER_KEY: "dict[str, tuple[str, frozenset]]" = {
    # ── 12 real JDs ──
    "bsport_ai_automation_ops":         ("APPLY",  frozenset({"APPLY"})),
    "personio_ai_ops_specialist":       ("APPLY",  frozenset({"APPLY"})),
    "remote_lifecycle_ops_lead":        ("MAYBE",  frozenset({"MAYBE"})),
    "flyboard_ai_implementation":       ("APPLY",  frozenset({"APPLY"})),
    "fever_business_ops_manager":       ("REJECT", frozenset({"REJECT"})),
    "persona_project_manager_remote":   ("MAYBE",  frozenset({"MAYBE", "APPLY"})),
    "maltego_senior_partner_manager":   ("MAYBE",  frozenset({"MAYBE", "APPLY"})),
    "arxada_ai_governance_program_ops": ("APPLY",  frozenset({"APPLY"})),
    "tabby_ai_transformation_people":   ("MAYBE",  frozenset({"MAYBE"})),
    "msig_operational_excellence":      ("MAYBE",  frozenset({"MAYBE", "APPLY"})),
    "preply_localization_ops":          ("MAYBE",  frozenset({"MAYBE"})),
    "palta_project_manager":            ("MAYBE",  frozenset({"MAYBE"})),
    # ── 6 synthetic gate-isolation JDs (all expect REJECT) ──
    "synthetic_stem_required":          ("REJECT", frozenset({"REJECT"})),
    "synthetic_german_required":        ("REJECT", frozenset({"REJECT"})),
    "synthetic_bundled_language":       ("REJECT", frozenset({"REJECT"})),
    "synthetic_pmp_prince2_required":   ("REJECT", frozenset({"REJECT"})),
    "synthetic_contractor_only":        ("REJECT", frozenset({"REJECT"})),
    "synthetic_onsite_frankfurt":       ("REJECT", frozenset({"REJECT"})),
}


# ── pure helpers (no engine imports — offline-testable) ─────────
def parse_fixture(path: Path) -> "tuple[str, str]":
    """Return (title, description) for one fixture file.

    A fixture is a '#'-prefixed header block, the DESC_MARKER line, then a
    blank line, then the full JD text. title is the first non-empty body
    line — it is the job title in every fixture, real and synthetic.
    """
    text = path.read_text(encoding="utf-8")
    if DESC_MARKER in text:
        body = text.split(DESC_MARKER, 1)[1]
    else:
        body = "\n".join(ln for ln in text.splitlines()
                         if not ln.lstrip().startswith("#"))
    body = body.strip()
    if not body:
        raise ValueError(f"fixture has no description body: {path.name}")
    title = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")
    return title, body


def evaluate(results: list) -> dict:
    """Score a completed run. results: list of dicts with keys
    slug, expected, accept, got, status. Returns a summary dict."""
    total = len(results)
    match_slugs = {r["slug"] for r in results
                   if r["status"] == "ok" and r["got"] in r["accept"]}
    matches = [r for r in results if r["slug"] in match_slugs]
    misses = [r for r in results if r["slug"] not in match_slugs]
    false_rejects = [r for r in results
                     if r["status"] == "ok" and r["got"] == "REJECT"
                     and "REJECT" not in r["accept"]]
    errors = [r for r in results if r["status"] != "ok"]
    match_rate = (len(match_slugs) / total) if total else 0.0
    passed = total > 0 and match_rate >= MATCH_THRESHOLD and not false_rejects
    return {"total": total, "matches": len(match_slugs), "matched": matches,
            "misses": misses, "false_rejects": false_rejects,
            "errors": errors, "match_rate": match_rate, "passed": passed}


def _looks_like_key(value: str) -> bool:
    """A real Anthropic key starts 'sk-ant-' and is ~100+ chars. This rejects
    obvious placeholders such as the literal 'sk-ant-...'."""
    return value.startswith("sk-ant-") and len(value) >= 40


def _read_api_key() -> str:
    """Resolve ANTHROPIC_API_KEY.

    The ~/.config/jobhunt/.env file is preferred over the process environment,
    so a stale exported shadow variable cannot win over the configured key
    (the old engine's load_dotenv(override=True) fix). Returns the first
    source that looks like a real key; if none do, returns the first
    non-empty value so the caller can report the bad one.
    """
    found = []  # list of (source, value)
    if ENV_PATH.is_file():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):]
            name, sep, value = line.partition("=")
            if sep and name.strip() == "ANTHROPIC_API_KEY":
                v = value.strip().strip('"').strip("'")
                if v:
                    found.append(("file", v))
                break
    env = (os.environ.get("ANTHROPIC_API_KEY") or "").strip()
    if env:
        found.append(("env", env))
    for _src, val in found:
        if _looks_like_key(val):
            return val
    return found[0][1] if found else ""


# ── the live run ────────────────────────────────────────────────
def run_golden() -> int:
    # heavy imports kept local so the pure helpers above stay offline-testable
    try:
        import anthropic
    except ImportError:
        print("SETUP ERROR: the 'anthropic' package is not installed "
              "(pip install anthropic).")
        return 2

    from config.loader import load_config
    from core.models import CanonicalJob, ScoreError
    from core.score import (MODEL, CreditExhaustedError, build_system_prompt,
                            load_cv, make_anthropic_caller, score_job)
    from core.gate import gate_job

    fixtures = sorted(GOLDEN_DIR.glob("*.txt"))
    found = {f.stem for f in fixtures}
    expected = set(ANSWER_KEY)
    if found != expected:
        missing = sorted(expected - found)
        extra = sorted(found - expected)
        if missing:
            print(f"SETUP ERROR: answer-key slugs with no fixture file: {missing}")
        if extra:
            print(f"SETUP ERROR: fixture files with no answer-key entry: {extra}")
        return 2

    api_key = _read_api_key()
    if not api_key:
        print(f"SETUP ERROR: ANTHROPIC_API_KEY not found in {ENV_PATH} "
              f"or the environment.")
        return 2
    if not _looks_like_key(api_key):
        print(f"SETUP ERROR: the resolved ANTHROPIC_API_KEY looks invalid "
              f"(length {len(api_key)}, starts {api_key[:8]!r}). A real key "
              f"is ~100+ chars beginning 'sk-ant-api03-'. Replace the "
              f"placeholder in {ENV_PATH}, and clear any stale "
              f"ANTHROPIC_API_KEY exported in your shell.")
        return 2

    config = load_config()
    profile, rubric = config["profile"], config["rubric"]
    cv_text = load_cv(CONFIG_DIR / "cv.md")
    system_prompt = build_system_prompt(cv_text)
    client = anthropic.Anthropic(api_key=api_key)
    call_model = make_anthropic_caller(client, system_prompt)

    print(f"\nGolden set: {len(fixtures)} fixtures — calling the live scorer "
          f"(model {MODEL}).")
    print(f"{'slug':36} {'exp':>7} {'got':>7}  {'composite f/r/s':<21} result")
    print("-" * 78)

    results: list = []
    try:
        for path in fixtures:
            slug = path.stem
            exp, accept = ANSWER_KEY[slug]
            title, description = parse_fixture(path)
            job = CanonicalJob(
                source="golden", external_id=slug, title=title,
                company="", location="", url="", description=description,
            )
            score = score_job(job, call_model)
            if isinstance(score, ScoreError):
                detail = score.detail or score.reason
                results.append({"slug": slug, "expected": exp, "accept": accept,
                                "got": "ERROR", "status": "score_error",
                                "reasons": [score.reason], "detail": detail})
                print(f"{slug:36} {exp:>7} {'ERROR':>7}  {'':<21} !! {detail}")
                time.sleep(0.3)
                continue
            gated = gate_job(score, profile, rubric)
            got = gated.verdict
            ok = got in accept
            if got == "REJECT" and "REJECT" not in accept:
                tag = "FALSE-REJECT"
            else:
                tag = "ok" if ok else "MISS"
            results.append({"slug": slug, "expected": exp, "accept": accept,
                            "got": got, "status": "ok",
                            "reasons": list(gated.reasons)})
            hint = ""
            if not ok and gated.reasons:
                hint = "  <- " + "; ".join(gated.reasons[:2])
            scores = (f"c={gated.composite:>3} "
                      f"f{gated.fit}/r{gated.realistic}/s{gated.strategic}")
            print(f"{slug:36} {exp:>7} {got:>7}  {scores:<21} {tag}{hint}")
            time.sleep(0.3)
    except CreditExhaustedError as e:
        print(f"\nABORTED: Anthropic credit exhausted — {e}")
        print("Top up credits and re-run.")
        return 2

    s = evaluate(results)
    print("-" * 78)
    print(f"match {s['matches']}/{s['total']} = {s['match_rate'] * 100:.1f}%  "
          f"(threshold {MATCH_THRESHOLD * 100:.0f}%)")

    if s["false_rejects"]:
        print(f"\nFALSE-REJECTS ({len(s['false_rejects'])}) — CATASTROPHIC, "
              f"a real match was killed:")
        for r in s["false_rejects"]:
            print(f"  {r['slug']}: expected {r['expected']}, got REJECT  <- "
                  f"{'; '.join(r.get('reasons') or [])}")

    fr_slugs = {r["slug"] for r in s["false_rejects"]}
    other = [r for r in s["misses"] if r["slug"] not in fr_slugs]
    if other:
        print(f"\nOther misses ({len(other)}):")
        for r in other:
            extra = ""
            if r.get("status") == "score_error" and r.get("detail"):
                extra = f"  <- {r['detail']}"
            print(f"  {r['slug']}: expected {r['expected']}, got {r['got']} "
                  f"({r['status']}){extra}")

    print()
    if s["passed"]:
        print("PASS  golden set — verdict match >= 90% and zero false-rejects.")
        return 0
    print("FAIL  golden set — investigate every miss before proceeding.")
    return 1


if __name__ == "__main__":
    sys.exit(run_golden())
