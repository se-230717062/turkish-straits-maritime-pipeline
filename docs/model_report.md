# Model Report — turkish-straits-maritime-pipeline

> Status: M7 — model trained by the pipeline since 2026-12-13. Sections 2 and 6 to 10 are written from the model card by `finish_report.py` after a frozen rebuild, so that every number in them is the card's number; sections 1, 3, 4, 5 and 11 are the argument.

## 1. The problem card

| Row | Answer |
|---|---|
| Unit | One marine point in one local 6-hour block (00–06, 06–12, 12–18, 18–24, Europe/Istanbul). |
| Target | The share of waiting positions (`sog` below 0.5 knots) among the trusted AIS positions that lie within 0.5 degrees of the point and whose wave height is known, in that block. Only blocks with at least 10 such positions have a target (the M4 rule: a share of fewer positions is noise). |
| Prediction time and horizon | The end of the previous block; the horizon is one block, six hours. |
| Known at that time | Everything up to the end of the previous block: its waiting share, its positions and its wave heights. Not known: anything of the target block itself (its count, its wave, its share), and the wave forecast for the target block as it was published at that moment (we store only the newest value of every forecast hour, see section 3). |
| Decision it serves | Planning of anchorage and pilotage near the straits: how many of the vessels around a point will be waiting in the next six hours. |
| Cost of errors | Under-predicting the waiting share is the worse mistake: the queue grows unannounced and the berth, tug or pilot plan is short. Over-predicting costs idle capacity, which is cheaper. We nevertheless report MAE, which is symmetric, because it is what a planner reads (percentage points of the share) and the model's bias is small by construction (it starts from the point's mean); we say here that MAE does not weigh the two mistakes differently. |
| Baselines to beat | (1) the point's training mean of the target; (2) persistence: the waiting share of the previous block. Both were named before any model was fitted, and both are fitted on training rows only. |

**How many events.** The target is a share, not a rare event, but the number of independent occasions is small. The data is about 20 local days (2026-11-23 onwards). Only 2 of the 8 wave points have positions: on the frozen snapshot of 12 December, point 6 has 13,151 near positions (90% of them waiting), point 7 has 1,361 (38% waiting), and points 1, 3 and 5 have 66 or fewer. 55 blocks of point 6 and 43 of point 7 have at least 10 positions; 71 of them also have a valid previous block, so 71 rows could be built on that snapshot (the exact count of the final build is in section 2). The independent unit is the day (about 20): the blocks of one day share the same vessels and the same weather. With a final test set of the last 6 days this is a small test, and the report says what that costs in section 9. "This question can only be answered weakly with this data, and here is what it would take" is part of the result (section 11).

## 2. The training table

The step is `src/build_training.py`: it builds the table from the serving layer (`serving_ais_position`), runs in `run_pipeline.py` after `build_serving.py` and before `validate.py`, and is logged in `pipeline_run` like every other step. It drops, recreates and fills the table in one transaction, so a failure keeps the previous table.

| | |
|---|---|
| Table | `training_block` |
| Grain (also written in the CREATE TABLE comment) | one row per marine point per local 6-hour block (the target block) whose previous block is also valid |
| Rows | 80 (68 training, 12 test) |
| Target days | 2026-11-24 to 2026-12-16 |
| Points | 6, 7 |

The STOP checks (`validate.py`, code in `src/training_checks.py`): every target is a unit of the serving layer (the block exists there, with the same count); every feature comes from the time it claims (the calendar block before the target); the feature values equal the serving layer; one row per eligible unit (checked against an independent count); no unit twice; the target equals waiting / n.

**Failure drill.** `python src/drills_m7.py` breaks the step on purpose (`TRAINING_BREAK`, off unless set), runs the pipeline in a sandbox, and records what `validate.py` said and the runner's exit code:

| What we broke | Meaning | What validate.py said | Runner exit code |
|---|---|---|---|
| `lag_over_rows` | yesterday taken from the previous ROW (LAG over the filtered rows), not from the calendar | STOP training: every feature comes from the time it claims 35 rows whose feature block is not the calendar block before the target; STOP training: one row per eligible unit table 115 rows, serving layer says 80 | 1 |
| `same_block` | features taken from the target's own block | STOP training: every feature comes from the time it claims 80 rows whose feature block is not the calendar block before the target; STOP training: feature values equal the serving layer 80 rows whose features differ from the block | 1 |
| `phantom_row` | a target that is not a unit of the serving layer | STOP training: every target is a unit of the serving layer 1 rows whose target block is not in the serving layer or has a different count; STOP training: feature values equal the serving layer 1 rows whose features differ from the | 1 |
| `duplicate_row` | the same unit twice: the PRIMARY KEY refuses it and the build aborts |  | 1 |

Full output of the drill:

```
(copy of the frozen snapshot of data/raw)

### 1. the pipeline builds the training table and trains the model
exit code: 0 | PIPELINE OK run_id=9578ca07 run_time=2026-11-20T10:30Z (6 steps, all exit code 0)
steps logged: ['load', 'clean', 'build_serving', 'build_training', 'validate', 'train_model']
training_block: 80 rows (one per point and local 6-hour block with a valid previous block)
point 6: 47 rows, target days 2026-11-24 .. 2026-12-16
point 7: 33 rows, target days 2026-11-24 .. 2026-12-14
STATUS: COMPLETE (one transaction; previous table kept on failure)
PASS  training table exists                          training_block found (did build_training.py run?)
PASS  training: every target is a unit of the serving layer 0 rows whose target block is not in the serving layer or has a different count
PASS  training: every feature comes from the time it claims 0 rows whose feature block is not the calendar block before the target
PASS  training: feature values equal the serving layer 0 rows whose features differ from the block they claim to come from
PASS  training: one row per eligible unit            table 80 rows, serving layer says 80
PASS  training: no unit twice                        0 units appear more than once
PASS  training: target share = waiting / n           0 rows where the target contradicts its counts
model: alpha 100.0 chosen on 3 rolling origins of the training rows (68 training rows, 12 test rows over 5 days)
test MAE: model 0.0639 | point training mean 0.0671 | persistence 0.0740
model - point_training_mean: -0.0032 [-0.0115, 0.0036]
ceiling: phi 0.45, the best possible MAE is about 89% of the level baseline's; guard: 0 test rows fell back
wrote /var/folders/qr/412br34d5wn8l_70h92fg6qc0000gn/T/tmpgb2b2khf/models/block_share_ridge.joblib and /var/folders/qr/412br34d5wn8l_70h92fg6qc0000gn/T/tmpgb2b2khf/models/block_share_ridge.json
STATUS: COMPLETE
run_id of this pipeline run: 9578ca07 | built_from_run_id in the card: 9578ca07 | equal: True

### 2. two runs, same --run-time, same raw data
exit code: 0 | cards identical apart from built_from_run_id: True

### 3. the training step, broken on purpose (TRAINING_BREAK=<mode>, off by default)

TRAINING_BREAK=lag_over_rows  (yesterday taken from the previous ROW (LAG over the filtered rows), not from the calendar)
  exit code: 1 | PIPELINE FAILED run_id=9ac5f43e at src/validate.py (exit code 1); later steps did not run
  STOP  training: every feature comes from the time it claims 35 rows whose feature block is not the calendar block before the target
  STOP  training: one row per eligible unit            table 115 rows, serving layer says 80

TRAINING_BREAK=same_block  (features taken from the target's own block)
  exit code: 1 | PIPELINE FAILED run_id=97150a63 at src/validate.py (exit code 1); later steps did not run
  STOP  training: every feature comes from the time it claims 80 rows whose feature block is not the calendar block before the target
  STOP  training: feature values equal the serving layer 80 rows whose features differ from the block they claim to come from

TRAINING_BREAK=phantom_row  (a target that is not a unit of the serving layer)
  exit code: 1 | PIPELINE FAILED run_id=1433108d at src/validate.py (exit code 1); later steps did not run
  STOP  training: every target is a unit of the serving layer 1 rows whose target block is not in the serving layer or has a different count
  STOP  training: feature values equal the serving layer 1 rows whose features differ from the block they claim to come from
  STOP  training: one row per eligible unit            table 81 rows, serving layer says 80

TRAINING_BREAK=duplicate_row  (the same unit twice: the PRIMARY KEY refuses it and the build aborts)
  exit code: 1 | PIPELINE FAILED run_id=0f2186ae at src/build_training.py (exit code 1); later steps did not run
  sqlite3.IntegrityError: UNIQUE constraint failed: training_block.point_key, training_block.target_date, training_block.target_block

after the drills, the normal run again: exit code 0
```

## 3. Leakage audit

Every feature, and every statistic that is fitted. "Almost" is explained.

| Feature | Comes from (table, column) | Becomes known at | Known by the prediction time? | Fitted on |
|---|---|---|---|---|
| `prev_anom` = waiting share of the previous block minus the point's training mean | `serving_ais_position.is_waiting`, counted per previous block (`training_block.prev_share`); the mean is a statistic | the end of the previous block | Yes | the share: not fitted; the point mean: training rows |
| `prev_wave_mean` = mean wave height at the nearest point over the previous block's positions | `serving_ais_position.wave_height`, which comes from `wave_reading_clean.wave_height` | the hour of each position; but the value can be revised afterwards | **Almost** (see arrival below) | not fitted; the standardisation (mean and spread) is fitted on training rows |
| `blk_1`, `blk_2`, `blk_3` = which 6-hour block of the local day the target block is | the calendar (`training_block.target_block`) | known in advance | Yes | not fitted (block 0 is the reference) |

Statistics and settings that are fitted or chosen:

| Statistic or setting | Where it is fitted or chosen |
|---|---|
| The point's mean of the target (the level baseline, and the zero of the anomaly) | training rows only |
| `StandardScaler` mean and spread | training rows only (inside the pipeline) |
| Ridge coefficients | training rows only |
| Ridge penalty `alpha` (grid 0.01 to 1000) | training rows only, by 3 rolling origins inside them |
| The guard's wave range (minimum and maximum of `prev_wave_mean`) | training rows only |
| Which baseline is "the best" (for the paired comparison) | the same development origins, training rows only |
| Fixed rules: block of 6 hours, at least 10 positions, 0.5 degree radius, 0.5 knot waiting threshold, prediction clipped to [0, 1] | none: fixed from the M4 report before any result, not fitted |
| The test window (the last 6 local days of the data) | a rule fixed in advance, not chosen after seeing results |

**Arrival (data that arrives late or is revised).**
- AIS never arrives late or revised: the M5 delay report found positions observed between 18 s before and 619 s after the start stamp of the file that carries them, and no revisions. The previous block is complete by the prediction time.
- The wave values are a forecast model's output and **are revised**: in the M5 delay report, 7% of the hours that were 0 to 6 hours old changed in the next file (up to 0.78 m) and 6% of those 6 to 24 hours old (up to 0.52 m); of the hours older than 24 hours, only 3 of 11,704 pairs changed (0.02 m). The serving layer keeps only the newest value of every hour, so `prev_wave_mean` is the value as it is now, not as it was at the prediction time. That is why the feature is "Almost": for a block that ended a few hours before the prediction time the value could still change a little. We did not remove it because the revision is small and rare against the block's wave range; we state it as a known limit (the card says so).

**Features removed or never used, and why.**
- `target_n`, the number of positions in the target block: only known afterwards (kept in the table for the checks, never a feature).
- The wave of the target block itself: not known at the prediction time. The forecast for the target block as published at that time would be allowed, but we do not store forecast versions, so it cannot be rebuilt without leaking the revised value.
- The share of the target block (obviously) and anything computed from it.
- `prev_n` (positions in the previous block): stored in the table, not used; its effect on a share was not argued in advance and we did not search for features on the data.
- The point as a feature: not used; with two points the point's mean (the baseline) already carries it.

A leak found and removed is evidence of a good audit, not a weakness: the first candidate list held the wave forecast of the target block, and we removed it because its published version at the prediction time is not stored.

## 4. Baselines and evaluation design

- **Baselines**, both fitted on training rows only: the point's training mean of the target (an overall training mean for a point not seen in training); persistence, the waiting share of the previous block. They are reported in the same table as the model, with the same metric.
- **Split: by time.** The model forecasts the future from the past, so training rows are earlier days and the final test set is the last 6 local days of the data. A shuffled split is not used. A held-out-entity split would not match the use (the same two points are predicted again and again).
- **Development scheme** (for every choice): 3 rolling origins inside the training rows; each origin checks the next 2 days and fits only on the rows before it. The penalty and the best baseline are chosen on it.
- **Final test set:** the last 6 local days of the data, stated by its dates in section 8 and in the card; looked at once, after every choice is fixed. The test rows are never used to choose a setting or to fit a statistic; `src/checks_m7.py` overwrites the test targets and checks that the chosen settings, the baselines and the training error do not move.
- **Metric: MAE of the waiting share**, chosen before the model. The decision (a planner reading "how many vessels will wait") thinks in absolute errors of the share, in percentage points; it is robust to the few blocks where the share jumps, and the same metric is used for every line. The cost asymmetry of section 1 is not in the metric (stated there).

## 5. Models and tuning

- **One model, as one pipeline object** (`src/model_defs.py`, `BaselineAdjusted`, wrapped in a scikit-learn `Pipeline`): the target is written as an anomaly from the point's training mean (so the model's zero is the baseline), and a `StandardScaler` plus a `Ridge` are fitted on the anomaly with the features of section 3. Everything it learns, the point means, the scaler, the ridge and the guard's range, is learned inside `fit()` on training rows. The prediction is clipped to [0, 1].
- **Setting: the ridge penalty `alpha`**, grid 0.01, 0.1, 1, 10, 100, 1000 (0.01 is almost ordinary least squares, so the grid shows whether a penalty helps), chosen by the lowest mean MAE over the 3 development origins; ties go to the larger alpha. The feature set is fixed in advance (section 3), not searched.
- **Nested or not.** The rolling origins are used only to choose `alpha` and the best baseline; their scores are reported as the development column, not as an estimate of the error. We therefore do not re-choose the setting inside each origin; no rolling-origin result is presented as a result.
- **Guard.** When the previous block's wave lies outside the range seen in training, or the point was not seen in training, the model returns the baseline (the point's training mean). The number of test rows that fell back is in the card.
- **No second model family.** One well-evaluated linear model with honest tuning, as asked; a tree would need more rows than the 60 or so we have to tune responsibly.

## 6. Diagnosis

| Model | Training error (MAE) | Test error (MAE) |
|---|---|---|
| Model (ridge on the anomaly, alpha 100) | 0.0673 | 0.0639 |
| Baseline: the point's training mean | 0.0718 | 0.0671 |
| Baseline: persistence | 0.0804 | 0.0740 |

The ladder (the penalty grid, mean development MAE over the rolling origins inside the training rows; from the card): alpha 0.01: 0.0601, alpha 0.1: 0.0601, alpha 1.0: 0.0599, alpha 10.0: 0.0579, alpha 100.0: 0.0546, alpha 1000.0: 0.0555. The development MAE of the baselines: point training mean 0.0558, persistence 0.0834.

**Variance?** Training error (0.0673) against test error (0.0639) for the model: no large gap. Leave-one-day-out coefficient ranges, refitted on the training rows (the card): prev_anom [0.0123, 0.0216]; prev_wave_mean [-0.0088, -0.0031]; blk_1 [-0.0032, 0.0013]; blk_2 [0.0026, 0.0105]; blk_3 [-0.0028, 0.0021]; the coefficients keep their sign and stay small when a day is removed.
**A few rows decide everything?** No: removing any single training day moves no coefficient by more than 0.0093.
**Remedy:** a penalty is already in the model and it chose the strongest one; more information (more days, more points, the forecast with its versions) is what could change the answer.

## 7. The ceiling

phi, computed on the training rows only (how much of a block's deviation from its point's normal carries over to the next block): **0.4504**. The best possible error relative to the level baseline is sqrt(1 - phi^2) = **0.8928**: about 89% of the level baseline's error, that is a best possible MAE of about **0.0599** against 0.0671 for the point's training mean on the test days. The correlation of the strongest feature (the wave of the previous block) with the deviation from the point's normal, on the training rows: -0.1541.

Read against it: our model is **4.8%** better than the level baseline on the test days (0.0639 against 0.0671), and the ceiling allowed about **10.7%**.

## 8. Results

Final test set: 2026-12-11 to 2026-12-16 (5 days with rows out of a window of 6 local days, 12 rows), looked at once, after every choice was fixed. The same metric for every line: MAE of the waiting share (a share between 0 and 1; 0.01 = one percentage point).

| Forecast | MAE on the final test set | Mean MAE over the rolling origins in the training rows (development) |
|---|---|---|
| Model: ridge on the anomaly (alpha 100) | **0.0639** | 0.0546 |
| Baseline: the point's training mean | 0.0671 | 0.0558 |
| Baseline: persistence (the previous block) | 0.0740 | 0.0834 |

The development column is what the penalty and the best baseline were chosen on; it is not an estimate of the test error.

## 9. Uncertainty

Best baseline: **the point's training mean**, chosen by the lower development MAE (training rows only). The paired difference, model minus baseline, resampling the **5 test days** with whole days drawn at random (10,000 resamples, seed 10):

| Comparison | Difference in MAE | 95% interval |
|---|---|---|
| Model - the point's training mean | **-0.0032** | [-0.0115, 0.0036] |
| Model - persistence (the previous block) | -0.0101 | [-0.0296, 0.0215] |

Why days: the blocks of one day share the same vessels, the same weather and the same collection gaps, so rows within a day are not independent; the day is the independent unit.

The interval of the difference to the best baseline contains zero (or lies above it): **the difference is not established on this test set.** The model is as good as the baseline, which is what the ceiling and the diagnosis predicted. The two intervals of the other baseline and the best one are separate comparisons; two separate intervals that overlap are not a comparison, and none of them is read that way.

## 10. The model card

The card is `models/block_share_ridge.json`, written by `src/train_model.py` on every run next to `models/block_share_ridge.joblib`; every number in this report is its number. Its most important fields:

```json
{
  "target": "share of waiting positions (sog < 0.5 kn) among the trusted positions within 0.5 degrees of the point whose wave height is known, in one local 6-hour block; only blocks with at least 10 such positions have a target",
  "unit": "one row = one marine point in one local 6-hour block (Europe/Istanbul) whose previous block is also valid",
  "prediction_time": "the end of the previous block; horizon one block (6 hours)",
  "built_from_run_id": "3f3525f9",
  "training_window": [
    "2026-11-24",
    "2026-12-10"
  ],
  "test_window": [
    "2026-12-11",
    "2026-12-16"
  ],
  "settings": {
    "alpha": 100.0
  },
  "metrics": {
    "metric": "MAE of the waiting share",
    "model": 0.0639,
    "point_training_mean": 0.0671,
    "persistence": 0.074
  },
  "uncertainty": "model - point_training_mean, paired bootstrap over the 5 test days, 10,000 resamples: -0.0032 [-0.0115, 0.0036]",
  "guard": "fall back to the point's training mean when the previous block's wave lies outside its training range or the point was not seen in training; 0 of 12 test rows fell back (metrics and interval are of the guarded model)"
}
```

## 11. What would change the answer

The result is limited by the data, not by the model: about 20 days, 2 active points, one block per row and a test set of 6 days. What would make a better model possible, in the order we would do it:

1. **Keep the forecast versions.** Store every Open-Meteo file's forecast with its fetch time (we keep only the newest value of each hour), so that the wave forecast for the target block as it was published at the prediction time can be used: the one feature that carries information about the future and that we had to leave out.
2. **More days.** The schedule keeps collecting; at the present rate every week adds roughly 11 to 16 usable rows per active point (point 6 and point 7). With three months the test set would hold weeks and the intervals of section 9 would shrink, as a rule of thumb, with the square root of the number of days.
3. **More active points.** Six of the eight points have almost no positions inside 0.5 degrees; points placed on the vessels' real anchorages and lanes (or a larger radius, argued first) would give more rows and more variation than point 6's 90% waiting share.
4. **Continuous AIS collection** instead of about 10 minutes of each hour, so that a block is not a sample of the vessels that happened to be heard, and a finer unit (an hour) becomes possible.
5. **Ship type** from the AIS static messages: a tanker queue and a ferry timetable are different processes.

What we would do first: item 1, because it is cheap (a change to the landing step, no new source) and the only item that adds information about the future; then re-run this report with the same procedure and compare with the ceiling of section 7.
