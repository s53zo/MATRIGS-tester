# Repository Guidelines

## Project Structure & Module Organization
- Core automation lives in `matrigs.py`, `measure_v11.py`, and `diagnose_v2.py`; legacy revisions (e.g. `measure_v9.py`) remain for reference but new work should target the v11 series.
- Helper runners (`run_single_pair.py`, `run_single_pair_v2.py`) filter routing CSVs for ad-hoc checks. Generated data (CSV route tables, `measure.jsonl`) stays in the repo root or under `data/` when you pass `--output-dir`.
- RF topology sources (`diagram.drawio.*`, `diagram.xml`) feed the graph builder. Keep these exports synced before regenerating paths to ensure switching logic mirrors the latest station layout.

## Build, Test, and Development Commands
- `python3 matrigs.py` — scrape MQTT, fetch `diagram.xml`, and regenerate all routing CSVs (requires broker at `10.0.10.9`).
- `python3 measure_v11.py --paths-file paths_ABcoverage.csv --broker 10.0.10.9 --port 4883 --output-dir data --debug` — run a controlled sweep with verbose MQTT trace.
- `python3 diagnose_v2.py --paths paths_ABcoverage.csv --dest A1-80 --freq 14000000 --threshold 1.8` — interactive SWR triage using `measure_v11.py` under the hood.
- Always work inside a Python 3.10+ virtualenv and install dependencies via `pip install -r requirements.txt` if/when the file appears; for now, `paho-mqtt`, `networkx`, and `pandas` are mandatory.

## Coding Style & Naming Conventions
- Python files use 4-space indentation, descriptive snake_case functions, and ALL_CAPS module constants (`BROKER_HOST` etc.).
- Match existing command-topic helpers (`t_set`) and keep MQTT topics literal strings—avoid f-string drift that introduces double slashes.
- Keep inline comments purposeful: explain non-obvious RF behaviors (e.g., why A1-80 toggles twice), not trivial assignments.

## Testing Guidelines
- Before merging, rerun `python3 matrigs.py` to ensure routes still serialize and network lookups succeed.
- Validate measurement flows with a dry sweep (`--freq` pointing at a known safe frequency) and confirm `measure.jsonl` grows with new entries.
- Use `python3 -m compileall .` as a quick syntax smoke test when touching multiple modules.

## Commit & Pull Request Guidelines
- Keep commit subjects short, present-tense, and task-focused (`Regenerate AB coverage tables`). Body SHOULD call out broker tweaks, new CSV schema, or measurement side effects.
- Pull requests should summarize scope, list touched scripts, note required hardware access (broker/analyzer), and confirm routes + measurement scripts were exercised. Link tracker tickets or station logs when available.
