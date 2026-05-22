"""
tests/test_score.py — Stage 6, fully offline (no API calls).

BUILD-PLAN 8e acceptance: mock the API — a clean response parses; a
double-fault yields a ScoreError object, not None, not a crash.

The load-bearing guarantee here is Bug 13: score_job NEVER returns None.
Every failure mode is exercised and asserted to yield a ScoreError.

Run:  python tests/test_score.py
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.models import CanonicalJob, ScoreError, ScoreResult
from core.score import (CreditExhaustedError, build_system_prompt,
                        build_user_message, score_job)


def _job():
    return CanonicalJob(
        source="linkedin", external_id="4412687258",
        title="Operations Manager", company="bsport",
        location="Barcelona, Spain", url="https://linkedin.com/jobs/view/4412687258",
        description="We are hiring an Operations Manager to build process "
                    "excellence and KPI governance for a Series B scaleup.")


def _valid_structured(**overrides):
    """A complete, schema-valid tool_use input dict."""
    base = {
        "language_requirement": "english_only_or_unspecified",
        "all_required_languages": ["english"],
        "location_constraint": "barcelona_or_remote_spain",
        "onsite_days_per_week": None,
        "office_city": "barcelona",
        "employment_type": "employee_full_time",
        "primary_archetype": "operations_generalist",
        "seniority_actual": "manager_team_2_to_5",
        "team_management_required": True,
        "p_and_l_responsibility_required": False,
        "stem_degree_explicitly_required": False,
        "specific_certifications_required": [],
        "specific_tools_deep_mastery_required": [],
        "asymmetric_advantage_signals": ["scaleup_under_100_employees"],
        "fit_score": 80,
        "realistic_score": 60,
        "strategic_score": 75,
        "confidence": 0.85,
        "reasoning_pro": ["Strong ops/process fit", "Barcelona-based"],
        "reasoning_con": ["Team management required"],
        "matched_strengths": ["DMAIC", "KPI governance"],
        "flagged_gaps": [],
        "inferred_industry": "saas",
        "inferred_company_size": "scaleup_50_to_500",
    }
    base.update(overrides)
    return base


def test_clean_response_parses():
    """A valid tool_use dict -> ScoreResult with raw axes + structured fields."""
    result = score_job(_job(), call_model=lambda _msg: _valid_structured())
    print(f"  clean -> {type(result).__name__} fit={result.fit_score} "
          f"real={result.realistic_score} strat={result.strategic_score} "
          f"verdict={result.verdict}")
    assert isinstance(result, ScoreResult)
    assert (result.fit_score, result.realistic_score,
            result.strategic_score) == (80, 60, 75)
    assert result.confidence == 0.85
    assert result.primary_archetype == "operations_generalist"
    # Stage 6 must NOT compute these — gate.py does
    assert result.composite is None, "score.py must not compute composite"
    assert result.verdict is None, "score.py must not compute verdict"
    # the full extraction is carried for gate.py
    assert result.structured_fields["stem_degree_explicitly_required"] is False
    assert result.structured_fields["all_required_languages"] == ["english"]


def test_list_field_coercion():
    """A list field returned as a bare string is coerced to a list."""
    result = score_job(
        _job(),
        call_model=lambda _m: _valid_structured(reasoning_con="single concern"))
    print(f"  reasoning_con coerced -> {result.reasoning_con!r}")
    assert isinstance(result, ScoreResult)
    assert result.reasoning_con == ["single concern"]


def test_retry_then_success():
    """A transient failure on attempt 1 is retried; attempt 2 succeeds."""
    calls = {"n": 0}

    def flaky(_msg):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ConnectionError("transient network blip")
        return _valid_structured(fit_score=70)

    result = score_job(_job(), call_model=flaky)
    print(f"  retry -> {type(result).__name__} after {calls['n']} calls, "
          f"fit={result.fit_score}")
    assert isinstance(result, ScoreResult)
    assert result.fit_score == 70
    assert calls["n"] == 2, "must retry exactly once before succeeding"


def test_double_fault_returns_scoreerror():
    """
    THE BUG 13 TEST.
    The API fails on both attempts -> score_job returns a ScoreError object.
    NOT None. NOT an exception escaping. The job is accounted for.
    """
    def always_fails(_msg):
        raise RuntimeError("API down")

    result = score_job(_job(), call_model=always_fails)
    print(f"  double-fault -> {type(result).__name__}: {result.reason}")
    assert result is not None, "score_job returned None — Bug 13 NOT fixed"
    assert isinstance(result, ScoreError), \
        f"expected ScoreError, got {type(result).__name__}"
    assert result.is_error is True
    assert "RuntimeError" in (result.detail or "")


def test_score_job_never_returns_none():
    """
    Bug 13, exhaustively: every failure shape yields a ScoreError,
    never None, never a crash.
    """
    cases = {
        "always raises": lambda _m: (_ for _ in ()).throw(RuntimeError("boom")),
        "returns None": lambda _m: None,
        "returns a string": lambda _m: "not a dict",
        "returns empty dict": lambda _m: {},
        "missing axis scores": lambda _m: {"confidence": 0.9},
        "non-numeric score": lambda _m: _valid_structured(fit_score="high"),
    }
    for label, call_model in cases.items():
        result = score_job(_job(), call_model=call_model)
        print(f"  {label:22} -> {type(result).__name__}")
        assert result is not None, f"[{label}] returned None — Bug 13"
        assert isinstance(result, ScoreError), \
            f"[{label}] expected ScoreError, got {type(result).__name__}"


def test_credit_exhaustion_propagates():
    """
    CreditExhaustedError is a run-level abort — it must propagate out of
    score_job, NOT be swallowed into a per-job ScoreError (that would
    silently mark every remaining job as a scoring failure).
    """
    def credit_dead(_msg):
        raise CreditExhaustedError("your credit balance is too low")

    raised = False
    try:
        score_job(_job(), call_model=credit_dead)
    except CreditExhaustedError:
        raised = True
    print(f"  credit exhaustion propagated = {raised}")
    assert raised, "CreditExhaustedError must propagate, not become ScoreError"


def test_build_user_message_carries_full_jd():
    """The per-job message includes title, company and the full description."""
    msg = build_user_message(_job())
    print(f"  user message length = {len(msg)} chars")
    assert "Operations Manager" in msg
    assert "bsport" in msg
    assert "process excellence and KPI governance" in msg
    assert "score_job_match tool" in msg


def test_system_prompt_wraps_cv():
    """build_system_prompt places the CV between the rubric head and tail."""
    prompt = build_system_prompt("CANDIDATE_CV_MARKER")
    print(f"  system prompt length = {len(prompt)} chars")
    assert "CANDIDATE_CV_MARKER" in prompt
    assert prompt.index("=== CANDIDATE CV ===") < prompt.index("CANDIDATE_CV_MARKER")
    assert prompt.index("CANDIDATE_CV_MARKER") < prompt.index("=== END CV ===")
    assert "DIMENSION 1: FIT" in prompt


def _main():
    tests = [test_clean_response_parses,
             test_list_field_coercion,
             test_retry_then_success,
             test_double_fault_returns_scoreerror,
             test_score_job_never_returns_none,
             test_credit_exhaustion_propagates,
             test_build_user_message_carries_full_jd,
             test_system_prompt_wraps_cv]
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
