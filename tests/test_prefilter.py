"""
tests/test_prefilter.py — Stage 4.

BUILD-PLAN 8d acceptance: junk titles killed; the four formerly-killed
ops-adjacent titles now PASS to scoring (Bugs 2, 20).

Run:  python tests/test_prefilter.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.models import CanonicalJob
from core.prefilter import PROTECTED_TITLES, prefilter, prefilter_one


def _job(title):
    return CanonicalJob(source="linkedin", external_id="x",
                        title=title, company="Acme")


JUNK = [
    "Warehouse Operative",
    "Forklift Driver",
    "Delivery Driver",
    "Registered Nurse",
    "Welder",
    "Line Cook",
    "Barista",
    "Security Guard",
    "Software Engineer",
    "Senior Frontend Developer",
    "Data Scientist",
]

# ops-adjacent — must SURVIVE prefilter (the scorer judges these)
OPS_ADJACENT = [
    "Customer Experience Manager",
    "Program Manager",
    "Transformation Manager",
    "Product Operations Manager",
    "Operations Manager",
    "Chief of Staff",
    "Head of Operations",
    "Continuous Improvement Manager",
    "Founder's Associate",
    "AI Operations Lead",
    "Implementation Manager",
    "Customer Operations Lead",
]


def test_junk_titles_are_killed():
    """Unambiguous non-jobs are killed, each with a reason."""
    batch = prefilter([_job(t) for t in JUNK])
    print(f"  {len(JUNK)} junk titles -> {batch.kill_count} killed")
    assert batch.kill_count == len(JUNK), \
        f"all junk must be killed; survivors: " \
        f"{[s.title for s in batch.survivors]}"
    for k in batch.killed:
        assert k.reason, "every kill must carry a reason for the ledger"


def test_ops_adjacent_titles_survive():
    """
    THE BUG 2 / 20 REGRESSION.
    Ops-adjacent titles must pass prefilter to reach the AI scorer.
    """
    batch = prefilter([_job(t) for t in OPS_ADJACENT])
    survivors = {s.title for s in batch.survivors}
    killed = [k.job.title for k in batch.killed]
    print(f"  {len(OPS_ADJACENT)} ops-adjacent -> {len(survivors)} survived, "
          f"killed={killed}")
    assert batch.kill_count == 0, \
        f"ops-adjacent titles were killed (Bug 2/20 regression): {killed}"
    assert survivors == set(OPS_ADJACENT)


def test_protected_titles_never_match():
    """The explicit PROTECTED_TITLES list must never be prefiltered."""
    for title in PROTECTED_TITLES:
        res = prefilter_one(_job(title))
        print(f"  protected: {title:32} killed={res.killed}")
        assert res.killed is False, f"protected title killed: {title}"


def test_mixed_batch_splits_correctly():
    """A mixed batch splits into the right survivors and kills."""
    jobs = [_job("Operations Manager"), _job("Forklift Driver"),
            _job("Chief of Staff"), _job("Line Cook")]
    batch = prefilter(jobs)
    print(f"  mixed batch -> survivors={[s.title for s in batch.survivors]}, "
          f"killed={[k.job.title for k in batch.killed]}")
    assert len(batch.survivors) == 2
    assert batch.kill_count == 2
    assert {s.title for s in batch.survivors} == {"Operations Manager",
                                                  "Chief of Staff"}


def _main():
    tests = [test_junk_titles_are_killed,
             test_ops_adjacent_titles_survive,
             test_protected_titles_never_match,
             test_mixed_batch_splits_correctly]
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
