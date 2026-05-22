#!/usr/bin/env python3
"""
db/migrate.py — Job Hunt Engine v4 migration runner.

Applies db/migrations/NNN_*.sql in numeric order. Tracks what has been
applied in a schema_migrations table, so re-running only applies new
migrations (idempotent).

Usage:
    python db/migrate.py [--db PATH]      # default PATH: jobs.db

Acceptance (BUILD-PLAN Step 2):
    python db/migrate.py --db /tmp/test_v4.db   -> creates 5 tables + indexes
    re-run the same command                     -> no-op

Note: each migration is applied with executescript() and is expected to
contain DDL only. A migration that fails partway should be fixed and the
target DB recreated — migrations are forward-only.
"""

import argparse
import sqlite3
import sys
from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def ensure_migrations_table(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        "  version    TEXT PRIMARY KEY,"
        "  applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP"
        ")"
    )
    conn.commit()


def applied_versions(conn):
    return {row[0] for row in
            conn.execute("SELECT version FROM schema_migrations").fetchall()}


def discover_migrations():
    if not MIGRATIONS_DIR.is_dir():
        sys.exit(f"ERROR: migrations directory not found: {MIGRATIONS_DIR}")
    files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not files:
        sys.exit(f"ERROR: no .sql migrations found in {MIGRATIONS_DIR}")
    return files


def migration_version(path):
    # "001_initial.sql" -> "001"
    return path.name.split("_", 1)[0]


def main():
    ap = argparse.ArgumentParser(description="v4 DB migration runner")
    ap.add_argument("--db", default="jobs.db",
                    help="SQLite database path (default: jobs.db)")
    args = ap.parse_args()

    conn = sqlite3.connect(args.db)
    conn.execute("PRAGMA foreign_keys = ON")

    ensure_migrations_table(conn)
    done = applied_versions(conn)
    migrations = discover_migrations()

    applied_now = []
    for path in migrations:
        version = migration_version(path)
        if version in done:
            print(f"  skip   {path.name}  (already applied)")
            continue
        sql = path.read_text(encoding="utf-8")
        try:
            conn.executescript(sql)
            conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (?)", (version,)
            )
            conn.commit()
        except Exception as e:
            conn.rollback()
            conn.close()
            sys.exit(f"ERROR applying {path.name}: {e}")
        applied_now.append(path.name)
        print(f"  apply  {path.name}  OK")

    if not applied_now:
        print("  nothing to apply — database already up to date")

    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()]
    indexes = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='index' "
        "AND name NOT LIKE 'sqlite_%' ORDER BY name"
    ).fetchall()]
    conn.close()

    print(f"\n  DB:      {args.db}")
    print(f"  tables:  {', '.join(tables)}")
    print(f"  indexes: {', '.join(indexes)}")


if __name__ == "__main__":
    main()
