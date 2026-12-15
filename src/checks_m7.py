#!/usr/bin/env python3
"""M7 checks: regression tests for the training table (build_training.py, training_checks.py) and the model (train_model.py).

Run from the repository root:  python src/checks_m7.py
Everything runs on a temporary database whose serving_ais_position table is built here (two points, 30 local days, some empty
and some thin blocks, a block share that depends a little on the previous block); the models directory is a temporary folder.
The real data/ and models/ are never touched. Helpers (report, RESULTS) come from checks_m5.py. Ends with ALL M7 CHECKS PASSED.
"""
import json
import random
import re
import shutil
import sqlite3
import sys
import tempfile
from datetime import date, timedelta
from pathlib import Path

import build_training as B
import checks_m5 as K
import train_model as T
import training_checks as TC
from db import connect

RUN_ID = "abc12345"
CARD_FIELDS = ("target", "unit", "prediction_time", "built_from_run_id", "training_window", "training_entities", "test_window",
               "test_entities", "features", "model", "settings", "settings_chosen_by", "baselines", "metrics", "uncertainty",
               "guard", "known_limits")
POINTS = (6, 7)
DAYS = 30
DAY0 = date(2026, 11, 1)


# ---------------------------------------------------------------- synthetic serving layer
def make_serving(path, seed=7):
    """serving_ais_position with the columns build_training reads. Returns nothing; the table is the whole fixture.

    Per point and local day there are four 6-hour blocks. A block is empty (about 15%), thin (about 8%: fewer than 10 usable
    positions, sometimes padded with far or wave-less positions that must NOT count) or normal. The waiting share of a block is
    pulled a little towards the share of the block before it, so there is something for the model to find.
    """
    rnd = random.Random(seed)
    con = connect(path, create=True)
    con.execute("CREATE TABLE serving_ais_position (vessel_key INTEGER NOT NULL, observed_at TEXT NOT NULL, local_date TEXT NOT NULL, "
                "local_hour INTEGER NOT NULL, is_near INTEGER NOT NULL, wave_height REAL, is_waiting INTEGER NOT NULL, point_key INTEGER, "
                "PRIMARY KEY (vessel_key, observed_at))")
    sql = ("INSERT INTO serving_ais_position (vessel_key, observed_at, local_date, local_hour, is_near, wave_height, is_waiting, point_key) "
           "VALUES (?, ?, ?, ?, ?, ?, ?, ?)")
    vessel = 0
    rows = []

    def add(point, day, blk, near, wave, waiting):
        nonlocal vessel
        vessel += 1
        hour = blk * 6 + rnd.randrange(6)
        stamp = "%sT%02d:%02d:%02d.000Z" % (day.isoformat(), hour, rnd.randrange(60), rnd.randrange(60))
        rows.append((vessel, stamp, day.isoformat(), hour, near, wave, waiting, point))

    for point in POINTS:
        share = 0.5
        for d in range(DAYS):
            day = DAY0 + timedelta(days=d)
            for blk in range(4):
                roll = rnd.random()
                if roll < 0.15:
                    continue                                              # an empty block
                n = rnd.randint(4, 9) if roll < 0.23 else rnd.randint(12, 22)
                share = min(0.95, max(0.05, 0.5 + 0.35 * (share - 0.5) + rnd.uniform(-0.12, 0.12)))
                wave = 0.15 + 0.1 * point % 3 + 0.05 * blk + rnd.uniform(0, 0.1)
                for _ in range(n):
                    add(point, day, blk, 1, round(wave + rnd.uniform(-0.02, 0.02), 3), int(rnd.random() < share))
                if n < 10 and rnd.random() < 0.7:                         # padding that must not count towards the 10
                    for _ in range(4):
                        add(point, day, blk, 0, round(wave, 3), int(rnd.random() < share))      # far from the point
                    for _ in range(3):
                        add(point, day, blk, 1, None, int(rnd.random() < share))                 # wave unknown
    con.executemany(sql, rows)
    con.close()


def expected_rows(con):
    """The training table recomputed in plain Python: block = local_hour // 6, at least 10 usable positions,
    the previous block taken from the CALENDAR (block 0 looks at block 3 of the previous day)."""
    blocks = {}
    for point, day, hour, waiting, wave in con.execute(
            "SELECT point_key, local_date, local_hour, is_waiting, wave_height FROM serving_ais_position WHERE is_near = 1 AND wave_height IS NOT NULL"):
        blocks.setdefault((point, day, hour // 6), []).append((waiting, wave))
    valid = {k: v for k, v in blocks.items() if len(v) >= 10}
    out = {}
    for (point, day, blk), v in valid.items():
        prev = (point, (date.fromisoformat(day) - timedelta(days=1)).isoformat(), 3) if blk == 0 else (point, day, blk - 1)
        if prev not in valid:
            continue
        p = valid[prev]
        out[(point, day, blk)] = (len(v), sum(w for w, _ in v), prev[1], prev[2], len(p), sum(w for w, _ in p) / len(p),
                                  sum(x for _, x in p) / len(p))
    return out


def table_rows(con):
    return con.execute("SELECT * FROM training_block ORDER BY point_key, target_date, target_block").fetchall()


def run_checks(con):
    results = {}
    TC.training_checks(con, lambda level, name, ok, detail: results.__setitem__(name, (level, bool(ok), detail)))
    return results


def failed(results, phrase):
    return [n for n, (_, ok, _) in results.items() if phrase in n and not ok]


def passed_all(results):
    return all(ok for _, ok, _ in results.values())


def train(db, models_dir, run_id=RUN_ID):
    T.MODELS_DIR = Path(models_dir)
    lines = []
    rc = T.run(db, run_id=run_id, out=lines.append)
    return rc, "\n".join(lines)


def card_of(models_dir):
    return json.loads((Path(models_dir) / (T.NAME + ".json")).read_text(encoding="utf-8"))


def copy_db(src, dst):
    shutil.copyfile(src, dst)
    return dst


def main() -> int:
    keep_break, keep_dir = B.BREAK, T.MODELS_DIR
    try:
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            db = tmp / "m7.db"
            make_serving(db)
            B.BREAK = ""

            # ------------------------------------------------ the training table
            con = connect(db)
            n = B.build(con)
            exp = expected_rows(con)
            got = {(r[0], r[1], r[2]): (r[3], r[4], r[6], r[7], r[8], r[9], r[10]) for r in table_rows(con)}
            same_content = got.keys() == exp.keys() and all(
                got[k][:5] == exp[k][:5] and abs(got[k][5] - exp[k][5]) < 1e-9 and abs(got[k][6] - exp[k][6]) < 1e-9 for k in got)
            K.report("1) normal build: same rows as an independent Python count", n == len(exp) and n > 40, "%d rows, python says %d" % (n, len(exp)))
            K.report("1) normal build: same targets and features, row by row", same_content)
            ok_results = run_checks(con)
            K.report("1) training_checks.training_checks: every check passes", passed_all(ok_results) and len(ok_results) >= 7,
                     "%d checks" % len(ok_results))
            gaps = sum(1 for k in exp if k[2] == 0)
            K.report("1) the fixture is a real test: blocks 0 reach back to the previous day, thin and empty blocks exist",
                     gaps > 5 and len({(p, d, b) for (p, d, b) in exp}) < len(POINTS) * DAYS * 4 - 20, "%d rows with block 0" % gaps)
            healthy = table_rows(con)
            con.close()

            # ------------------------------------------------ the four breaks
            for mode, must_fail in (("lag_over_rows", ("every feature comes from the time it claims", "one row per eligible unit")),
                                    ("same_block", ("every feature comes from the time it claims",)),
                                    ("phantom_row", ("every target is a unit of the serving layer",))):
                B.BREAK = mode
                con = connect(db)
                B.build(con)
                res = run_checks(con)
                con.close()
                missing = [p for p in must_fail if not failed(res, p)]
                K.report("2) TRAINING BREAK=%s: %s" % (mode, " and ".join("'%s'" % p for p in must_fail)), not missing,
                         "not caught: %s" % missing if missing else "caught")
            B.BREAK = "duplicate_row"
            con = connect(db)
            B.BREAK = ""
            B.build(con)
            before = table_rows(con)
            B.BREAK = "duplicate_row"
            try:
                B.build(con)
                raised = False
            except sqlite3.IntegrityError:
                raised = True
            B.BREAK = ""
            K.report("2) TRAINING BREAK=duplicate_row: build raises IntegrityError", raised)
            K.report("2) ... and the previous table is unchanged", table_rows(con) == before == healthy)
            con.close()

            # ------------------------------------------------ the model
            models = tmp / "models"
            rc, text = train(db, models)
            card = card_of(models)
            absent = [f for f in CARD_FIELDS if f not in card]
            K.report("3) card: every required field present", rc == 0 and not absent, "missing: %s" % absent if absent else "%d fields" % len(CARD_FIELDS))
            K.report("3) card: built_from_run_id is the run_id given", card.get("built_from_run_id") == RUN_ID, card.get("built_from_run_id"))
            m = card.get("metrics", {})
            K.report("3) card: metrics for the model and both baselines", all(k in m for k in ("model", "point_training_mean", "persistence"))
                     and all(isinstance(m[k], float) for k in ("model", "point_training_mean", "persistence")), m)
            K.report("3) card: both baselines named, entities and windows filled", set(card["baselines"]) == {"point_training_mean", "persistence"}
                     and card["training_entities"] == list(POINTS) and card["test_entities"] and card["training_window"][0] < card["test_window"][0])
            first = (models / (T.NAME + ".json")).read_text(encoding="utf-8")

            # 4) two runs, the same card text
            rc2, _ = train(db, models)
            second = (models / (T.NAME + ".json")).read_text(encoding="utf-8")
            K.report("4) two runs write the identical card text", rc2 == 0 and first == second)

            # 5) changing the TEST rows changes the metric but no choice made on the training rows
            db5 = copy_db(db, tmp / "t5.db")
            con = connect(db5)
            df = T.load_rows(con)
            _, test = T.split(df)
            rnd = random.Random(3)
            con.executemany("UPDATE training_block SET target_share = ? WHERE point_key = ? AND target_date = ? AND target_block = ?",
                            [(rnd.random(), int(r.point_key), r.target_date, int(r.target_block)) for r in test.itertuples()])
            con.close()
            models5 = tmp / "models5"
            rc5, _ = train(db5, models5)
            c5 = card_of(models5)
            same = [k for k in ("settings", "settings_chosen_by", "development_scores", "development_baselines", "baselines", "training_metrics")
                    if c5[k] == card[k]]
            K.report("5) test rows overwritten: settings, development scores, baselines, training metrics unchanged",
                     rc5 == 0 and len(same) == 6, "same: %s" % same)
            K.report("5) ... while metrics.model changes", c5["metrics"]["model"] != card["metrics"]["model"],
                     "%s -> %s" % (card["metrics"]["model"], c5["metrics"]["model"]))

            # 6) the guard counts one more fallback
            def fell_back(text_):
                mm = re.search(r"(\d+) of (\d+) test rows fell back", text_)
                return int(mm.group(1)), int(mm.group(2))
            base_fb = fell_back(card["guard"])
            db6 = copy_db(db, tmp / "t6.db")
            con = connect(db6)
            df = T.load_rows(con)
            train_rows, test = T.split(df)
            lo, hi = train_rows["prev_wave_mean"].min(), train_rows["prev_wave_mean"].max()
            seen = set(train_rows["point_key"])
            row = test[(test["prev_wave_mean"] >= lo) & (test["prev_wave_mean"] <= hi) & test["point_key"].isin(seen)].iloc[0]
            con.execute("UPDATE training_block SET prev_wave_mean = ? WHERE point_key = ? AND target_date = ? AND target_block = ?",
                        (99.0, int(row.point_key), row.target_date, int(row.target_block)))
            con.close()
            models6 = tmp / "models6"
            rc6, _ = train(db6, models6)
            c6 = card_of(models6)
            new_fb = fell_back(c6["guard"])
            K.report("6) guard: one test row with prev_wave_mean 99 adds one fallback", rc6 == 0 and new_fb == (base_fb[0] + 1, base_fb[1]),
                     "%d of %d -> %d of %d" % (base_fb + new_fb))

            # 7) too few rows: return 0, say so, write no card and leave an existing card alone
            db7 = copy_db(db, tmp / "t7.db")
            con = connect(db7)
            con.execute("DELETE FROM training_block WHERE (point_key, target_date, target_block) NOT IN "
                        "(SELECT point_key, target_date, target_block FROM training_block ORDER BY target_date, target_block, point_key LIMIT ?)", (10,))
            left = con.execute("SELECT COUNT(*) FROM training_block").fetchone()[0]
            con.close()
            models7 = tmp / "models7"
            rc7, text7 = train(db7, models7)
            K.report("7) 10 rows: returns 0, prints NOT ENOUGH ROWS", left == 10 and rc7 == 0 and "NOT ENOUGH ROWS" in text7, text7.splitlines()[0][:70])
            K.report("7) ... and writes no card", not (models7 / (T.NAME + ".json")).exists() and not (models7 / (T.NAME + ".joblib")).exists())
            models7b = tmp / "models7b"
            shutil.copytree(models, models7b)
            before_card = (models7b / (T.NAME + ".json")).read_bytes()
            before_model = (models7b / (T.NAME + ".joblib")).read_bytes()
            rc7b, text7b = train(db7, models7b)
            K.report("7) ... and leaves an existing card and model untouched", rc7b == 0 and "NOT ENOUGH ROWS" in text7b
                     and (models7b / (T.NAME + ".json")).read_bytes() == before_card and (models7b / (T.NAME + ".joblib")).read_bytes() == before_model)
    finally:
        B.BREAK, T.MODELS_DIR = keep_break, keep_dir

    ok = all(K.RESULTS)
    print("\nALL M7 CHECKS PASSED" if ok else "\nSOME M7 CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
