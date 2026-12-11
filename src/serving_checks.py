"""M6 checks of the serving layer, called by validate.py (section 6 of the M6 brief). Every STOP check names the error it catches.

Each check compares a serving table with the CORE (the cleaned tables) computed independently, so opposite errors
cannot cancel: a row count alone passes when 42 rows go missing and 42 are duplicated.
"""
import build_serving as S

TABLES_EXIST = "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN ('serving_wave_point_day', 'serving_ais_position')"
AIS_ROWS = ("SELECT (SELECT COUNT(*) FROM serving_ais_position), (SELECT COUNT(*) FROM ais_position_clean)")
WAVE_HOURS = ("SELECT (SELECT COALESCE(SUM(n_hours), 0) FROM serving_wave_point_day), (SELECT COUNT(*) FROM wave_reading_clean)")
WAVE_TRUSTED = ("SELECT (SELECT COALESCE(SUM(n_trusted), 0) FROM serving_wave_point_day), "
                "(SELECT COUNT(*) FROM wave_reading_clean WHERE wave_height IS NOT NULL AND wave_height_flag IN (?, ?, ?))")
TRUSTED_AIS = ("SELECT (SELECT COALESCE(SUM(is_trusted), 0) FROM serving_ais_position), "
               "(SELECT COUNT(*) FROM ais_position_clean WHERE sog IS NOT NULL AND latitude IS NOT NULL AND longitude IS NOT NULL "
               "AND sog_flag IN (?, ?) AND row_flag IN (?, ?))")
WAITING = ("SELECT (SELECT COALESCE(SUM(is_waiting), 0) FROM serving_ais_position), "
           "(SELECT COUNT(*) FROM ais_position_clean WHERE sog IS NOT NULL AND latitude IS NOT NULL AND longitude IS NOT NULL "
           "AND sog_flag IN (?, ?) AND row_flag IN (?, ?) AND sog < ?)")
TWICE = ("SELECT COUNT(*) FROM (SELECT vessel_key, observed_at FROM serving_ais_position GROUP BY vessel_key, observed_at HAVING COUNT(*) > 1)")
POINT_WITHOUT_DAYS = ("SELECT COUNT(*) FROM marine_point AS m WHERE EXISTS (SELECT 1 FROM wave_reading_clean AS c WHERE c.point_key = m.point_key) "
                      "AND NOT EXISTS (SELECT 1 FROM serving_wave_point_day AS s WHERE s.point_key = m.point_key)")
POSITION_WITHOUT_POINT = ("SELECT COUNT(*) FROM serving_ais_position AS s JOIN ais_position_clean AS c "
                          "ON c.vessel_key = s.vessel_key AND c.observed_at = s.observed_at "
                          "WHERE c.latitude IS NOT NULL AND c.longitude IS NOT NULL AND s.point_key IS NULL")
DAYS_WITHOUT_ROW = ("SELECT COUNT(*) FROM (SELECT DISTINCT point_key, local_date(observed_at) AS d FROM wave_reading_clean) AS c "
                    "WHERE NOT EXISTS (SELECT 1 FROM serving_wave_point_day AS s WHERE s.point_key = c.point_key AND s.local_date = c.d)")
MEAN_MISMATCH = ("SELECT COUNT(*) FROM (SELECT s.point_key, SUM(s.sum_wave_height) / SUM(s.n_trusted) AS from_parts FROM serving_wave_point_day AS s "
                 "GROUP BY s.point_key HAVING SUM(s.n_trusted) > 0) AS a JOIN (SELECT point_key, AVG(wave_height) AS from_core FROM wave_reading_clean "
                 "WHERE wave_height IS NOT NULL AND wave_height_flag IN (?, ?, ?) GROUP BY point_key) AS b USING (point_key) "
                 "WHERE ABS(a.from_parts - b.from_core) > 1e-9")
VALID_RULE = ("SELECT COUNT(*) FROM serving_wave_point_day WHERE is_valid_day <> (n_trusted >= ?)")
NOT_VALID_DAYS = "SELECT COUNT(*), SUM(is_valid_day = 0) FROM serving_wave_point_day"


def serving_checks(con, check):
    """check(level, name, ok, detail) is validate.py's reporter. Returns nothing; STOP results stop the pipeline."""
    con.create_function("local_date", 1, S.local_date, deterministic=True)
    n_tables = con.execute(TABLES_EXIST).fetchone()[0]
    check("STOP", "serving tables exist", n_tables == 2, "%d of 2 (did build_serving.py run?)" % n_tables)
    if n_tables != 2:
        return
    a, b = con.execute(AIS_ROWS).fetchone()
    check("STOP", "serving: ais rows = cleaned positions", a == b, "serving %d, core %d" % (a, b))
    a, b = con.execute(WAVE_HOURS).fetchone()
    check("STOP", "serving: wave hours = cleaned readings", a == b, "serving %d, core %d" % (a, b))
    a, b = con.execute(WAVE_TRUSTED, S.WAVE_FLAGS).fetchone()
    check("STOP", "serving: trusted hours = trusted readings", a == b, "serving %d, core %d" % (a, b))
    a, b = con.execute(TRUSTED_AIS, S.SOG_FLAGS + S.ROW_FLAGS).fetchone()
    check("STOP", "serving: trusted positions agree with core", a == b, "serving %d, core %d" % (a, b))
    n = con.execute(TWICE).fetchone()[0]
    check("STOP", "serving: each position exactly once", n == 0, "%d positions appear more than once" % n)
    n = con.execute(POINT_WITHOUT_DAYS).fetchone()[0] + con.execute(DAYS_WITHOUT_ROW).fetchone()[0]
    check("STOP", "serving: no reading without its day row", n == 0, "%d points or point-days without a row" % n)
    n = con.execute(POSITION_WITHOUT_POINT).fetchone()[0]
    check("STOP", "serving: no position without its point", n == 0, "%d positions with coordinates but no nearest point" % n)
    a, b = con.execute(WAITING, S.SOG_FLAGS + S.ROW_FLAGS + (S.WAIT_KN,)).fetchone()
    check("STOP", "serving: waiting count agrees with core", a == b, "serving %d, core %d" % (a, b))
    n = con.execute(MEAN_MISMATCH, S.WAVE_FLAGS).fetchone()[0]
    check("STOP", "serving: sum / count equals the core mean", n == 0, "%d points whose mean from the parts differs from the core" % n)
    n = con.execute(VALID_RULE, (S.MIN_HOURS,)).fetchone()[0]
    check("STOP", "serving: is_valid_day follows the rule", n == 0, "%d days where the column contradicts n_trusted >= %d" % (n, S.MIN_HOURS))
    total, bad = con.execute(NOT_VALID_DAYS).fetchone()
    check("INFO", "serving: coverage (days not valid)", (bad or 0) == 0, "%d of %d point-days have fewer than %d trusted hours" % (bad or 0, total, S.MIN_HOURS))
