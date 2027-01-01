#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyserial"]
# ///
"""Local HiRange recorder. Run with uv run panel.py [--demo]."""

import argparse
import csv
import json
import math
import os
import random
import shutil
import signal
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from contextlib import closing, contextmanager, suppress
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

import serial
from serial.tools import list_ports

from hirange_live import NAMES, ask, read

MINUTE = 60_000
DAY = 24 * 60 * MINUTE
WEEK = 7 * DAY
EVENT_MS = 20_000
COLUMNS = [f'"{name}"' for name in NAMES]
CSV_CHANNELS = [
    ("Pole elektryczne, niskie cz.", "V/m"), ("Pole elektryczne, wysokie cz.", "V/m"),
    ("Pole magnetyczne, niskie cz.", "nT"), ("Pole magnetyczne, wysokie cz.", "nT"),
    ("Radio, średnie", "mW/m²"), ("Radio, szczytowe", "mW/m²"),
]
MESSAGES = {
    "searching": "Podłącz miernik kablem USB do transmisji danych.",
    "busy": "Port jest zajęty. Zamknij inne programy korzystające z miernika.",
    "no_reply": "Miernik nie odpowiada. Włącz go albo odłącz i podłącz kabel.",
    "storage_error": "Nie można zapisać pomiarów. Sprawdź wolne miejsce na dysku.",
    "wrong_device": "Nie rozpoznano miernika. Podłącz Milerd HiRange.",
    "wrong_firmware": "Podłącz HiRange z oprogramowaniem 1.1.0.",
    "live": "Pomiar na żywo",
}


def now_ms():
    return time.time_ns() // 1_000_000


def default_db(demo):
    return Path(__file__).with_name("hirange-demo.db" if demo else "hirange.db")


def compare(before, after):
    def percentiles(rows, i):
        if len(rows) >= 8:
            q = statistics.quantiles((row[i] for row in rows), n=10, method="inclusive")
            return q[0], q[4], q[8]

    channels = []
    for i in range(len(NAMES)):
        a, b = percentiles(before, i), percentiles(after, i)
        changed = False
        if a and b and (a[2] < b[0] or b[2] < a[0]):
            low, high = sorted((a[1], b[1]))
            changed = high - low >= max(5, 0.10 * low) if i < 4 else high >= 2 * max(low, 0.01)
        channels.append(dict(before=a[1] if a else None, after=b[1] if b else None, changed=changed))
    return channels


class Store:
    """One locked writer for immediate live reads, independent WAL readers for reports."""

    def __init__(self, path, demo=False):
        self.path = path
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, timeout=0.25, check_same_thread=False)
        # Keep a custom --db from mixing simulated and measured samples.
        mode = int.from_bytes(b"HIDM" if demo else b"HIRM", "big")
        existing = self.db.execute("PRAGMA application_id").fetchone()[0]
        if existing not in (0, mode):
            self.db.close()
            raise ValueError("Ta baza jest przeznaczona do innego trybu. Wybierz inny plik przez --db.")
        if not existing:
            self.db.execute(f"PRAGMA application_id={mode}")
        self.db.executescript(f"""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS samples(ts INTEGER PRIMARY KEY,
                {', '.join(c + ' REAL NOT NULL' for c in COLUMNS)});
            CREATE TABLE IF NOT EXISTS minutes(
                ts INTEGER, channel INTEGER, lo REAL, avg REAL, hi REAL, n INTEGER,
                PRIMARY KEY(ts, channel)) WITHOUT ROWID;
            CREATE TABLE IF NOT EXISTS events(
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts INTEGER, label TEXT, result TEXT);
            CREATE INDEX IF NOT EXISTS pending ON events(ts) WHERE result IS NULL;
        """)
        self.committed_ts = self.db.execute("SELECT max(ts) FROM samples").fetchone()[0]
        self.status = dict(demo=demo, last_ts=self.committed_ts)
        self.set_state("searching")

    def set_state(self, state):
        with self.lock:
            self.status.update(state=state, message=MESSAGES[state])

    @contextmanager
    def writing(self, *, background=False):
        # Roll back before releasing the lock so no other thread can commit half a sample.
        with self.lock:
            try:
                yield
            except sqlite3.Error:
                with suppress(sqlite3.Error):
                    self.db.rollback()
                self.status["last_ts"] = self.committed_ts
                self.set_state("storage_error")
                if not background:
                    raise

    def add(self, ts, values):
        minute = ts - ts % MINUTE
        with self.lock:
            # A wall-clock correction can revisit a millisecond. Count it only once.
            if not self.db.execute("INSERT OR IGNORE INTO samples VALUES(?,?,?,?,?,?,?)",
                                   (ts, *values)).rowcount:
                return
            self.db.executemany("""
                INSERT INTO minutes VALUES(?,?,?,?,?,1)
                ON CONFLICT(ts, channel) DO UPDATE SET
                    lo=min(lo,excluded.lo), hi=max(hi,excluded.hi),
                    avg=(avg*n+excluded.avg)/(n+1), n=n+1
            """, ((minute, i, v, v, v) for i, v in enumerate(values)))
            self.status["last_ts"] = ts
            if self.status["state"] == "storage_error":
                self.commit()  # Confirm a durable write before reporting recovery.
            self.set_state("live")

    def commit(self):
        with self.writing():
            self.db.commit()
            self.committed_ts = self.status["last_ts"]

    def maintain(self, prune=False):
        with self.writing(background=True):
            if prune:
                self.prune(now_ms())
            else:
                self.finalize(now_ms())
            self.commit()
            return True
        return False

    def close(self):
        with self.lock:
            with suppress(sqlite3.Error):
                self.commit()
            self.db.close()

    def live(self, since):
        with self.lock:
            rows = self.db.execute(
                "SELECT * FROM samples WHERE ts>? ORDER BY ts LIMIT 1000", (since,)
            ).fetchall()
            return dict(status=self.status.copy(), samples=list(map(list, rows)))

    def history(self, start, end):
        unit = MINUTE if end - start >= 600 * MINUTE else 1
        width = max(1, math.ceil((end - start) / (600 * unit))) * unit
        return dict(bucket_ms=width, buckets=list(self.buckets(start, end, width)))

    def buckets(self, start, end, width):
        self.commit()
        with closing(sqlite3.connect(self.path)) as db:
            def raw(a, b):
                stats = ", ".join(f"min({c}), avg({c}), max({c})" for c in COLUMNS)
                for row in db.execute(f"""
                    SELECT ts/?*? AS bucket, count(*), {stats}
                    FROM samples WHERE ts BETWEEN ? AND ? GROUP BY bucket ORDER BY bucket
                """, (width, width, a, b)):
                    yield dict(ts=row[0], n=row[1], lo=list(row[2::3]),
                               avg=list(row[3::3]), hi=list(row[4::3]))

            if width < MINUTE:
                yield from raw(start, end)
            else:
                # Only the two edge buckets may need sub-minute precision.
                db.execute("BEGIN")
                oldest = db.execute("SELECT min(ts) FROM samples").fetchone()[0]
                left, right = start - start % MINUTE, end + 1
                if oldest is not None and start >= oldest and start % MINUTE:
                    left = (start // width + 1) * width
                    yield from raw(start, left - 1)
                if oldest is not None and end >= oldest - oldest % MINUTE and right % MINUTE:
                    right = end - end % width
                for ts, i, lo, avg, hi, n in db.execute("""
                    SELECT ts/?*? AS bucket, channel, min(lo), sum(avg*n)/sum(n), max(hi), sum(n)
                    FROM minutes WHERE ts>=? AND ts<? GROUP BY bucket, channel
                    ORDER BY bucket, channel
                """, (width, width, left, right)):
                    if i == 0:
                        bucket = dict(ts=ts, n=n, lo=[], avg=[], hi=[])
                    bucket["lo"].append(lo)
                    bucket["avg"].append(avg)
                    bucket["hi"].append(hi)
                    if i == len(NAMES) - 1:
                        yield bucket
                if right <= end:
                    yield from raw(right, end)

    def export_rows(self, start, end, by_minute):
        if by_minute:
            for b in self.buckets(start, end, MINUTE):
                yield b["ts"], *(v for pair in zip(b["avg"], b["hi"]) for v in pair)
        else:
            self.commit()
            with closing(sqlite3.connect(self.path)) as db:
                yield from db.execute("SELECT * FROM samples WHERE ts BETWEEN ? AND ? ORDER BY ts",
                                      (start, end))

    def _comparison(self, ts):
        def window(a, b):
            return [r[1:] for r in self.db.execute(
                "SELECT * FROM samples WHERE ts BETWEEN ? AND ?", (ts + a, ts + b))]
        return compare(window(-EVENT_MS, -5000), window(5000, EVENT_MS))

    def finalize(self, now):
        with self.lock:
            due = self.db.execute(
                "SELECT id, ts FROM events WHERE result IS NULL AND ts<=?", (now - EVENT_MS,)
            ).fetchall()
            for key, ts in due:
                self.db.execute("UPDATE events SET result=? WHERE id=?",
                                (json.dumps(self._comparison(ts)), key))

    def prune(self, now):
        with self.lock:
            self.finalize(now)
            self.db.execute("DELETE FROM samples WHERE ts<?", (now - WEEK,))

    def events(self, key=None):
        with self.writing():
            self.finalize(now_ms())
            query = "SELECT id, ts, label, result FROM events "
            if key is None:
                rows = self.db.execute(query + "ORDER BY ts DESC, id DESC")
            else:
                rows = self.db.execute(query + "WHERE id=?", (key,))
            return [dict(id=k, ts=ts, label=label, pending=result is None,
                         channels=json.loads(result) if result else self._comparison(ts))
                    for k, ts, label, result in rows]

    def create_event(self, label, ts):
        with self.writing():
            key = self.db.execute("INSERT INTO events(ts,label) VALUES(?,?)", (ts, label)).lastrowid
            event = self.events(key)[0]
            self.commit()
            return event

    def delete_event(self, key):
        with self.writing():
            deleted = self.db.execute("DELETE FROM events WHERE id=?", (key,)).rowcount
            self.commit()
            return deleted


class MeterError(Exception):
    pass


@contextmanager
def meter(port):
    if port is None:
        port = next((p.device for p in list_ports.comports()
                     if (p.vid, p.pid) == (0x0E6A, 0x0122)), None)
    if not port:
        raise MeterError("searching")
    try:
        device = serial.Serial(port, 230400, timeout=0.02, write_timeout=0.3, exclusive=True)
    except OSError as exc:
        raise MeterError("busy" if Path(port).exists() else "searching") from exc
    with device:
        time.sleep(0.3)
        board, version = ask(device, (1, 10)), ask(device, (1, 1))
        if not board or len(board) < 8 or not version or len(version) < 10:
            raise MeterError("no_reply")
        if board[6] | board[7] << 8 != 290:
            raise MeterError("wrong_device")
        if (version[9], version[8]) != (1, 1):
            raise MeterError("wrong_firmware")
        yield lambda: read(device)


def simulated(ts):
    t = ts / 1000
    pulse = int(t % 113 < 13)
    noise = random.gauss
    rf = (0.045 + 0.027 * math.sin(t / 19) + pulse * 3.2) * random.uniform(0.82, 1.2)
    return [max(0, round(v)) for v in (
        17 + 3 * math.sin(t / 32) + noise(0, 0.55) + pulse * 9,
        4 + math.sin(t / 23) + noise(0, 0.36),
        52 + 6 * math.cos(t / 28) + noise(0, 1.1) + pulse * 31,
        12 + 2 * math.cos(t / 17) + noise(0, 0.7),
    )] + [round(rf, 3), round(rf * random.uniform(2, 5), 3)]


@contextmanager
def simulation():
    yield lambda: simulated(now_ms())


def record(store, stop, source, period=0.4, retry=2.0):
    previous_error = None
    while not stop.is_set():
        try:
            with source() as sample:
                deadline = time.monotonic()
                failures = 0
                while not stop.is_set():
                    values = sample()
                    if not values:
                        failures += 1
                        if failures >= 10:
                            raise MeterError("searching")
                    else:
                        failures = 0
                        with store.writing(background=True):
                            store.add(now_ms(), values)
                    deadline += period
                    # Skip missed deadlines after a stall instead of polling in a burst.
                    now = time.monotonic()
                    if deadline < now:
                        deadline += math.ceil((now - deadline) / period) * period
                    stop.wait(deadline - now)
        except MeterError as exc:
            store.set_state(str(exc))
        except Exception as exc:
            # Serial drivers can also raise non-OSError exceptions on disconnect.
            message = " ".join(str(exc).splitlines())
            if message != previous_error:
                print(f"Błąd odczytu ({type(exc).__name__}) — {message}", file=sys.stderr)
                previous_error = message
            store.set_state("searching")
        stop.wait(retry)


def number(value):
    if not value.isascii() or not value.isdecimal() or len(value) > 15:
        raise ValueError
    return int(value)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def headers_for(self, kind, length=None, status=200):
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        if length is not None:
            self.send_header("Content-Length", str(length))
        if kind == "text/csv":
            self.send_header("Content-Disposition", 'attachment; filename="hirange.csv"')
        self.end_headers()

    def reply(self, obj, status=200):
        data = json.dumps(obj, separators=(",", ":"), ensure_ascii=False).encode()
        self.headers_for("application/json", len(data), status)
        self.wfile.write(data)

    def send_error(self, code, message=None, explain=None):
        self.reply({"error": "Nieprawidłowe żądanie."}, code)

    def export(self, start, end):
        by_minute = end - start > 2 * DAY
        suffixes = (", średnia", ", maksimum") if by_minute else ("",)
        columns = [f"{name}{suffix} ({unit})" for name, unit in CSV_CHANNELS for suffix in suffixes]
        # Finish the snapshot and release SQLite before waiting on a slow client.
        with tempfile.TemporaryFile("w+", encoding="utf-8-sig", newline="") as out:
            writer = csv.writer(out, delimiter=";")
            writer.writerow(["Czas (minuta)" if by_minute else "Czas", *columns])
            for ts, *values in self.server.store.export_rows(start, end, by_minute):
                stamp = f"{datetime.fromtimestamp(ts // 1000):%Y-%m-%d %H:%M:%S},{ts % 1000:03d}"
                writer.writerow([stamp, *(str(v).replace(".", ",") for v in values)])
            out.flush()
            length = out.buffer.tell()
            out.seek(0)
            self.connection.settimeout(120)
            self.headers_for("text/csv", length)
            shutil.copyfileobj(out.buffer, self.wfile)

    def route(self):
        port = self.server.server_port
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1 or hosts[0].lower() not in (f"127.0.0.1:{port}", f"localhost:{port}"):
            return self.reply({"error": "Niedozwolony adres."}, 403)
        if self.command != "GET" and self.headers.get_all("X-Panel") != ["1"]:
            return self.reply({"error": "Brak nagłówka X-Panel."}, 403)
        sizes = self.headers.get_all("Content-Length", ["0"])
        if len(sizes) != 1 or "Transfer-Encoding" in self.headers:
            raise ValueError
        size = number(sizes[0])
        if size > 4096 or (size and self.command != "POST"):
            raise ValueError
        store = self.server.store
        path, _, query = self.path.partition("?")
        params = parse_qs(query, strict_parsing=True, keep_blank_values=True,
                          max_num_fields=2) if query else {}
        if self.command == "GET" and path in ("/api/history", "/api/export.csv"):
            start, end = number(params["from"][0]), number(params["to"][0])
            if start > end:
                raise ValueError
            if path == "/api/history":
                return self.reply(store.history(start, end))
            return self.export(start, end)
        if self.command == "GET" and path == "/api/live":
            if params and (set(params) != {"since"} or len(params["since"]) != 1):
                raise ValueError
            return self.reply(store.live(number(params["since"][0]) if params else 0))
        if params:
            raise ValueError
        if self.command == "GET" and path == "/":
            data = Path(__file__).with_name("panel.html").read_bytes()
            self.headers_for("text/html", len(data))
            return self.wfile.write(data)
        if self.command == "GET" and path == "/api/events":
            return self.reply(store.events())
        if self.command == "POST" and path == "/api/events":
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError
            body = json.loads(data.decode())
            if not isinstance(body, dict) or set(body) - {"ts", "label"}:
                raise ValueError
            label, ts = body["label"], body.get("ts", now_ms())
            if not isinstance(label, str) or not 1 <= len(label.strip()) <= 80:
                return self.reply({"error": "Wpisz nazwę o długości od 1 do 80 znaków."}, 400)
            label.encode()
            if type(ts) is not int or not 0 <= ts < 10**15:
                raise ValueError
            return self.reply(store.create_event(label.strip(), ts), 201)
        if self.command == "DELETE" and path.startswith("/api/events/"):
            if store.delete_event(number(path.removeprefix("/api/events/"))):
                return self.reply({"ok": True})
        self.reply({"error": "Nie znaleziono zasobu."}, 404)

    def do_GET(self):
        try:
            self.route()
        except sqlite3.Error:
            store = self.server.store
            store.set_state("storage_error")
            if self.path.partition("?")[0] == "/api/live":
                self.reply(dict(status=store.status.copy(), samples=[]))
            else:
                self.reply({"error": MESSAGES["storage_error"]}, 503)
        except (ValueError, KeyError, RecursionError):
            self.send_error(400)
        except (ConnectionError, TimeoutError):
            pass

    do_POST = do_DELETE = do_GET


class Server(ThreadingHTTPServer):
    daemon_threads = False

    def __init__(self, address, store):
        super().__init__(address, Handler)
        self.store = store
        self.timeout = 0.25

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(5)
        return sock, addr


@contextmanager
def prevent_sleep(demo):
    child = None
    if sys.platform == "darwin" and not demo:
        try:
            child = subprocess.Popen(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())])
        except OSError as exc:
            print(f"Nie udało się wyłączyć usypiania Maca — {exc}", file=sys.stderr)
        else:
            print("Mac nie uśpi się sam, dopóki panel działa. Zamknięcie pokrywy przerywa zapis.",
                  flush=True)
    try:
        yield
    finally:
        if child is not None:
            child.terminate()
            child.wait()


def main():
    parser = argparse.ArgumentParser(description="Lokalny rejestrator pomiarów HiRange.")
    parser.add_argument("--demo", action="store_true", help="użyj danych symulowanych")
    parser.add_argument("--port", help="port szeregowy miernika")
    parser.add_argument("--db", type=Path, help="plik bazy danych")
    parser.add_argument("--http-port", type=int, default=8765, help="port panelu")
    parser.add_argument("--no-open", action="store_true", help="nie otwieraj przeglądarki")
    args = parser.parse_args()
    if not 0 <= args.http_port <= 65535:
        parser.error("Nieprawidłowy port HTTP.")
    path = args.db or default_db(args.demo)
    fresh_demo = args.demo and not path.exists()
    stop = threading.Event()
    stopping = False

    def request_shutdown(*_):
        # A second signal from uv can interrupt the first. Event.set() takes a lock.
        nonlocal stopping
        stopping = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, request_shutdown)
    try:
        store = Store(path, args.demo)
    except (ValueError, sqlite3.Error) as exc:
        sys.exit(f"Nie można otworzyć bazy {path}. {exc}")
    with closing(store):
        try:
            server = Server(("127.0.0.1", args.http_port), store)
        except OSError as exc:
            sys.exit(f"Port {args.http_port} jest zajęty lub niedostępny. "
                     f"Wybierz inny przez --http-port. ({exc.errno})")
        with server, prevent_sleep(args.demo):
            if fresh_demo:
                # Give the first demo a full five-minute trace. Never fill gaps on restart.
                end = now_ms()
                with store.writing(background=True):
                    for ts in range(end - 5 * MINUTE, end, 400):
                        store.add(ts, simulated(ts))
            prune_at = time.monotonic() + 3600 if store.maintain(prune=True) else 0
            source = simulation if args.demo else lambda: meter(args.port)
            worker = threading.Thread(target=record, args=(store, stop, source))
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}"
                print(f"Panel HiRange — {url}  (Ctrl+C kończy zapis)", flush=True)
                if not args.no_open:
                    webbrowser.open(url)
                commit_at = time.monotonic() + 2
                while not stopping:
                    server.handle_request()
                    now = time.monotonic()
                    if now >= commit_at:
                        due = now >= prune_at
                        if store.maintain(prune=due) and due:
                            prune_at = now + 3600
                        commit_at = now + 2
            finally:
                stop.set()
                worker.join()


if __name__ == "__main__":
    main()
