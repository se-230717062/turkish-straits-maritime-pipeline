#!/usr/bin/env python3
"""measure.py - every number in docs/design.md, section 4, reproducible.   python src/measure.py [--bench]

Read-only on the real database (it is opened with mode=ro). --bench builds a SCRATCH copy of serving_ais_position
multiplied by 100 in a temporary file, measures a question there with and without one candidate index, and deletes it.
Paste the output into docs/design.md. Times differ between machines; plans, row counts and sizes must not.
"""
import argparse
import os
import sqlite3
import statistics
import sys
import tempfile
import time
from pathlib import Path

from db import DEFAULT_DB

DB = Path(os.environ.get("MEASURE_DB", DEFAULT_DB))

QUERIES = {   # the questions of docs/design.md, section 1, against the serving layer
    "Q1 share of positions waiting, by collection window (UTC date and hour)":
        "SELECT substr(observed_at, 1, 13) AS window, COUNT(*) AS n, SUM(is_waiting) AS waiting FROM serving_ais_position "
        "WHERE is_near = 1 AND wave_height IS NOT NULL GROUP BY window ORDER BY window",
    "Q2 mean wave height per point over valid local days":
        "SELECT point_key, SUM(sum_wave_height) / SUM(n_trusted) AS mean_m, COUNT(*) AS days FROM serving_wave_point_day "
        "WHERE is_valid_day = 1 GROUP BY point_key ORDER BY point_key",
    "Q3 speed against the wave height of the nearest point":
        "SELECT ROUND(wave_height, 1) AS wave_m, COUNT(*) AS n, ROUND(AVG(sog), 2) AS mean_sog FROM serving_ais_position "
        "WHERE is_near = 1 AND wave_height IS NOT NULL GROUP BY ROUND(wave_height, 1) ORDER BY 1",
    "Q4 how many local days are valid, per point":
        "SELECT point_key, SUM(is_valid_day) AS valid_days, COUNT(*) AS days FROM serving_wave_point_day GROUP BY point_key ORDER BY point_key",
}
BENCH_COPIES = 100
BENCH_INDEX = "CREATE INDEX ix_bench_near ON serving_ais_position (is_near, observed_at)"


def plan(con, sql):
    return " | ".join(row[3] for row in con.execute("EXPLAIN QUERY PLAN " + sql))


def timed(con, sql, n=5):
    """Median of n runs, in milliseconds, after one warm-up run."""
    con.execute(sql).fetchall()
    runs = []
    for _ in range(n):
        t = time.perf_counter()
        con.execute(sql).fetchall()
        runs.append(time.perf_counter() - t)
    return statistics.median(runs) * 1000


def size_and_growth(con):
    print("\n-- size and growth")
    tables = [name for (name,) in con.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    counts = {}
    for name in tables:
        counts[name] = con.execute('SELECT COUNT(*) FROM "' + name + '"').fetchone()[0]    # identifier from sqlite_master, not a value
        print("  %-28s %12s rows" % (name, format(counts[name], ",")))
    for name, tbl in con.execute("SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL ORDER BY name"):
        print("  index %s on %s" % (name, tbl))
    if not any(r[0] for r in con.execute("SELECT 1 FROM sqlite_master WHERE type = 'index' AND sql IS NOT NULL")):
        print("  (no index beyond the primary keys)")
    span = con.execute("SELECT julianday(MAX(observed_at)) - julianday(MIN(observed_at)) FROM serving_ais_position").fetchone()[0]
    if span and span > 0:
        for name in ("serving_ais_position", "wave_reading", "ais_position"):
            if name in counts:
                per_day = counts[name] / span
                days = 99 * counts[name] / per_day if per_day else float("inf")
                print("  %-22s %10.0f rows per day over %.1f days; 100x its size in about %.0f days (%.1f years)"
                      % (name, per_day, span, days, days / 365))
    print("  (the lines above average over the whole span since the first record, early sparse days included)")
    last = con.execute("SELECT MAX(observed_at) FROM serving_ais_position").fetchone()[0]
    if last and "serving_ais_position" in counts:
        recent = con.execute("SELECT COUNT(*) FROM serving_ais_position WHERE julianday(observed_at) > julianday(?) - 7", (last,)).fetchone()[0] / 7
        if recent:
            days = 99 * counts["serving_ais_position"] / recent
            print("  serving_ais_position, last 7 days: %.0f rows per day; 100x its size in about %.0f days (%.1f years)" % (recent, days, days / 365))


def bench(con):
    print("\n-- 100x scratch benchmark (a temporary database, deleted afterwards)")
    rows = con.execute("SELECT COUNT(*) FROM serving_ais_position").fetchone()[0]
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "bench.db"
        b = sqlite3.connect(path)
        ddl = con.execute("SELECT sql FROM sqlite_master WHERE name = 'serving_ais_position'").fetchone()[0]
        b.execute(ddl.replace(" REFERENCES vessel (vessel_key)", "").replace(" REFERENCES marine_point (point_key)", ""))
        src = con.execute("SELECT * FROM serving_ais_position").fetchall()
        for k in range(BENCH_COPIES):
            b.executemany("INSERT INTO serving_ais_position VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                          [(r[0] + k * 1_000_000,) + tuple(r[1:]) for r in src])
        b.commit()
        sql = QUERIES["Q1 share of positions waiting, by collection window (UTC date and hour)"]
        n = b.execute("SELECT COUNT(*) FROM serving_ais_position").fetchone()[0]
        print("  %s rows (%d x %s), file %.1f MB" % (format(n, ","), BENCH_COPIES, format(rows, ","), path.stat().st_size / 1e6))
        print("  Q1 without index: plan: %s | time %.1f ms" % (plan(b, sql), timed(b, sql)))
        t = time.perf_counter(); b.execute(BENCH_INDEX); b.commit(); build_s = time.perf_counter() - t
        size_with = path.stat().st_size / 1e6
        print("  Q1 with (is_near, observed_at): plan: %s | time %.1f ms | index build %.2f s | file %.1f MB" % (plan(b, sql), timed(b, sql), build_s, size_with))
        b.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--bench", action="store_true", help="also run the 100x scratch benchmark")
    args = ap.parse_args()
    if not DB.exists():
        print("measure: %s not found" % DB, file=sys.stderr)
        return 1
    con = sqlite3.connect("file:%s?mode=ro" % DB.as_posix(), uri=True)
    print("SQLite %s | %s: %.1f MB" % (sqlite3.sqlite_version, DB, DB.stat().st_size / 1e6))
    size_and_growth(con)
    print("\n-- questions: plan and time (median of 5 after a warm-up)")
    for name, sql in QUERIES.items():
        print("\n%s\n  plan: %s\n  time: %.2f ms" % (name, plan(con, sql), timed(con, sql)))
    if args.bench:
        bench(con)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
