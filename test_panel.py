# /// script
# requires-python = ">=3.10"
# dependencies = ["pyserial"]
# ///
"""Hardware-free checks for the local panel. Run with uv run test_panel.py."""

import csv
import http.client
import io
import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager, redirect_stderr
from datetime import datetime
from pathlib import Path
from unittest import mock

import panel


class PanelTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.db"
        self.store = panel.Store(self.path, demo=True)
        self.addCleanup(self.store.close)
        self.minute = panel.now_ms() // 60_000 * 60_000

    def test_separate_defaults(self):
        self.assertEqual(panel.default_db(True).name, "hirange-demo.db")
        self.assertEqual(panel.default_db(False).name, "hirange.db")
        with self.assertRaises(ValueError):
            panel.Store(self.path, demo=False)

    def test_meter_selection_and_identification(self):
        board = bytes(6) + (290).to_bytes(2, "little")
        version = bytes(8) + b"\x01\x01"
        with (mock.patch.object(panel.serial, "Serial") as serial,
              mock.patch.object(panel.list_ports, "comports") as ports,
              mock.patch.object(panel, "ask") as ask,
              mock.patch.object(panel.time, "sleep")):
            ports.return_value = [mock.Mock(device="other1", vid=0x0E6A, pid=0),
                                  mock.Mock(device="other2", vid=0, pid=0x0122)]
            with self.assertRaisesRegex(panel.MeterError, "searching"), panel.meter(None):
                pass
            serial.assert_not_called()
            ports.return_value.append(mock.Mock(device="meter", vid=0x0E6A, pid=0x0122))
            for override in (None, "manual"):
                ask.side_effect = [board, version]
                with panel.meter(override):
                    self.assertEqual(serial.call_args.args[0], override or "meter")
                    self.assertTrue(serial.call_args.kwargs["exclusive"])
            for b, v, state in [(None, version, "no_reply"), (board, None, "no_reply"),
                                (bytes(8), version, "wrong_device"), (board, bytes(10), "wrong_firmware")]:
                ask.side_effect = [b, v]
                with self.assertRaisesRegex(panel.MeterError, state), panel.meter("manual"):
                    pass

    def test_reconnect_after_exception_and_ten_misses(self):
        stop = threading.Event()
        calls, closed = [], []

        @contextmanager
        def source():
            calls.append(0)
            connection = len(calls)

            def sample():
                calls[-1] += 1
                if calls[-1] == 1:
                    return [connection] * 6
                if connection == 1:
                    raise OSError("disconnected")
                if connection >= 3:
                    stop.set()
                return None

            try:
                yield sample
            finally:
                closed.append(connection)

        timeout = threading.Timer(3, stop.set)
        timeout.start()
        try:
            with redirect_stderr(io.StringIO()) as errors:
                panel.record(self.store, stop, source=source, period=0.005, retry=0.04)
            self.assertIn("disconnected", errors.getvalue())
        finally:
            timeout.cancel()
            timeout.join()
        self.assertEqual(calls, [2, 11, 2])
        self.assertEqual(closed, [1, 2, 3])
        rows = self.store.live(0)["samples"]
        self.assertEqual([r[1:] for r in rows], [[n] * 6 for n in (1, 2, 3)])
        for a, b in zip(rows, rows[1:]):
            self.assertGreaterEqual(b[0] - a[0], 30)

    def test_storage_lock_and_recovery(self):
        stop = threading.Event()
        states = []
        with closing(sqlite3.connect(self.path)) as other:
            other.execute("BEGIN IMMEDIATE")
            self.store.db.execute("PRAGMA busy_timeout=1")

            @contextmanager
            def source():
                def sample():
                    states.append(self.store.live(0)["status"]["state"])
                    if len(states) == 2:
                        other.rollback()
                        stop.set()
                    return [len(states)] * 6
                yield sample

            panel.record(self.store, stop, source, period=0.005, retry=0.005)
            self.assertEqual(states, ["searching", "storage_error"])
            self.assertEqual(self.store.live(0)["status"]["state"], "live")
            self.assertEqual(other.execute("SELECT * FROM samples").fetchall()[0][1:], (2,) * 6)

    def test_failed_maintenance_commit(self):
        self.store.add(self.minute, [1] * 6)
        with mock.patch.object(self.store, "commit", side_effect=sqlite3.OperationalError("full")):
            self.assertFalse(self.store.maintain())
        data = self.store.live(0)
        self.assertEqual(data["status"]["state"], "storage_error")
        self.assertIsNone(data["status"]["last_ts"])
        self.assertEqual(data["samples"], [])
        self.store.add(self.minute + 400, [2] * 6)
        self.assertTrue(self.store.maintain())
        self.assertEqual(self.store.live(0)["status"]["state"], "live")
        self.assertEqual(self.store.db.execute("SELECT sum(n) FROM minutes").fetchone()[0], 6)

    def test_buckets_omit_gaps(self):
        start = self.minute - 300_000
        for dt, value in [(1, 2), (100, 8), (120_000, 10)]:
            self.store.add(start + dt, [value] * 6)
        self.store.commit()
        history = self.store.history(start, self.minute)
        first, last = history["buckets"]
        self.assertGreater(last["ts"] - first["ts"], history["bucket_ms"])
        self.assertEqual(first["lo"], [2] * 6)
        self.assertEqual(first["avg"], [5] * 6)
        self.assertEqual(first["hi"], [8] * 6)
        self.assertEqual(last["avg"], [10] * 6)

    def test_clock_rollback_and_weighted_minutes(self):
        start = self.minute // 180_000 * 180_000 - 86_400_000
        t = start + 180_000
        for dt, value in [(0, 3), (60_000, 9), (200, 3), (200, 42)]:
            self.store.add(t + dt, [value] * 6)
        self.assertEqual(len(self.store.live(t)["samples"]), 2)
        self.store.prune(self.minute + panel.WEEK)
        self.store.commit()
        bucket, = self.store.history(start, start + 86_400_000)["buckets"]
        self.assertEqual(bucket["n"], 3)
        self.assertEqual(bucket["avg"], [5] * 6)

    def test_long_range_excludes_samples_outside_edges(self):
        end = self.minute - 30_000
        start = end - 86_400_000
        for ts in (start - 1, end + 1):
            self.store.add(ts, [7] * 6)
        self.assertEqual(self.store.history(start, end)["buckets"], [])
        for ts in (start, end):
            self.store.add(ts, [4] * 6)
        buckets = self.store.history(start, end)["buckets"]
        self.assertEqual([b["n"] for b in buckets], [1, 1])
        self.assertEqual([b["avg"][0] for b in buckets], [4, 4])

    def test_minutes_and_event_survive_pruning(self):
        start = self.minute - 8 * 86_400_000
        t = start + 30_000
        # Exactly eight samples per window, including both endpoints.
        for seconds in (5, 7, 9, 11, 13, 15, 17, 20):
            self.store.add(t - seconds * 1000, [1] * 6)
            self.store.add(t + seconds * 1000, [9] * 6)
        self.store.create_event("Test", t)
        self.store.finalize(panel.now_ms())
        self.store.prune(panel.now_ms())
        self.store.commit()
        with closing(panel.Store(self.path, demo=True)) as reopened:
            self.assertEqual(reopened.live(0)["samples"], [])
            bucket, = reopened.history(start, self.minute)["buckets"]
            self.assertEqual(bucket["n"], 16)
            self.assertEqual(bucket["avg"], [5] * 6)
            event, = reopened.events()
            self.assertFalse(event["pending"])
            self.assertEqual(event["channels"][0], {"before": 1, "after": 9, "changed": True})

    def test_change_uses_percentiles(self):
        t = self.minute - 30_000
        for i in range(11):
            self.store.add(t - 15_000 + i * 1000, [10 if i < 10 else 80, i, 5, 0, 0, 0])
            self.store.add(t + 5000 + i * 1000, [60 if i else 0, i + 8, 5, 0, 0, 0])
        channels = self.store.create_event("Test", t)["channels"]
        # Isolated outliers overlap, but the central ranges are disjoint.
        self.assertEqual(channels[0], {"before": 10, "after": 60, "changed": True})
        # A large median shift still fails when the percentile ranges touch.
        self.assertEqual(channels[1], {"before": 5, "after": 13, "changed": False})
        self.assertFalse(channels[2]["changed"])

    def test_change_thresholds(self):
        before = [[10, 10, 100, 110, 0, 0.02]] * 8
        after = [[15, 14, 109, 100, 0.019, 0]] * 8
        self.assertEqual([c["changed"] for c in panel.compare(before, after)],
                         [True, False, False, True, False, True])
        radio = panel.compare([[1] * 6] * 8, [[0, 0, 0, 0, 1.99, 2]] * 8)
        self.assertEqual([c["changed"] for c in radio[4:]], [False, True])

    def test_slow_drift_and_mistimed_clicks(self):
        t = self.minute - 30_000
        for dt in range(-24_000, 24_001, 400):
            self.store.add(t + dt, [10 + dt / 10_000, 1 if dt < 0 else 21, 0, 0, 0, 0])
        for offset in (-4000, 0, 4000):
            channels = self.store.create_event("Test", t + offset)["channels"]
            self.assertFalse(channels[0]["changed"])
            self.assertEqual(channels[1], {"before": 1, "after": 21, "changed": True})

    def test_pending_and_short_windows(self):
        t = panel.now_ms()
        for dt in (4999, *range(5000, 12_000, 1000), 20_001):
            self.store.add(t - dt, [1] * 6)
        event = self.store.create_event("Test", t)
        self.assertTrue(event["pending"])
        self.assertIsNone(event["channels"][0]["after"])
        for i in range(8):
            self.store.add(t + 5000 + i * 1000, [9] * 6)
        self.store.finalize(t + 19_999)
        self.assertTrue(self.store.events()[0]["pending"])
        self.store.finalize(t + 20_000)
        event, = self.store.events()
        self.assertFalse(event["pending"])
        self.assertEqual(event["channels"][0], {"before": None, "after": 9, "changed": False})

    def start_server(self):
        server = panel.Server(("127.0.0.1", 0), self.store)
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        return server.server_port

    def test_excel_export(self):
        port = self.start_server()
        start = self.minute - panel.WEEK
        self.store.add(start + 123, [1, 2, 3, 4, 0.125, 1])
        self.store.add(start + 923, [4, 3, 2, 1, 0.375, 17.056])

        def export(span):
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                conn.request("GET", f"/api/export.csv?from={start}&to={start + span}")
                response = conn.getresponse()
                data = response.read()
                self.assertEqual(response.status, 200)
                self.assertEqual(int(response.getheader("Content-Length")), len(data))
                self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
                return list(csv.reader(io.StringIO(data.decode("utf-8-sig")), delimiter=";"))

        headers, first, last = export(2 * panel.DAY)
        self.assertEqual(len(headers), 7)
        self.assertEqual(headers[1], "Pole elektryczne, niskie cz. (V/m)")
        stamp = datetime.fromtimestamp(start / 1000).strftime("%Y-%m-%d %H:%M:%S")
        self.assertEqual(first[0], stamp + ",123")
        self.assertEqual(last[-1], "17,056")
        self.store.prune(self.minute + panel.MINUTE)
        headers, row = export(panel.WEEK)
        self.assertEqual(len(headers), 13)
        self.assertIn("średnia", headers[1])
        self.assertIn("Radio, szczytowe, maksimum", headers[-1])
        self.assertEqual(row[:3], [stamp + ",000", "2,5", "4,0"])
        self.assertEqual(row[-2:], ["9,028", "17,056"])

    def test_http(self):
        port = self.start_server()
        headers = {"X-Panel": "1", "Content-Type": "application/json"}
        path = "/api/events"

        def request(method="GET", url=path, body=None, headers=None):
            with closing(http.client.HTTPConnection("127.0.0.1", port, timeout=2)) as conn:
                if isinstance(body, dict):
                    body = json.dumps(body)
                conn.request(method, url, body, headers or {})
                response = conn.getresponse()
                return response.status, json.loads(response.read() or b"null")

        for host in (f"example.org:{port}", "127.0.0.1:1"):
            self.assertIn(request(headers={"Host": host})[0], (400, 403))
        self.assertEqual(request(headers={"Host": f"localhost:{port}"})[0], 200)
        label = "<b>Ładowarka</b>"
        self.assertIn(request("POST", path, {"label": label})[0], (400, 403))
        for body in (b"{", b" " * 4096 + b'{"label":"x"}', {}, {"label": " "}, {"label": "x" * 81},
                     {"label": "x", "ts": "bad"}):
            status, data = request("POST", path, body, headers)
            self.assertEqual(status, 400)
            self.assertIn("error", data)
        for url in ("/api/live?since=x", "/api/history?from=2&to=1"):
            status, data = request("GET", url)
            self.assertEqual(status, 400)
            self.assertIn("error", data)
        status, event = request("POST", path, {"label": f" {label} "}, headers)
        self.assertIn(status, (200, 201))
        url = f"{path}/{event['id']}"
        self.assertIn(request("DELETE", url)[0], (400, 403))
        self.assertEqual(request()[1][0]["label"], label)
        self.assertIn(request("DELETE", url, headers=headers)[0], (200, 204))
        self.assertEqual(request()[1], [])


if __name__ == "__main__":
    unittest.main()
