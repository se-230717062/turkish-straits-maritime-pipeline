#!/usr/bin/env python3
"""M6 checks: regression tests for the serving layer (build_serving.py, serving_checks.py, run by validate.py).

Run from the repository root:  python src/checks_m6.py
Everything runs on temporary paths through run_pipeline.py --skip-ingest, with the helpers of checks_m5.py
(make_raw, runner, log_rows, report); the real data/ is never touched. Ends with ALL M6 CHECKS PASSED.
"""
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import build_serving
import checks_m5 as K
import run_pipeline
from db import connect

RUN_TIME = "2026-11-20T10:30Z"

# SERVING_BREAK mode -> the phrase of the STOP line that must catch it (names as in serving_checks.py)
BREAKS = (("lost_rows", "ais rows = cleaned positions"),
          ("double_count", "wave hours = cleaned readings"),
          ("bad_sum", "sum / count equals the core mean"),
          ("wrong_valid", "is_valid_day follows the rule"),
          ("wrong_rule", "waiting count agrees with core"),
          ("missing_day", "no reading without its day row"),
          ("no_point", "no position without its point"))


def steps(tmp):
    return [(Path(r[2]).stem, r[3]) for r in K.log_rows(tmp)]


def serving_digest(tmp):
    con = connect(tmp / "m.db")
    try:
        return build_serving.serving_digest(con)
    finally:
        con.close()


def validate_lines(proc):
    """The lines validate.py printed, without the runner's '[validate] ' prefix."""
    return [ln.split("[validate]", 1)[1].strip() for ln in proc.stdout.splitlines() if "[validate]" in ln]


def stop_line(proc, phrase):
    """The STOP line naming `phrase`, or None (a PASS line with the same name does not count)."""
    hits = [ln for ln in validate_lines(proc) if phrase in ln and ln.startswith("STOP")]
    return hits[0] if hits else None


def main() -> int:
    t0 = datetime(2026, 11, 20, 8, 7, tzinfo=timezone.utc)
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        K.make_raw(tmp / "raw", [t0 + timedelta(hours=h) for h in range(6)])

        # a) the pipeline builds the serving layer: exit 0 and the logged steps
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME)
        K.report("a) --skip-ingest: exit 0, steps logged", p.returncode == 0 and steps(tmp) == [(Path(s).stem, 0) for s in run_pipeline.STEPS if s != "src/ingest.py"], "exit %d, steps %s" % (p.returncode, steps(tmp)))
        K.report("a) serving checks ran and passed", any(ln.startswith("PASS") and "serving: ais rows = cleaned positions" in ln for ln in validate_lines(p))
                 and not any(ln.startswith("STOP") for ln in validate_lines(p)))
        K.report("a) negative control: no break phrase is a STOP on a healthy run",
                 all(stop_line(p, phrase) is None for _, phrase in BREAKS))
        d1 = serving_digest(tmp)

        # b) the same --run-time twice: identical serving tables
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME)
        d2 = serving_digest(tmp)
        K.report("b) two runs, same --run-time: identical serving tables", p.returncode == 0 and d1 == d2)

        # c) a failing build step: exit 1 and the previous serving tables stay
        before = len(K.log_rows(tmp))
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME, PIPELINE_DRILL="build_serving=fail")
        new = [(Path(r[2]).stem, r[3]) for r in K.log_rows(tmp)[before:]]
        K.report("c) PIPELINE_DRILL=build_serving=fail: exit 1, nothing after", p.returncode == 1 and new == [("load", 0), ("clean", 0), ("build_serving", 1)], new)
        K.report("c) serving tables unchanged by the failed run", serving_digest(tmp) == d1)

        # d) every SERVING_BREAK mode: exit 1 and the matching STOP line
        for mode, phrase in BREAKS:
            p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME, SERVING_BREAK=mode)
            line = stop_line(p, phrase)
            K.report("d) SERVING_BREAK=%s: exit 1, STOP '%s'" % (mode, phrase), p.returncode == 1 and line is not None,
                     "exit %d, %s" % (p.returncode, line[:70] if line else "no such STOP line"))
        # duplicate_position: the PRIMARY KEY refuses the row, so the BUILD step fails (not validate)
        before = len(K.log_rows(tmp))
        d_before_dup = serving_digest(tmp)
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME, SERVING_BREAK="duplicate_position")
        new = [(Path(r[2]).stem, r[3]) for r in K.log_rows(tmp)[before:]]
        K.report("d) SERVING_BREAK=duplicate_position: build_serving exits 1", p.returncode == 1 and new[-1:] == [("build_serving", 1)]
                 and ("validate", 0) not in new and ("validate", 1) not in new, new)
        K.report("d) the failed build kept the previous serving tables", serving_digest(tmp) == d_before_dup)

        # e) the breaks leave no damage behind: the normal build works again
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME)
        K.report("e) after the drills, the normal build passes again", p.returncode == 0 and serving_digest(tmp) == d1)

    ok = all(K.RESULTS)
    print("\nALL M6 CHECKS PASSED" if ok else "\nSOME M6 CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
