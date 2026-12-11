#!/usr/bin/env python3
"""M6 evidence of change, read from the landed raw snapshots (docs/design.md, section 3). Read-only.   python src/history_evidence.py

Question: has any descriptive attribute of any entity changed between snapshots?
  vessels:       MMSI -> ShipName in every AISStream position frame (names compared after trimming the padding)
  marine points: the grid cells Open-Meteo returned in every marine file
"""
import json
import os
import sys
from collections import defaultdict
from pathlib import Path

from db import ROOT

RAW = ROOT / os.environ.get("RAW_DATA_DIR", "data/raw")


def vessels():
    names = defaultdict(dict)                      # mmsi -> {name: first file that carried it}
    files = sorted((RAW / "ais").glob("*.jsonl"))
    for f in files:
        for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                meta = json.loads(line).get("MetaData") or {}
            except ValueError:
                continue
            if meta.get("MMSI") is None:
                continue
            name = (meta.get("ShipName") or "").strip()
            if name:
                names[meta["MMSI"]].setdefault(name, f.name)
    return len(files), names


def points():
    cells = defaultdict(set)                       # frozenset of (lat, lon) -> files
    files = sorted((RAW / "marine").glob("*.json"))
    for f in files:
        body = json.loads(f.read_text(encoding="utf-8"))
        locs = body if isinstance(body, list) else [body]
        cells[frozenset((round(x["latitude"], 4), round(x["longitude"], 4)) for x in locs)].add(f.name)
    return len(files), cells


def main():
    if not RAW.is_dir():
        print("history_evidence: %s not found" % RAW, file=sys.stderr)
        return 1
    n_files, names = vessels()
    changed = {m: n for m, n in names.items() if len(n) > 1}
    print("AIS: %d files, %d vessels with a name, %d vessels whose name changed between snapshots" % (n_files, len(names), len(changed)))
    for mmsi, n in sorted(changed.items())[:10]:
        print("  MMSI %s: %s" % (mmsi, " -> ".join("%r (first seen in %s)" % (k, v) for k, v in n.items())))
    n_files, cells = points()
    print("MARINE: %d files, %d distinct sets of grid cells returned%s" % (
        n_files, len(cells), "" if len(cells) <= 1 else " (the grid CHANGED between snapshots)"))
    if cells:
        print("  %d points, every file returned the same cells" % len(next(iter(cells))) if len(cells) == 1 else "  see the sets in the files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
