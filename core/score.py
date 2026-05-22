"""
core/score.py — Stage 6: AI scoring via Anthropic Tool Use.

This module does ONE thing: send a job to the model and turn the response
into a ScoreResult carrying the raw fit/realistic/strategic axes plus the
full structured extraction. It does NOT gate, penalise, or compute a
verdict — that is gate.py (Stage 7). The architecture splits the v3.1.x
monolithic score_job into score.py (this) + gate.py.

The scoring schema (SCORE_JOB_TOOL) and the rubric prompt are ported
faithfully from v3.1.x — they produced the calibrated results, so the
logic is unchanged (Architecture §6 Stage 6). What changed:

  - score_job() NEVER returns None. A double-fault returns an explicit
    ScoreError object (Bug 13). The orchestrator ledgers that as
    score_error and the job is retried next run.
  - Credit exhaustion raises CreditExhaustedError — a run-level abort
    condition, distinct from a per-job failure, handled by the orchestrator.
  - The model call is injected (`call_model`) so the unit test runs fully
    offline. `make_anthropic_caller` builds the real production caller.
  - The CV is read from config/cv.md, not baked into code or pulled from
    a .docx — no python-docx dependency in v4.

Reference: Job-Hunt-Engine-v4-Architecture.md §6 Stage 6.
"""

from __future__ import annotations

import random
import time
from pathlib import Path
from typing import Any, Callable, Optional, Union

from core.models import CanonicalJob, ScoreError, ScoreResult

MODEL = "claude-haiku-4-5-20251001"
_MAX_TOKENS = 1200
_TIMEOUT = 60.0

# Retry/backoff for transient API failures (529 overloaded, 429 rate-limit,
# timeouts). These are NOT per-job faults — the API is the problem — so the
# SAME job is retried with exponential backoff + jitter before giving up.
_RETRY_BACKOFF = (4.0, 12.0, 30.0, 60.0)   # seconds; len = max transient retries
_BACKOFF_JITTER = 0.25                      # +/- fraction added to each wait


# ── exceptions ──────────────────────────────────────────────────
class CreditExhaustedError(RuntimeError):
    """
    Raised when the Anthropic account is out of credit. This is a run-level
    abort condition — score_job lets it propagate; the orchestrator catches
    it, marks the run aborted, and alerts. It is NEVER turned into a
    per-job ScoreError (that would silently mark every remaining job as a
    scoring failure).
    """


class TransientAPIError(RuntimeError):
    """
    Internal signal: ONE transient API failure (529/429/timeout/5xx).
    Caught inside score_job, which backs off and retries the same job.
    It escalates to APIUnavailableError only if the whole backoff
    schedule is exhausted. Never seen by the orchestrator directly.
    """


class APIUnavailableError(RuntimeError):
    """
    Raised when the Anthropic API is persistently unavailable — a transient
    error (529 overloaded / 429 rate-limited / timeout) that did not recover
    after the full backoff schedule. Like CreditExhaustedError this is a
    RUN-LEVEL abort: the API is down, so grinding through the remaining
    jobs would just mark every one a failure. The orchestrator catches it,
    marks the run aborted, and the run is retried later. NEVER a per-job
    ScoreError.
    """


# ════════════════════════════════════════════════════════════════
# SCORE_JOB_TOOL — the structured-extraction schema.
# Ported verbatim from v3.1.x (job_hunt.py). Logic unchanged.
# ════════════════════════════════════════════════════════════════
SCORE_JOB_TOOL: dict[str, Any] = {
    "name": "score_job_match",
    "description": (
        "Extract structured requirements from the job posting AND provide "
        "subjective fit scores for the candidate. Required fields force the model to "
        "commit to specific values that Python uses for hard-gate decisions."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "language_requirement": {
                "type": "string",
                "enum": [
                    "english_only_or_unspecified",
                    "spanish_b1_b2_helpful_not_required",
                    "spanish_c1_required",
                    "spanish_native_required",
                    "german_required",
                    "french_required",
                    "dutch_required",
                    "catalan_required",
                    "implicit_spanish_high_level",
                ],
                "description": (
                    "PRIMARY working-language requirement. Use "
                    "'implicit_spanish_high_level' when JD doesn't state level "
                    "explicitly but role is Spain-located AND mentions Spanish "
                    "stakeholder communication, local clients, regulatory work "
                    "in Spanish, etc. For BUNDLED requirements like 'Fluent in "
                    "German AND English' or 'Spanish + English required', mark "
                    "the BLOCKING language (German/French/Dutch/Catalan/"
                    "non-English) here AND populate the all_required_languages "
                    "array."
                ),
            },
            "all_required_languages": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": [
                        "english", "spanish", "german", "french", "dutch",
                        "catalan", "portuguese", "italian", "swedish",
                        "danish", "finnish", "norwegian", "polish", "czech",
                    ],
                },
                "description": (
                    "EVERY language explicitly required at FLUENT / BUSINESS / "
                    "C1+ level. For 'fluent in German and English' include both "
                    "[german, english]. For 'English required, Spanish a plus' "
                    "include only [english]. For 'native English speaker + "
                    "working knowledge of one EU language' include only "
                    "[english]. A 'plus' / 'nice-to-have' / 'preferred' language "
                    "is NOT required — exclude from this array. Empty array if "
                    "no specific language required."
                ),
            },
            "location_constraint": {
                "type": "string",
                "enum": [
                    "remote_eu_no_constraint",
                    "remote_within_specific_eu_country",
                    "barcelona_or_remote_spain",
                    "spain_specific_city_other",
                    "non_eu_required",
                    "hybrid_specific_office",
                    "fully_onsite",
                ],
                "description": (
                    "Real WORK location constraint. 'Remote' in title but 'must "
                    "be based in Madrid' in body = hybrid_specific_office or "
                    "spain_specific_city_other. Mark non_eu_required ONLY when "
                    "JD explicitly states candidate must be PHYSICALLY LOCATED "
                    "outside EU. Default to remote_eu_no_constraint when global "
                    "remote. Use hybrid_specific_office for ANY mention of "
                    "'hybrid' / 'X days in office' / 'flexible hybrid'."
                ),
            },
            "onsite_days_per_week": {
                "type": ["integer", "null"],
                "description": (
                    "Number of mandatory in-office days per week. 0 = fully "
                    "remote. 5 = fully on-site. Null if not stated or fully "
                    "remote. For 'hybrid' without explicit number, leave null — "
                    "only mark integer when JD explicitly states (e.g., '3 days "
                    "in office', '2 days remote / 3 days in office'). Use "
                    "posted_date and JD body to determine."
                ),
            },
            "office_city": {
                "type": ["string", "null"],
                "description": (
                    "City where the office is located, lowercase. Examples: "
                    "'barcelona', 'madrid', 'berlin', 'london', 'amsterdam'. "
                    "Null if fully remote with no office. Null if multiple "
                    "offices and candidate can choose. Only fill when the "
                    "candidate would need to physically commute or relocate."
                ),
            },
            "employment_type": {
                "type": "string",
                "enum": [
                    "employee_full_time",
                    "employee_part_time",
                    "contractor_or_b2b_only",
                    "freelance_only",
                    "fixed_term_contract",
                    "internship_or_trainee",
                    "unclear",
                ],
            },
            "salary_min_eur_annual": {
                "type": ["integer", "null"],
                "description": (
                    "Annual EUR salary minimum. Convert if monthly (assume x14 "
                    "for Spanish payroll, x12 elsewhere), daily (x220), hourly "
                    "(x1800). Null if no salary mentioned."
                ),
            },
            "salary_max_eur_annual": {
                "type": ["integer", "null"],
            },
            "primary_archetype": {
                "type": "string",
                "enum": [
                    "operations_generalist",
                    "process_excellence_continuous_improvement",
                    "transformation_change_management",
                    "strategy_and_operations",
                    "chief_of_staff",
                    "pmo_program_management",
                    "implementation_or_post_sale_ops",
                    "product_operations_or_pm",
                    "sales_operations_or_revops",
                    "customer_success_operations",
                    "customer_support_or_care_pure",
                    "people_or_hr_operations",
                    "marketing_operations",
                    "data_analyst_or_bi",
                    "engineering_operations_or_sre",
                    "finance_or_accounting_operations",
                    "wrong_archetype_for_ops_candidate",
                ],
                "description": (
                    "What kind of role this REALLY is, regardless of title. "
                    "Read scope carefully. 'Senior Strategy & Operations "
                    "Manager' that mostly does product-squad ops = "
                    "product_operations_or_pm. 'Customer Care Manager' or "
                    "'Customer Support Manager' (front-line customer service) = "
                    "customer_support_or_care_pure (this is hard-gated). "
                    "'Customer Success Operations' (CS ops working on retention "
                    "metrics, churn analysis, playbooks) = "
                    "customer_success_operations (soft penalty, not gated)."
                ),
            },
            "seniority_actual": {
                "type": "string",
                "enum": [
                    "entry_or_intern",
                    "ic_coordinator",
                    "ic_specialist",
                    "manager_team_2_to_5",
                    "manager_team_6_plus",
                    "head_of_function",
                    "director",
                    "vp_or_c_level",
                ],
                "description": (
                    "Real seniority needed regardless of title. 'Senior "
                    "Manager' that's actually IC support = ic_coordinator."
                ),
            },
            "team_management_required": {
                "type": "boolean",
                "description": (
                    "Does the role explicitly require leading direct reports, "
                    "building/hiring a team, or managing existing operational "
                    "team members from day 1?"
                ),
            },
            "p_and_l_responsibility_required": {
                "type": "boolean",
                "description": (
                    "Does the role explicitly require P&L ownership / budget "
                    "responsibility?"
                ),
            },
            "min_years_experience_required": {
                "type": ["integer", "null"],
                "description": "Minimum years stated. Null if not specified.",
            },
            "specific_certifications_required": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": [
                        "pmp",
                        "prince2",
                        "lean_six_sigma_black_belt",
                        "scrum_master_csm_or_psm",
                        "acca_or_aca_or_cpa",
                        "aws_or_azure_or_gcp",
                        "salesforce_admin",
                        "itil_practitioner",
                        "spanish_security_clearance",
                        "other_blocking",
                    ],
                },
                "description": (
                    "Only list certifications explicitly REQUIRED (not "
                    "preferred / nice-to-have / valorable)."
                ),
            },
            "specific_tools_deep_mastery_required": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": [
                        "sap_s4hana",
                        "sap_fi_co",
                        "sap_mm_sd",
                        "salesforce_5_plus_years",
                        "netsuite",
                        "workday_hcm",
                        "oracle_erp",
                        "hubspot_expert",
                        "shopify_expert",
                        "gorgias_expert",
                    ],
                },
            },
            "stem_degree_explicitly_required": {
                "type": "boolean",
                "description": (
                    "TRUE when JD HARD-REQUIRES degree from STEM-only field "
                    "list. Counts as STEM: Engineering, Computer Science, "
                    "Mathematics, Physics, Statistics, Data Analytics, Data "
                    "Science, Quantitative Finance, or other quantitative-heavy "
                    "fields. TRUE if JD lists multiple STEM fields with 'or' "
                    "between them (e.g., 'Bachelor's in Engineering, Math, or "
                    "Statistics' = TRUE because all are STEM). TRUE also for "
                    "'Engineering, Math, Statistics, or Data Analytics' (all "
                    "STEM). FALSE only when JD includes a NON-STEM escape: "
                    "'Engineering OR Business', 'STEM OR related field', 'CS OR "
                    "equivalent experience', 'Engineering or relevant degree'. "
                    "Default FALSE when degree not mentioned. Default FALSE when "
                    "fields like 'Business', 'Economics', 'Marketing', 'Liberal "
                    "Arts', 'Communications', or 'equivalent experience' appear "
                    "in the OR list."
                ),
            },
            "applicant_count_visible": {
                "type": ["integer", "null"],
            },
            "asymmetric_advantage_signals": {
                "type": "array",
                "items": {
                    "type": "string",
                    "enum": [
                        "build_from_scratch_explicit",
                        "first_ops_hire",
                        "no_existing_processes",
                        "0_to_1_role",
                        "founder_close_relationship",
                        "ai_native_company_explicit",
                        "remote_first_explicit",
                        "english_first_culture_explicit",
                        "scaleup_under_100_employees",
                    ],
                },
                "description": (
                    "Phrases in the JD signaling the candidate has asymmetric advantage."
                ),
            },
            "fit_score": {
                "type": "integer", "minimum": 0, "maximum": 100,
                "description": (
                    "FIT (0-100, baseline 50). Can the candidate technically do this job "
                    "well? Tools, methodology (DMAIC), domain pattern-match. See "
                    "rubric in system prompt for boosts."
                ),
            },
            "realistic_score": {
                "type": "integer", "minimum": 0, "maximum": 100,
                "description": (
                    "REALISTIC (0-100, baseline 65). Probability the candidate passes "
                    "first screen GIVEN hard gates have already passed. Account "
                    "for archetype precision, applicant count, missing tool "
                    "mastery."
                ),
            },
            "strategic_score": {
                "type": "integer", "minimum": 0, "maximum": 100,
                "description": (
                    "STRATEGIC (0-100, baseline 55). Does this serve the candidate's "
                    "career goals? Salary upside, AI/automation positioning, "
                    "logo strength, scale-up growth, Barcelona, asymmetric "
                    "advantage."
                ),
            },
            "confidence": {
                "type": "number", "minimum": 0.0, "maximum": 1.0,
                "description": (
                    "Confidence in this scoring given JD detail. 0.9+ = full "
                    "detail. 0.5 = thin JD."
                ),
            },
            "reasoning_pro": {
                "type": "array", "items": {"type": "string"},
                "description": (
                    "2-4 short bullets max 150 chars each. Positive aspects."
                ),
            },
            "reasoning_con": {
                "type": "array", "items": {"type": "string"},
                "description": (
                    "2-4 short bullets max 150 chars each. Concerns."
                ),
            },
            "matched_strengths": {
                "type": "array", "items": {"type": "string"},
            },
            "flagged_gaps": {
                "type": "array", "items": {"type": "string"},
            },
            "inferred_industry": {
                "type": "string",
                "enum": [
                    "saas", "fintech", "professional_services",
                    "architecture_or_design", "luxury_retail",
                    "education_or_edtech", "ecommerce", "healthcare",
                    "manufacturing", "consulting",
                    "media_or_entertainment", "logistics",
                    "other",
                ],
            },
            "inferred_company_size": {
                "type": "string",
                "enum": [
                    "early_startup_under_50",
                    "scaleup_50_to_500",
                    "midmarket_500_to_5000",
                    "enterprise_5000_plus",
                    "unknown",
                ],
            },
        },
        "required": [
            "language_requirement",
            "all_required_languages",
            "location_constraint",
            "onsite_days_per_week",
            "office_city",
            "employment_type",
            "primary_archetype",
            "seniority_actual",
            "team_management_required",
            "p_and_l_responsibility_required",
            "stem_degree_explicitly_required",
            "specific_certifications_required",
            "specific_tools_deep_mastery_required",
            "asymmetric_advantage_signals",
            "fit_score",
            "realistic_score",
            "strategic_score",
            "confidence",
            "reasoning_pro",
            "reasoning_con",
            "matched_strengths",
            "flagged_gaps",
            "inferred_industry",
            "inferred_company_size",
        ],
    },
}


# ════════════════════════════════════════════════════════════════
# RUBRIC prompt — ported verbatim from v3.1.x RUBRIC_GUIDANCE.
# The full system prompt is HEAD + <cv text> + TAIL. The CV is read
# from config/cv.md at runtime so it is never baked into code.
#
# NOTE: the CANDIDATE CONTEXT block below mentions a "6-month runway"
# from the April-2026 calibration. That figure is prose context, not
# scoring logic — edit it here if the runway changes; it does not
# affect any gate or threshold.
# ════════════════════════════════════════════════════════════════
RUBRIC_PROSE_HEAD = (
    "You are scoring jobs for the candidate using the score_job_match "
    "tool. Use this rubric for FIT, REALISTIC, and STRATEGIC scores.\n\n"
    "=== CANDIDATE CV ===\n"
)

RUBRIC_PROSE_TAIL = """
=== END CV ===

=== CANDIDATE CONTEXT (calibrated April 2026) ===
- Anchor titles: Process Excellence Manager, Continuous Improvement Manager, Operations Manager, Transformation Manager, Strategy & Operations, Implementation Manager
- Real salary range: EUR 30,000 - 80,000 gross/year (target band 35-65K, floor 30K -- accept any role at 30K+ given 6-month runway)
- Spanish: B1-B2 (NOT C1, NOT native)
- English: C2 fluent
- Working language preference: English
- Geography: EU-wide, open to relocate (Barcelona base; Madrid / Berlin / Amsterdam / Dublin / Munich / Lisbon / Stockholm all viable; relocation acceptable but costly)
- Domain pattern-match: architecture firms / professional services (DMARK), luxury retail / watches / jewelry (TI'ME), higher education (GAU, Ilia State), scale-up operations
- Tools ACTUALLY used: monday.com, ClickUp, Power BI, Microsoft Project, Trello, Excel
- SQL: actively learning, interview-defensible by mid-May 2026
- Tools NOT used: SAP MM/SD/FI/CO, Salesforce, Gorgias, Shopify deep, NetSuite, HubSpot enterprise
- Differentiators: DMAIC methodology (NOT Black Belt — only Fundamentals), 9 years ops, built 2 operating models from scratch with measurable outcomes, PMO design, KPI governance
- Recent additions: Self-built Python automation, Anthropic API, prompt engineering, n8n workflows
- Strategic positioning shift: AI-Native Operations Engineer / Automation Architect
- Focus: Western EU only

=== SCORING GUIDANCE (apply within tool input) ===

DIMENSION 1: FIT (baseline 60)
Tools: monday.com or ClickUp +15, Power BI +8, MS Project +3
SAP hands-on required: -5
DMAIC / Lean / Six Sigma in JD: +18
Process Excellence / Continuous Improvement / BPI in title or core scope: +15
SOP development / process design: +10
KPI governance / dashboards: +10
PMO / program management: +10
Domain match (highest applicable): Professional services +10, Architecture +12, Luxury retail +10, Higher Ed +10, SaaS/Fintech +6
Scale-up 50-500 employees: +8
English working language: +8
Remote-first: +5

FIT HARD CAPS:
- Manufacturing primary: cap FIT at 30
- Heavy engineering/IT specialist: cap at 40
- Banking/finance specialist (accountant): cap at 35

DIMENSION 2: REALISTIC (baseline 65)
Hard gates handled by Python after scoring. Focus on softer probability factors:
- Title matches anchor, scope is genuine business operations: +10
- Title anchor BUT scope is sales/product/engineering: -10
- Specific tool gap (Salesforce certs, NetSuite, etc.): -10 each, max -25
- Spanish B2 operational helpful (not required): -5
- Recruitment agency post: -5
- 10+ years specific industry the candidate lacks: -10

DIMENSION 3: STRATEGIC (baseline 55)
- AI / automation / transformation in title: +15
- AI-native company: +12
- Salary 55K+: +12
- Salary 40-55K: +8
- Salary 30-40K: +3
- Salary unknown: no penalty
- CV-improving logo: +12
- Relocation-target city (Barcelona / Berlin / Amsterdam / Dublin / Munich / Lisbon / Madrid / Stockholm): +10
- 100% remote within EU: +8
- Other EU city: +3
- Scale-up the candidate could grow with: +8
- Consulting-adjacent: +6
- Pure execution coordinator role: -8
- Very large enterprise: -8
- Non-English working culture: -5
- Industry damages CV (defense/gambling/crypto/adult/MLM): -20

CONFIDENCE: 0.9+ = full JD detail. 0.7 = most criteria clear. 0.5 = thin JD. 0.3 = mostly guessing.

=== STRUCTURED FIELDS — precision instructions ===

language_requirement (primary working language):
  DEFAULT: english_only_or_unspecified.
  Mark spanish_native_required ONLY on explicit "espanol nativo" / "Spanish native".
  Mark spanish_c1_required ONLY on explicit "Spanish C1" / "fluent Spanish required".
  Mark german_required / french_required / dutch_required / catalan_required ONLY when that language is explicitly required (not "plus", "nice-to-have").
  Mark implicit_spanish_high_level ONLY when POSITIVE evidence of Spanish-context work exists.
  When in doubt: pick english_only_or_unspecified.

all_required_languages (BUNDLED-language detection):
  Populate this array with EVERY language explicitly required at FLUENT / BUSINESS / C1+ level.
  Examples:
  - "Fluent in German and English" -> ["german", "english"]
  - "English required, Spanish a plus" -> ["english"]  (plus = NOT required)
  - "English plus one other EU language" -> ["english"]  (vague second = NOT required)
  - "Native English + working knowledge of French" -> ["english", "french"]
  - "Bilingual English/Spanish required" -> ["english", "spanish"]
  - "English only" -> ["english"]
  - No language mentioned -> []
  This array catches bundled requirements where the primary language_requirement field misses the secondary blocking language.

onsite_days_per_week + office_city:
  onsite_days_per_week: integer 0-5 or null. Only fill when JD states explicit days.
    - "100% remote" -> 0
    - "fully remote" -> 0
    - "hybrid" (no number) -> null
    - "3 days in office, 2 remote" -> 3
    - "2 days remote / 3 days office" -> 3
    - "fully on-site" -> 5
    - "minimum 4 days in office" -> 4
  office_city: lowercase city name where the office is. Examples: "barcelona", "madrid", "berlin", "amsterdam".
    - Null if fully remote.
    - Null if candidate can choose from multiple offices.
    - Only fill when candidate would need to physically commute.

STEM detection (tightened):
  stem_degree_explicitly_required = TRUE when JD HARD-REQUIRES degree from STEM-only field list.
  STEM fields: Engineering, Computer Science, Mathematics, Physics, Statistics, Data Analytics, Data Science, Quantitative Finance, or other quantitative-heavy fields.
  TRUE examples:
    - "Bachelor's in Engineering, Math, or Statistics" -> TRUE (all STEM)
    - "Engineering, Math, Statistics, or Data Analytics" -> TRUE (all STEM)
    - "Master's in Engineering or Computer Science required" -> TRUE
    - "Bachelor's in a STEM field required" -> TRUE
  FALSE examples (NON-STEM escape):
    - "Engineering OR Business" -> FALSE
    - "STEM OR related field" -> FALSE
    - "CS OR equivalent experience" -> FALSE
    - "Engineering or relevant degree" -> FALSE
    - "MBA preferred" or no degree mentioned -> FALSE
  Default FALSE when unclear.

primary_archetype:
  customer_support_or_care_pure: front-line customer service / Customer Care Manager / Customer Support Lead / call-center ops / direct customer-complaint handling. THIS IS HARD-GATED.
  customer_success_operations: CS Ops team building playbooks, churn analysis, retention metrics, CSM tooling. NOT hard-gated (soft penalty only).
  Be careful to distinguish. If JD says "Customer Care Manager" and scope is "handle customer complaints, escalations, support team management" -> customer_support_or_care_pure.
  If JD says "Customer Success Operations" and scope is "build dashboards for CS team, define retention metrics, optimize CSM workflows" -> customer_success_operations.
  Read SCOPE not title. A "Senior Strategy & Operations" role focused on product squads = product_operations_or_pm.
  An "Operations Manager" role that's really cost-cutting at a manufacturer = wrong_archetype_for_ops_candidate.

team_management_required: ONLY true if explicitly required ("build and lead team", "manage 5 direct reports").

specific_certifications_required: ONLY required (not preferred / nice-to-have / valorable / plus).

asymmetric_advantage_signals: Look for EXPLICIT phrases. "Build operations from scratch" = build_from_scratch_explicit. "First operations hire" = first_ops_hire. "AI-first" or "AI-native" said explicitly = ai_native_company_explicit. Don't infer aggressively.

Apply these scores and structured fields via the score_job_match tool. The schema requires all fields — fill every required field."""


# the list-valued schema fields that must be coerced to lists if the
# model returns them as None or a bare string (ported from v3.1.x)
_LIST_FIELDS = (
    "reasoning_pro", "reasoning_con", "matched_strengths", "flagged_gaps",
    "specific_certifications_required", "specific_tools_deep_mastery_required",
    "asymmetric_advantage_signals", "all_required_languages",
)


# ── CV + prompt assembly ────────────────────────────────────────
def load_cv(path: Union[str, Path]) -> str:
    """Read the candidate CV text from config/cv.md."""
    text = Path(path).read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"CV file is empty: {path}")
    return text


def build_system_prompt(cv_text: str) -> str:
    """Compose the full RUBRIC_GUIDANCE system prompt around the CV."""
    return RUBRIC_PROSE_HEAD + cv_text + RUBRIC_PROSE_TAIL


def build_user_message(job: CanonicalJob) -> str:
    """The per-job user message — ported from v3.1.x score_job."""
    return (
        f"Title: {job.title}\n"
        f"Company: {job.company}\n"
        f"Location: {job.location or ''}\n"
        f"Posted: {job.posted_date or ''}\n"
        f"Source: {job.source}\n"
        f"URL: {job.url or ''}\n\n"
        f"DESCRIPTION:\n{job.description or '(no description available)'}\n\n"
        "Score this role for the candidate using the score_job_match tool. Fill ALL "
        "required fields. Be precise on language_requirement, "
        "all_required_languages, primary_archetype, onsite_days_per_week, "
        "office_city, stem_degree_explicitly_required, team_management_required "
        "— these drive Python-level gating decisions."
    )


# ── production model caller ─────────────────────────────────────
def _classify_error(exc: Exception) -> str:
    """
    Classify an exception from the Anthropic client into one of:
      "credit"      — billing/credit exhausted        -> run abort
      "transient"   — 529 overloaded / 429 rate-limit / timeout / 5xx
                      -> retry with backoff, then run abort if it persists
      "fault"       — anything else (malformed response, 4xx bad request,
                      parse error) -> per-job ScoreError after one retry

    Detection uses both the exception type name and its text, so it does
    not depend on a specific anthropic-SDK version. Credit is checked first
    because a billing failure can surface as a 400 that would otherwise
    look like a generic fault.
    """
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    status = getattr(exc, "status_code", None)

    credit_markers = (
        "credit balance", "insufficient", "billing", "payment",
        "quota", "out of credit", "spend limit",
    )
    if any(m in text for m in credit_markers):
        return "credit"

    if status in (429, 500, 502, 503, 504, 529):
        return "transient"
    transient_markers = (
        "overloaded", "529", "rate limit", "rate_limit", "429",
        "timeout", "timed out", "connection", "temporarily unavailable",
        "service unavailable", "bad gateway", "internal server error",
    )
    transient_types = (
        "overloadederror", "ratelimiterror", "apitimeouterror",
        "apiconnectionerror", "internalservererror", "apistatuserror",
    )
    if any(t in name for t in transient_types) or any(
            m in text for m in transient_markers):
        return "transient"

    return "fault"


def make_anthropic_caller(client, system_prompt: str, *,
                          model: str = MODEL) -> Callable[[str], dict]:
    """
    Build the production `call_model` callable. `client` is an
    anthropic.Anthropic instance. The returned function takes the per-job
    user message and returns the tool_use input dict, or raises:
      - CreditExhaustedError on a credit/billing failure (run-level abort)
      - ValueError if the response carries no tool_use block
      - the original exception on any other API failure
    """
    tool = {**SCORE_JOB_TOOL, "cache_control": {"type": "ephemeral"}}
    system = [{"type": "text", "text": system_prompt,
               "cache_control": {"type": "ephemeral"}}]

    def call_model(user_message: str) -> dict:
        try:
            resp = client.messages.create(
                model=model,
                max_tokens=_MAX_TOKENS,
                temperature=0,
                tools=[tool],
                tool_choice={"type": "tool", "name": "score_job_match"},
                system=system,
                messages=[{"role": "user", "content": user_message}],
                timeout=_TIMEOUT,
            )
        except (CreditExhaustedError, TransientAPIError):
            raise
        except Exception as e:
            kind = _classify_error(e)
            if kind == "credit":
                raise CreditExhaustedError(str(e)) from e
            if kind == "transient":
                # signal score_job to back off and retry; the run only
                # aborts if the backoff schedule is exhausted.
                raise TransientAPIError(
                    f"{type(e).__name__}: {e}") from e
            raise
        block = next(
            (b for b in resp.content if getattr(b, "type", None) == "tool_use"),
            None,
        )
        if block is None:
            raise ValueError("no tool_use block in model response")
        return dict(block.input)

    return call_model


# ── parsing ─────────────────────────────────────────────────────
def _coerce_list(value: Any) -> list:
    """A list field may arrive as None or a bare string — normalize it."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if not isinstance(value, list):
        return [value]
    return value


def _parse_structured(structured: Any) -> ScoreResult:
    """
    Turn the model's tool_use input dict into a ScoreResult.

    Raises ValueError if the response is not a dict or is missing the three
    axis scores — that is a parse fault, handled by score_job's retry /
    ScoreError path. composite and verdict are intentionally left unset:
    gate.py (Stage 7) computes them.
    """
    if not isinstance(structured, dict):
        raise ValueError(f"scorer returned {type(structured).__name__}, not a dict")

    fields = dict(structured)
    for key in _LIST_FIELDS:
        fields[key] = _coerce_list(fields.get(key))

    try:
        fit = int(fields["fit_score"])
        realistic = int(fields["realistic_score"])
        strategic = int(fields["strategic_score"])
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError(f"response missing/invalid axis score: {e}") from e

    confidence = fields.get("confidence", 0.7)
    try:
        confidence = float(confidence)
    except (TypeError, ValueError):
        confidence = 0.7

    return ScoreResult(
        fit_score=fit,
        realistic_score=realistic,
        strategic_score=strategic,
        confidence=confidence,
        primary_archetype=fields.get("primary_archetype"),
        structured_fields=fields,
        reasoning_pro=fields.get("reasoning_pro", []),
        reasoning_con=fields.get("reasoning_con", []),
        # composite / verdict / gate_status / gate_reasons -> set by gate.py
    )


# ── the Stage 6 entry point ─────────────────────────────────────
def score_job(job: CanonicalJob,
              call_model: Callable[[str], dict],
              *, max_attempts: int = 2,
              sleep_fn: Callable[[float], None] = time.sleep
              ) -> Union[ScoreResult, ScoreError]:
    """
    Score one job. Stage 6 of the pipeline.

    CONTRACT — this function NEVER returns None (Bug 13). It distinguishes
    two fundamentally different failure kinds:

      PER-JOB FAULT (malformed response, missing axis, bad request) — the
      job is the problem, the API is fine. Retried once; a second fault
      returns a ScoreError. The job is ledgered score_error and retried
      on the next run. The run continues.

      API-DOWN (529 overloaded / 429 rate-limit / timeout / 5xx) — the API
      is the problem, not the job. The SAME job is retried with exponential
      backoff (_RETRY_BACKOFF). If the whole schedule is exhausted the API
      is genuinely down: score_job raises APIUnavailableError, a RUN-LEVEL
      abort — because grinding through the remaining jobs would just mark
      every one a failure (the May-22 529 incident).

      CREDIT exhausted — raises CreditExhaustedError, a run-level abort.

    Outcomes:
      - success            -> ScoreResult
      - per-job fault x2    -> ScoreError
      - credit exhausted    -> raises CreditExhaustedError
      - API wall            -> raises APIUnavailableError

    `sleep_fn` is injected so the unit test exercises the backoff path
    without real waiting.
    """
    user_message = build_user_message(job)
    fault_error: Optional[Exception] = None
    fault_attempts = 0

    # transient retries get their own budget (the backoff schedule);
    # per-job faults get `max_attempts`. A transient failure does NOT burn
    # a fault attempt and vice versa.
    transient_idx = 0
    while True:
        try:
            structured = call_model(user_message)
            return _parse_structured(structured)

        except CreditExhaustedError:
            raise  # run-level abort — never a per-job error

        except TransientAPIError as e:
            if transient_idx >= len(_RETRY_BACKOFF):
                # backoff schedule exhausted — the API is genuinely down.
                raise APIUnavailableError(
                    f"API unavailable after {len(_RETRY_BACKOFF)} backoff "
                    f"retries: {e}") from e
            wait = _RETRY_BACKOFF[transient_idx]
            wait += wait * random.uniform(-_BACKOFF_JITTER, _BACKOFF_JITTER)
            transient_idx += 1
            sleep_fn(max(0.0, wait))
            continue

        except Exception as e:
            # genuine per-job fault — malformed response, bad request, etc.
            fault_error = e
            fault_attempts += 1
            if fault_attempts >= max_attempts:
                return ScoreError(
                    reason=(f"scoring double-faulted after "
                            f"{fault_attempts} attempts"),
                    detail=f"{type(fault_error).__name__}: {fault_error}",
                )
            continue
