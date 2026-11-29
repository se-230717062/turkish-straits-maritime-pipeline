#!/usr/bin/env python3
"""Checks for the AIS reconnect logic of src/ingest.py, with a simulated connection (no network, no real clock).

Run from the repository root:  python src/checks_ais.py
The real stream is tested by hand:  AIS_COLLECT_SECONDS=60 python src/ingest.py
"""
import io
import json
import sys
import tempfile
from pathlib import Path
from unittest import mock

import websocket

import ingest

RESULTS = []


def report(name, ok, detail=""):
    RESULTS.append(ok)
    print("%-50s %s%s" % (name + ":", "PASS" if ok else "FAIL", ("  " + str(detail)) if detail else ""))


class Clock:
    """A fake clock: sleeping and timing out move time forward, nothing really waits."""
    def __init__(self):
        self.t = 0.0
        self.sleeps = []

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class FakeWS:
    """A connection that plays a script: bytes = a message, 'timeout' = a read timeout, 'close' = the server hangs up."""
    def __init__(self, clock, script):
        self.clock, self.script = clock, list(script)

    def send(self, _):
        pass

    def settimeout(self, _):
        pass

    def close(self):
        pass

    def recv(self):
        item = self.script.pop(0) if self.script else "timeout"
        if item == "timeout":
            self.clock.t += 15
            raise websocket.WebSocketTimeoutException("read timed out")
        if item == "close":
            raise websocket.WebSocketConnectionClosedException("Connection to remote host was lost.")
        return item


def msg(i):
    return json.dumps({"MessageType": "PositionReport", "n": i}).encode()


def make_connect(clock, plan):
    """plan: one entry per connection attempt: 'fail' (connect times out) or a list of recv items. After the plan: 'fail'."""
    attempts = []

    def connect(url, timeout=15):
        attempts.append(1)
        step = plan.pop(0) if plan else "fail"
        if step == "fail":
            clock.t += timeout
            raise websocket.WebSocketTimeoutException("Connection timed out")
        return FakeWS(clock, step)
    connect.attempts = attempts
    return connect


def collect(plan, window=600):
    clock = Clock()
    connect = make_connect(clock, plan)
    buf = io.BytesIO()
    stats = ingest.collect_ais(buf, "{}", window, connect=connect, sleep=clock.sleep, clock=clock.now)
    return stats, buf.getvalue().splitlines(), clock, connect


def main() -> int:
    # 1. the reported bug: connections keep timing out. The old code gave up after 5 attempts (about 2 minutes);
    #    now it keeps trying until the 600-second window is over and reports 0 messages.
    stats, lines, clock, connect = collect([])
    report("no connection at all: tries until the window ends", stats["count"] == 0 and clock.t >= 600 and len(connect.attempts) > 5,
           "%d attempts, ended at %.0f s" % (len(connect.attempts), clock.t))
    report("back-off is capped at 30 s", max(clock.sleeps) <= ingest.RECONNECT_MAX_DELAY and clock.sleeps[:4] == [2, 4, 8, 16], clock.sleeps[:7])

    # 2. some messages, then the stream breaks for good: keep what we have
    stats, lines, clock, connect = collect([[msg(1), msg(2), msg(3), "close"]])
    report("3 messages, then nothing works: 3 kept", stats["count"] == 3 and len(lines) == 3 and stats["reconnects"] > 5 and clock.t >= 600)

    # 3. a connection that delivers messages resets the back-off: 10 drops in a row never end the run
    plan = [[msg(i), msg(i + 100), "close"] for i in range(10)]
    stats, lines, clock, connect = collect(plan)
    report("ten drops, each after messages: all 20 kept", stats["count"] == 20 and clock.sleeps[:10] == [2] * 10, clock.sleeps[:10])

    # 4. a quiet stream (timeouts only) waits for the window to end without reconnecting
    stats, lines, clock, connect = collect([["timeout"] * 100])
    report("quiet stream: waits, no reconnect, 0 messages", stats["count"] == 0 and stats["reconnects"] == 0 and len(connect.attempts) == 1)

    # 5. an error frame about the key stops at once; any other error frame is a reconnect
    try:
        collect([[json.dumps({"error": "Api Key Is Not Valid"}).encode()]])
        auth_ok = False
    except ingest.AuthError:
        auth_ok = True
    report("error frame about the key: AuthError at once", auth_ok)
    stats, lines, clock, connect = collect([[json.dumps({"error": "too many requests"}).encode(), msg(1)], [msg(2)]])
    report("other error frame: reconnect, run goes on", stats["count"] >= 1 and stats["reconnects"] >= 1)

    # 6. the whole ingest_ais: 0 messages = failure, some messages = success, the file stays
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        from datetime import datetime, timedelta, timezone
        base = datetime(2026, 11, 28, 12, 7, tzinfo=timezone.utc)
        counter = [0]

        def run_ingest(plan, key="k"):
            counter[0] += 1
            rt = base + timedelta(hours=counter[0])      # every run has its own run time, so its own file name
            clock = Clock()
            connect = make_connect(clock, plan)
            with mock.patch.object(ingest, "RAW_DIR", tmp / "raw"), mock.patch.object(ingest, "ROOT", tmp), \
                    mock.patch.object(ingest, "AIS_COLLECT_SECONDS", 600), \
                    mock.patch.dict(ingest.os.environ, {"AISSTREAM_API_KEY": key}), \
                    mock.patch.object(ingest.websocket, "create_connection", connect), \
                    mock.patch.object(ingest.time, "sleep", clock.sleep), mock.patch.object(ingest.time, "monotonic", clock.now):
                return ingest.ingest_ais(rt)
        try:
            run_ingest([])
            zero_fails = False
        except ingest.IngestError as exc:
            zero_fails = "0 messages" in str(exc)
        files = list((tmp / "raw" / "ais").glob("*.jsonl"))
        report("0 messages: IngestError, empty file removed", zero_fails and not files, "files left: %d" % len(files))
        result = run_ingest([[msg(1), msg(2), "close"]])
        files = list((tmp / "raw" / "ais").glob("*.jsonl"))
        report("some messages: success, file kept", result["records"] == 2 and len(files) == 1 and len(files[0].read_bytes().splitlines()) == 2,
               "records %d, reconnects %d" % (result["records"], result["reconnects"]))
        try:
            run_ingest([[json.dumps({"error": "Invalid API key"}).encode()]])
            bad_key = False
        except ingest.AuthError:
            bad_key = True
        report("wrong key: AuthError, nothing left behind", bad_key and len(list((tmp / "raw" / "ais").glob("*.jsonl"))) == 1)

    ok = all(RESULTS)
    print("\nALL AIS CHECKS PASSED" if ok else "\nSOME AIS CHECKS FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
