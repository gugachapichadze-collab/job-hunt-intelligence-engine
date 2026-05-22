"""
tests/test_gate.py — Stage 7, fully offline (no API, no DB).

BUILD-PLAN 8f acceptance, the four load-bearing cases:
  - Berlin on-site role        -> soft-penalised, NOT gated   (Bug 21)
  - Mainz on-site role         -> hard-gated                  (Bug 21)
  - German-required role       -> hard-gated                  (language)
  - bundled "German and English" -> hard-gated                (Bug 11)

Plus coverage of the verdict math (correct 0.35/0.30/0.35 weights),
the soft penalties, and the credential / STEM / contractor gates.

Run:  python tests/test_gate.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.gate import GatedResult, compute_verdict, gate_job
from core.models import ScoreResult


# ── fixtures ─────────────────────────────────────────────────────────────────

# profile.yaml, as Step 4 encoded it.
PROFILE = {
    "home_city": "barcelona",
    "relocation_cities": ["berlin", "munich", "amsterdam",
                          "dublin", "madrid", "lisbon", "stockholm"],
    "relocation_soft_penalty": 12,
    "salary_floor_eur": 30000,
    "salary_target_band": [35000, 65000],
    "languages_fluent": ["english"],
    "languages_blocking_if_required": ["german", "french", "dutch", "catalan"],
    "anchor_titles": ["operations manager", "continuous improvement manager"],
    "hard_exclusions": ["sap_deep", "salesforce_deep",
                        "six_sigma_black_belt", "pmp", "prince2"],
}

# rubric.yaml, the CORRECTED Step-8f version (weights 0.35/0.30/0.35).
RUBRIC = {
    "scoring_logic_version": "v4.0.0",
    "weights": {"fit": 0.35, "realistic": 0.30, "strategic": 0.35},
    "thresholds": {
        "apply": {"composite_min": 72, "realistic_min": 55},
        "maybe": {"composite_min": 55},
    },
    "hard_gates": {
        "language_required": {"enabled": True},
        "location_onsite_outside_scope": {"enabled": True},
        "credential_required": {"enabled": True},
        "stem_degree_required": {"enabled": True},
        "contractor_only": {"enabled": True},
        "non_eu_business_hours": {"enabled": True},
    },
    "soft_penalties": {
        "team_management_required": 3,
        "adjacent_archetype_primary": 4,
        "adjacent_archetype_secondary": 2,
        "enterprise_scale_gap": 4,
        "salary_below_floor": 6,
    },
}


def _extraction(**overrides):
    """A complete, clean structured-extraction dict — no gate, no penalty."""
    base = {
        "language_requirement": "english_only_or_unspecified",
        "all_required_languages": ["english"],
        "location_constraint": "remote_eu_no_constraint",
        "onsite_days_per_week": None,
        "office_city": None,
        "employment_type": "employee_full_time",
        "primary_archetype": "operations_generalist",
        "seniority_actual": "manager_team_2_to_5",
        "team_management_required": False,
        "p_and_l_responsibility_required": False,
        "stem_degree_explicitly_required": False,
        "min_years_experience_required": None,
        "specific_certifications_required": [],
        "specific_tools_deep_mastery_required": [],
        "asymmetric_advantage_signals": [],
        "applicant_count_visible": None,
        "salary_min_eur_annual": None,
        "inferred_industry": "saas",
        "inferred_company_size": "scaleup_50_to_500",
    }
    base.update(overrides)
    return base


def _score(fit=75, real=65, strat=70, confidence=0.85, **extraction_overrides):
    return ScoreResult(
        fit_score=fit, realistic_score=real, strategic_score=strat,
        confidence=confidence,
        primary_archetype=extraction_overrides.get("primary_archetype",
                                                   "operations_generalist"),
        structured_fields=_extraction(**extraction_overrides),
    )


# ── BUILD-PLAN 8f acceptance — the four load-bearing cases ──────────────────

def test_berlin_onsite_soft_penalised_not_gated():
    """
    Bug 21. An on-site role in Berlin — a relocation city — must be
    SOFT-penalised, never hard-gated. The gate must agree with the
    candidate's stated relocation appetite.
    """
    score = _score(
        location_constraint="hybrid_specific_office",
        onsite_days_per_week=3,
        office_city="berlin",
    )
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  Berlin on-site -> gated={r.gated} verdict={r.verdict} "
          f"reasons={r.reasons}")
    assert r.gated is False, "Berlin on-site must NOT be hard-gated (Bug 21)"
    assert any("relocation city" in s for s in r.reasons), \
        "Berlin on-site must carry the relocation soft penalty"
    # strategic axis dropped by exactly relocation_soft_penalty (12)
    assert r.strategic == 70 - 12


def test_mainz_onsite_hard_gated():
    """
    Bug 21. An on-site role in Mainz — neither home nor a relocation
    city — IS a hard gate.
    """
    score = _score(
        location_constraint="hybrid_specific_office",
        onsite_days_per_week=4,
        office_city="mainz",
    )
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  Mainz on-site -> gated={r.gated} verdict={r.verdict} "
          f"reasons={r.reasons}")
    assert r.gated is True, "Mainz on-site must be hard-gated"
    assert r.verdict == "REJECT"
    assert any("location_gate" in s and "mainz" in s for s in r.reasons)


def test_german_required_hard_gated():
    """A role hard-requiring German is gated on the language_requirement enum."""
    score = _score(language_requirement="german_required")
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  German required -> gated={r.gated} reasons={r.reasons}")
    assert r.gated is True
    assert r.verdict == "REJECT"
    assert any("language_gate" in s and "german" in s for s in r.reasons)


def test_bundled_german_and_english_hard_gated():
    """
    Bug 11. "Fluent in German and English" — the single-enum field reads
    english_only, but all_required_languages carries both. The bundled
    array must be checked, and German must gate.
    """
    score = _score(
        language_requirement="english_only_or_unspecified",   # enum misses it
        all_required_languages=["german", "english"],          # array catches it
    )
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  bundled German+English -> gated={r.gated} reasons={r.reasons}")
    assert r.gated is True, "bundled German must be caught (Bug 11)"
    assert r.verdict == "REJECT"
    assert any("bundled_required" in s and "german" in s for s in r.reasons)


# ── location: home city and remote must NOT gate or penalise ────────────────

def test_barcelona_onsite_no_gate_no_penalty():
    """On-site in Barcelona — the home city — is neither gated nor penalised."""
    score = _score(
        location_constraint="hybrid_specific_office",
        onsite_days_per_week=5,
        office_city="barcelona",
    )
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  Barcelona on-site -> gated={r.gated} reasons={r.reasons}")
    assert r.gated is False
    assert not any("location" in s for s in r.reasons)
    assert r.strategic == 70, "home-city on-site must not move the strategic axis"


# ── credential / STEM / contractor gates ────────────────────────────────────

def test_pmp_required_hard_gated():
    """A role requiring PMP is gated — PMP is in profile.hard_exclusions."""
    score = _score(specific_certifications_required=["pmp"])
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  PMP required -> gated={r.gated} reasons={r.reasons}")
    assert r.gated is True
    assert any("credential_gate" in s and "pmp" in s for s in r.reasons)


def test_stem_degree_hard_gated():
    """A STEM-degree hard requirement gates."""
    score = _score(stem_degree_explicitly_required=True)
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  STEM required -> gated={r.gated} reasons={r.reasons}")
    assert r.gated is True
    assert any("stem_degree_gate" in s for s in r.reasons)


def test_contractor_only_hard_gated():
    """A contractor-only role gates on employment_type."""
    score = _score(employment_type="contractor_or_b2b_only")
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  contractor-only -> gated={r.gated} reasons={r.reasons}")
    assert r.gated is True
    assert any("employment_gate" in s for s in r.reasons)


def test_multi_violation_collects_all_reasons():
    """A job that trips several gates records EVERY reason (v3.1.7 behaviour)."""
    score = _score(
        language_requirement="french_required",
        stem_degree_explicitly_required=True,
        specific_certifications_required=["prince2"],
    )
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  multi-violation -> {len(r.reasons)} reasons: {r.reasons}")
    assert r.gated is True
    assert len(r.reasons) >= 3, "every gate violation must be recorded"


# ── verdict math — the corrected 0.35/0.30/0.35 weights ─────────────────────

def test_composite_uses_correct_weights():
    """composite = round(fit*0.35 + real*0.30 + strat*0.35)."""
    composite, verdict = compute_verdict(80, 60, 75, 0.85, RUBRIC)
    # 80*0.35 + 60*0.30 + 75*0.35 = 28 + 18 + 26.25 = 72.25 -> rounds to 72
    expected = round(80 * 0.35 + 60 * 0.30 + 75 * 0.35)   # = 72
    print(f"  composite(80,60,75) = {composite} (expected {expected})")
    assert composite == expected == 72
    assert verdict == "APPLY", "72 composite + 60 real clears APPLY (72/55)"


def test_apply_needs_both_thresholds():
    """A high composite with realistic below 55 cannot be APPLY."""
    composite, verdict = compute_verdict(95, 50, 95, 0.9, RUBRIC)
    print(f"  composite={composite} real=50 -> verdict={verdict}")
    assert verdict == "MAYBE", "real<55 blocks APPLY even at high composite"


def test_low_confidence_demotes_apply():
    """Confidence below 0.5 demotes an APPLY verdict to MAYBE."""
    composite, verdict = compute_verdict(85, 70, 85, 0.4, RUBRIC)
    print(f"  composite={composite} confidence=0.4 -> verdict={verdict}")
    assert verdict == "MAYBE", "confidence<0.5 must demote APPLY"


def test_clean_job_passes_to_apply():
    """A strong, clean job with no gate and no penalty lands APPLY."""
    score = _score(fit=85, real=72, strat=80)
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  clean strong job -> composite={r.composite} verdict={r.verdict}")
    assert r.gated is False
    assert r.verdict == "APPLY"
    assert r.reasons == [], "a clean job carries no penalty reasons"


# ── soft penalties move scores without gating ───────────────────────────────

def test_adjacent_archetype_soft_penalty():
    """An adjacent archetype (RevOps) is penalised, not gated."""
    score = _score(fit=80, real=70, strat=70,
                    primary_archetype="sales_operations_or_revops")
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  RevOps archetype -> gated={r.gated} fit={r.fit} real={r.realistic} "
          f"reasons={r.reasons}")
    assert r.gated is False
    assert r.fit == 80 - 4, "adjacent archetype: -4 fit"
    assert r.realistic == 70 - 2, "adjacent archetype: -2 real"


def test_salary_below_floor_penalised():
    """A posted salary below the floor takes the configured strategic penalty."""
    score = _score(fit=80, real=70, strat=70, salary_min_eur_annual=24000)
    r = gate_job(score, PROFILE, RUBRIC)
    print(f"  salary 24k -> strat={r.strategic} reasons={r.reasons}")
    assert r.gated is False
    assert r.strategic == 70 - 6, "salary below floor: -6 strat"


# ── 2026-05-22 fixes: extended language gate + lowered years ceiling ─────

# A profile with the post-2026-05-22 blocking-language list. Separate from
# PROFILE so the four original 8f cases stay frozen on their fixture.
PROFILE_EXTENDED_LANGS = dict(
    PROFILE,
    languages_blocking_if_required=[
        "german", "french", "dutch", "catalan", "swedish", "italian",
        "portuguese", "danish", "norwegian", "finnish", "polish", "czech",
    ],
)


def test_swedish_required_hard_gated():
    """
    2026-05-22. A Stockholm role requiring Swedish must hard-gate. The
    language_requirement enum has no 'swedish' value, so this is caught
    via the all_required_languages bundled array (Bug 11 path) once
    swedish is in profile.languages_blocking_if_required.
    """
    score = _score(all_required_languages=["swedish", "english"])
    r = gate_job(score, PROFILE_EXTENDED_LANGS, RUBRIC)
    print(f"  Swedish required -> gated={r.gated} reasons={r.reasons}")
    assert r.gated is True, "Swedish-required role must be hard-gated"
    assert r.verdict == "REJECT"
    assert any("swedish" in s for s in r.reasons)


def test_italian_required_hard_gated():
    """2026-05-22. An Italian-required role (e.g. Milan) hard-gates."""
    score = _score(all_required_languages=["italian", "english"])
    r = gate_job(score, PROFILE_EXTENDED_LANGS, RUBRIC)
    print(f"  Italian required -> gated={r.gated} reasons={r.reasons}")
    assert r.gated is True
    assert any("italian" in s for s in r.reasons)


def test_english_only_still_not_gated_under_extended_langs():
    """The extended blocking list must NOT gate a plain English-only role."""
    score = _score(all_required_languages=["english"])
    r = gate_job(score, PROFILE_EXTENDED_LANGS, RUBRIC)
    print(f"  English-only -> gated={r.gated}")
    assert r.gated is False, "English-only role must never be language-gated"


def test_years_gate_ceiling_is_twelve():
    """
    2026-05-22. YEARS_GATE_CEILING lowered 13 -> 12. A role requiring 13+
    years hard-gates; 12 still passes to merit scoring.
    """
    from core.gate import YEARS_GATE_CEILING
    assert YEARS_GATE_CEILING == 12, "years ceiling must be 12"

    r12 = gate_job(_score(min_years_experience_required=12), PROFILE, RUBRIC)
    r13 = gate_job(_score(min_years_experience_required=13), PROFILE, RUBRIC)
    print(f"  12yr gated={r12.gated}  13yr gated={r13.gated}")
    assert r12.gated is False, "12 years required must pass to scoring"
    assert r13.gated is True, "13 years required must hard-gate"
    assert any("years_gate" in s for s in r13.reasons)


def test_relocation_penalty_configurable():
    """
    2026-05-22. relocation_soft_penalty is read from profile (now 8 in
    production). On-site in a relocation city drops strategic by exactly
    that amount.
    """
    profile_8 = dict(PROFILE, relocation_soft_penalty=8)
    score = _score(strat=78, location_constraint="hybrid_specific_office",
                   onsite_days_per_week=3, office_city="berlin")
    r = gate_job(score, profile_8, RUBRIC)
    print(f"  Berlin on-site, penalty=8 -> strat={r.strategic} "
          f"reasons={r.reasons}")
    assert r.gated is False
    assert r.strategic == 78 - 8, "relocation penalty must be the configured 8"
    assert any("relocation city" in s for s in r.reasons)


def _main():
    tests = [
        # 8f acceptance
        test_berlin_onsite_soft_penalised_not_gated,
        test_mainz_onsite_hard_gated,
        test_german_required_hard_gated,
        test_bundled_german_and_english_hard_gated,
        # location
        test_barcelona_onsite_no_gate_no_penalty,
        # gates
        test_pmp_required_hard_gated,
        test_stem_degree_hard_gated,
        test_contractor_only_hard_gated,
        test_multi_violation_collects_all_reasons,
        # verdict
        test_composite_uses_correct_weights,
        test_apply_needs_both_thresholds,
        test_low_confidence_demotes_apply,
        test_clean_job_passes_to_apply,
        # soft penalties
        test_adjacent_archetype_soft_penalty,
        test_salary_below_floor_penalised,
        # 2026-05-22 fixes
        test_swedish_required_hard_gated,
        test_italian_required_hard_gated,
        test_english_only_still_not_gated_under_extended_langs,
        test_years_gate_ceiling_is_twelve,
        test_relocation_penalty_configurable,
    ]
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
