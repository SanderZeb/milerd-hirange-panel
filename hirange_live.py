#!/usr/bin/env -S uv run
# /// script
# requires-python = ">=3.10"
# dependencies = ["pyserial"]
# ///
"""Live reader for Milerd HiRange with firmware 1.1.0, which ignores the normal
read-parameter command. Values are read straight from RAM. Read-only.

  uv run hirange_live.py                     live view, Ctrl-C to stop
  uv run hirange_live.py --csv log.csv       also save every new reading
  uv run hirange_live.py --seconds 15        stop after 15 s and print a summary

Framing and radio formula: github.com/kkettinger/milerd-hirange-cli (MIT)."""
import argparse, csv, glob, sys, time
from datetime import datetime
import serial

RAM_ADDR = 0x04A0                       # six big-endian u16, found on firmware 1.1.0 only
NAMES = ["E_LF_V/m", "E_HF_V/m", "B_LF_nT", "B_HF_nT", "RF_avg_mW/m2", "RF_peak_mW/m2"]

def crc16(d):
    c = 0xFFFF
    for b in d: c = (c + 1 + (0x5A ^ b)) & 0xFFFF
    return c

def frame(p):
    c = crc16(p); d = bytes(p) + bytes([c & 255, c >> 8])
    return b"\xc0" + d.replace(b"\xdb", b"\xdb\xdd").replace(b"\xc0", b"\xdb\xdc") + b"\xc0"

def ask(s, cmd, args=(), wait=0.3):
    s.reset_input_buffer(); s.write(frame([0, 1, 0, 1, *cmd, *args])); raw = bytearray(); end = time.monotonic() + wait
    while time.monotonic() < end:
        raw += s.read(s.in_waiting or 1)
        for part in bytes(raw).split(b"\xc0"):
            d = part.replace(b"\xdb\xdc", b"\xc0").replace(b"\xdb\xdd", b"\xdb")
            if len(d) > 8 and d[-2] | d[-1] << 8 == crc16(d[:-2]) and d[4:6] == bytes([0x41, cmd[1]]): return d[:-2]
    return None

def radio(raw): return round(max(0.0, 1000 * 10 ** ((raw - 550) / 100) - 1000 * 10 ** -5.5), 3)

def read(s):
    f = ask(s, (1, 2), (*RAM_ADDR.to_bytes(4, "little"), 12))
    if not f or len(f) != 23 or int.from_bytes(f[6:10], "little") != RAM_ADDR: return None
    v = [f[i] << 8 | f[i + 1] for i in range(11, 23, 2)]
    return v[:4] + [radio(v[4]), radio(v[5])]

def main():
    a = argparse.ArgumentParser(); a.add_argument("--port"); a.add_argument("--csv"); a.add_argument("--seconds", type=float)
    a = a.parse_args(); port = a.port or next(iter(glob.glob("/dev/cu.usbmodem*") + glob.glob("/dev/ttyACM*")), None)
    if not port: sys.exit("No meter found. Plug it in with a USB data cable.")
    with serial.Serial(port, 230400, timeout=0.02, exclusive=True) as s:
        time.sleep(0.3); b, v = ask(s, (1, 10)), ask(s, (1, 1))
        if not b or b[6] | b[7] << 8 != 290: sys.exit("This is not a HiRange meter.")
        if not v or (v[9], v[8]) != (1, 1): sys.exit("Firmware is not 1.1.0, so the RAM address may be wrong. Stopping.")
        out = open(a.csv, "a", newline="") if a.csv else None; w = csv.writer(out) if out else None
        if w and out.tell() == 0: w.writerow(["time", *NAMES])
        rows, last, miss, t0 = [], None, 0, time.monotonic()
        try:
            while not a.seconds or time.monotonic() - t0 < a.seconds:
                r = read(s)
                if r is None:
                    miss += 1
                    if miss > 20: sys.exit("The meter stopped replying.")
                elif r != last:
                    last, miss = r, 0; now = datetime.now(); rows.append((time.monotonic() - t0, r))
                    if w: w.writerow([now.isoformat(timespec="milliseconds"), *r]); out.flush()
                    if not a.seconds: print(now.strftime("%H:%M:%S"), "  ".join(f"{n} {x}" for n, x in zip(NAMES, r)))
                time.sleep(0.05)
        except KeyboardInterrupt: pass
        finally:
            if out: out.close()
        if a.seconds and rows:
            g = sorted(y[0] - x[0] for x, y in zip(rows, rows[1:])) or [0]
            print(f"{len(rows)} new readings in {a.seconds:.0f}s, median gap {g[len(g)//2]*1000:.0f} ms, missed reads {miss}")
            for i, n in enumerate(NAMES):
                c = sorted(r[i] for _, r in rows); print(f"{n:14} min {c[0]:>8} median {c[len(c)//2]:>8} max {c[-1]:>8}")

if __name__ == "__main__": main()
