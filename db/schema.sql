-- ════════════════════════════════════════════════════════════════
-- Job Hunt Engine v4 — canonical database schema
-- Schema version: 1  (state after migrations through 001_initial.sql)
--
-- Reference snapshot. The migration runner (db/migrate.py) is what
-- actually builds a database, by applying db/migrations/NNN_*.sql.
-- This file documents the resulting canonical state and can also
-- initialise a fresh DB directly:  sqlite3 new.db < db/schema.sql
--
-- Reference: Job-Hunt-Engine-v4-Architecture.md §4
-- ════════════════════════════════════════════════════════════════

-- ────────────────────────────────────────────────────────────────
-- runs : one row per pipeline execution. The funnel record.
-- ────────────────────────────────────────────────────────────────
CREATE TABLE runs (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at              TIMESTAMP NOT NULL,
    finished_at             TIMESTAMP,
    status                  TEXT NOT NULL,        -- running|complete|error|aborted
    trigger                 TEXT,                 -- scheduled|manual|catchup
    scoring_logic_version   TEXT NOT NULL,
    build_version           TEXT NOT NULL,
    raw_scraped             INTEGER DEFAULT 0,
    after_source_dedup      INTEGER DEFAULT 0,
    new_jobs                INTEGER DEFAULT 0,
    rescored_jobs           INTEGER DEFAULT 0,
    skipped_already_scored  INTEGER DEFAULT 0,
    prefiltered             INTEGER DEFAULT 0,
    scored                  INTEGER DEFAULT 0,
    score_errors            INTEGER DEFAULT 0,
    gated                   INTEGER DEFAULT 0,
    verdict_apply           INTEGER DEFAULT 0,
    verdict_maybe           INTEGER DEFAULT 0,
    verdict_reject          INTEGER DEFAULT 0,
    conservation_ok         BOOLEAN,              -- the Law 1 assertion result
    runtime_sec             REAL,
    error_detail            TEXT
);

-- ────────────────────────────────────────────────────────────────
-- jobs : immutable posting record. Written once, never updated.
-- ────────────────────────────────────────────────────────────────
CREATE TABLE jobs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source              TEXT NOT NULL,
    external_id         TEXT NOT NULL,
    url                 TEXT,
    title               TEXT NOT NULL,
    company             TEXT NOT NULL,
    location            TEXT,
    workplace_type      TEXT,             -- remote|hybrid|onsite|unknown
    posted_date         TEXT,
    description         TEXT,             -- FULL, up to 8000 chars
    first_seen_run_id   INTEGER REFERENCES runs(id),
    first_seen_at       TIMESTAMP NOT NULL,
    raw_json            TEXT,
    UNIQUE(source, external_id)
);

-- ────────────────────────────────────────────────────────────────
-- scores : APPEND-ONLY. Multiple rows per job allowed.
--          Re-scoring INSERTs a new row; never overwrites.
-- ────────────────────────────────────────────────────────────────
CREATE TABLE scores (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id                  INTEGER NOT NULL REFERENCES jobs(id),
    run_id                  INTEGER NOT NULL REFERENCES runs(id),
    scoring_logic_version   TEXT NOT NULL,
    scored_at               TIMESTAMP NOT NULL,
    fit_score               INTEGER,
    realistic_score         INTEGER,
    strategic_score         INTEGER,
    composite               INTEGER,
    verdict                 TEXT,         -- APPLY|MAYBE|REJECT
    confidence              REAL,
    primary_archetype       TEXT,
    gate_status             TEXT,         -- passed|gated
    gate_reasons            TEXT,         -- JSON array
    structured_fields       TEXT,         -- JSON: full extracted schema
    reasoning_pro           TEXT,         -- JSON array
    reasoning_con           TEXT,         -- JSON array
    is_latest               BOOLEAN DEFAULT 1   -- exactly one per job is 1
);
CREATE INDEX idx_scores_job ON scores(job_id);
CREATE INDEX idx_scores_latest ON scores(job_id, is_latest);

-- ────────────────────────────────────────────────────────────────
-- applications : the feedback loop. SCORING NEVER WRITES THIS TABLE.
-- ────────────────────────────────────────────────────────────────
CREATE TABLE applications (
    job_id          INTEGER PRIMARY KEY REFERENCES jobs(id),
    status          TEXT NOT NULL DEFAULT 'not_applied',
                    -- not_applied|applied|screening|interview|offer|rejected|withdrawn
    applied_at      TIMESTAMP,
    last_update_at  TIMESTAMP,
    outcome         TEXT,
    notes           TEXT
);

-- ────────────────────────────────────────────────────────────────
-- pipeline_events : THE CONSERVATION LEDGER.
--   Every job, every stage, every run. This is what makes silent
--   loss structurally impossible.
-- ────────────────────────────────────────────────────────────────
CREATE TABLE pipeline_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES runs(id),
    job_id        INTEGER REFERENCES jobs(id),   -- null only pre-insert
    source        TEXT,
    external_id   TEXT,
    stage         TEXT NOT NULL,   -- scraped|dedup|prefilter|score|gate|verdict
    disposition   TEXT NOT NULL,   -- passed|dropped_duplicate|skipped_already_scored|
                                   -- dropped_prefilter|scored|score_error|gated|
                                   -- apply|maybe|reject
    reason        TEXT,
    created_at    TIMESTAMP NOT NULL
);
CREATE INDEX idx_events_run ON pipeline_events(run_id);
CREATE INDEX idx_events_job ON pipeline_events(job_id);
