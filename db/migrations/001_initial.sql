-- ════════════════════════════════════════════════════════════════
-- Migration 001 — initial schema
-- Job Hunt Engine v4 · forward-only · applied by db/migrate.py
--
-- This is the DDL that takes an empty database to schema version 1.
-- It is identical in effect to db/schema.sql. Future schema changes
-- arrive as new files (002_*.sql, 003_*.sql, ...) — this file is
-- never edited once shipped.
--
-- Reference: Job-Hunt-Engine-v4-Architecture.md §4
-- ════════════════════════════════════════════════════════════════

CREATE TABLE runs (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at              TIMESTAMP NOT NULL,
    finished_at             TIMESTAMP,
    status                  TEXT NOT NULL,
    trigger                 TEXT,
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
    conservation_ok         BOOLEAN,
    runtime_sec             REAL,
    error_detail            TEXT
);

CREATE TABLE jobs (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    source              TEXT NOT NULL,
    external_id         TEXT NOT NULL,
    url                 TEXT,
    title               TEXT NOT NULL,
    company             TEXT NOT NULL,
    location            TEXT,
    workplace_type      TEXT,
    posted_date         TEXT,
    description         TEXT,
    first_seen_run_id   INTEGER REFERENCES runs(id),
    first_seen_at       TIMESTAMP NOT NULL,
    raw_json            TEXT,
    UNIQUE(source, external_id)
);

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
    verdict                 TEXT,
    confidence              REAL,
    primary_archetype       TEXT,
    gate_status             TEXT,
    gate_reasons            TEXT,
    structured_fields       TEXT,
    reasoning_pro           TEXT,
    reasoning_con           TEXT,
    is_latest               BOOLEAN DEFAULT 1
);
CREATE INDEX idx_scores_job ON scores(job_id);
CREATE INDEX idx_scores_latest ON scores(job_id, is_latest);

CREATE TABLE applications (
    job_id          INTEGER PRIMARY KEY REFERENCES jobs(id),
    status          TEXT NOT NULL DEFAULT 'not_applied',
    applied_at      TIMESTAMP,
    last_update_at  TIMESTAMP,
    outcome         TEXT,
    notes           TEXT
);

CREATE TABLE pipeline_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id        INTEGER NOT NULL REFERENCES runs(id),
    job_id        INTEGER REFERENCES jobs(id),
    source        TEXT,
    external_id   TEXT,
    stage         TEXT NOT NULL,
    disposition   TEXT NOT NULL,
    reason        TEXT,
    created_at    TIMESTAMP NOT NULL
);
CREATE INDEX idx_events_run ON pipeline_events(run_id);
CREATE INDEX idx_events_job ON pipeline_events(job_id);
