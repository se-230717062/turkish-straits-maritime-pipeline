#!/usr/bin/env python3
"""M7 training table: one row per prediction, built from the serving layer (M6) as of the prediction time.

Run from the repository root:  python src/build_training.py [--db PATH] [--run-time 2026-11-20T08:10Z]
It runs inside run_pipeline.py after build_serving.py and before validate.py. The table is dropped, recreated and
filled in ONE transaction: if anything fails, the previous table stays. It is a pure function of the serving layer
(no clock needed; --run-time is accepted for the runner), so two runs on the same data give identical tables.

The problem card (docs/model_report.md, section 1):
  unit             one marine point in one local 6-hour block (00-06, 06-12, 12-18, 18-24, Europe/Istanbul)
  target           the share of waiting positions (is_waiting) among the trusted positions near that point whose
                   wave height is known, in the block; only blocks with at least MIN_N such positions have a target
  prediction time  the end of the previous block; the horizon is one block (6 hours)
  features         taken from the previous block of the same point, by the CALENDAR (never "the previous row")
A row exists only when the previous block also has at least MIN_N positions (a feature needs a valid previous block).
"""
import argparse
import os
import sys

from db import connect, drill, transaction

BLOCK_HOURS = 6                      # a block is this many local hours
MIN_N = 10                           # a block needs at least this many near, trusted positions with a known wave (M4 rule)
LAST_BLOCK = 24 // BLOCK_HOURS - 1   # the last block of a day: its index

# Drill switch for docs/model_report.md section 2 (OFF unless TRAINING_BREAK is set):
#   lag_over_rows | same_block | phantom_row | duplicate_row
BREAK = os.environ.get("TRAINING_BREAK", "")

DDL = (
    "DROP TABLE IF EXISTS training_block",
    """CREATE TABLE training_block (
    -- GRAIN: one row per marine point per local 6-hour block (the TARGET block), only when the previous block is valid too.
    point_key       INTEGER NOT NULL,
    target_date     TEXT    NOT NULL,   -- local date of the target block
    target_block    INTEGER NOT NULL,   -- 0..3: which 6-hour block of the local day
    target_n        INTEGER NOT NULL,   -- positions in the target block (never a feature: it is only known afterwards)
    target_waiting  INTEGER NOT NULL,   -- waiting positions in the target block
    target_share    REAL    NOT NULL,   -- THE TARGET: target_waiting / target_n
    feature_date    TEXT    NOT NULL,   -- local date of the block the features come from: the previous block, by the calendar
    feature_block   INTEGER NOT NULL,
    prev_n          INTEGER NOT NULL,   -- feature: positions in the previous block
    prev_share      REAL    NOT NULL,   -- feature: waiting share of the previous block
    prev_wave_mean  REAL    NOT NULL,   -- feature: mean wave height at the nearest point over the previous block's positions
    PRIMARY KEY (point_key, target_date, target_block)
    ) STRICT, WITHOUT ROWID""",
)

BLOCKS_CTE = """WITH b AS (
    SELECT point_key, local_date, local_hour / :block_hours AS blk, COUNT(*) AS n, SUM(is_waiting) AS w, AVG(wave_height) AS wave
    FROM serving_ais_position
    WHERE is_near = 1 AND wave_height IS NOT NULL
    GROUP BY point_key, local_date, local_hour / :block_hours
    HAVING COUNT(*) >= :min_n)"""

INSERT_SQL = BLOCKS_CTE + """
INSERT INTO training_block (point_key, target_date, target_block, target_n, target_waiting, target_share,
                            feature_date, feature_block, prev_n, prev_share, prev_wave_mean)
SELECT t.point_key, t.local_date, t.blk, t.n, t.w, 1.0 * t.w / t.n, p.local_date, p.blk, p.n, 1.0 * p.w / p.n, p.wave
FROM b AS t
JOIN b AS p ON p.point_key = t.point_key
 AND p.local_date = CASE WHEN t.blk = 0 THEN date(t.local_date, '-1 day') ELSE t.local_date END
 AND p.blk = CASE WHEN t.blk = 0 THEN :last_block ELSE t.blk - 1 END
"""

# the mistake of the Week 10 lab: "yesterday" taken from the previous ROW, which skips every missing block
LAG_OVER_ROWS_SQL = BLOCKS_CTE + """, o AS (
    SELECT *, LAG(local_date) OVER w AS pd, LAG(blk) OVER w AS pb, LAG(n) OVER w AS pn, LAG(w) OVER w AS pw, LAG(wave) OVER w AS pwave
    FROM b WINDOW w AS (PARTITION BY point_key ORDER BY local_date, blk))
INSERT INTO training_block (point_key, target_date, target_block, target_n, target_waiting, target_share,
                            feature_date, feature_block, prev_n, prev_share, prev_wave_mean)
SELECT point_key, local_date, blk, n, w, 1.0 * w / n, pd, pb, pn, 1.0 * pw / pn, pwave FROM o WHERE pd IS NOT NULL
"""

SUMMARY_SQL = ("SELECT point_key, COUNT(*), MIN(target_date), MAX(target_date) FROM training_block GROUP BY point_key ORDER BY point_key")
COUNT_SQL = "SELECT COUNT(*) FROM training_block"


def build(con):
    """Drop, recreate and fill the table in one transaction. Returns the number of rows."""
    params = dict(block_hours=BLOCK_HOURS, min_n=MIN_N, last_block=LAST_BLOCK)
    with transaction(con):
        for stmt in DDL:
            con.execute(stmt)
        con.execute(LAG_OVER_ROWS_SQL if BREAK == "lag_over_rows" else INSERT_SQL, params)
        if BREAK == "same_block":        # features of the target's own block: they are not known yet
            con.execute("UPDATE training_block SET feature_date = target_date, feature_block = target_block, "
                        "prev_share = target_share")
        elif BREAK == "phantom_row":     # a target that is not a unit of the serving layer
            con.execute("INSERT INTO training_block SELECT 999, '1999-01-01', 1, 12, 6, 0.5, '1999-01-01', 0, 12, 0.5, 0.3")
        elif BREAK == "duplicate_row":   # impossible by construction: the PRIMARY KEY refuses it and the build aborts
            con.execute("INSERT INTO training_block SELECT * FROM training_block LIMIT 1")
    return con.execute(COUNT_SQL).fetchone()[0]


def run(db_path=None, out=print):
    con = connect(db_path)
    try:
        rows = build(con)
        out("training_block: %d rows (one per point and local 6-hour block with a valid previous block)" % rows)
        for point, n, first, last in con.execute(SUMMARY_SQL):
            out("  point %s: %d rows, target days %s .. %s" % (point, n, first, last))
        out("STATUS: COMPLETE (one transaction; previous table kept on failure)")
        return 0
    finally:
        con.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db")
    ap.add_argument("--run-time", help="the pipeline's clock (accepted; the build is a function of the serving layer)")
    args = ap.parse_args()
    drill("build_training")
    return run(args.db)


if __name__ == "__main__":
    sys.exit(main())
