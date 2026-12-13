#!/usr/bin/env python3
"""M7 evidence for docs/model_report.md, run in a throw-away sandbox (your real database, run log and models/ are never touched).

Run from the repository root:  python src/drills_m7.py
 1. the pipeline builds the training table, validates it and trains the model; the card names the run that built the table
 2. two runs with the same --run-time give the identical card
 3. the training step is broken on purpose (TRAINING_BREAK, off by default): validate.py's answer and the runner's exit code
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import checks_m5 as K
from db import ROOT

RUN_TIME = "2026-11-20T10:30Z"
BREAKS = (("lag_over_rows", "yesterday taken from the previous ROW (LAG over the filtered rows), not from the calendar"),
          ("same_block", "features taken from the target's own block"),
          ("phantom_row", "a target that is not a unit of the serving layer"),
          ("duplicate_row", "the same unit twice: the PRIMARY KEY refuses it and the build aborts"))


def lines_of(proc, tag):
    return [ln.split("] ", 1)[1].strip() for ln in proc.stdout.splitlines() if "[%s]" % tag in ln]


def closing(proc):
    return ([ln for ln in proc.stdout.splitlines() if ln.startswith("PIPELINE")] or ["(none)"])[-1]


def main() -> int:
    argparse.ArgumentParser(description=__doc__.splitlines()[0]).parse_args()
    real_raw = ROOT / os.environ.get("RAW_DATA_DIR", "data/raw")
    if not real_raw.is_dir():
        print("drills_m7: %s not found (the drills need the real raw files: the synthetic ones are too small to make a training table)" % real_raw, file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        shutil.copytree(real_raw, tmp / "raw")
        print("(copy of the frozen snapshot of data/raw)")
        card_path = tmp / "models" / "block_share_ridge.json"

        print("\n### 1. the pipeline builds the training table and trains the model")
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME)
        print("exit code: %d | %s" % (p.returncode, closing(p)))
        print("steps logged:", [Path(r[2]).stem for r in K.log_rows(tmp)])
        for ln in lines_of(p, "build_training") + [x for x in lines_of(p, "validate") if "training" in x] + lines_of(p, "train_model"):
            print(ln)
        run_id = K.log_rows(tmp)[0][0]
        if not card_path.exists():
            print("no card was written: this data has too few rows for a model (train_model said so above)")
            card, first = None, None
        else:
            card = json.loads(card_path.read_text(encoding="utf-8"))
            print("run_id of this pipeline run: %s | built_from_run_id in the card: %s | equal: %s" % (run_id, card["built_from_run_id"], run_id == card["built_from_run_id"]))
            first = card_path.read_text(encoding="utf-8")

        print("\n### 2. two runs, same --run-time, same raw data")
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME)
        if card is None:
            print("exit code: %d | (no card to compare)" % p.returncode)
        else:
            second = json.loads(card_path.read_text(encoding="utf-8"))
            second["built_from_run_id"] = card["built_from_run_id"]      # the only field that is supposed to differ: the run
            print("exit code: %d | cards identical apart from built_from_run_id: %s" % (p.returncode, json.loads(first) == second))

        print("\n### 3. the training step, broken on purpose (TRAINING_BREAK=<mode>, off by default)")
        for mode, what in BREAKS:
            p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME, TRAINING_BREAK=mode)
            print("\nTRAINING_BREAK=%s  (%s)" % (mode, what))
            print("  exit code: %d | %s" % (p.returncode, closing(p)))
            shown = [x for x in lines_of(p, "validate") if x.startswith("STOP")] or lines_of(p, "build_training")[-1:]
            for ln in shown:
                print("  " + ln[:150])
        p = K.runner(tmp, "--skip-ingest", "--run-time", RUN_TIME)
        print("\nafter the drills, the normal run again: exit code %d" % p.returncode)
    return 0


if __name__ == "__main__":
    sys.exit(main())
