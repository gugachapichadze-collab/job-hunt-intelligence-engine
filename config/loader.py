"""
config/loader.py — loads and validates the four v4 config files.

Reads profile.yaml, rubric.yaml, sources.yaml, queries.yaml; validates
required keys; expands the query groups into a flat list; fails LOUD on
any missing or malformed key (Law 9 — fail loud).

Acceptance (BUILD-PLAN Step 4):
    python -c "from config.loader import load_config; load_config()"
prints a clean parsed summary.
"""

import sys
from pathlib import Path

try:
    import yaml
except ImportError:
    sys.exit("config error: PyYAML not installed — run:  pip install pyyaml")

CONFIG_DIR = Path(__file__).resolve().parent

REQUIRED_KEYS = {
    "profile.yaml": [
        "home_city", "relocation_cities", "relocation_soft_penalty",
        "salary_floor_eur", "salary_target_band", "languages_fluent",
        "languages_blocking_if_required", "anchor_titles", "hard_exclusions",
    ],
    "rubric.yaml": [
        "scoring_logic_version", "weights", "thresholds", "hard_gates",
        "soft_penalties", "archetypes",
    ],
    "sources.yaml": ["linkedin", "remotive"],
    "queries.yaml": ["groups"],
}


def _fail(msg):
    sys.exit(f"CONFIG ERROR: {msg}")


def _load_yaml(name):
    path = CONFIG_DIR / name
    if not path.is_file():
        _fail(f"missing file {path}")
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        _fail(f"{name} is not valid YAML: {e}")
    if not isinstance(data, dict):
        _fail(f"{name} must be a mapping at the top level")
    missing = [k for k in REQUIRED_KEYS[name] if k not in data]
    if missing:
        _fail(f"{name} missing required keys: {missing}")
    return data


def _expand_queries(qdata):
    """Query groups (terms × locations) -> flat list of query dicts."""
    groups = qdata["groups"]
    if not isinstance(groups, list) or not groups:
        _fail("queries.yaml 'groups' must be a non-empty list")
    queries = []
    for g in groups:
        name = g.get("name", "<unnamed>")
        remote = bool(g.get("remote", False))
        terms = g.get("terms") or []
        locations = g.get("locations") or []
        if not terms or not locations:
            _fail(f"query group '{name}' needs both 'terms' and 'locations'")
        for loc in locations:
            # Bug 22 guard: a non-remote location must be "City, Country"
            if not remote and "," not in loc:
                _fail(f"query group '{name}': location '{loc}' must be "
                      f"a fully-qualified 'City, Country' string (Bug 22)")
            for term in terms:
                queries.append({"group": name, "term": term,
                                 "location": loc, "remote": remote})
    return queries


def _cross_checks(profile, rubric):
    if not isinstance(profile["salary_floor_eur"], (int, float)) \
            or profile["salary_floor_eur"] <= 0:
        _fail("profile.salary_floor_eur must be a positive number")

    weights = rubric["weights"]
    total = sum(float(weights.get(k, 0))
                for k in ("fit", "realistic", "strategic"))
    if abs(total - 1.0) > 1e-6:
        _fail(f"rubric.weights (fit+realistic+strategic) must sum to 1.0 "
              f"— got {total}")

    th = rubric["thresholds"]
    for tier, keys in (("apply", ("composite_min", "realistic_min")),
                       ("maybe", ("composite_min",))):
        if tier not in th:
            _fail(f"rubric.thresholds missing '{tier}'")
        for k in keys:
            if k not in th[tier]:
                _fail(f"rubric.thresholds.{tier} missing '{k}'")


def load_config():
    profile = _load_yaml("profile.yaml")
    rubric = _load_yaml("rubric.yaml")
    sources = _load_yaml("sources.yaml")
    qdata = _load_yaml("queries.yaml")

    _cross_checks(profile, rubric)
    queries = _expand_queries(qdata)

    config = {"profile": profile, "rubric": rubric,
              "sources": sources, "queries": queries}
    _print_summary(config)
    return config


def _print_summary(c):
    p, r, s, q = c["profile"], c["rubric"], c["sources"], c["queries"]
    th = r["thresholds"]
    print("config loaded OK")
    print(f"  profile  : home={p['home_city']}, "
          f"{len(p['relocation_cities'])} relocation cities, "
          f"salary floor EUR {p['salary_floor_eur']:,}")
    print(f"  rubric   : logic={r['scoring_logic_version']}, "
          f"APPLY composite>={th['apply']['composite_min']} "
          f"& real>={th['apply']['realistic_min']}, "
          f"MAYBE>={th['maybe']['composite_min']}")
    print(f"           : {len(r['hard_gates'])} hard gates, "
          f"{len(r['soft_penalties'])} soft penalties")
    print(f"  sources  : linkedin={'on' if s['linkedin'].get('enabled') else 'off'}, "
          f"remotive={'on' if s['remotive'].get('enabled') else 'off'}")
    groups = {x["group"] for x in q}
    print(f"  queries  : {len(q)} expanded across {len(groups)} groups "
          f"({', '.join(sorted(groups))})")


if __name__ == "__main__":
    load_config()
