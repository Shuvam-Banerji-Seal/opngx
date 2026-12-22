"""Extract 1,500,000 tiny frames into one folder and print the speed as the
folder fills (run by .github/workflows/ntfs-scale.yml on real Windows NTFS).

    python ntfs_scale.py ENGINE WORKDIR [FRAMES] [MINUTES]

Up to v2.3.0 this fell to a few frames per second past ~1.2 million files:
NTFS ran out of 8.3 short names (src/port.h). OPNGX_FRAME_LINKS=0 shows it.
Frame i stores i in its pixels, so the finished folder can be checked."""

import os
import re
import struct
import subprocess
import sys
import threading
import time
import zlib

import numpy as np

engine, work = sys.argv[1], sys.argv[2]
N = int(sys.argv[3]) if len(sys.argv) > 3 else 1_500_000
limit = 60 * float(sys.argv[4]) if len(sys.argv) > 4 else 3600
os.makedirs(work, exist_ok=True)
rec, out = os.path.join(work, "rec.bin"), os.path.join(work, "out")
a = np.zeros(N, dtype=[("t", "<u8"), ("p", "u1", (64,))])
a["t"] = 1000 + 200 * np.arange(N, dtype=np.uint64)
a["p"][:, :4] = np.arange(N, dtype="<u4").view(np.uint8).reshape(N, 4)
a.tofile(rec)
del a

p = subprocess.Popen([engine, "extract", "--bin", rec, "--width", "8", "--height", "8", "-m", "raw", "--channels", "gray",
                      "--prefix", "square_2.5V_0.05_0.1hz_", "--out", out, "-v"], stderr=subprocess.PIPE)
now = [0]


def read():
    buf = b""
    while True:
        c = p.stderr.read1(4096)
        if not c:
            return
        buf = (buf + c)[-4096:]
        m = re.findall(rb"opngx: (\d+)/\d+ \(", buf)
        if m:
            now[0] = int(m[-1])


threading.Thread(target=read, daemon=True).start()
t0 = t = time.time()
last = shown = 0
print("   time s      frames   frames/s", flush=True)
while p.poll() is None and time.time() - t0 < limit:
    time.sleep(1)
    if now[0] - shown >= 100_000 or time.time() - t >= 60:
        dt, k = time.time() - t, now[0]
        print(f"{time.time() - t0:9.0f} {k:11,} {(k - last) / dt:10,.0f}", flush=True)
        t, last, shown = time.time(), k, k
if p.poll() is None:
    p.kill()
    p.wait()
    print(f"STOPPED after {limit / 60:.0f} min at {now[0]:,} of {N:,} frames")
    sys.exit(3)
print(f"finished: exit {p.returncode}, {time.time() - t0:.0f} s, {N / (time.time() - t0):,.0f} frames/s")

files = sorted((e.name, e.stat().st_mtime_ns) for e in os.scandir(out) if e.name.endswith(".Png"))
assert [int(re.search(r"_(\d+)\.Png$", n).group(1)) for n, _ in files] == list(range(N)), "names"
assert all(x[1] < y[1] for x, y in zip(files, files[1:])), "file times"
for i in list(range(0, N, 499)) + [99_999, 100_000, N - 1]:
    d = open(os.path.join(out, files[i][0]), "rb").read()
    o, idat = 8, b""
    while o < len(d):
        size = struct.unpack(">I", d[o:o + 4])[0]
        if d[o + 4:o + 8] == b"IDAT":
            idat += d[o + 8:o + 8 + size]
        o += 12 + size
    assert int.from_bytes(zlib.decompress(idat)[1:5], "little") == i, files[i]
print(f"{N:,} names and file times in frame order; contents checked on every 499th frame")
sys.exit(p.returncode)
