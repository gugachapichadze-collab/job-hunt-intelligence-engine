# Architecture

This document describes the design of the Job Hunt Intelligence Engine: the
problem it solves, the structural guarantee at its centre, the data model,
the pipeline, and the design decisions a reader is most likely to question.

---

## 1. The problem the design answers

The predecessor system had a fatal, invisible flaw. It chained five filters,
and four of them discarded jobs *before any verdict was recorded* — no log
line, no database row. The symptom: a run that scraped 535 jobs reported on
15. The other ~520 left no trace. Nobody could see the loss, so for weeks the
loss was misread as "a small job market."

The lesson generalised: **a pipeline that can lose work silently will lose
work silently, and you will not find out by testing the happy path.** The
v4 design treats this as the primary threat.

## 2. The central guarantee — conservation of jobs

Every job that enters the pipeline must exit with exactly one *terminal
disposition*, recorded as a row in the `pipeline_events` ledger.

Terminal dispositions: `DROPPED_DUPLICATE`, `SKIPPED_ALREADY_SCORED`,
`PREFILTERED`, `GATED`, `APPLY`, `MAYBE`, `REJECT`, `SCORE_ERROR`.

At the end of every run:

```
raw_scraped  ==  count of jobs with a terminal disposition
```

If the equality holds, the run is `complete`. If it does not, the run is
flagged `error` and the discrepancy is reported. This is asserted in code
(`ledger.assert_conservation`) on every run, and exercised directly by
`tests/test_pipeline_conservation.py`, which drives the real orchestrator
over the real stage modules with mocked external I/O.

The effect: silent loss is not "a bug we try to avoid." It is a state the
system cannot end a run in without screaming.

## 3. Data model

Five tables (`db/schema.sql`):

| Table | Role |
|---|---|
| `runs` | One row per execution: timestamps, status, funnel counts, conservation result. |
| `jobs` | Immutable job records, keyed by `(source, external_id)`. |
| `scores` | Append-only score history. Each row carries its `scoring_logic_version`; one row per job is flagged `is_latest`. |
| `applications` | The outcome feedback loop. Written **only** by the CLI, never by the pipeline — so a re-score can never overwrite an application's real-world status. |
| `pipeline_events` | The conservation ledger: one row per job per stage transition. |

Two deliberate choices:

- **`scores` is append-only.** A re-score never destroys the prior score; it
  adds a row and moves the `is_latest` flag. The predecessor used
  `INSERT OR REPLACE`, which silently wiped application status on every
  re-score. Append-only makes that class of bug impossible.
- **`applications` is owned by the CLI alone.** Scoring logic physically
  cannot touch it. The write path that records "I applied / I got a
  callback" is isolated from the write path that scores jobs.

## 4. The 8-stage pipeline

`pipeline.py` is the orchestrator. Each stage is a module in `core/`,
testable in isolation.

| # | Stage | Module | Note |
|---|---|---|---|
| 1 | Scrape | `scrape.py` | City-granular queries. A failed query is recorded, never fatal. |
| 2 | Normalize | `normalize.py` | Raw rows → canonical records. Missing external IDs get a synthetic hash ID so they stay trackable. |
| 3 | Dedup | `dedup.py` | Keyed on `(source, external_id)`. Classifies: new / needs-rescore / already-scored / duplicate. |
| 4 | Prefilter | `prefilter.py` | Kills only unambiguous non-jobs. Borderline titles pass — recall over precision here. |
| 5 | Fetch descriptions | `scrape.py` | Full text fetched for survivors only, *after* the prefilter — never pay to fetch a job already discarded. |
| 6 | Score | `score.py` | LLM via structured tool-use → three axis scores + a structured requirement extraction. |
| 7 | Gate | `gate.py` | Hard gates force REJECT; soft penalties adjust; composite + verdict computed. |
| 8 | Report | `report.py` | Digest with funnel line; per-job notes written to a local vault. |

**Why fetch descriptions at stage 5, not stage 1.** Description fetch is the
slowest, most rate-limited operation. Fetching after the prefilter means the
engine only pays for jobs that survived the cheap filters — a large cost
saving on every run.

## 5. The scoring model

### Three axes

The LLM returns three independent axis scores (0–100): **fit**,
**realistic**, **strategic**. The composite is a fixed weighted blend:

```
composite = round(fit*0.35 + realistic*0.30 + strategic*0.35)
```

### Hard gates vs soft penalties

**Hard gates** (`gate.py`) run first and force `REJECT` regardless of the
composite — a required language the candidate doesn't speak, a required STEM
degree, VP/C-level seniority, contractor-only employment, on-site outside the
allowed cities, a required credential the candidate lacks. Each gate fires a
ledger row stating its reason.

**Soft penalties** subtract from the composite but are bounded by a floor
rule: a soft penalty can demote `APPLY → MAYBE` or re-rank, but can never
*by itself* push a job into `REJECT`. A reject comes only from a hard gate
or from the model's own low raw scores. This prevents an accumulation of
small penalties from silently manufacturing a rejection.

### Verdict

`APPLY` if composite ≥ 72 **and** realistic ≥ 55. `MAYBE` if composite ≥ 55.
Otherwise `REJECT`. A low model confidence demotes `APPLY → MAYBE`.

## 6. Configuration as data

All of "who the candidate is" and "how scoring behaves" lives in four YAML
files (`config/`), never in Python: `profile.yaml`, `rubric.yaml`,
`sources.yaml`, `queries.yaml`. Changing strategy — a new target city, a
re-tuned penalty, a different threshold — is a config edit, not a code
change. The scoring logic carries a `scoring_logic_version`; bumping it
causes the dedup stage to re-score the existing database under the new rules.

## 7. Resilience

Two failure classes, handled differently:

- **Per-job fault** — a malformed model response. Retried once; if it fails
  again it is recorded as `SCORE_ERROR` (a terminal disposition — still
  conserved) and retried on the next run. The run continues.
- **API-down condition** — HTTP 529/429, timeouts, credit exhaustion.
  Transient errors retry the *same* job with exponential backoff. A sustained
  wall raises a run-level abort: the run is marked `aborted`, and — crucially
  — a *partial digest* of everything found before the abort is still emitted
  and written. Hours of completed work are never discarded.

A circuit breaker aborts the run on either a long consecutive error streak
or a high error rate over a sliding window — so a degraded API does not burn
a thousand jobs marking them all failed.

## 8. Testing strategy

- **Unit tests** — one test file per module, 13 in total. The offline suite
  has zero API cost and runs in CI on every push.
- **Conservation test** — drives the real orchestrator end to end with
  mocked I/O; asserts the conservation equality holds across multiple runs,
  including runs with deliberately injected duplicates and errors.
- **Golden-set test** — runs the real scorer against hand-verified job
  descriptions and asserts a verdict-match rate, with **zero false-rejects**
  as a hard pass condition. A real match wrongly rejected is treated as the
  catastrophic error. This test calls a live LLM and is excluded from CI.

## 9. Honest limitations

A reader evaluating this design should know two things the test suite does
**not** prove:

1. **The three axes are correlated.** They come from one model call, not
   three independent measurements. The composite should be read as a tier
   (apply / maybe / reject), not as meaningful to the individual point. Two
   jobs scoring 72 and 76 are, in practice, the same job.
2. **A green golden-set test proves consistency, not correctness.** It shows
   the scorer reproduces hand-assigned verdicts. It cannot show those
   verdicts predict real outcomes. Only the `applications` feedback loop —
   recording which `APPLY` predictions led to callbacks — can establish
   whether the rubric is actually right. That loop is in the schema and
   fills with use; until it has data, rubric correctness is formally open.

These are not defects to be patched. They are the honest boundary of what an
LLM-scored pipeline can claim about itself, stated so the design is not
oversold.
