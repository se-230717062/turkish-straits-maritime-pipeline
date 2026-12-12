# Serving Layer Design — turkish-straits-maritime-pipeline

> Status: M6 — serving layer built by the pipeline since 2026-12-11. Numbers in section 4 come from `python src/measure.py`, run on a fresh `--skip-ingest` build of the landed raw files; section 3 and 5 paste the output of `src/history_evidence.py` and `src/drills_m6.py`.

## 1. The questions

They are the questions of the M4 report (`docs/eda_report.md`), taken from `sql/queries/` and the M4 notebook.

| # | Question | Asked how often, by whom | Rules the core query repeats |
|---|---|---|---|
| Q1 | Of the vessels near a wave point, what share is waiting (below 0.5 knots), per collection window? | once per report today; it would be a dashboard panel (every page load) if we kept it | filter (trusted sog and row flags) · clock (UTC window) · coverage (a position needs a trusted wave at its hour) · nearest point and 0.5 degree radius |
| Q2 | What is the mean wave height at each point, over the days that have enough data? | once per report | filter (trusted wave flags) · clock (local day, Europe/Istanbul) · coverage (18 of 24 hours) |
| Q3 | How does speed change with the wave height at the nearest point? | once per report; also the first input of any model | filter (both) · clock (the UTC hour of the position) · nearest point and radius |
| Q4 | How many local days per point have enough data to count? | once per report, and after every build as a coverage figure | clock (local day) · coverage (18 of 24 hours) |

The core query of Q1 as it runs today against the cleaned tables (the same SQL `drills_m6.py` uses, with `:cos2 = 0.587`, `:radius2 = 0.25`, `:wait = 0.5`). Every one of its five rules is written out here, and every other question repeats some of them:

```sql
WITH d AS (SELECT p.vessel_key, p.observed_at, p.sog, m.point_key,
           (p.latitude - m.latitude) * (p.latitude - m.latitude)
         + :cos2 * (p.longitude - m.longitude) * (p.longitude - m.longitude) AS dist2
           FROM ais_position_clean AS p CROSS JOIN marine_point AS m
           WHERE p.sog IS NOT NULL AND p.latitude IS NOT NULL AND p.longitude IS NOT NULL
             AND p.sog_flag IN ('ok', 'unusual_high')
             AND p.row_flag IN ('ok', 'nav_status_conflicts_with_sog')),
nearest AS (SELECT *, ROW_NUMBER() OVER (PARTITION BY vessel_key, observed_at ORDER BY dist2, point_key) AS rn FROM d)
SELECT COUNT(*), SUM(n.sog < :wait) FROM nearest AS n
JOIN wave_reading_clean AS w ON w.point_key = n.point_key AND w.observed_at = strftime('%Y-%m-%dT%H:00Z', n.observed_at)
WHERE n.rn = 1 AND n.dist2 <= :radius2 AND w.wave_height IS NOT NULL
  AND w.wave_height_flag IN ('ok', 'unusual_high', 'stuck_value');
```

The same question against the serving layer, with the rules gone:

```sql
SELECT COUNT(*), SUM(is_waiting) FROM serving_ais_position WHERE is_near = 1 AND wave_height IS NOT NULL;
```

Both return the same answer on the data of the drill (section 5, part 5): 14,580 positions, 12,296 waiting.

The serving queries of the four questions (the same text is in `src/measure.py`, which times them):

| # | Serving query |
|---|---|
| Q1 | `SELECT substr(observed_at, 1, 13) AS window, COUNT(*), SUM(is_waiting) FROM serving_ais_position WHERE is_near = 1 AND wave_height IS NOT NULL GROUP BY window` |
| Q2 | `SELECT point_key, SUM(sum_wave_height) / SUM(n_trusted), COUNT(*) FROM serving_wave_point_day WHERE is_valid_day = 1 GROUP BY point_key` |
| Q3 | `SELECT ROUND(wave_height, 1), COUNT(*), ROUND(AVG(sog), 2) FROM serving_ais_position WHERE is_near = 1 AND wave_height IS NOT NULL GROUP BY ROUND(wave_height, 1)` |
| Q4 | `SELECT point_key, SUM(is_valid_day), COUNT(*) FROM serving_wave_point_day GROUP BY point_key` |

## 2. The design

```
core (cleaned, M3)                                   serving (M6, rebuilt on every run)

vessel ───────────┐
                  ├── ais_position_clean ──┐
marine_point ─────┤                        ├──► serving_ais_position   (1 row per AIS position)
                  └── wave_reading_clean ──┤       nearest point, distance, is_near, is_waiting, wave of that hour
                                           └──► serving_wave_point_day (1 row per point per local day)
                                                   n_hours, n_trusted, sum_wave_height, max, is_valid_day
```

| Table | Grain (one sentence) | Built from | Rebuilt |
|---|---|---|---|
| `serving_wave_point_day` | One row per marine point per local day (Europe/Istanbul). | `wave_reading_clean` | dropped and recreated in one transaction by `build_serving.py` on every run |
| `serving_ais_position` | One row per AIS position (vessel, observation time): every cleaned position, trusted or not. | `ais_position_clean`, `marine_point`, `wave_reading_clean` | same |

| Column | Table | Additive / semi-additive / non-additive | Stored with |
|---|---|---|---|
| `n_hours`, `n_trusted` | wave_point_day | additive | — |
| `sum_wave_height` | wave_point_day | additive (it exists only to build a mean) | `n_trusted`: mean = sum / count at any coarser grain; the mean itself is never stored |
| `max_wave_height` | wave_point_day | non-additive (combine only with MAX) | — |
| `is_valid_day` | wave_point_day | non-additive flag (a coverage rule as a column) | `n_trusted` |
| `is_trusted`, `is_waiting`, `is_near` | ais_position | additive 0/1 (a share = SUM / COUNT) | the row itself is the denominator |
| `sog`, `dist2`, `wave_height` | ais_position | non-additive (levels and distances) | — |

Rules applied once, in the build (`src/build_serving.py`, constants at the top):

| Rule | Value | Where it comes from |
|---|---|---|
| Quality filter | sog flag in (ok, unusual_high), row flag in (ok, nav_status_conflicts_with_sog), wave flag in (ok, unusual_high, stuck_value) | M4 main filter |
| Clock | local = Europe/Istanbul, converted in Python with the zone's rules (not `+3 hours`) | M4: the place the data describes |
| Coverage | a local day is valid with at least 18 trusted hourly readings, stored as `is_valid_day`; no row is dropped | M4 |
| Matching | nearest marine point, distance in degrees with longitude scaled by 0.587, near = within 0.5 degrees | M4 |
| Waiting | sog below 0.5 knots | M4 |
| Calendar | the local date only; no holiday or weekday attributes | no question groups by them |

The build is a pure function of the cleaned layer: it needs no clock, so two runs on the same data give identical tables (section 5, part 2).

### Star or not
We did not build a star. Following 3.3:

1. **Every question is answered by the serving tables** (the four queries in section 1), each with one filter and no repeated rule.
2. **What a star would add, for these questions: nothing.** `dim_date` would hold attributes (weekday, holiday) that no question groups by; every question groups by `local_date` or by a one-hour window, both already columns. `dim_vessel` would hold MMSI and a name, and no question slices by either. `dim_point` would hold two coordinates that the build already uses to compute the nearest point. A dimension no question slices by is decoration.
3. **When we would build one:** (a) a question that slices vessels by an attribute we do not have yet, for example ship type or flag from the AIS static messages, which would be a new source and a `dim_vessel` (type 2 if the flag can change); (b) a question that compares weekdays or holidays over months, which needs `dim_date` with the Turkish holidays; (c) a second wave source or more than 8 points, which needs one conformed `dim_point` shared by both fact tables.

## 3. History

| Entity | Attribute | Type 1 / 2 | Why |
|---|---|---|---|
| vessel | `mmsi` | identifier | it is the identity of a vessel; a second MMSI for one physical vessel is a `vessel_alias` decision (M3), not a version |
| vessel | `ship_name` | type 1 | no question groups by name; the changes we see are spellings and noise (below); last month's analysis must not change when a name is corrected |
| marine_point | `latitude`, `longitude` | identity | `UNIQUE (latitude, longitude)`: a moved grid cell would be a new point, not a new version of the old one |
| serving tables | every column | derived | rebuilt from the core on every run |

### Evidence of change
`python src/history_evidence.py` over the landed raw snapshots (198 AIS files and 243 marine files, from 2026-11-23): has any attribute of any entity changed?

```
AIS: 198 files, 1420 vessels with a name, 12 vessels whose name changed between snapshots
  MMSI 207420000: 'R/K 26' (first seen in 20261124T060701Z.jsonl) -> 'RK 26' (first seen in 20261125T070700Z.jsonl)
  MMSI 207428000: 'MEDUZA 3' (first seen in 20261125T050701Z.jsonl) -> 'MEDUZA-3' (first seen in 20261125T060701Z.jsonl)
  MMSI 207822650: 'KHERSON' (first seen in 20261125T050701Z.jsonl) -> 'HERSON' (first seen in 20261125T090757Z.jsonl)
  MMSI 271042538: 'MIP 1' (first seen in 20261123T194930Z.jsonl) -> 'MIP-1' (first seen in 20261127T220701Z.jsonl)
  MMSI 271052940: 'ISIK 3' (first seen in 20261130T180700Z.jsonl) -> 'ISIK3' (first seen in 20261203T220700Z.jsonl)
  MMSI 271111111: 'NAVSER' (first seen in 20261126T120701Z.jsonl) -> 'STMTEST' (first seen in 20261207T110700Z.jsonl)
  MMSI 271111112: 'TRC' (first seen in 20261201T080700Z.jsonl) -> 'TRCTEST' (first seen in 20261203T220700Z.jsonl)
  MMSI 314089000: 'TITAN PEARL' (first seen in 20261129T180700Z.jsonl) -> '@ITAN PEARL        H' (first seen in 20261130T010700Z.jsonl)
  MMSI 352846000: 'T-MOON' (first seen in 20261123T194930Z.jsonl) -> 'TYCOON-S' (first seen in 20261130T220700Z.jsonl)
  MMSI 400000224: 'NB34' (first seen in 20261124T040700Z.jsonl) -> 'NB34MILGEM' (first seen in 20261126T060701Z.jsonl)
MARINE: 243 files, 1 distinct sets of grid cells returned
  8 points, every file returned the same cells
```

(The script prints the first ten of the 12 changes.) 12 of 1,420 vessels changed name in 19 days, and the examples fall into four kinds: spelling and punctuation variants (`R/K 26` → `RK 26`, `MEDUZA 3` → `MEDUZA-3`, `ISIK 3` → `ISIK3`, `MIP 1` → `MIP-1`), a correction (`KHERSON` → `HERSON`), transmission noise (`TITAN PEARL` → `@ITAN PEARL        H`), and what look like real renames or test transmissions (`T-MOON` → `TYCOON-S`, `NB34` → `NB34MILGEM`, and `NAVSER` → `STMTEST`, `TRC` → `TRCTEST` on MMSIs 271111111 and 271111112, which look like test transponders). None of the 8 grid cells moved in 243 files.

The question to ask is whether last month's analysis should change if the attribute changes tomorrow. For a spelling variant or noise, no: type 1, the newest name wins (it is what `load.py` already does). For a real rename, the answer to Q1 to Q4 does not change either, because no question groups by name; the cost of type 1 is that a report that printed a name would show the new one for old positions. That is why `ship_name` is type 1 and a type 2 dimension would be history nobody asked for.

### Changes of identity
- **A vessel that changes MMSI** (re-registered, or two transponders) is a new vessel, unless the M3 table `vessel_alias` says otherwise; it holds 0 rows today and the pipeline's identity check (`validate.py`, a WARN) lists the candidate pairs that share a normalised name. Comparing before with after would mislead, so the break is visible as a new `vessel_key`.
- **A wave grid cell that moves** is a new point (a new `point_key`), never a version of the old one; the evidence above shows no move.
- **Type 2 is not used**, so the six requirements of 4.2 do not apply. We would use it for the first attribute a question slices by that can change (ship type or flag), built from the snapshots with LAG / LEAD, half-open intervals and a `9999-12-31` sentinel, with `valid_from` equal to the first snapshot that saw the change (maximum error: the snapshot interval of one hour).

## 4. Physical design

Every number below comes from `python src/measure.py --bench`, pasted at the end of this section. Times are a median of five runs after a warm-up; they differ between machines, plans and row counts do not.

### Size and growth
The database of a fresh build is 18.6 MB (about 19 MB). Its serving tables are 168 point-days and 37,705 positions; `serving_ais_position` is the largest table, and the only one that grows meaningfully (`serving_wave_point_day` grows by 8 rows a day). Growth is read from the output below: 2,088 AIS rows a day on average since the schedule started on 2026-11-23 (18.1 days), but 1,053 a day over the last 7 days, because the machine slept for long stretches and the AIS stream failed on some runs (see `docs/pipeline.md`). At the average rate the largest table reaches 100 times its size in about 1,790 days (4.9 years); at the recent rate in about 3,500 days (9.7 years). Either way the 100× question is a question about the next terms, not about this one.

### Questions and plans
Against the serving layer (exact times in the output):

| Question | Plan | Time |
|---|---|---|
| Q1 waiting share per window | `SCAN serving_ais_position` + `USE TEMP B-TREE FOR GROUP BY` | about 4 ms |
| Q2 mean wave per point | `SCAN serving_wave_point_day` | well under 1 ms |
| Q3 speed against wave | `SCAN serving_ais_position` + `USE TEMP B-TREE FOR GROUP BY` | about 8 ms |
| Q4 valid days per point | `SCAN serving_wave_point_day` | well under 1 ms |

A `SCAN` means every row is read once. For Q1 and Q3 that is the point of the query (each position is counted), and for Q2 and Q4 the table has 224 rows. The `TEMP B-TREE` is the `GROUP BY` sorting its groups.

### Indexes
No index beyond the primary keys, tested rather than assumed. The one candidate that fits Q1 is `(is_near, observed_at)`. On the scratch 100× copy (3.77 million rows):

| Index | For query | Plan before → after | Time before → after | Build time and size, without → with |
|---|---|---|---|---|
| `ix_bench_near (is_near, observed_at)` | Q1 | `SCAN` → `SEARCH ... USING INDEX (is_near=?)` | about 0.57 s → about 2.3 s (four times slower) | build 1.8 s; file 313 MB → 446 MB (+132 MB) |

Rejected: the plan changed from SCAN to SEARCH, but about 40% of the positions are near a wave point (14,580 of 37,643 trusted ones), so the index still reads about two fifths of the table in random order and loses to a sequential scan, and it costs 42% more disk. It stays out until a question filters on a rare value; we would change our mind at a question that selects well under 5% of the rows. The primary keys (`vessel_key, observed_at` and `point_key, local_date`) are `WITHOUT ROWID`: the table is its own index. (The index was measured at 100×; at the current size a scan already costs about 4 ms, so there is nothing to gain.)

### The storage choice
SQLite, now: the database is about 19 MB, one pipeline writes it once an hour, and the slowest question (Q3) takes about 8 ms on the real data. At 100× the data (3.77 million positions, 313 MB) Q1 takes about 0.57 s without any index: still answerable by SQLite for a report, slow for a dashboard that asks on every page load. What we would change first at 100×: not the engine but a third table, a pre-aggregated `serving_waiting_by_window` (one row per window), because Q1 only changes once an hour; DuckDB on Parquet is the next step if questions start to scan many columns (not measured; we did not compare). We changed nothing for Q2 and Q4, whose tables are 224 rows.

### Views or tables
- `serving_wave_point_day`: a table, because the 18-hour rule and the local-day conversion are paid once in the build, and `validate.py` can check it before anyone reads it.
- `serving_ais_position`: a table, because its nearest-point step (a cross join with the 8 points and a window function) is the expensive part and would be recomputed by every query if it were a view; and a view cannot be reconciled against the core before it is read.

Build time of the step (from the run log; `build_serving` is logged in `pipeline_run` like every other step):

```
src/load.py             1.0 s
src/clean.py            1.0 s
src/build_serving.py    1.0 s
src/validate.py         0.0 s
```

### measure.py output

```
SQLite 3.45.3 | /Users/seyma/Desktop/turkish-straits-maritime-pipeline/data/fresh.db: 18.6 MB

-- size and growth
  ais_position                       37,705 rows
  ais_position_clean                 37,705 rows
  marine_point                            8 rows
  name_placeholder                        9 rows
  nav_status_map                         15 rows
  quarantine                              0 rows
  serving_ais_position               37,705 rows
  serving_wave_point_day                168 rows
  vessel                              1,437 rows
  vessel_alias                            0 rows
  vessel_clean                        1,437 rows
  wave_reading                        3,840 rows
  wave_reading_clean                  3,840 rows
  index ix_ais_position_time on ais_position
  serving_ais_position         2088 rows per day over 18.1 days; 100x its size in about 1788 days (4.9 years)
  wave_reading                  213 rows per day over 18.1 days; 100x its size in about 1788 days (4.9 years)
  ais_position                 2088 rows per day over 18.1 days; 100x its size in about 1788 days (4.9 years)
  (the lines above average over the whole span since the first record, early sparse days included)
  serving_ais_position, last 7 days: 1053 rows per day; 100x its size in about 3545 days (9.7 years)

-- questions: plan and time (median of 5 after a warm-up)

Q1 share of positions waiting, by collection window (UTC date and hour)
  plan: SCAN serving_ais_position | USE TEMP B-TREE FOR GROUP BY
  time: 3.83 ms

Q2 mean wave height per point over valid local days
  plan: SCAN serving_wave_point_day
  time: 0.01 ms

Q3 speed against the wave height of the nearest point
  plan: SCAN serving_ais_position | USE TEMP B-TREE FOR GROUP BY
  time: 8.36 ms

Q4 how many local days are valid, per point
  plan: SCAN serving_wave_point_day
  time: 0.01 ms

-- 100x scratch benchmark (a temporary database, deleted afterwards)
  3,770,500 rows (100 x 37,705), file 313.4 MB
  Q1 without index: plan: SCAN serving_ais_position | USE TEMP B-TREE FOR GROUP BY | time 566.1 ms
  Q1 with (is_near, observed_at): plan: SEARCH serving_ais_position USING INDEX ix_bench_near (is_near=?) | USE TEMP B-TREE FOR GROUP BY | time 2283.6 ms | index build 1.83 s | file 445.5 MB
```

## 5. Validation

The build adds ten STOP checks to `validate.py` (code in `src/serving_checks.py`) and one INFO line (how many point-days are not valid: the first and the current day are always partial, so a WARN would fire on every run). Each STOP check compares a serving table with the core computed independently. The build step is also a pipeline step: a failure keeps the previous version (one transaction), shown below.

| Check | Level | What it caught when we broke the build on purpose | Runner exit code |
|---|---|---|---|
| ais rows = cleaned positions | STOP | `lost_rows`: a join loses 5 positions (37,700 against 37,705) | 1 at `validate.py` |
| wave hours = cleaned readings | STOP | `double_count`: every reading counted twice (7,680 against 3,840) | 1 |
| trusted hours = trusted readings | STOP | `double_count` and `missing_day` | 1 |
| trusted positions agree with core | STOP | `lost_rows` (37,638 against 37,643) | 1 |
| each position exactly once | STOP | `duplicate_position`: the PRIMARY KEY refuses the duplicate, `build_serving.py` aborts (`IntegrityError`) and the previous tables stay: it cannot even be built | 1 at `build_serving.py` |
| no reading without its day row | STOP | `missing_day`: the last day of every point missing (8 point-days) | 1 |
| no position without its point | STOP | `no_point`: 3 positions without a nearest point | 1 |
| waiting count agrees with core | STOP | `wrong_rule`: threshold 5.0 knots instead of 0.5 (31,963 against 29,450), also `lost_rows` | 1 |
| sum / count equals the core mean | STOP | `bad_sum` (1 point) and `missing_day` (8 points). **It did not catch `double_count`**: the sum and the count doubled together and the mean stayed right; the reconciliation checks caught it | 1 |
| `is_valid_day` follows the rule | STOP | `wrong_valid`: 8 days where the column says valid and `n_trusted < 18` | 1 |
| coverage (days not valid) | INFO | 8 of 168 point-days on a fresh build (24 of 224 on the live database, which also keeps older history): information, not an error | — |

The `double_count` row is the reason for the reconciliation checks: a mean computed from the parts is right when both parts are wrong in the same way.

The drill switch is `SERVING_BREAK=<mode>`, read by `src/build_serving.py`; it is off unless the variable is set. `PIPELINE_DRILL=build_serving=fail` makes the step fail (the same hook as in M5). Output of `python src/drills_m6.py`, run on a copy of `data/raw` in a throw-away sandbox (the live database and run log are not touched):

```
(copy of the frozen snapshot of data/raw)

### 1. the pipeline builds the serving layer
exit code: 0 | PIPELINE OK run_id=9e5a0c75 run_time=2026-11-20T10:30Z (4 steps, all exit code 0)
steps logged: ['load', 'clean', 'build_serving', 'validate']
[build_serving] serving_wave_point_day: 168 rows (160 valid days, 8 not valid)
[build_serving] serving_ais_position: 37705 rows (37643 trusted, 29450 waiting, 14580 near a wave point)
[build_serving] STATUS: COMPLETE (one transaction; previous version kept on failure)
[validate] PASS  serving: ais rows = cleaned positions          serving 37705, core 37705
[validate] PASS  serving: wave hours = cleaned readings         serving 3840, core 3840
[validate] PASS  serving: trusted hours = trusted readings      serving 3840, core 3840
[validate] PASS  serving: trusted positions agree with core     serving 37643, core 37643
[validate] PASS  serving: each position exactly once            0 positions appear more than once
[validate] PASS  serving: no reading without its day row        0 points or point-days without a row
[validate] PASS  serving: no position without its point         0 positions with coordinates but no nearest point
[validate] PASS  serving: waiting count agrees with core        serving 29450, core 29450
[validate] PASS  serving: sum / count equals the core mean      0 points whose mean from the parts differs from the core
[validate] PASS  serving: is_valid_day follows the rule         0 days where the column contradicts n_trusted >= 18
[validate] INFO  serving: coverage (days not valid)             8 of 168 point-days have fewer than 18 trusted hours

### 2. two runs, same --run-time, same raw data
exit code: 0 | serving tables identical: True

### 3. a failing build step keeps the previous version (PIPELINE_DRILL=build_serving=fail)
exit code: 1 | PIPELINE FAILED run_id=a749d1b2 at src/build_serving.py (exit code 1); later steps did not run
serving tables unchanged by the failed run: True

### 4. each STOP check, shown to fail (SERVING_BREAK=<mode>, off by default)

SERVING_BREAK=lost_rows  (a join loses 5 positions (reconciliation))
  exit code: 1 | PIPELINE FAILED run_id=0f2cd581 at src/validate.py (exit code 1); later steps did not run
  STOP  serving: ais rows = cleaned positions          serving 37700, core 37705
  STOP  serving: trusted positions agree with core     serving 37638, core 37643
  STOP  serving: waiting count agrees with core        serving 29448, core 29450

SERVING_BREAK=double_count  (a fan-out join: every wave reading counted twice; the mean still looks right)
  exit code: 1 | PIPELINE FAILED run_id=93edd9e1 at src/validate.py (exit code 1); later steps did not run
  STOP  serving: wave hours = cleaned readings         serving 7680, core 3840
  STOP  serving: trusted hours = trusted readings      serving 7680, core 3840

SERVING_BREAK=bad_sum  (an additive part (a sum) that disagrees with the core)
  exit code: 1 | PIPELINE FAILED run_id=058d0172 at src/validate.py (exit code 1); later steps did not run
  STOP  serving: sum / count equals the core mean      1 points whose mean from the parts differs from the core

SERVING_BREAK=wrong_valid  (the coverage column contradicts its own rule)
  exit code: 1 | PIPELINE FAILED run_id=727abf97 at src/validate.py (exit code 1); later steps did not run
  STOP  serving: is_valid_day follows the rule         8 days where the column contradicts n_trusted >= 18

SERVING_BREAK=wrong_rule  (the waiting rule applied with the wrong threshold (5.0 kn instead of 0.5))
  exit code: 1 | PIPELINE FAILED run_id=7fd1ae88 at src/validate.py (exit code 1); later steps did not run
  STOP  serving: waiting count agrees with core        serving 31963, core 29450

SERVING_BREAK=missing_day  (a calendar that ends too early: the last day of every point is missing)
  exit code: 1 | PIPELINE FAILED run_id=8ecdde56 at src/validate.py (exit code 1); later steps did not run
  STOP  serving: wave hours = cleaned readings         serving 3816, core 3840
  STOP  serving: trusted hours = trusted readings      serving 3816, core 3840
  STOP  serving: no reading without its day row        8 points or point-days without a row
  STOP  serving: sum / count equals the core mean      8 points whose mean from the parts differs from the core

SERVING_BREAK=no_point  (3 positions lose their nearest-point row)
  exit code: 1 | PIPELINE FAILED run_id=31b72efb at src/validate.py (exit code 1); later steps did not run
  STOP  serving: no position without its point         3 positions with coordinates but no nearest point

SERVING_BREAK=duplicate_position  (the same position twice: the PRIMARY KEY refuses it and the build aborts)
  exit code: 1 | PIPELINE FAILED run_id=f69ae772 at src/build_serving.py (exit code 1); later steps did not run
  [build_serving] sqlite3.IntegrityError: UNIQUE constraint failed: serving_ais_position.vessel_key, serving_ais_position.observed_at

after the drills, the normal build again: exit code 0

### 5. the key number of M4, core query against serving query
core    (positions near a point with a trusted wave, waiting): (14580, 12296)
serving (same question, one filter):                           (14580, 12296)
same answer: True
```

The `--run-time` of the sandbox is pinned (as in M5), so its counts are those of a fresh build of `data/raw`; they are what `measure.py` reports on the same build in section 4.

## 6. What this design doesn't handle

| Question or situation | What happens | What we would change first |
|---|---|---|
| Q1 and Q3 at 100× the data | a full scan: about 0.57 s for Q1 on 3.77 million rows, slow for a dashboard that asks on every page load | a pre-aggregated `serving_waiting_by_window` table, built by the same step (Q1 only changes once an hour) |
| The 10-positions-per-window minimum of M4 | not in the build: it depends on the grouping window, so it stays in the query (`HAVING COUNT(*) >= 10`) and a reader who forgets it gets noisy shares | a `serving_ais_window` table with an `is_valid_window` column, like `is_valid_day` |
| `wave_height` on a position that is not near | the column holds the wave of the nearest point whatever the distance; a query that forgets `is_near = 1` silently uses a wave that is far away | store the wave only when `is_near = 1`, or rename the column |
| Slicing by ship type, flag or owner | not possible: the data does not carry them (AIS position reports only) | a second source (AIS static messages) and a `dim_vessel`, type 2 if the flag can change |
| Weekday or holiday questions | only `local_date` exists; no calendar attributes | `dim_date` with the Turkish holidays, built by a recursive CTE over the data's range |
| Hours with no AIS positions | lost for good: AIS is a live stream with no history; `monitor.py` reports them | nothing in the serving layer; a second AIS source with history |
| Distance | approximate: a fixed `cos²(40°) = 0.587` for latitudes from 36° to 42° | the exact great-circle or haversine distance, in Python |
| A full rebuild on every run | cheap now (the step takes about the time in section 4), it grows with the data | an incremental build, only with the M5 guarantees and a check that it equals a full rebuild |
| Only 8 wave points | a position far from all of them still gets a nearest point; `is_near` marks it | more points, one conformed `dim_point` |
