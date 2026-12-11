#!/usr/bin/env python3
"""M6 evidence for docs/design.md, run in a throw-away sandbox (your real database and run log are never touched).

Run from the repository root:  python src/drills_m6.py [--synthetic]
 1. the pipeline builds the serving layer and validate.py passes
 2. two runs with the same --run-time give identical serving tables
 3. a failing build step keeps the previous version (one transaction)
 4. each STOP check is shown to fail: the build is broken on purpose with SERVING_BREAK (off by default) and
    validate.py's answer and the runner's exit code are printed
 5. the key number of M4 computed on the core and on the serving layer, side by side
"""
import argparse
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import build_serving as S
import checks_m5 as K
from db import ROOT, connect

RUN_TIME = "2026-11-20T10:30Z"
BREAKS = (("lost_rows", "a join loses 5 positions (reconciliation)"),
          ("double_count", "a fan-out join: every wave reading counted twice; the mean still looks right"),
          ("bad_sum", "an additive part (a sum) that disagrees with the core"),
          ("wrong_valid", "the coverage column contradicts its own rule"),
          ("wrong_rule", "the waiting rule applied with the wrong threshold (5.0 kn instead of 0.5)"),
          ("missing_day", "a calendar that ends too early: the last day of every point is missing"),
          ("no_point", "3 positions lose their nearest-point row"),
          ("duplicate_position", "the same position twice: the PRIMARY KEY refuses it and the build aborts"))

CORE_Q1 = """
WITH d AS (SELECT p.vessel_key, p.observed_at, p.sog, m.point_key,
           (p.latitude - m.latitude) * (p.latitude - m.latitude) + ? * (p.longitude - m.longitude) * (p.longitude - m.longitude) AS dist2
           FROM ais_position_clean AS p CROSS JOIN marine_point AS m
           WHERE p.sog IS NOT NULL AND p.latitude IS NOT NULL AND p.longitude IS NOT NULL
             AND p.sog_flag IN (?, ?) AND p.row_flag IN (?, ?)),
nearest AS (SELECT *, ROW_NUMBER() OVER (PARTITION BY vessel_key, observed_at ORDER BY dist2, point_key) AS rn FROM d)
SELECT COUNT(*), SUM(n.sog < ?) FROM nearest AS n
JOIN wave_reading_clean AS w ON w.point_key = n.point_key AND w.observed_at = strftime('%Y-%m-%dT%H:00Z', n.observed_at)
WHERE n.rn = 1 AND n.dist2 <= ? AND w.wave_height IS NOT NULL AND w.wave_height_flag IN (?, ?, ?)"""
SERVING_Q1 = "SELECT COUNT(*), SUM(is_waiting) FROM serving_ais_position WHERE is_near = 1 AND wave_height IS NOT NULL"


def stops(proc):
    return [ln.split("] ", 1)[1].strip() for ln in proc.stdout.splitlines() if "[validate] STOP" in ln]


def closing(proc):
    return ([ln for ln in proc.stdout.splitlines() if ln.startswith("PIPELINE")] or ["(none)"])[-1]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--synthetic", action="store_true", help="synthetic raw files instead of a copy of data/raw")
    args = ap.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        real_raw = ROOT / os.environ.get("RAW_DATA_DIR", "data/raw")
        if args.synthetic or not real_raw.is_dir():
            t0 = datetime(2026, 11, 20, 8, 7, tzinfo=timezone.utc)
            K.make_raw(tmp / "raw", [t0 + timedelta(hours=h) for h in range(6)])
            print("(synthetic raw files)")
        else:
            shutil.copytree(real_raw, tmp / "raw")
            print("(copy of %s)" % real_raw)

        print("\n### 1. the pipeline builds the serving layer")
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME)
        print("exit code: %d | %s" % (p.returncode, closing(p)))
        print("steps logged:", [Path(r[2]).stem for r in K.log_rows(tmp)])
        for ln in p.stdout.splitlines():
            if "[build_serving]" in ln or "serving:" in ln:
                print(ln.strip())
        con = connect(tmp / "m.db")
        d1 = S.serving_digest(con); con.close()

        print("\n### 2. two runs, same --run-time, same raw data")
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME)
        con = connect(tmp / "m.db"); d2 = S.serving_digest(con); con.close()
        print("exit code: %d | serving tables identical: %s" % (p.returncode, d1 == d2))

        print("\n### 3. a failing build step keeps the previous version (PIPELINE_DRILL=build_serving=fail)")
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME, PIPELINE_DRILL="build_serving=fail")
        con = connect(tmp / "m.db"); d3 = S.serving_digest(con); con.close()
        print("exit code: %d | %s" % (p.returncode, closing(p)))
        print("serving tables unchanged by the failed run: %s" % (d3 == d1))

        print("\n### 4. each STOP check, shown to fail (SERVING_BREAK=<mode>, off by default)")
        for mode, what in BREAKS:
            p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME, SERVING_BREAK=mode)
            print("\nSERVING_BREAK=%s  (%s)" % (mode, what))
            print("  exit code: %d | %s" % (p.returncode, closing(p)))
            for ln in stops(p) or [x.strip() for x in p.stdout.splitlines() if "[build_serving]" in x][-1:]:
                print("  " + ln[:150])
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME)
        print("\nafter the drills, the normal build again: exit code %d" % p.returncode)

        print("\n### 5. the key number of M4, core query against serving query")
        con = connect(tmp / "m.db")
        core = con.execute(CORE_Q1, (S.COS2, *S.SOG_FLAGS, *S.ROW_FLAGS, S.WAIT_KN, S.RADIUS_DEG ** 2, *S.WAVE_FLAGS)).fetchone()
        serving = con.execute(SERVING_Q1).fetchone()
        con.close()
        print("core    (positions near a point with a trusted wave, waiting): %s" % (tuple(core),))
        print("serving (same question, one filter):                           %s" % (tuple(serving),))
        print("same answer: %s" % (tuple(core) == tuple(serving)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
