"""M7 checks of the training table, called by validate.py. Every STOP check names the mistake it catches.

Each check recomputes the blocks from the serving layer on its own, so a wrong join cannot agree with itself.
"""
import build_training as T

TABLE_EXISTS = "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name = 'training_block'"
INVALID_TARGETS = T.BLOCKS_CTE + """
SELECT COUNT(*) FROM training_block AS t
LEFT JOIN b ON b.point_key = t.point_key AND b.local_date = t.target_date AND b.blk = t.target_block
WHERE b.n IS NULL OR b.n <> t.target_n OR b.w <> t.target_waiting OR t.target_n < :min_n"""
WRONG_FEATURE_TIME = """
SELECT COUNT(*) FROM training_block AS t
WHERE NOT ((t.feature_date = t.target_date AND t.feature_block = t.target_block - 1)
        OR (t.target_block = 0 AND t.feature_block = :last_block AND t.feature_date = date(t.target_date, '-1 day')))"""
WRONG_FEATURE_VALUES = T.BLOCKS_CTE + """
SELECT COUNT(*) FROM training_block AS t
LEFT JOIN b ON b.point_key = t.point_key AND b.local_date = t.feature_date AND b.blk = t.feature_block
WHERE b.n IS NULL OR b.n <> t.prev_n OR ABS(1.0 * b.w / b.n - t.prev_share) > 1e-12 OR ABS(b.wave - t.prev_wave_mean) > 1e-9"""
EXPECTED_ROWS = T.BLOCKS_CTE + """
SELECT (SELECT COUNT(*) FROM training_block), (SELECT COUNT(*) FROM b AS t WHERE EXISTS (SELECT 1 FROM b AS p
        WHERE p.point_key = t.point_key
          AND p.local_date = CASE WHEN t.blk = 0 THEN date(t.local_date, '-1 day') ELSE t.local_date END
          AND p.blk = CASE WHEN t.blk = 0 THEN :last_block ELSE t.blk - 1 END))"""
TWICE = ("SELECT COUNT(*) FROM (SELECT point_key, target_date, target_block FROM training_block "
         "GROUP BY point_key, target_date, target_block HAVING COUNT(*) > 1)")
SHARE_RULE = "SELECT COUNT(*) FROM training_block WHERE ABS(target_share - 1.0 * target_waiting / target_n) > 1e-12 OR target_share < 0 OR target_share > 1"


def training_checks(con, check):
    """check(level, name, ok, detail) is validate.py's reporter."""
    p = dict(block_hours=T.BLOCK_HOURS, min_n=T.MIN_N, last_block=T.LAST_BLOCK)
    exists = con.execute(TABLE_EXISTS).fetchone()[0]
    check("STOP", "training table exists", exists == 1, "training_block %s (did build_training.py run?)" % ("found" if exists else "missing"))
    if not exists:
        return
    n = con.execute(INVALID_TARGETS, p).fetchone()[0]
    check("STOP", "training: every target is a unit of the serving layer", n == 0, "%d rows whose target block is not in the serving layer or has a different count" % n)
    n = con.execute(WRONG_FEATURE_TIME, {"last_block": T.LAST_BLOCK}).fetchone()[0]
    check("STOP", "training: every feature comes from the time it claims", n == 0, "%d rows whose feature block is not the calendar block before the target" % n)
    n = con.execute(WRONG_FEATURE_VALUES, p).fetchone()[0]
    check("STOP", "training: feature values equal the serving layer", n == 0, "%d rows whose features differ from the block they claim to come from" % n)
    got, expected = con.execute(EXPECTED_ROWS, p).fetchone()
    check("STOP", "training: one row per eligible unit", got == expected, "table %d rows, serving layer says %d" % (got, expected))
    n = con.execute(TWICE).fetchone()[0]
    check("STOP", "training: no unit twice", n == 0, "%d units appear more than once" % n)
    n = con.execute(SHARE_RULE).fetchone()[0]
    check("STOP", "training: target share = waiting / n", n == 0, "%d rows where the target contradicts its counts" % n)
