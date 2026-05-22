"""
tests/test_normalize.py — Stage 2.

BUILD-PLAN 8b acceptance: a row with no id gets a stable synthetic id;
workplace_type parses remote/hybrid/onsite correctly from fixtures.

Run:  python tests/test_normalize.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.models import RawJob
from core.normalize import normalize, normalize_all, parse_workplace_type


def _raw(**kw):
    base = dict(source="linkedin", title="Operations Manager",
                company="Acme", url="https://linkedin.com/jobs/view/123")
    base.update(kw)
    return RawJob(**base)


def test_missing_external_id_gets_synthetic_stable_id():
    """Empty external_id -> synthetic id; same posting -> same id (Bug 14)."""
    r1 = _raw(external_id=None)
    r2 = _raw(external_id="")          # same posting, empty string id
    c1, c2 = normalize(r1), normalize(r2)
    print(f"  synthetic id : {c1.external_id}  synthetic_flag={c1.synthetic_id}")
    assert c1.synthetic_id is True
    assert c1.external_id.startswith("syn-")
    assert c1.external_id == c2.external_id, "same posting must hash identically"
    # the job is NOT dropped — it has a usable dedup key
    assert c1.key == ("linkedin", c1.external_id)


def test_real_external_id_is_kept():
    """A present external_id is used as-is; synthetic flag stays False."""
    c = normalize(_raw(external_id="4412687258"))
    print(f"  real id      : {c.external_id}  synthetic_flag={c.synthetic_id}")
    assert c.external_id == "4412687258"
    assert c.synthetic_id is False


def test_workplace_type_parsing():
    """remote / hybrid / onsite / unknown parsed from the raw fields."""
    cases = [
        (_raw(title="Operations Manager (Remote)"), "remote"),
        (_raw(location="Berlin, Germany — Hybrid"), "hybrid"),
        (_raw(raw={"is_remote": True}), "remote"),
        (_raw(raw={"location_type": "On-site"}), "onsite"),
        (_raw(description="This is a fully remote role"), "remote"),
        (_raw(description="hybrid remote — 2 days in office"), "hybrid"),
        (_raw(), "unknown"),
        # a falsy is_remote flag must NOT become 'onsite' (Bug 5 care)
        (_raw(raw={"is_remote": False}), "unknown"),
    ]
    for raw, expected in cases:
        got = parse_workplace_type(raw)
        label = (raw.title, raw.location, raw.raw)
        print(f"  {expected:8} <- {label}")
        assert got == expected, f"expected {expected}, got {got} for {label}"


def test_normalize_all_batch():
    """normalize_all maps a batch and every job ends up with a key."""
    raws = [_raw(external_id="1"), _raw(external_id=None),
            _raw(external_id="3")]
    canon = normalize_all(raws)
    print(f"  batch -> {len(canon)} canonical jobs, "
          f"keys all set = {all(c.external_id for c in canon)}")
    assert len(canon) == 3
    assert all(c.external_id for c in canon)
    assert canon[1].synthetic_id is True


def _main():
    tests = [test_missing_external_id_gets_synthetic_stable_id,
             test_real_external_id_is_kept,
             test_workplace_type_parsing,
             test_normalize_all_batch]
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
