# Job Hunt Intelligence Engine

A self-built automation pipeline that runs a daily, EU-wide job search end to
end: it scrapes job boards, scores every posting against a candidate profile
with an LLM, stores results in a relational database, and delivers a ranked
digest. It is built around one structural guarantee — **no job is ever
silently lost** — and that guarantee is the most interesting thing about it.

This repository is a **portfolio snapshot**. It is the real engine code and
architecture, with the owner's personal configuration replaced by generic
`.example` templates. It is shared to show how the system is built, not as a
hosted product.

---

## Why this exists

The first version of this engine (v3.x) was a quiet failure. It was not a
job-matcher with bugs — it was a funnel of five sequential filters, four of
which discarded jobs *before any verdict was recorded*: no log line, no
database row. One production run scraped 535 jobs and recorded verdicts on 15.
The other ~520 vanished untraced. The owner spent weeks believing the job
market was tiny. It was not — the funnel was leaking ~97% of its own input.

v4 is the complete rewrite. Its central design principle is a direct answer
to that failure.

## Core principle — conservation of jobs

> Every job that enters the pipeline exits it with exactly one recorded
> terminal disposition.

At the end of every run, `raw_scraped` must equal the sum of terminal
dispositions in the `pipeline_events` ledger — or the run is flagged `error`
and a conservation failure is reported. A job that is dropped, deduplicated,
prefiltered, gated, or scored is *always* accounted for by a ledger row. A
job that disappears breaks the arithmetic and the run fails loudly.

This turns silent data loss — the bug class that killed v3 — into a
structural impossibility rather than something you hope you remembered to
test for.

## Architecture at a glance

An 8-stage pipeline. Each stage is an isolated, independently-tested module.

```
scrape → normalize → dedup → prefilter → fetch-descriptions → score → gate → report
```

1. **Scrape** — city-granular queries against a job-board scraper; listings
   only. A failed query is recorded, never fatal.
2. **Normalize** — raw rows become canonical job records; jobs with no
   external ID get a synthetic hash ID so they remain trackable.
3. **Dedup** — keyed on `(source, external_id)`. Classifies each job: new,
   needs-rescore (scored under an older logic version), already-scored, or
   duplicate.
4. **Prefilter** — kills only unambiguous non-jobs (warehouse, nurse,
   welder). Borderline titles deliberately pass — recall is favoured over
   precision at this stage.
5. **Fetch descriptions** — full job text is fetched only for survivors,
   *after* the prefilter, so the engine never pays to fetch text for a job it
   has already discarded.
6. **Score** — each job is sent to an LLM via structured tool-use. The model
   returns three axis scores plus a structured extraction of the job's hard
   requirements.
7. **Gate** — deterministic hard gates can force a `REJECT` regardless of
   score; soft penalties adjust scores; a composite and verdict are computed.
8. **Report** — builds the digest with a funnel summary line; writes
   per-job notes to a local vault.

See [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) for the full design.

## The scoring model

Each job gets three independent axis scores (0–100):

- **Fit** — match between the role's requirements and the candidate's
  background.
- **Realistic** — likelihood of clearing screening given seniority, years,
  domain.
- **Strategic** — career value of the role if won.

`composite = round(fit*0.35 + realistic*0.30 + strategic*0.35)`

**Hard gates** run before the composite matters and force `REJECT`:
required language the candidate doesn't speak, required STEM degree,
VP/C-level seniority, contractor-only employment, on-site outside the
candidate's home and relocation cities, and named credentials the candidate
lacks.

**Soft penalties** demote but never gate. A floor rule guarantees a soft
penalty can re-rank or demote `APPLY → MAYBE`, but can never *manufacture* a
`REJECT` — a reject comes only from a hard gate or the model's own raw
scores.

**Verdict:** `APPLY` (composite ≥ 72 and realistic ≥ 55), `MAYBE`
(composite ≥ 55), else `REJECT`.

## Resilience

The engine separates two failure classes:

- A **per-job fault** (a malformed model response) is retried once, then
  recorded as a score error and retried on the next run. The run continues.
- An **API-down condition** (HTTP 529/429, timeouts, credit exhaustion) is a
  run-level event: transient errors retry the same job with exponential
  backoff; a sustained wall aborts the run *cleanly* — marking it `aborted`
  and emitting a partial digest of whatever was found — rather than marking a
  thousand jobs as failures. A circuit breaker also aborts on a sustained
  error streak or a high error rate over a sliding window.

## Testing

- **13 test files**, each shipped alongside the module it covers. The offline
  suite has zero API cost and runs on every push via GitHub Actions.
- **A conservation test** drives the real orchestrator over the real stage
  modules with mocked I/O and asserts `raw_scraped == terminal_total` across
  multiple runs.
- **A golden-set test** runs the real scorer against hand-verified job
  descriptions and asserts a verdict-match rate, with zero false-rejects as a
  hard requirement — a real match wrongly killed is the catastrophic error.
  (This test calls a live LLM and is excluded from CI.)

```
python run_tests.py            # offline suite — no API cost
python run_tests.py --with-golden   # adds the live-LLM calibration test
```

## Tech stack

Python 3.12 · SQLite · an LLM API (Anthropic Claude) for scoring ·
`python-jobspy` for scraping · `launchd` for unattended scheduling.
No web framework, no ORM — deliberately minimal.

## Repository layout

```
core/        the 8 pipeline stage modules + data models, ledger, persistence
config/      configuration-as-data: profile, rubric, sources, queries (YAML)
             — provided here as .example templates
db/          schema, migrations, legacy-merge tooling
tests/       13 test files + a synthetic golden-set sample
docs/        architecture and design write-ups
pipeline.py  the orchestrator — wires the 8 stages, owns the conservation check
cli.py       operator commands: applied / status / funnel / calibration
```

## Running it

This is a personal tool; it is not a hosted service and has no UI. To run it
you would supply your own `config/*.yaml` (copy the `.example` files), your
own API credentials via environment variables, and your own database. See
[`docs/SETUP.md`](docs/SETUP.md).

## Status & honest limitations

The engine works: every module is tested, the conservation guarantee holds,
the scoring is calibrated against hand-verified cases. Two honest limitations
a reader should know:

- The three axis scores come from a single model call, so they are
  correlated, not independent measurements. The weighted composite should be
  read as a *tier* (apply / maybe / reject), not as precise to the point.
- A passing golden-set test proves the scorer is *self-consistent*, not that
  its rubric is *correct*. Rubric correctness can only be established by an
  outcome feedback loop — recording which `APPLY` predictions actually led to
  callbacks. That loop exists in the schema (`applications` table, `cli.py
  calibration`) and fills with use.

## License

MIT — see [`LICENSE`](LICENSE).
