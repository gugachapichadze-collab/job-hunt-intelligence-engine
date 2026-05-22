#!/bin/bash
# assemble_public_repo.sh — builds the clean, public-safe portfolio repo.
#
# Copies the real engine code from job_hunt_v4/ into job-hunt-engine-public/,
# EXCLUDING every file that contains personal data. Personal config files are
# replaced by genericised .example templates (created separately).
#
# Safe to re-run: it only copies code, never secrets, DBs, or personal config.
# Run:  bash assemble_public_repo.sh

set -eu

SRC="$HOME/Documents/GugaBrain/job_hunt_v4"
DST="$HOME/Documents/GugaBrain/job-hunt-engine-public"

echo "=== assembling public repo ==="
echo "source: $SRC"
echo "dest:   $DST"
echo

mkdir -p "$DST/core" "$DST/config" "$DST/db/migrations" "$DST/tests/golden_set" "$DST/docs" "$DST/.github/workflows"

# ── core/ — all 10 stage + support modules (pure code, no personal data) ──
echo "[core]    copying 10 modules"
cp "$SRC"/core/*.py "$DST/core/"

# ── db/ — schema, migrations, merge tooling (code only) ──
echo "[db]      copying schema + migrations"
cp "$SRC"/db/schema.sql       "$DST/db/"
cp "$SRC"/db/migrate.py       "$DST/db/"
cp "$SRC"/db/merge_legacy.py  "$DST/db/"
cp "$SRC"/db/migrations/*.sql "$DST/db/migrations/"

# ── tests/ — all test files (code only) ──
echo "[tests]   copying 13 test files + runner"
cp "$SRC"/tests/test_*.py        "$DST/tests/"
cp "$SRC"/tests/refetch_golden_set.py "$DST/tests/" 2>/dev/null || true

# Golden set: copy ONLY the 6 synthetic JDs (engineered test fixtures, no
# copyright concern). The 12 real scraped company JDs are NOT copied.
echo "[tests]   copying 6 synthetic golden fixtures (real scraped JDs excluded)"
cp "$SRC"/tests/golden_set/synthetic_*.txt "$DST/tests/golden_set/"

# ── top-level code files (no personal data) ──
echo "[root]    copying pipeline, cli, runner, requirements"
cp "$SRC"/pipeline.py     "$DST/"
cp "$SRC"/cli.py          "$DST/"
cp "$SRC"/run_tests.py    "$DST/"
cp "$SRC"/requirements.txt "$DST/"
cp "$SRC"/config/loader.py "$DST/config/"

# ── CI workflow ──
if [ -f "$SRC/../GugaBrain/.github/workflows/tests.yml" ]; then
  cp "$SRC/../GugaBrain/.github/workflows/tests.yml" "$DST/.github/workflows/"
  echo "[ci]      copied tests.yml"
fi

# ── deliberately NOT copied (personal / sensitive) ──
echo
echo "EXCLUDED (personal — never copied):"
echo "  config/cv.md                  — personal CV"
echo "  config/profile.yaml           — personal job-search profile"
echo "  config/rubric.yaml            — (use .example)"
echo "  config/queries.yaml           — personal search terms"
echo "  config/sources.yaml           — (use .example)"
echo "  tests/golden_set/<12 real>.txt — scraped company JDs"
echo "  *.db  logs/  *.log  venv/  .env  — data, secrets, runtime"
echo
echo "=== code copy done — .example configs + docs written separately ==="
