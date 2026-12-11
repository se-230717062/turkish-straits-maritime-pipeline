#!/usr/bin/env python3
"""M6 serving layer: two tables that apply the rules of the M4 questions ONCE, built from the cleaned layer.

Run from the repository root:  python src/build_serving.py [--db PATH] [--run-time 2026-11-20T08:10Z]
It runs inside run_pipeline.py, after clean.py and before validate.py. Both tables are dropped and rebuilt in ONE
transaction on every run: if anything fails, the previous version stays. The build is a pure function of the cleaned
layer, so two runs on the same data give identical tables (--run-time is accepted for the runner, no clock is needed).

serving_wave_point_day   one row per marine point per local day (Europe/Istanbul)
serving_ais_position     one row per AIS position (vessel, observation time), trusted or not

Rules applied here, once (values come from the M4 report, docs/eda_report.md):
  quality filter   sog_flag in SOG_FLAGS, row_flag in ROW_FLAGS, wave_height_flag in WAVE_FLAGS
  clock            local = Europe/Istanbul, converted in Python with the zone's rules (not "+3 hours")
  coverage         a local day is valid with at least MIN_HOURS trusted hourly readings: a COLUMN, never a WHERE
  matching         nearest marine point, distance in degrees with longitude scaled by COS2; near = within RADIUS_DEG
  waiting          sog below WAIT_KN knots
"""
import argparse
import os
import sys
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from db import connect, drill, transaction

TZ = ZoneInfo("Europe/Istanbul")          # UTC+3 all year since 2016; the zone's own rules are used anyway
WAIT_KN = 0.5                             # "waiting" = sog below this many knots
RADIUS_DEG = 0.5                          # an AIS position is "near" a wave point within this many degrees
COS2 = 0.587                              # cos(40 deg)^2: a degree of longitude is shorter than one of latitude here
SOG_FLAGS = ("ok", "unusual_high")        # M4 main filter
ROW_FLAGS = ("ok", "nav_status_conflicts_with_sog")
WAVE_FLAGS = ("ok", "unusual_high", "stuck_value")
MIN_HOURS = 18                            # a local day needs at least this many of 24 trusted hourly readings

COUNT_SQL = {"serving_wave_point_day": "SELECT COUNT(*) FROM serving_wave_point_day",
             "serving_ais_position": "SELECT COUNT(*) FROM serving_ais_position"}

# Drill switch for docs/design.md section 5 (OFF unless SERVING_BREAK is set):
#   lost_rows | double_count | wrong_rule | missing_day | no_point | bad_sum | wrong_valid | duplicate_position
BREAK = os.environ.get("SERVING_BREAK", "")


def local_date(utc_text):
    """'2026-11-20T21:30Z' (seconds allowed) -> local calendar date '2026-11-21'."""
    if utc_text is None:
        return None
    t = datetime.strptime(utc_text[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    return t.astimezone(TZ).strftime("%Y-%m-%d")


def local_hour(utc_text):
    if utc_text is None:
        return None
    t = datetime.strptime(utc_text[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    return t.astimezone(TZ).hour


DDL = (
    "DROP TABLE IF EXISTS serving_wave_point_day",
    "DROP TABLE IF EXISTS serving_ais_position",
    """CREATE TABLE serving_wave_point_day (
    -- GRAIN: one row per marine point per local day (Europe/Istanbul).
    point_key       INTEGER NOT NULL REFERENCES marine_point (point_key),
    local_date      TEXT    NOT NULL,
    n_hours         INTEGER NOT NULL,   -- additive: hourly readings present, any flag
    n_trusted       INTEGER NOT NULL,   -- additive: readings with a value and a trusted wave_height_flag
    sum_wave_height REAL    NOT NULL,   -- additive: sum over the trusted readings (mean = sum / n_trusted, never stored)
    max_wave_height REAL,               -- non-additive: only valid at this grain or by MAX over days; NULL if none trusted
    is_valid_day    INTEGER NOT NULL,   -- coverage rule as a column: 1 when n_trusted >= MIN_HOURS
    PRIMARY KEY (point_key, local_date)
    ) STRICT, WITHOUT ROWID""",
    """CREATE TABLE serving_ais_position (
    -- GRAIN: one row per AIS position (vessel_key, observed_at): every cleaned position, trusted or not.
    vessel_key  INTEGER NOT NULL REFERENCES vessel (vessel_key),
    observed_at TEXT    NOT NULL,       -- UTC, as in the core
    local_date  TEXT    NOT NULL,       -- Europe/Istanbul calendar date of observed_at
    local_hour  INTEGER NOT NULL,       -- Europe/Istanbul hour of day, 0-23
    is_trusted  INTEGER NOT NULL,       -- 1 when sog and coordinates exist and sog_flag / row_flag are in the trusted sets
    sog         REAL,                   -- knots; NULL unless is_trusted
    is_waiting  INTEGER,                -- additive 0/1: sog < WAIT_KN; NULL unless is_trusted
    point_key   INTEGER REFERENCES marine_point (point_key),   -- nearest marine point; NULL without coordinates
    dist2       REAL,                   -- squared distance to it, degrees^2 (longitude scaled by COS2)
    is_near     INTEGER NOT NULL,       -- additive 0/1: is_trusted and dist2 <= RADIUS_DEG^2
    wave_height REAL,                   -- trusted wave height at that point in the position's UTC hour; NULL if none
    PRIMARY KEY (vessel_key, observed_at)
    ) STRICT, WITHOUT ROWID""",
)

WAVE_DAY_SQL = """
INSERT INTO serving_wave_point_day (point_key, local_date, n_hours, n_trusted, sum_wave_height, max_wave_height, is_valid_day)
SELECT point_key, local_date(observed_at), COUNT(*),
       SUM(wave_height IS NOT NULL AND wave_height_flag IN (:w1, :w2, :w3)),
       COALESCE(SUM(CASE WHEN wave_height IS NOT NULL AND wave_height_flag IN (:w1, :w2, :w3) THEN wave_height END), 0.0),
       MAX(CASE WHEN wave_height IS NOT NULL AND wave_height_flag IN (:w1, :w2, :w3) THEN wave_height END),
       SUM(wave_height IS NOT NULL AND wave_height_flag IN (:w1, :w2, :w3)) >= :min_hours
FROM wave_reading_clean
GROUP BY point_key, local_date(observed_at)
"""

AIS_SQL = """
INSERT INTO serving_ais_position (vessel_key, observed_at, local_date, local_hour, is_trusted, sog, is_waiting,
                                  point_key, dist2, is_near, wave_height)
WITH base AS (
    SELECT vessel_key, observed_at, latitude, longitude, sog,
           (sog IS NOT NULL AND latitude IS NOT NULL AND longitude IS NOT NULL
            AND sog_flag IN (:s1, :s2) AND row_flag IN (:r1, :r2)) AS is_trusted
    FROM ais_position_clean
), d AS (
    SELECT b.vessel_key, b.observed_at, m.point_key,
           (b.latitude - m.latitude) * (b.latitude - m.latitude)
         + :cos2 * (b.longitude - m.longitude) * (b.longitude - m.longitude) AS dist2
    FROM base AS b CROSS JOIN marine_point AS m
    WHERE b.latitude IS NOT NULL AND b.longitude IS NOT NULL
), nearest AS (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY vessel_key, observed_at ORDER BY dist2, point_key) AS rn FROM d
)
SELECT b.vessel_key, b.observed_at, local_date(b.observed_at), local_hour(b.observed_at), b.is_trusted,
       CASE WHEN b.is_trusted THEN b.sog END,
       CASE WHEN b.is_trusted THEN b.sog < :wait_kn END,
       n.point_key, n.dist2,
       b.is_trusted AND n.dist2 IS NOT NULL AND n.dist2 <= :radius2,
       CASE WHEN b.is_trusted THEN w.wave_height END
FROM base AS b
LEFT JOIN nearest AS n ON n.vessel_key = b.vessel_key AND n.observed_at = b.observed_at AND n.rn = 1
LEFT JOIN wave_reading_clean AS w ON w.point_key = n.point_key
     AND w.observed_at = strftime('%Y-%m-%dT%H:00Z', b.observed_at)
     AND w.wave_height IS NOT NULL AND w.wave_height_flag IN (:w1, :w2, :w3)
"""

SERVING_DUMP_SQL = {
    "serving_wave_point_day": "SELECT * FROM serving_wave_point_day ORDER BY point_key, local_date",
    "serving_ais_position": "SELECT * FROM serving_ais_position ORDER BY vessel_key, observed_at",
}


def serving_digest(con):
    """Content fingerprint of the serving tables (two builds of the same data must be identical)."""
    import hashlib
    out = {}
    for name, sql in SERVING_DUMP_SQL.items():
        h = hashlib.sha256()
        for row in con.execute(sql):
            h.update(repr(row).encode("utf-8"))
        out[name] = h.hexdigest()
    return out


def build(con):
    """Drop and recreate both tables inside one transaction. Returns the row counts."""
    con.create_function("local_date", 1, local_date, deterministic=True)
    con.create_function("local_hour", 1, local_hour, deterministic=True)
    wave = dict(w1=WAVE_FLAGS[0], w2=WAVE_FLAGS[1], w3=WAVE_FLAGS[2], min_hours=MIN_HOURS)
    ais = dict(s1=SOG_FLAGS[0], s2=SOG_FLAGS[1], r1=ROW_FLAGS[0], r2=ROW_FLAGS[1], cos2=COS2,
               wait_kn=WAIT_KN * (10 if BREAK == "wrong_rule" else 1), radius2=RADIUS_DEG ** 2,
               w1=WAVE_FLAGS[0], w2=WAVE_FLAGS[1], w3=WAVE_FLAGS[2])
    with transaction(con):
        for stmt in DDL:
            con.execute(stmt)
        con.execute(WAVE_DAY_SQL, wave)
        con.execute(AIS_SQL, ais)
        if BREAK:                        # failure drills only; nothing below runs in a normal build
            break_the_build(con)
    return {t: con.execute(sql).fetchone()[0] for t, sql in COUNT_SQL.items()}


def break_the_build(con):
    """Each mode reproduces one real mistake, so that validate.py can be shown to catch it (docs/design.md, section 5)."""
    if BREAK == "double_count":          # a join that fans out: every reading counted twice
        con.execute("UPDATE serving_wave_point_day SET n_hours = 2 * n_hours, n_trusted = 2 * n_trusted, "
                    "sum_wave_height = 2 * sum_wave_height")
    elif BREAK == "bad_sum":             # an additive part that disagrees with the core
        con.execute("UPDATE serving_wave_point_day SET sum_wave_height = sum_wave_height + 1.0 "
                    "WHERE point_key = (SELECT MIN(point_key) FROM serving_wave_point_day)")
    elif BREAK == "wrong_valid":         # the coverage column contradicts its own rule
        con.execute("UPDATE serving_wave_point_day SET is_valid_day = 1")
    elif BREAK == "missing_day":         # a calendar that ends too early
        con.execute("DELETE FROM serving_wave_point_day WHERE (point_key, local_date) IN "
                    "(SELECT point_key, MAX(local_date) FROM serving_wave_point_day GROUP BY point_key)")
    elif BREAK == "lost_rows":           # a join that loses records
        con.execute("DELETE FROM serving_ais_position WHERE (vessel_key, observed_at) IN "
                    "(SELECT vessel_key, observed_at FROM serving_ais_position ORDER BY observed_at DESC, vessel_key LIMIT 5)")
    elif BREAK == "no_point":            # positions that lost their dimension row
        con.execute("UPDATE serving_ais_position SET point_key = NULL, dist2 = NULL WHERE (vessel_key, observed_at) IN "
                    "(SELECT vessel_key, observed_at FROM serving_ais_position ORDER BY observed_at, vessel_key LIMIT 3)")
    elif BREAK == "duplicate_position":  # impossible by construction: the PRIMARY KEY refuses it and the build aborts
        con.execute("INSERT INTO serving_ais_position SELECT * FROM serving_ais_position LIMIT 1")


def run(db_path=None, out=print):
    con = connect(db_path)
    try:
        counts = build(con)
        n_valid, n_days = con.execute("SELECT SUM(is_valid_day), COUNT(*) FROM serving_wave_point_day").fetchone()
        n_trusted, n_wait, n_near = con.execute("SELECT SUM(is_trusted), SUM(is_waiting), SUM(is_near) FROM serving_ais_position").fetchone()
        out("serving_wave_point_day: %d rows (%d valid days, %d not valid)" % (counts["serving_wave_point_day"], n_valid or 0, (n_days or 0) - (n_valid or 0)))
        out("serving_ais_position: %d rows (%d trusted, %d waiting, %d near a wave point)" % (counts["serving_ais_position"], n_trusted or 0, n_wait or 0, n_near or 0))
        out("STATUS: COMPLETE (one transaction; previous version kept on failure)")
        return 0
    finally:
        con.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db")
    ap.add_argument("--run-time", help="the pipeline's clock (accepted; the build needs no clock: it is a function of the cleaned layer)")
    args = ap.parse_args()
    drill("build_serving")
    return run(args.db)


if __name__ == "__main__":
    sys.exit(main())
