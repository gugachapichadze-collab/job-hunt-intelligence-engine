# Setup

This is a personal automation tool, not a hosted service. There is no UI and
no account system. Running it means supplying your own configuration, your
own API credentials, and your own database. This guide covers a local setup.

## Requirements

- Python 3.12+
- An Anthropic API key (for the scoring stage)
- macOS or Linux (the scheduled-run wrapper uses `launchd`; on Linux use
  `cron` instead)

## 1. Install

```bash
git clone <your-fork-url> job-hunt-engine
cd job-hunt-engine
python3.12 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
```

The core modules and the offline test suite are pure standard library. The
third-party packages in `requirements.txt` are needed only for a real run:
`pyyaml` (config), `python-jobspy` (scraping), `requests` (description fetch
and notifications), `anthropic` (LLM scoring).

## 2. Configure

Copy each example config and edit it for your situation:

```bash
cp config/profile.example.yaml  config/profile.yaml
cp config/rubric.example.yaml   config/rubric.yaml
cp config/sources.example.yaml  config/sources.yaml
cp config/queries.example.yaml  config/queries.yaml
```

- `profile.yaml` — who you are: home city, relocation cities, languages,
  salary floor, target titles, credentials you lack.
- `queries.yaml` — what to search: role terms × locations.
- `sources.yaml` — scraping parameters per source.
- `rubric.yaml` — scoring weights, thresholds, gates, penalties.

The real `*.yaml` files are git-ignored — only the `*.example.yaml`
templates are tracked.

## 3. Credentials

The engine reads secrets from environment variables — never from a file in
the repo. Set at minimum:

```bash
export ANTHROPIC_API_KEY="your-key-here"
```

If you enable the optional notification digest, also set the relevant
notification token and channel variables (see `pipeline.py`).

## 4. Initialise the database

```bash
python db/migrate.py
```

This creates the SQLite database with the five-table schema. The database
file is git-ignored.

## 5. Run the test suite

```bash
python run_tests.py
```

The offline suite has zero API cost and should report all test files
passing. To additionally run the live-LLM golden-set calibration test:

```bash
python run_tests.py --with-golden
```

## 6. A dry run

```bash
python pipeline.py --dry-run
```

A dry run scrapes and scores into a scratch database, prints the funnel, and
sends no notifications and writes no notes — safe for verifying the setup.

## 7. A production run

```bash
python pipeline.py
```

This scrapes, scores, writes per-job notes, and sends the digest. A first
full run over a wide lookback window can take a few hours; subsequent daily
runs over a short window are much faster, since the dedup stage skips
everything already scored.

## 8. Scheduling (optional)

To run unattended, schedule the provided wrapper script. On macOS, adapt the
`launchd` plist; on Linux, add a `cron` entry. The machine must be awake at
the scheduled time. A missed run is caught up when the machine next wakes.

## CLI

```bash
python cli.py applied <job_id>          # mark a job as applied to
python cli.py status <job_id> <state>   # update an application's status
python cli.py funnel                    # show the most recent run's funnel
python cli.py calibration               # engine verdict vs real outcome
```

The `calibration` command is the feedback loop: as you record real
application outcomes, it shows whether `APPLY` verdicts actually predict
callbacks — the only true test of whether the rubric is correct.
