"""
tests/refetch_golden_set.py — Step 9a (revised): re-fetch FULL job
descriptions for the golden set from the live LinkedIn URLs.

Why this exists: the merged jobs.db stores only the first 2,500 chars of
every description (the v3.1.x truncation, Bug 4). The golden set's answer
key must be set against COMPLETE JD text, so the descriptions are re-fetched
from the original postings.

This reuses core.scrape.fetch_description — the exact LinkedIn guest-endpoint
fetcher the Step 1 spike validated (0.36s/job, 10/10 success) — with the real
requests.get and a real HTML-to-text parser injected.

Honest limitation: these are May 2026 postings. An expired posting returns
nothing; that job is reported as EXPIRED and simply drops out of the golden
set. The script reports the alive/expired split so we know the real set size.

It writes NOTHING to the database. Run once:
    python tests/refetch_golden_set.py
"""

from __future__ import annotations

import html
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests
from core.scrape import fetch_description

# ── the chosen calibration jobs — (url, slug, provisional_bucket) ───────────
# provisional_bucket is NOT the answer key — the verdict is hand-set in
# Step 9b after the full descriptions are read.
CALIBRATION_JOBS = [
    ("https://www.linkedin.com/jobs/view/4412687258", "bsport_ai_automation_ops",         "apply"),
    ("https://www.linkedin.com/jobs/view/4403754809", "personio_ai_ops_specialist",       "apply"),
    ("https://www.linkedin.com/jobs/view/4414559057", "remote_lifecycle_ops_lead",        "apply"),
    ("https://www.linkedin.com/jobs/view/4410575019", "flyboard_ai_implementation",       "apply"),
    ("https://www.linkedin.com/jobs/view/4413043737", "fever_business_ops_manager",       "apply"),
    ("https://www.linkedin.com/jobs/view/4412667613", "persona_project_manager_remote",   "apply"),
    ("https://www.linkedin.com/jobs/view/4410607214", "maltego_senior_partner_manager",   "apply"),
    ("https://www.linkedin.com/jobs/view/4415329436", "arxada_ai_governance_program_ops", "apply"),
    ("https://www.linkedin.com/jobs/view/4379961807", "tabby_ai_transformation_people",   "maybe"),
    ("https://www.linkedin.com/jobs/view/4412930617", "msig_operational_excellence",      "maybe"),
    ("https://www.linkedin.com/jobs/view/4404456636", "preply_localization_ops",          "maybe"),
    ("https://www.linkedin.com/jobs/view/4413550817", "palta_project_manager",            "maybe"),
]

OUT_DIR = Path(__file__).resolve().parent / "golden_set"

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t]+")
_BLANKS_RE = re.compile(r"\n\s*\n+")


def html_to_text(raw_html: str) -> str:
    """Minimal HTML -> text: drop tags, unescape entities, tidy whitespace.

    The LinkedIn guest jobPosting endpoint returns an HTML fragment; this
    is enough to recover clean description text for scoring.
    """
    text = re.sub(r"<\s*br\s*/?>", "\n", raw_html, flags=re.I)
    text = re.sub(r"</\s*(p|li|div|ul|ol)\s*>", "\n", text, flags=re.I)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text)
    text = _BLANKS_RE.sub("\n\n", text)
    return text.strip()


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    print(f"{'slug':38} {'status':>9} {'chars':>7}")
    print("-" * 60)

    alive, expired = [], []
    for url, slug, bucket in CALIBRATION_JOBS:
        desc = fetch_description(url, get_fn=requests.get, parse_fn=html_to_text)
        if desc and len(desc) > 600:        # a real JD is well over 600 chars
            alive.append((slug, len(desc)))
            print(f"{slug:38} {'ALIVE':>9} {len(desc):>7}")
            fixture = (
                f"# GOLDEN FIXTURE — {slug}\n"
                f"# provisional_bucket: {bucket}  (NOT the answer key)\n"
                f"# url: {url}\n"
                f"# description_length: {len(desc)}\n"
                f"# --- FULL DESCRIPTION BELOW ---\n\n"
                f"{desc}\n"
            )
            (OUT_DIR / f"{slug}.txt").write_text(fixture, encoding="utf-8")
        else:
            expired.append(slug)
            print(f"{slug:38} {'EXPIRED':>9} {(len(desc) if desc else 0):>7}")
        time.sleep(2.0)                     # polite spacing between fetches

    print("-" * 60)
    print(f"alive {len(alive)}/{len(CALIBRATION_JOBS)}, "
          f"expired {len(expired)} -> written to {OUT_DIR}")
    if expired:
        print(f"EXPIRED (drop from golden set): {', '.join(expired)}")
    if alive:
        avg = sum(n for _, n in alive) // len(alive)
        print(f"average full-description length: {avg} chars "
              f"(vs the old 2,500 cap)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
