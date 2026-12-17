## Data Model (M2)

### ER diagram
```mermaid
erDiagram
    VESSEL ||--o{ AIS_POSITION : reports
    MARINE_POINT ||--o{ WAVE_READING : has
    VESSEL {
        INTEGER vessel_key PK
        INTEGER mmsi UK
        TEXT ship_name
        TEXT retrieved_at
        TEXT source_file
    }
    AIS_POSITION {
        INTEGER vessel_key PK, FK
        TEXT observed_at PK
        REAL latitude
        REAL longitude
        REAL sog
        REAL cog
        INTEGER true_heading
        INTEGER nav_status
        INTEGER rate_of_turn
        TEXT retrieved_at
        TEXT source_file
    }
    MARINE_POINT {
        INTEGER point_key PK
        REAL latitude UK
        REAL longitude UK
        TEXT retrieved_at
        TEXT source_file
    }
    WAVE_READING {
        INTEGER point_key PK, FK
        TEXT observed_at PK
        REAL wave_height
        REAL wave_direction
        REAL wave_period
        REAL wind_wave_height
        TEXT retrieved_at
        TEXT source_file
    }
    QUARANTINE {
        INTEGER quarantine_key PK
        TEXT source UK
        TEXT payload_hash UK
        TEXT reason
        TEXT payload
        TEXT retrieved_at
        TEXT source_file
    }
```

### Grain of every table
- `vessel`: one row per vessel (MMSI).
- `marine_point`: one row per Open-Meteo wave-model grid cell (coordinates as returned by the API).
- `ais_position`: one row per AIS position report of one vessel at one timestamp (ms precision, UTC).
- `wave_reading`: one row per grid cell per UTC hour.
- `quarantine`: one row per distinct raw record (per source) that could not be loaded.

### Decisions and findings
**Keys.** Vessel = MMSI; event = (vessel_key, observed_at); wave point = (latitude, longitude) as
returned by the API (the API snaps our requested points to its grid, so we key on the *returned* cell);
wave event = (point_key, observed_at). Tested with `python src/key_tests.py` on the landed raw data:

| Key | Result |
|---|---|
| AIS (mmsi, observed_at) | 72 records, 72 distinct keys: unique |
| Same AIS key with different content | 0: a key always means the same thing |
| MMSI with more than one ship name | 0 of 67 vessels |
| AIS records without a usable key | 0 (nothing needed quarantine) |
| Marine points | 8 distinct (latitude, longitude) |
| Marine (point, time) | 960 distinct keys; 177 of them appear in several files with different values |

The 177 differing marine keys are not key violations: the same forecast hour is re-fetched in later files and
the model revises its values. The loader keeps the version from the most recently retrieved file.

**Missing values.** AIS: non-numeric/unparseable numbers -> NULL, counted in the run summary. AIS
"not available" sentinel codes (heading 511, SOG 102.3, lat 91 / lon 181) are stored *as received* (M3 decision).
Marine: JSON `null` = the model has no value for that cell/hour (e.g. points on land) -> stored as NULL,
**not zero**.

**Unknown references.** Entities are derived from the same record as the event (MMSI and coordinates
travel with every message), so an "unknown vessel" cannot occur. The equivalent failure is a record
*without a usable key* (no/invalid MMSI, unparseable `time_utc`, bad coordinates, broken JSON line): it goes to
`quarantine` verbatim, with a reason, deduplicated by hash: never dropped, never a crash. Structural problems
(a marine file that is not JSON, mismatched array lengths, non-UTC-stamp file names) abort the whole run and
roll everything back.

**Change over time.** Type 1. `vessel.ship_name` keeps the latest non-empty name (newest `retrieved_at`
wins; an empty name never overwrites a known one). The run summary reports how many names changed.
Grid points are immutable; a *new* point in a non-empty DB triggers a warning.

**Timestamps.** AIS `time_utc` (`2026-10-10 11:48:30.614308799 +0000 UTC`) -> `2026-10-10T11:48:30.614Z`
(nanoseconds truncated to ms). Marine times are requested in UTC and are converted explicitly using
`utc_offset_seconds` -> `2026-10-20T13:00Z`. Naive timestamps are quarantined, never guessed.

**Known issues.**
- ShipName is space-padded in the source (we trim it).
- AIS sentinel values (heading 511, SOG 102.3) are stored as received; cleaning is M3.
- Marine forecast hours are revised between fetches (latest fetch wins).
- The AIS sample is small (72 position reports from 67 vessels), so the analytical query rests on very few rows.
- No anchorage polygons yet: "waiting" currently means Sog < 0.5 kn near a wave point, not "inside an anchorage" (M3/M4).
- The data are 10-minute snapshots on a few days, so waiting duration cannot be measured reliably yet.
- Only the calm class (<= 1.5 m) appears in the result: no matched position fell in an hour with waves above 1.5 m.

### Analytical query
`sql/queries/wave_vs_speed.sql`: share of waiting vessels (Sog < 0.5 kn) and average speed by nearest wave
point and wave-height class (<= 1.5 m, 1.5-2.5 m, > 2.5 m).
Result grain: one row per (marine_point, wave class). Each AIS position is matched to its nearest wave point and
its own UTC hour, so it is counted at most once.

```
point_lat  point_lon  wave_class         n_positions  avg_sog_knots  n_waiting  pct_waiting
---------  ---------  -----------------  -----------  -------------  ---------  -----------
40.958336  28.958344  1 calm (<= 1.5 m)  1            11.7           0          0.0
41.375     29.208344  1 calm (<= 1.5 m)  3            6.93           1          33.3
```

### How to build the database
```bash
pip install -r requirements.txt        # requests, websocket-client, python-dotenv
python src/ingest.py                   # M1: land raw data (skip if data/raw already exists)
python src/load.py                     # builds data/maritime.db from scratch; running again changes nothing
python src/key_tests.py                # key evidence (section above)
python src/checks.py                   # six M2 checks on a temporary copy
python src/clean.py                    # M3: builds the cleaned layer from the M2 tables (idempotent, atomic)
python src/validate.py                 # M3: expectations as code (PASS / WARN / STOP)
python src/checks_m3.py                # M3: tests of clean.py and validate.py on synthetic rows
```
The database file is git-ignored (`data/*.db`); anyone with the raw data can rebuild it with `python src/load.py`.

## Data Quality (M3)

The AIS data carry "not available" codes in `true_heading` (20 of 72 rows), `rate_of_turn` (20), `cog` (11) and `nav_status` (3); they become NULL with a flag and the raw value stays next to them. The wave data has no NULLs, but it covers only 5 days (9, 10, 20, 21 and 22 Oct, a 9-day gap in between), its highest wave is 0.64 m, and no reading is above 1.5 m, so the wave-versus-speed question cannot be answered yet. Half of the AIS positions lie more than 180 km from every wave point. Unusual values (29 wave heights) and model plateaus (9) are flagged and kept, never deleted.
Full evidence, issues register, flag dictionary and decisions: [docs/cleaning_report.md](docs/cleaning_report.md).
Profile (committed with outputs): `notebooks/m3_profile.ipynb`.

The M2 tables are never changed. The cleaned layer sits next to them (`sql/clean_schema.sql`): for every
value cleaning can change there is `<col>_raw` (exactly as loaded), `<col>` (cleaned, NULL when not trusted,
never imputed) and `<col>_flag` (why they differ, with a CHECK list). Name, category and identity decisions are
data in `data/mappings/*.csv` (who decided, when, why). Analyses should read vessels through the view
`vessel_resolved`.

```bash
python src/load.py        # M2 tables from data/raw (running it again changes nothing)
python src/clean.py       # cleaned layer + mapping tables; prints flag counts; exit code 1 on failure
python src/validate.py    # PASS / WARN / STOP; exit code 1 if any STOP fails
python src/checks_m3.py   # optional: tests of the cleaning and validation code
```

## Exploration (M4)

![Wave height at the nearest point against vessel speed](figures/fig05_wave_vs_sog.png)

The data cannot answer the project question yet (exploratory): the highest wave in the sample is 0.64 m against the 1.5 m threshold of the question, and only 5 of 72 AIS positions lie within 0.5 degrees of a wave point. Vessel speed is two groups, 43 of 72 positions below 0.5 kn and the rest mostly at 8 to 12 kn, so we report the share of waiting positions rather than the mean. The one comparison we could make (waiting share on 10 Oct against the later windows, +7.5 points, 95% interval -15.9 to +30.6) shows no reliable difference, and the groups have different latitude mixtures. Cleaning changed nothing for the key number. Details, 11 findings with labels and what would change them: [docs/eda_report.md](docs/eda_report.md).

Reproduce from a fresh clone with landed raw data:

```bash
python src/load.py
python src/clean.py
python src/validate.py
jupyter nbconvert --to notebook --execute --inplace notebooks/m4_eda.ipynb
```
The notebook opens the database read-only and writes the seven figures to `figures/`.

## Pipeline (M5)

```bash
python src/run_pipeline.py                 # fetch, load, clean, validate (one command, logs every step)
python src/run_pipeline.py --skip-ingest   # rebuild everything from landed raw data, no network
python src/monitor.py                      # is it healthy? (run log, gaps, completeness, freshness; exit 1 on ALARM)
```
Schedule: hourly (pipeline at minute 7, monitor at minute 20) with cron on  Şeyma's MacBook (macOS); `ops/crontab.txt` has the exact lines, `sh ops/install_cron.sh` installs them.
When a step fails the runner stops, exits with that step's code (124 for a timeout, 75 if another run is in progress) and records the step in `data/pipeline_log.db`; nothing after it runs, so later steps never see half-written data.
A missed run is healed by the next one for the wave data (the request reaches back to the last landed file plus a 30-hour overlap) but not for AIS, which has no history; `monitor.py` reports both. Details, drills and what can still go wrong: [docs/pipeline.md](docs/pipeline.md).

### Status
M5 — pipeline running on a schedule since 2026-11-23.

## Serving layer (M6)

- `serving_wave_point_day`: one row per marine point per local day (Europe/Istanbul), with the additive parts of the wave mean and `is_valid_day`.
- `serving_ais_position`: one row per AIS position, with `is_trusted`, `is_waiting`, the nearest wave point, `is_near` and the wave height of that hour.

Rules, diagram, history decisions, measurements and the failure drills: [docs/design.md](docs/design.md).

```bash
python src/run_pipeline.py --skip-ingest   # rebuilds core and serving layer, then validates
python src/measure.py                      # sizes, plans and times quoted in docs/design.md
```

Status: M6 — serving layer built by the pipeline since 2026-12-11; design justified in docs/design.md.

## Model (M7)

We predict the share of waiting vessels near a marine point in a local 6-hour block, from the previous block (waiting share and wave height), one block (6 hours) ahead.

| Forecast | MAE on the final test set |
|---|---|
| Model (ridge on the anomaly) | 0.0639 |
| Baseline: the point's training mean | 0.0671 |
| Baseline: persistence | 0.0740 |

Model − best baseline: −0.0032 [−0.0115, 0.0036], paired bootstrap over 5 test days: the difference is not established. Details in docs/model_report.md.

```bash
python src/run_pipeline.py --skip-ingest   # rebuilds serving layer, training table, model and card
cat models/block_share_ridge.json          # every number in docs/model_report.md
```

Status: M7 — model trained by the pipeline since 2026-12-13; evaluation in docs/model_report.md.
