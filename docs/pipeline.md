# Pipeline: Turkish Straits maritime pipeline

> Evidence in section 4 was collected on 2026-11-29 on the scheduling machine (Şeyma's MacBook, macOS) after seven days of scheduled runs.
> The only part filled in at tagging time is the last `monitor.py` output.

## 1. The graph
```
 AISStream (WebSocket, live)  ---> ingest.py ---> data/raw/ais/<run stamp>.jsonl     (a 10-minute window per run)
 Open-Meteo marine (HTTP)     ---/            \--> data/raw/marine/<run stamp>.json  (since the last file + overlap)
                                                         |
 data/raw/**  ---> load.py ---> data/maritime.db: vessel, marine_point, ais_position, wave_reading, quarantine   (M2 tables)
 M2 tables    ---> clean.py --> vessel_clean, ais_position_clean, wave_reading_clean (+ mapping tables)         (M3 layer)
 both layers  ---> validate.py -> PASS / WARN / STOP on stdout, exit code 1 on STOP
 run_pipeline.py runs the four steps as separate processes and writes data/pipeline_log.db; monitor.py reads both, read-only.
```
| Step | Input | Output | Rebuildable from |
|---|---|---|---|
| `src/ingest.py` | the two sources, `--run-time` | one raw file per source and run | not rebuildable: AIS has no history, marine only 92 days |
| `src/load.py` | all raw files | M2 tables | raw files (full reload, idempotent) |
| `src/clean.py` | M2 tables | cleaned layer, mapping tables | M2 tables (full rebuild) |
| `src/validate.py` | both layers, `--run-time` | PASS/WARN/STOP lines | nothing is written |
| `src/run_pipeline.py` | the four steps | `data/pipeline_log.db`, `data/pipeline.lock` | the log is not rebuildable (it is evidence) |

## 2. Design decisions
| Decision | Our choice | Why |
|---|---|---|
| Ingestion: where each run starts | Marine: `past_days` from the newest landed marine file (`plan_marine_window` in `ingest.py`). AIS: a fresh 10-minute window | A file exists only after a fully valid fetch, so "newest file" is "last success". AIS is a live stream: there is nothing to ask for "since" |
| Overlap | 30 hours (`OVERLAP_HOURS` in `ingest.py`; the first version used 24) | Forecasts of past hours are revised between fetches (M2: 177 keys differ across files). See the delay table below. The line "oldest age at which a value still changed: 27 h" is longer than the 24 h of the first version; 30 h covers it with 3 h to spare. (Revisions at an age of 24 to 48 h are rare: 3 of 11,704 pairs, at most 0.02 m.) |
| Loading | Full reload of all raw files on every run | Simple and correct; `load.py` prints its time (below). The upsert is idempotent, so a reload changes nothing unless a file is new |
| Version rule | `retrieved_at` (= the run time that stamped the file); upsert guarded with `WHERE excluded.retrieved_at > <table>.retrieved_at` | The source has no version stamp of its own. The guard means an old file loaded later cannot undo a newer value (drill 5) |
| Cleaning | Full rebuild of the cleaned layer inside one transaction on every run | Flags are always computed on the whole history. Old flags may change as history grows: `unusual_high` uses each wave point's median and MAD over all its readings, and the speed fence uses all positions |
| The clock | `--run-time` (default: now) is passed to every step; file names, "since" and freshness all come from it. `datetime.now()` appears only in `db.parse_run_time` (the default) and in `run_pipeline.py` for `started_at` / `finished_at` | A rerun with the same run time gives identical tables; a backfill is a rerun |
| Schedule | Hourly, pipeline at minute 7, monitor at minute 20 | AIS is live and sampled for 10 minutes per run, so hourly gives a sample every hour. Open-Meteo's free tier allows fewer than 10,000 calls per day, 5,000 per hour and 600 per minute (its terms of use, open-meteo.com/en/terms, checked 2026-11-28). A run is one request with 8 locations: at most 8 calls, 192 a day even if every location counts as a call. The wave models behind the Marine API update every 6 hours (ECMWF WAM, GFS Wave) or every 12 hours (MFWAM, DWD EWAM) according to its documentation, so most hourly fetches repeat values, which the idempotent load absorbs |
| Lock | `O_CREAT \| O_EXCL` file `data/pipeline.lock`, removed in `finally`; a lock whose process is gone (or older than 6 h) is taken over | A crash or power loss must not block the schedule forever |
| Timeouts | ingest 1500 s, load 600 s, clean 600 s, validate 300 s | ingest is the AIS window (600 s, always run to its end, see the next row) plus HTTP retries (at most 5 x 30 s plus back-off); the others take seconds today, a timeout is a hang |
| AIS connection trouble | A dropped or failed connection is retried with a back-off of 2, 4, 8, 16, then 30 s, until the window (`AIS_COLLECT_SECONDS`, 600) ends. 0 messages in the whole window: exit 1. Some messages: the file is kept, the run succeeds, a `WARNING` names the number of reconnects. A bad key stops at once | The first version gave up after 5 attempts, about 2 minutes into a 10-minute window, and lost the whole hour (22 of 48 hours had no AIS, 6 of them a sleeping laptop). A window with some positions is still evidence; an empty one is a failure the runner must see |

### How late our data arrives
Produced by `python src/delay_report.py` on the landed raw files (paste the output):
```
MARINE: 129 files
  window of each file, in hours relative to the file time (negative = in the past, positive = still ahead):
    2026-11-23T19:59:37Z  from   -44.0 h to    +3.0 h
    2026-11-23T20:17:04Z  from   -44.3 h to    +2.7 h
    2026-11-23T21:17:03Z  from   -45.3 h to    +1.7 h
    2026-11-23T22:17:03Z  from   -46.3 h to    +0.7 h
    2026-11-23T23:17:05Z  from   -47.3 h to    -0.3 h
    2026-11-24T00:17:02Z  from   -24.3 h to   +22.7 h
    ... (120 per-file lines omitted here; the report prints one line for every file)
    2026-11-29T11:07:00Z  from   -35.1 h to   +11.9 h
    2026-11-29T12:07:00Z  from   -36.1 h to   +10.9 h
    2026-11-29T13:07:00Z  from   -37.1 h to    +9.9 h
  revisions: the same (point, hour) in two consecutive files, by the age of the hour at the earlier fetch:
    age at earlier fetch              pairs  changed    share max change m
    forecast (hour still ahead)       11912      386       3%         0.24
    0-6 h old                          6144      408       7%         0.78
    6-24 h old                        18432     1089       6%         0.52
    24-48 h old                       11704        3       0%         0.02
    48 h or older                         0        0       0%         0.00
  oldest age at which a value still changed: 27 h
  -> the overlap must reach back at least that far (OVERLAP_HOURS in ingest.py, now 24).
AIS: 90 files
  19896 positions: observed between -18 s and +619 s after the file's start stamp
  -> AIS arrives in real time and never revised: no overlap, but a missed run cannot be recovered.
```
The report was run before the overlap was raised from 24 to 30 h, which is why its last line still says 24. The per-file lines are shortened here.

Reading it: the marine series is a forecast window, so most readings are fetched *before* the hour they describe (negative delay) and
re-fetched later, when they are revised. The "oldest age at which a value still changed" line is the minimum overlap; `OVERLAP_HOURS`
(30 in `ingest.py`) must be at least that long. AIS positions arrive within the window of the run that fetched them and are never revised.

### Loading time
`load.py` prints `load time: X s for N raw files`. On 2026-11-28 (run `7b969db7`): `load time: 0.45 s for 176 raw files (16115 AIS records, 39552 wave readings read)`, so t = 0.45 / 176 = 0.0026 s per file. With 48 new files a day (two sources, hourly) the 600 s timeout is reached after about (600 / 2) / (48 x 0.0026) = 2,400 days, roughly 6.7 years; far beyond this project, so a full reload stays. If the load time ever passes 60 s, switch to a manifest of loaded files.

### The source's memory
- **Open-Meteo marine**: `past_days` is documented as an integer from 0 to 92 (Marine API documentation, checked 2026-11-28), and it describes the past days as "recently archived forecasts". An outage longer than 92 days loses the oldest hours; `ingest.py` then lands what exists and exits non-zero with a message starting `GAP:` naming the lost window. Shorter outages are healed by the next run (`past_days` is computed from the gap).
- **AISStream**: no history at all. Every missed run loses that 10-minute window of vessel positions for good. `ingest.py` prints a `WARNING` when the last AIS window is older than 3 h, and `monitor.py` raises an ALARM for every hour without positions.

## 3. Operations
- Run by hand: `python src/run_pipeline.py` (fetch, load, clean, validate) and `python src/monitor.py`.
- Rebuild without the network: `python src/run_pipeline.py --skip-ingest [--run-time 2026-11-20T08:10Z]`.
- Backfill after changing a cleaning rule: the same command. Everything after raw is rebuilt, and the same run time gives identical tables.
- Schedule: `sh ops/install_cron.sh` on the scheduling machine writes `ops/crontab.txt` with the real paths and installs the two lines. Check with `crontab -l`.
- Exit codes: 0 success - 1 a step failed - 75 another run in progress - 124 a step timed out - 127 a step could not start. The runner exits with the failing step's code.
- Logs: `logs/pipeline.log` and `logs/monitor.log` (cron output), `data/pipeline_log.db` table `pipeline_run` (one row per step per run), `data/pipeline.lock` while running. All three are git-ignored.
- macOS note: cron cannot read `~/Desktop` or `~/Documents` unless `/usr/sbin/cron` has Full Disk Access (System Settings, Privacy and Security). Keep the repository elsewhere, or grant it.

## 4. Evidence
### The schedule
Machine: Şeyma's MacBook Pro, macOS (cron). Interval: hourly (minute 7, monitor minute 20). File: `ops/crontab.txt`. First scheduled run: 2026-11-23T20:07Z (the run log starts at 19:41Z with two manual runs). The machine must stay on and plugged in; `caffeinate -s` only prevents sleep on mains power.

### The run log
```sql
SELECT MIN(run_time) AS first_run, MAX(run_time) AS last_run, COUNT(DISTINCT run_id) AS runs,
       COUNT(DISTINCT substr(run_time, 1, 10)) AS days,
       SUM(exit_code <> 0) AS failed_steps
FROM pipeline_run;
SELECT step, exit_code, COUNT(*) AS n FROM pipeline_run WHERE exit_code <> 0 GROUP BY step, exit_code;
```
```
first_run          last_run           runs  days  failed_steps
-----------------  -----------------  ----  ----  ------------
2026-11-23T19:41Z  2026-11-29T13:07Z  137   7     45

step           exit_code  n
-------------  ---------  --
src/ingest.py  1          44
src/load.py    1          1
```
Causes of the 45 failed steps:
- **43 x `src/ingest.py`: AIS connection timeout.** `AIS stream: giving up after 5 reconnect attempts (WebSocketTimeoutException('Connection timed out'))`, about two minutes into the window (the log has two lines per such failure: `grep -c` printed 86). The runner stopped at ingest each time and nothing after it ran; the next hourly run rebuilt everything. Fixed on 2026-11-29 (commit `fca3d84`): a dropped connection is retried until the window ends.
- **1 x `src/ingest.py`: `AISSTREAM_API_KEY is not set`.** A manual run on 2026-11-23T19:41Z, before the `.env` file existed (this is also drill 1 in real life).
- **1 x `src/load.py`: no raw files found.** A manual `--skip-ingest` run on 2026-11-23T19:41Z, before any raw data had been landed.

The 137 runs are the scheduled hourly runs plus a few manual ones; the query counts every run, scheduled or not.

### Missed runs
**What happened.** This was not planned. On 2026-11-27 the MacBook was running on battery (the charger had been pulled out by accident) and went to sleep; `pmset -g log` shows it asleep until `2026-11-27 13:36:27 +0300 Wake from Deep Idle ... lid ... Using BATT`. The runs of 06:07Z, 07:07Z, 08:07Z, 09:07Z and 10:07Z (five in a row, 09:07 to 13:07 local) never started; the next one, 11:07Z (14:07 local), ran normally. We could not afford the two-day outage this section originally planned, so we report this real gap and say plainly that it was not deliberate.

**Before the next run** (2026-11-27, shortly before the 14:07 local run), AIS positions per hour from the database:
```
saat_utc       ais_kayit
2026-11-27T02  240
2026-11-27T03  293
2026-11-27T04  316
2026-11-27T05  263
2026-11-27T06  0
2026-11-27T07  0
2026-11-27T08  0
2026-11-27T09  0
2026-11-27T10  0
2026-11-27T11  0      (the 11:07Z run had not happened yet)
```
`python src/monitor.py --now 2026-11-27T10:30Z` (what the monitor reports inside the gap):
```
monitor time: 2026-11-27T10:30Z
ALARM  last success                       last fully successful run 2026-11-27T05:07Z, 5.4 h before now (limit 3 h)
PASS   gaps between runs                  no gap above 2.5 h in the last 7 days
PASS   completeness: wave hours           all 8 points have a value in every hour 2026-11-25T10:00Z .. 2026-11-27T10:00Z
ALARM  completeness: AIS hours            28 hour(s) without AIS positions, lost for good (no history at the source), e.g. 2026-11-25T12:00Z
PASS   freshness: wave per point          every point has a value up to or beyond now - 6 h
ALARM  freshness: newest landed file      too old (limit 3 h): [('AIS', '2026-11-27T05:07:01Z', 5.38), ('marine', '2026-11-26T23:17:02Z', 11.2)]
```
**After the next run**, `python src/monitor.py --now 2026-11-27T11:30Z`:
```
monitor time: 2026-11-27T11:30Z
PASS   last success                       last fully successful run 2026-11-27T11:07Z, 0.4 h before now (limit 3 h)
ALARM  gaps between runs                  1 gap(s) above 2.5 h, e.g. 2026-11-27T05:07Z -> 2026-11-27T11:07Z (6.0 h)
PASS   completeness: wave hours           all 8 points have a value in every hour 2026-11-25T11:00Z .. 2026-11-27T11:00Z
ALARM  completeness: AIS hours            29 hour(s) without AIS positions, lost for good (no history at the source), e.g. 2026-11-25T12:00Z
PASS   freshness: wave per point          every point has a value up to or beyond now - 6 h
ALARM  freshness: newest landed file      too old (limit 3 h): [('marine', '2026-11-26T23:17:02Z', 12.2)]
```
(The `freshness: newest landed file` line for marine in this replay reads rows that later runs have overwritten, so it is an artefact of replaying the past, not a finding; the live `python src/monitor.py` on 2026-11-28 passed it.)

**What it shows.**
- *Detected:* inside the gap `last success` raised an ALARM (5.4 h, limit 3 h); once the run at 11:07Z existed, `gaps between runs` raised one (6.0 h).
- *Wave data:* `completeness: wave hours` stayed PASS before and after. The marine file landed at 05:17Z reached 17.7 h into the future, so no hour was ever missing and there was nothing to heal. This outage was shorter than the forecast horizon; it does not show a heal. The heal logic (`past_days` computed from the gap, capped at 92 days) is covered by `src/checks_m5.py` (look-back windows of 1, 4 and 92 days). The self-healing `ingest.py` went live on 2026-11-28 14:28 local, so the 2026-11-27 run requested a fixed one-day window and there is no `asking for past_days=...` log line for it.
- *AIS data:* hours 06 to 10 stay at 0 positions after the next run: AIS has no history, those windows are lost for good, and `completeness: AIS hours` keeps its ALARM until they leave the 48-hour window. The count (28, 29) is higher than the five sleeping hours because every hourly run that failed on the AIS connection timeout also left an hour without positions.

### Drills
`python src/drills.py` on the scheduling machine (`--network` adds the wrong-key drill); the drills run in a sandbox copy and never touch the real log. **Run them with `.env` moved away** (`mv .env .env.bak; python src/drills.py; mv .env.bak .env`): the script unsets the key in the environment, but `ingest.py` reads `.env` itself, so with the file present drill 1 uses the real key, runs a real ingest in the sandbox and lands a new file, which most likely made drill 2 report `database unchanged: False` on our first run (inferred from the re-run, not observed directly). With `.env` moved away it reports `True` (the same drill without ingest also changed no table: a separate check on the real raw files). Output of the run with `.env` moved away:
```
(copy of /Users/seyma/Desktop/turkish-straits-maritime-pipeline/data/raw)
sandbox build: exit 0

### Drill 1 - credential failure (API key missing)
exit code:    1
closing line: PIPELINE FAILED run_id=e6e9626d at src/ingest.py (exit code 1); later steps did not run
run log rows: [('ingest', 1)]   (expected: ingest 1, nothing after)

### Drill 2 - a step fails (injected database error in clean.py)
exit code:    1
closing line: PIPELINE FAILED run_id=6f6318d9 at src/clean.py (exit code 1); later steps did not run
run log rows: [('load', 0), ('clean', 1)]   (expected: load 0, clean 1, no validate)
database unchanged by the failed run: True

### Drill 3 - a step hangs (PIPELINE_DRILL=clean=hang, --timeout 4)
exit code:    124
closing line: PIPELINE FAILED run_id=4f503f44 at src/clean.py (exit code 124); later steps did not run
run log rows: [('load', 0), ('clean', 124)]   (expected: load 0, clean 124)

### Drill 4 - two runs at once
exit code:    75
closing line: PIPELINE NOT RUN: another run is in progress (lock lock). Nothing was run.
run log rows added by the second run: 0   (expected: 0)

### Drill 5 - an old file re-loaded after a newer one
reading (point 5, 2026-11-28T02:00Z): after the newest file (0.24, '2026-11-29T16:07:00Z'); after re-loading 20261123T195937Z.json: (0.24, '2026-11-29T16:07:00Z')
the newer value stayed: True

### Drill 6 - missed runs: see the section above (a real, unplanned gap).

### Drill 1b - credential failure (WRONG key against AISStream), from the earlier run with --network
exit code:    1
closing line: PIPELINE FAILED run_id=ab97c4be at src/ingest.py (exit code 1); later steps did not run
run log rows: [('ingest', 1)]
```
| # | Drill | What we do | Expected | What the log shows |
|---|---|---|---|---|
| 1 | Credential failure | run without `AISSTREAM_API_KEY` (and with a wrong one, `--network`) | ingest exits 1, runner exits 1, no later step | one row: ingest 1 |
| 2 | A step fails | trigger on `wave_reading_clean` that aborts inserts | runner stops at clean, database unchanged | load 0, clean 1 |
| 3 | A step hangs | `PIPELINE_DRILL=clean=hang` with `--timeout 4` | exit 124 | clean 124 |
| 4 | Two runs at once | start a second run while the first holds the lock | second exits 75 and runs nothing | no new rows |
| 5 | An old file re-loaded | load the newest marine file, then only the oldest | the newer value stays | n/a (database) |
| 6 | Missed runs | see above | monitor.py ALARM, next run heals marine | gap in `run_time` |

The hook behind drills 2 to 4 is the environment variable `PIPELINE_DRILL` (for example `load=fail`, `clean=hang`); it is off unless set and documented in `src/db.py`.
Each of the four monitor checks was also made to ALARM on purpose (`src/checks_m5.py`): last success too old, a gap between runs, a missing wave hour, a missing AIS hour, stale per-point and per-feed freshness, and a missing run log.

### monitor.py on the day we tagged
```
monitor time: 2026-11-29T20:13Z
PASS   last success                       last fully successful run 2026-11-29T19:07Z, 1.1 h before now (limit 3 h)
ALARM  gaps between runs                  2 gap(s) above 2.5 h, e.g. 2026-11-27T05:07Z -> 2026-11-27T11:07Z (6.0 h)
PASS   completeness: wave hours           all 8 points have a value in every hour 2026-11-27T20:00Z .. 2026-11-29T20:00Z
ALARM  completeness: AIS hours            15 hour(s) without AIS positions, lost for good (no history at the source), e.g. 2026-11-28T01:00Z
PASS   freshness: wave per point          every point has a value up to or beyond now - 6 h
PASS   freshness: newest landed file      AIS 2026-11-29T19:07Z (1.1 h), marine 2026-11-29T19:07Z (1.1 h)
2 ALARM(s)
```

## 5. What can still go wrong
- **Power.** `caffeinate -s` only prevents sleep on mains power; on battery the MacBook slept for five hours on 2026-11-27 (see Missed runs). The charger must stay in.
- **The drills are not fully hermetic.** The drill script unsets the API key in the environment but `ingest.py` also reads `.env`, so the "key missing" drill needs `.env` moved away (see Drills). It should set the variable to an empty string instead; not changed before the deadline.
- **The missed-run demonstration was accidental and short** (6 h, shorter than the forecast horizon), so a live heal of lost marine hours is not shown, only unit-tested.
- **The monitor stays red for days.** Sleep gaps and AIS connection failures keep ALARMs on `gaps between runs` and `completeness: AIS hours` until the hours leave the 7-day and 48-hour windows; they are true reports, but a person has to know that.
- **The machine is off or asleep.** The schedule stops. `monitor.py` runs on the same machine, so when the whole machine is off nothing alarms until it is back; only the next run's gap check shows it. An outside heartbeat (a free uptime service that expects a ping) would close this and is not built.
- **A laptop that sleeps loses AIS windows.** The scheduling machine is a MacBook: while it sleeps no run starts, and AIS cannot be fetched afterwards. `monitor.py` keeps an ALARM on `completeness: AIS hours` for every such hour until it leaves the 48-hour window; that ALARM is a true report of lost data, not a fault of the monitor.
- **A dead stream still ends the window.** If AISStream never delivers during a whole window the run fails (exit 1, no file); if it delivers only for part of it the run succeeds with a partial window and a `WARNING`, so a thin hour is visible in the log but not in the exit code.
- **AIS has no history.** Every missed run loses vessel positions permanently; we notice (ALARM) but cannot recover.
- **A sample, not a record.** AIS is a 10-minute window per hour: it says nothing about the other 50 minutes, and waiting durations stay unmeasurable.
- **Silent source changes.** If Open-Meteo changes a variable or the AISStream message format, the data still lands; the loader quarantines what it cannot parse and `validate.py` counts them, but a renamed field that still parses would pass.
- **`retrieved_at` is the pipeline's clock, not the model's.** Two fetches in one minute would share a stamp (the second run fails with "file already exists"); revisions inside one model run cannot be told apart.
- **Single machine, single copy.** A disk failure loses the log and the raw files (AIS irrecoverably). No backup is automated.
- **Full reload cost.** Load time grows with every file; the estimate above says when to move to a manifest.
- **Clock skew.** The run time comes from the machine's clock; a wrong clock stamps files with wrong times. Not checked.
- **Cleaning decisions change as history grows** (`unusual_high` thresholds), so a flag seen today may be gone tomorrow; this is by design and stated above.
- **Quiet WARNs.** The WARNs that stay (nav-status conflicts, stuck values) only look at the last 7 days so old events cannot keep them on; a real recurring problem would show up on every run and should then be fixed, not ignored.

## 7. When the model is trained (M7)

src/train_model.py runs on every pipeline run, after validate.py, so that the model and its card always describe the newest training table. Why: it takes about 3.9 seconds on this data (the average in the run log), and the table changes every hour. The numbers of docs/model_report.md do not come from these hourly runs: they come from a frozen rebuild of the raw files (python src/run_pipeline.py --skip-ingest on a snapshot of data/raw), because the hourly card moves with the data.
