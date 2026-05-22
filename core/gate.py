"""
core/gate.py — Stage 7: hard gates + soft penalties + verdict.

Takes a clean ScoreResult from Stage 6 (raw fit/realistic/strategic axes +
the structured JD extraction) and produces the final GatedResult: composite
score, verdict (APPLY / MAYBE / REJECT), and the list of gate/penalty reasons.

This module ports the v3.1.x scoring brain — apply_hard_gates,
apply_post_ai_checks, compute_verdict — faithfully, with deliberate v4
corrections the architecture requires:

  Bug 21 — location gate.  v3.1.x only hard-gated `non_eu_required` and let
    on-site roles in non-relocation cities through. v4 reads onsite_days_per_week
    + office_city: on-site in home_city -> no penalty; on-site in a
    relocation_cities entry -> no penalty (relocation_soft_penalty is 0);
    on-site anywhere else -> hard gate.

  Bug 11 — bundled-language gate.  v3.1.x checked only the single
    `language_requirement` enum, so "fluent in German and English" slipped
    through (enum got english_only). v4 also checks the all_required_languages
    array against profile.languages_blocking_if_required.

Candidate-specific gate policy (set by the candidate, 2026-05-21):
  - The entry/junior SENIORITY gate is removed. A genuinely junior role is
    no longer auto-rejected; it scores on merit and surfaces as MAYBE/REJECT.
    The AI fit score still reflects that a junior role is a weaker fit for a
    senior candidate — only the auto-kill is gone. (VP/C-level is still gated.)
  - The non-EU business-hours gate is disabled (rubric.yaml). A US-hours role
    scores on merit; the candidate judges the schedule.

Law 2 (no silent failure): every gate and every penalty appends a human-readable
reason string. A gated job is REJECT with reasons, never a silent drop.
Law 6 (configuration is data): thresholds, weights, gate enables, penalty
magnitudes all come from rubric.yaml + profile.yaml — never hard-coded here.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from core.models import ScoreResult


# ── Gate constants — ported verbatim from v3.1.x ─────────────────────────────
# These map the SCORE_JOB_TOOL enum values to gate decisions. They are
# intrinsic to the tool schema (also fixed, in score.py), so they live in
# code, not rubric.yaml — rubric.yaml only toggles whether each gate fires.

BLOCKING_LANGUAGE_ENUMS = {
    # single-language_requirement enum values that hard-gate
    "spanish_native_required",
    "spanish_c1_required",
    "german_required",
    "french_required",
    "dutch_required",
    "catalan_required",
}

BLOCKING_CERT_ENUMS = {
    # v3.1.8: Six Sigma Black Belt is a soft penalty, not a gate.
    "pmp",
    "prince2",
    "acca_or_aca_or_cpa",
    "salesforce_admin",
    "spanish_security_clearance",
}

BLOCKING_TOOL_ENUMS = {
    # v3.1.8: SAP / ERP / Workday are soft penalties. Only deep Salesforce gates.
    "salesforce_5_plus_years",
}

BLOCKING_SENIORITY_ENUMS = {
    # v3.1.11: 'director' removed — director-titled scaleup roles are in-band.
    # 2026-05-21 (maintainer): 'entry_or_intern' removed — junior roles are no longer
    # auto-killed; they score on merit and surface as MAYBE/REJECT. Only
    # VP/C-level remains gated (genuinely out of band for an ops IC/manager).
    "vp_or_c_level",
}

BLOCKING_EMPLOYMENT_ENUMS = {
    "internship_or_trainee",
}

ADJACENT_ARCHETYPE_ENUMS = {
    "product_operations_or_pm",
    "sales_operations_or_revops",
    "customer_success_operations",
    "people_or_hr_operations",
    "marketing_operations",
    "data_analyst_or_bi",
    "engineering_operations_or_sre",
    "finance_or_accounting_operations",
}

SAP_TOOL_ENUMS = {"sap_s4hana", "sap_fi_co", "sap_mm_sd"}
ERP_TOOL_ENUMS = {"netsuite", "workday_hcm", "oracle_erp"}

# v3.1.11 years gate: a stated minimum strictly above this is a hard gate.
# 2026-05-22: lowered 13 -> 12. The candidate has 9 years; a role demanding
# 12+ is a 3-year gap, the realistic ceiling before a recruiter knockout
# question kills the application anyway. 10-12 still pass to merit scoring.
YEARS_GATE_CEILING = 12


@dataclass
class GatedResult:
    """Stage-7 output: the final scored verdict for one job.

    fit/realistic/strategic are the *post-penalty* axis scores (0-100).
    composite is the rounded weighted blend. verdict is the terminal call.
    gated is True when a hard gate fired. reasons holds every gate and
    penalty explanation, in firing order — this is what the ledger records.
    """
    fit: int
    realistic: int
    strategic: int
    composite: int
    verdict: str                       # APPLY | MAYBE | REJECT
    gated: bool
    reasons: list[str] = field(default_factory=list)
    confidence: float = 0.7


def _clamp(value: float) -> int:
    """Clamp a score to the integer range 0-100."""
    return max(0, min(100, int(round(value))))


def _as_set(value) -> set:
    """Coerce a possibly-None / possibly-scalar field to a set of strings."""
    if value is None:
        return set()
    if isinstance(value, str):
        return {value} if value.strip() else set()
    try:
        return set(value)
    except TypeError:
        return {value}


# ── Hard gates ───────────────────────────────────────────────────────────────

def apply_hard_gates(score: ScoreResult, profile: dict, rubric: dict) -> list[str]:
    """Collect ALL hard-gate violations (multi-violation, v3.1.7 behaviour).

    Returns a list of reason strings; empty list means no gate fired. Each
    enabled gate in rubric['hard_gates'] is checked independently so the
    ledger shows every reason a job was rejected, not just the first.
    """
    gates = rubric.get("hard_gates", {})
    x = score.structured_fields or {}
    violations: list[str] = []

    def enabled(name: str) -> bool:
        g = gates.get(name)
        return bool(g and g.get("enabled", False))

    # ── language gate (Bug 11: single enum + bundled array) ──────────────
    if enabled("language_required"):
        blocking = {s.lower() for s in profile.get("languages_blocking_if_required", [])}

        # (a) the single language_requirement enum — v3.1.x behaviour
        lang_enum = (x.get("language_requirement") or "").lower()
        if lang_enum in BLOCKING_LANGUAGE_ENUMS:
            violations.append(f"language_gate: {lang_enum}")

        # (b) the bundled all_required_languages array — the v4 Bug-11 fix.
        # "fluent in German and English" sets the enum to english_only but
        # populates this array with both; catch the blocking member here.
        required_langs = {str(s).lower() for s in _as_set(x.get("all_required_languages"))}
        bundled_hits = sorted(required_langs & blocking)
        if bundled_hits:
            violations.append(f"language_gate: bundled_required {', '.join(bundled_hits)}")

    # ── location gate (Bug 21: relocation-aware) ─────────────────────────
    # v3.1.x gated only non_eu_required. v4 also handles on-site roles:
    #   on-site in home_city          -> no gate, no penalty
    #   on-site in a relocation city  -> no gate; relocation_soft_penalty (0)
    #   on-site anywhere else         -> HARD gate (here)
    if enabled("location_onsite_outside_scope"):
        loc_constraint = (x.get("location_constraint") or "").lower()
        if loc_constraint == "non_eu_required":
            violations.append("location_gate: non_eu_required")
        else:
            onsite_days = x.get("onsite_days_per_week")
            office_city = (x.get("office_city") or "").strip().lower()
            # Treat any positive on-site requirement as a commute. 0 / None =
            # remote or unspecified -> no location gate.
            if isinstance(onsite_days, (int, float)) and onsite_days and onsite_days > 0:
                home = (profile.get("home_city") or "").strip().lower()
                reloc = {c.strip().lower() for c in profile.get("relocation_cities", [])}
                if office_city and office_city != home and office_city not in reloc:
                    violations.append(
                        f"location_gate: onsite in {office_city} "
                        f"(not home_city, not a relocation city)"
                    )
                # office_city in home_city  -> no gate, no penalty
                # office_city in reloc set  -> no gate; relocation penalty is 0

    # ── credential gate ─────────────────────────────────────────────────
    # rubric hard_exclusions covers pmp / prince2 / six_sigma_black_belt /
    # sap_deep / salesforce_deep. The schema's cert + tool enums are mapped
    # onto those exclusions.
    if enabled("credential_required"):
        exclusions = {s.lower() for s in profile.get("hard_exclusions", [])}
        certs = {str(s).lower() for s in _as_set(x.get("specific_certifications_required"))}
        tools = {str(s).lower() for s in _as_set(x.get("specific_tools_deep_mastery_required"))}

        cert_hits = sorted(certs & BLOCKING_CERT_ENUMS)
        if cert_hits:
            violations.append(f"credential_gate: {', '.join(cert_hits)}")

        tool_hits = sorted(tools & BLOCKING_TOOL_ENUMS)
        if tool_hits:
            violations.append(f"credential_gate: {', '.join(tool_hits)}")

        # honour profile.hard_exclusions explicitly so a YAML edit takes effect
        if "pmp" in exclusions and "pmp" in certs and "pmp" not in cert_hits:
            violations.append("credential_gate: pmp")
        if "prince2" in exclusions and "prince2" in certs and "prince2" not in cert_hits:
            violations.append("credential_gate: prince2")

    # ── STEM-degree gate ────────────────────────────────────────────────
    if enabled("stem_degree_required") and x.get("stem_degree_explicitly_required"):
        violations.append("stem_degree_gate: STEM degree explicitly required")

    # ── seniority gate ──────────────────────────────────────────────────
    # Only VP/C-level remains gated. The entry/junior gate was removed
    # 2026-05-21 (maintainer) — junior roles score on merit, never auto-killed.
    seniority = (x.get("seniority_actual") or "").lower()
    if seniority in BLOCKING_SENIORITY_ENUMS:
        violations.append(f"seniority_gate: {seniority}")

    # ── years-of-experience gate ────────────────────────────────────────
    min_years = x.get("min_years_experience_required")
    if isinstance(min_years, (int, float)) and min_years > YEARS_GATE_CEILING:
        violations.append(f"years_gate: {int(min_years)}+ years required")

    # ── contractor-only / employment gate ──────────────────────────────
    if enabled("contractor_only"):
        emp = (x.get("employment_type") or "").lower()
        if emp in BLOCKING_EMPLOYMENT_ENUMS:
            violations.append(f"employment_gate: {emp}")
        if emp in ("contractor_or_b2b_only", "freelance_only"):
            violations.append(f"employment_gate: {emp}")

    # ── non-EU business-hours gate ──────────────────────────────────────
    # Disabled in rubric.yaml (the candidate, 2026-05-21): a non-EU-hours role is not
    # gated and carries no penalty — it scores on merit. The schema also has
    # no dedicated business-hours field, so this remains a no-op while
    # disabled; documented so it isn't mistaken for a miss.

    return violations


# ── Soft penalties ───────────────────────────────────────────────────────────

def apply_soft_penalties(
    score: ScoreResult, profile: dict, rubric: dict
) -> tuple[int, int, int, list[str]]:
    """Apply post-AI soft penalties and boosts to the three axis scores.

    Returns (fit, realistic, strategic, reasons). Penalties never force a
    REJECT — they only move scores. Magnitudes come from rubric.soft_penalties
    and profile.relocation_soft_penalty (Law 6).
    """
    x = score.structured_fields or {}
    pens = rubric.get("soft_penalties", {})
    fit = score.fit_score
    real = score.realistic_score
    strat = score.strategic_score
    reasons: list[str] = []

    # ── saturation (applicant count) — v3.1.x magnitudes, kept in code ──
    applicants = x.get("applicant_count_visible")
    if isinstance(applicants, (int, float)) and applicants:
        if applicants >= 200:
            strat -= 15
            real -= 10
            reasons.append(f"penalty: saturated ({int(applicants)}+ applicants)")
        elif applicants >= 100:
            strat -= 10
            real -= 5
            reasons.append(f"penalty: high competition ({int(applicants)}+ applicants)")
        elif applicants >= 50:
            strat -= 5
            reasons.append(f"penalty: moderate competition ({int(applicants)}+ applicants)")

    # ── asymmetric-advantage boost ──────────────────────────────────────
    signals = list(_as_set(x.get("asymmetric_advantage_signals")))
    if signals:
        boost = min(15, 4 * len(signals))
        strat += boost
        reasons.append(f"boost: asymmetric advantage +{boost} ({len(signals)} signals)")

    # ── relocation on-site soft penalty (Bug 21) ────────────────────────
    # On-site in a relocation city. relocation_soft_penalty is 0 (the candidate,
    # 2026-05-21) so this is currently a no-op; the code stays so a future
    # YAML edit can re-enable a penalty without a code change (Law 6).
    onsite_days = x.get("onsite_days_per_week")
    office_city = (x.get("office_city") or "").strip().lower()
    if isinstance(onsite_days, (int, float)) and onsite_days and onsite_days > 0:
        reloc = {c.strip().lower() for c in profile.get("relocation_cities", [])}
        if office_city and office_city in reloc:
            mag = int(profile.get("relocation_soft_penalty", 0))
            if mag:
                strat -= mag
                reasons.append(
                    f"penalty: on-site in relocation city {office_city} (-{mag} strat)"
                )

    # ── enterprise-scale gap ────────────────────────────────────────────
    size = (x.get("inferred_company_size") or "").lower()
    if size == "enterprise_5000_plus":
        mag = int(pens.get("enterprise_scale_gap", 0))
        if mag:
            real -= mag
            reasons.append(f"penalty: enterprise scale gap (-{mag} real)")

    # ── team-management required ────────────────────────────────────────
    if x.get("team_management_required"):
        mag = int(pens.get("team_management_required", 0))
        if mag:
            real -= mag
            reasons.append(f"penalty: team management required (-{mag} real)")

    # ── P&L responsibility (v3.1.x fixed -5; kept in code) ──────────────
    if x.get("p_and_l_responsibility_required"):
        real -= 5
        reasons.append("penalty: P&L responsibility required (-5 real)")

    # ── archetype mismatch ──────────────────────────────────────────────
    archetype = (x.get("primary_archetype") or "").lower()
    if archetype == "wrong_archetype_for_ops_candidate":
        fit -= 10
        real -= 5
        reasons.append("penalty: wrong archetype for ops candidate (-10 fit, -5 real)")
    elif archetype in ADJACENT_ARCHETYPE_ENUMS:
        mag_f = int(pens.get("adjacent_archetype_primary", 0))
        mag_r = int(pens.get("adjacent_archetype_secondary", 0))
        if mag_f or mag_r:
            fit -= mag_f
            real -= mag_r
            reasons.append(
                f"penalty: adjacent archetype {archetype} (-{mag_f} fit, -{mag_r} real)"
            )

    # ── implicit Spanish in a Spain-located role ────────────────────────
    lang_enum = (x.get("language_requirement") or "").lower()
    if lang_enum == "implicit_spanish_high_level":
        loc = (x.get("location_constraint") or "").lower()
        if loc in ("barcelona_or_remote_spain", "spain_specific_city_other"):
            real -= 10
            reasons.append("penalty: implicit Spanish in Spain-located role (-10 real)")

    # ── SAP / ERP / Six Sigma Black Belt soft penalties ─────────────────
    tools = {str(s).lower() for s in _as_set(x.get("specific_tools_deep_mastery_required"))}
    certs = {str(s).lower() for s in _as_set(x.get("specific_certifications_required"))}
    if tools & SAP_TOOL_ENUMS:
        real -= 20
        reasons.append("penalty: SAP deep mastery required (-20 real)")
    if tools & ERP_TOOL_ENUMS:
        real -= 15
        reasons.append("penalty: ERP deep mastery required (-15 real)")
    if "lean_six_sigma_black_belt" in certs:
        real -= 10
        reasons.append("penalty: Six Sigma Black Belt required (-10 real)")

    # ── salary below floor ──────────────────────────────────────────────
    salary_min = x.get("salary_min_eur_annual")
    floor = profile.get("salary_floor_eur")
    if (
        isinstance(salary_min, (int, float))
        and isinstance(floor, (int, float))
        and salary_min < floor
    ):
        mag = int(pens.get("salary_below_floor", 0))
        if mag:
            strat -= mag
            reasons.append(
                f"penalty: salary {int(salary_min)} below floor {int(floor)} (-{mag} strat)"
            )

    return _clamp(fit), _clamp(real), _clamp(strat), reasons


# ── Verdict ──────────────────────────────────────────────────────────────────

def compute_verdict(
    fit: int, real: int, strat: int, confidence: float, rubric: dict
) -> tuple[int, str]:
    """Composite + verdict from final adjusted axis scores.

    composite = round(fit*w_fit + real*w_real + strat*w_strat) — the real
    v3.1.x weights, 0.35/0.30/0.35, read from rubric.weights.
    Verdict tiers from rubric.thresholds. Confidence < 0.5 demotes APPLY->MAYBE.
    """
    w = rubric.get("weights", {})
    composite = int(round(
        fit * float(w.get("fit", 0))
        + real * float(w.get("realistic", 0))
        + strat * float(w.get("strategic", 0))
    ))

    th = rubric.get("thresholds", {})
    apply_t = th.get("apply", {})
    maybe_t = th.get("maybe", {})

    if (
        composite >= apply_t.get("composite_min", 72)
        and real >= apply_t.get("realistic_min", 55)
    ):
        verdict = "APPLY"
    elif composite >= maybe_t.get("composite_min", 55):
        verdict = "MAYBE"
    else:
        verdict = "REJECT"

    # confidence-based demotion — a thin JD cannot earn a confident APPLY
    if verdict == "APPLY" and confidence is not None and confidence < 0.5:
        verdict = "MAYBE"

    return composite, verdict


# ── Stage-7 entry point ──────────────────────────────────────────────────────

def gate_job(score: ScoreResult, profile: dict, rubric: dict) -> GatedResult:
    """Run Stage 7 on one scored job.

    A hard-gate hit forces verdict REJECT and composite 0, but preserves the
    AI fit/strategic scores for diagnostics (v3.1.x build_gated_result
    behaviour) and records every gate reason. No gate -> apply soft penalties,
    then compute composite + verdict.
    """
    confidence = score.confidence if score.confidence is not None else 0.7

    gate_reasons = apply_hard_gates(score, profile, rubric)
    if gate_reasons:
        return GatedResult(
            fit=_clamp(score.fit_score),
            realistic=0,
            strategic=_clamp(score.strategic_score),
            composite=0,
            verdict="REJECT",
            gated=True,
            reasons=gate_reasons,
            confidence=confidence,
        )

    fit, real, strat, penalty_reasons = apply_soft_penalties(score, profile, rubric)
    composite, verdict = compute_verdict(fit, real, strat, confidence, rubric)

    # Soft-penalty floor.  Golden-set principle: a false REJECT is the
    # catastrophic error.  Soft penalties may demote APPLY -> MAYBE and lower
    # scores for ranking, but they must NOT manufacture a REJECT from a job
    # the AI itself rated at least a MAYBE.  A legitimate REJECT comes only
    # from a hard gate (handled above) or from the AI's own raw scores.  If
    # penalties alone pushed a non-gated job under the MAYBE line, hold it at
    # MAYBE.  (Golden run #1, 2026-05-21, caught this: preply, raw composite
    # 64, dragged to ~55 by the saturation + team + P&L penalties, flipping
    # REJECT/MAYBE on scorer variance.)
    if verdict == "REJECT":
        _, raw_verdict = compute_verdict(
            score.fit_score, score.realistic_score, score.strategic_score,
            confidence, rubric)
        if raw_verdict != "REJECT":
            verdict = "MAYBE"
            penalty_reasons.append(
                "floor: held at MAYBE — soft penalties alone cannot force a "
                "REJECT on a non-gated job the AI rated >= MAYBE")

    return GatedResult(
        fit=fit,
        realistic=real,
        strategic=strat,
        composite=composite,
        verdict=verdict,
        gated=False,
        reasons=penalty_reasons,
        confidence=confidence,
    )
