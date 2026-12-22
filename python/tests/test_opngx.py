"""pytest suite for the opngx Python package.

Covers: metadata probing, LUT formula, native+fallback engine parity,
timestamps, PNG structure, CLI surface. Real-data tests skip when the
sample tree is absent (CI-safe).
"""

from __future__ import annotations

import os
import shutil
import struct
import subprocess
import sys
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]

import numpy as np  # noqa: E402
import pytest  # noqa: E402
from PIL import Image  # noqa: E402

sys.path.insert(0, str(REPO / "tests"))
from gen_fixture import build_lut  # noqa: E402

import opngx  # noqa: E402

SAMPLE_BIN = Path(
    os.environ.get(
        "OPNGX_SAMPLE", "/home/shuvam/codes/ayush_opt/sbs/bin/brow_1.2/brow_1.2.bin"
    )
)
SAMPLE_PNG_DIR = SAMPLE_BIN.parent.parent.parent / "png" / "brow_1_2"


# ----------------------------------------------------------------- fixtures
# fixture_dir / native_available live in conftest.py (shared with the
# audit regression suite)


# ------------------------------------------------------------------- probes
def test_probe_parses_fixture(fixture_dir):
    m = opngx.probe(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    assert (m.width, m.height) == (64, 48)
    assert m.num_images == 200
    assert m.capacity_frames == 200
    assert m.frame_stride == 8 + 64 * 48
    assert m.camera_name == "cam_9.9"
    assert m.brightness == 49 and m.contrast == 18
    assert m.verified_operating_point


def test_probe_missing_bin_raises(tmp_path):
    with pytest.raises(FileNotFoundError):
        opngx.probe(tmp_path / "nope.bin")


def test_lut_matches_verified_formula():
    lut = build_lut(49.0, 18.0)
    assert lut[34] == 113 and lut[35] == 114 and lut[36] == 116
    assert lut[138] == 254 and lut[139] == 255  # saturation boundary
    # independent recomputation for the entire domain
    exp = np.clip(np.floor((np.arange(256) + 49) * 1.36 + 0.5), 0, 255)
    assert np.array_equal(lut, exp.astype(np.uint8))


def test_raw_mode_is_identity():
    lut = build_lut(0, 0)
    assert np.array_equal(lut, np.arange(256, dtype=np.uint8))


# ------------------------------------------------------- python extraction
def test_python_extract_reference_pixel_exact(fixture_dir):
    out = fixture_dir / "py_out"
    st = opngx.extract(
        str(fixture_dir / "cam_9.9" / "cam_9.9.bin"), str(out), jobs=4, prefix="cam_"
    )
    assert st.frames_written == 200
    rep = opngx.verify(fixture_dir / "ref_pngs", out, prefix="cam_")
    assert rep.passed, rep.first_error


def test_timestamp_reader(fixture_dir):
    m = opngx.probe(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    ts = opngx.read_timestamps(m.bin_path, m)
    assert len(ts) == 200
    assert ts[0] == 10_000_000 and ts[199] == 10_000_000 + 199 * 2000
    assert np.all(np.diff(ts.astype(np.int64)) == 2000)


def test_png_structure_of_output(fixture_dir):
    out = fixture_dir / "py_out"
    p = sorted(out.glob("*.Png"))[0]
    d = p.read_bytes()
    assert d[:8] == b"\x89PNG\r\n\x1a\n"
    pos, chunks = 8, []
    while pos < len(d):
        ln = struct.unpack(">I", d[pos : pos + 4])[0]
        typ = d[pos + 4 : pos + 8].decode()
        chunks.append(typ)
        pos += 12 + ln
        if typ == "IEND":
            break
    assert chunks == ["IHDR", "sRGB", "gAMA", "pHYs", "IDAT", "IEND"]


# --------------------------------------------------------- native parity
@pytest.mark.skipif(
    not Path(SAMPLE_BIN).exists(), reason="real sample data not present"
)
def test_native_real_data_subset(native_available):
    if not native_available:
        pytest.skip("native engine missing")
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        st = opngx.extract(str(SAMPLE_BIN), td, frames=60, jobs=8)
        assert st.frames_written == 60
        rep = opngx.verify(SAMPLE_PNG_DIR, td)
        assert rep.passed, rep.first_error
        assert rep.bytes_compared == 60 * 300 * 256 * 4


def test_fallback_engine_matches_native_formula(fixture_dir):
    """Fallback engine output must equal independently computed pixels."""
    from opngx._fallback import encode_png, _render_frame

    from PIL import Image as _PILImage

    Image = _PILImage  # noqa: F841 — used by later assertions in this module scope
    _, (_ext, blob) = _render_frame(
        (
            str(fixture_dir / "cam_9.9" / "cam_9.9.bin"),
            3,
            0,
            8 + 64 * 48,
            64,
            48,
            49.0,
            18.0,
            1.0,
            8,
            6,
            "png",
            90,
        )
    )
    # decode our own PNG via zlib and compare against expected RGBA matrix
    pos, idat = 8, b""
    while pos < len(blob):
        ln = struct.unpack(">I", blob[pos : pos + 4])[0]
        typ = blob[pos + 4 : pos + 8]
        if typ == b"IDAT":
            idat += blob[pos + 8 : pos + 8 + ln]
        pos += 12 + ln
    raw = zlib.decompress(idat)
    h, w, stride = 48, 64, 64 * 4 + 1
    px = np.frombuffer(bytearray(raw), dtype=np.uint8).reshape(h, stride)
    assert np.all(px[:, 0] == 0)  # filter bytes zero
    rgba = px[:, 1:].reshape(h, w, 4)
    src = open(fixture_dir / "cam_9.9" / "cam_9.9.bin", "rb").read()
    gray = np.frombuffer(
        src[3 * (8 + w * h) + 8 : (3 * (8 + w * h)) + 8 + w * h], dtype=np.uint8
    ).reshape(h, w)
    exp = np.empty((h, w, 4), dtype=np.uint8)
    g = build_lut(49.0, 18.0)[gray]
    exp[..., 0] = exp[..., 1] = exp[..., 2] = g
    exp[..., 3] = 255
    assert np.array_equal(rgba, exp)


# ------------------------------------------------------------- verify tool
def test_verify_detects_corruption(fixture_dir):
    out = fixture_dir / "corrupt_out"
    if out.exists():
        import shutil

        shutil.rmtree(out)
    import shutil

    shutil.copytree(fixture_dir / "py_out", out)
    victim = sorted(out.glob("*.Png"))[5]
    data = bytearray(victim.read_bytes())
    data[-30] ^= 0xFF
    victim.write_bytes(bytes(data))
    rep = opngx.verify(fixture_dir / "ref_pngs", out, prefix="cam_")
    assert not rep.passed


# ------------------------------------------------------------- CLI smoke
def _opngx_cmd() -> list:
    """The installed `opngx` entry point of THIS interpreter's environment
    (a non-activated venv is not on PATH — e.g. CI testing a wheel on
    Windows), else `python -m opngx.cli`."""
    import shutil
    import sys

    here = Path(sys.executable).parent
    for cand in (here / "opngx", here / "opngx.exe", here / "Scripts" / "opngx.exe"):
        if cand.exists():
            return [str(cand)]
    exe = shutil.which("opngx")
    return [exe] if exe else [sys.executable, "-m", "opngx.cli"]


def test_cli_help():
    r = subprocess.run(_opngx_cmd() + ["--help"], capture_output=True, text=True)
    assert r.returncode == 0
    assert "extract" in r.stdout


def test_cli_info_on_sample():
    if not Path(SAMPLE_BIN).exists():
        pytest.skip("real sample data not present")
    r = subprocess.run(
        _opngx_cmd() + ["info", str(SAMPLE_BIN)], capture_output=True, text=True
    )
    assert r.returncode == 0
    assert "width: 256" in r.stdout


# ------------------------------------------------- audit regressions
def test_backend_reported_truthfully(fixture_dir, native_available):
    """stats.backend_used must reflect the engine actually used (audit #9)."""
    out = fixture_dir / "be_out"
    st = opngx.extract(
        str(fixture_dir / "cam_9.9" / "cam_9.9.bin"),
        str(out),
        jobs=2,
        prefix="cam_",
        backend="zlib",
    )
    # never the literal 'auto'; without the engine (sdist) it is the fallback
    real = ("zlib", "libdeflate") if native_available else ("python-fallback",)
    assert st.backend in real
    st2 = opngx.extract(
        str(fixture_dir / "cam_9.9" / "cam_9.9.bin"),
        str(out) + "_2",
        jobs=2,
        prefix="cam_",
    )
    assert st2.backend == st.backend  # same binary => same real backend


def test_fallback_start_offset_matches_native(fixture_dir):
    """fallback engine must honor --start like native (audit #5)."""
    from opngx import _fallback

    binp = str(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    out = fixture_dir / "fb_start"
    _fallback.extract_frames(
        binp,
        str(out),
        64,
        48,
        10,
        8 + 64 * 48,
        "cam_",
        ".Png",
        49.0,
        18.0,
        1.0,
        8,
        jobs=1,
        channels=6,
        start=100,
    )
    # with start=100 files are numbered by ABSOLUTE frame index
    ref = fixture_dir / "ref_pngs" / "cam_00100.Png"
    got = out / "cam_00100.Png"
    a = np.array(Image.open(ref))
    b = np.array(Image.open(got))
    assert np.array_equal(a, b)


def test_native_start_parity(fixture_dir):
    """native --start slice must be byte-identical to full run slice."""
    if not Path(SAMPLE_BIN).exists():
        pytest.skip("real sample data not present")
    if opngx.engine_backend() == "python-fallback":
        pytest.skip("native engine missing")
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        s1 = opngx.extract(SAMPLE_BIN, td + "/a", frames=8, jobs=4)
        s2 = opngx.extract(SAMPLE_BIN, td + "/b", start=7, frames=4, jobs=4)
        f_a = Path(td, "a", "brow_00007.Png").read_bytes()
        f_b = Path(td, "b", "brow_00007.Png").read_bytes()
        assert s2.frames_written == 4 and f_a == f_b


def test_zlib_backend_roundtrip(fixture_dir):
    """explicit zlib backend decodes identically via PIL (CRC strict)."""
    from PIL import Image

    out = fixture_dir / "zb_out"
    st = opngx.extract(
        str(fixture_dir / "cam_9.9" / "cam_9.9.bin"),
        str(out),
        jobs=2,
        prefix="cam_",
        backend="zlib",
        frames=20,
    )
    assert st.frames_written == 20
    rep = opngx.verify(fixture_dir / "ref_pngs", out, prefix="cam_")
    assert rep.passed, rep.first_error


def test_sidecarless_bin_with_manual_geometry(fixture_dir):
    """A .bin without .footage works when W×H are supplied (user report)."""
    import shutil

    bin_only = fixture_dir / "nosidecar.bin"
    shutil.copy(fixture_dir / "cam_9.9" / "cam_9.9.bin", bin_only)
    # probe: no geometry
    m = opngx.probe(bin_only)
    assert m.width == 0 and m.height == 0
    # extractor with explicit geometry
    ex = opngx.Extractor(bin_only, width=64, height=48)
    assert ex.meta.capacity_frames == 200
    out = fixture_dir / "noside_out"
    st = ex.extract(str(out), mode="raw", jobs=2, prefix="ns_")
    assert st.frames_written == 200
    rep = opnx_verify_raw(bin_only, out)
    assert rep


def opnx_verify_raw(bin_path, out):
    import numpy as np
    from PIL import Image

    data = Path(bin_path).read_bytes()
    stride = 8 + 64 * 48
    for idx in (0, 137, 199):
        off = idx * stride + 8
        gray = np.frombuffer(data[off : off + 64 * 48], dtype=np.uint8).reshape(48, 64)
        img = np.array(Image.open(out / f"ns_{idx:05d}.Png"))
        if not np.array_equal(img[..., 0], gray):
            return False
    return True


def test_ffmpeg_resolution():
    from opngx.video import resolve_ffmpeg

    p = resolve_ffmpeg()
    if not shutil.which("ffmpeg") and p is None:
        pytest.skip("no ffmpeg anywhere")
    assert p and Path(p).exists()


# ------------------------------------------------- ADD-5: verify --json
def test_verify_json_machine_readable(fixture_dir):
    """Native engine emits parseable JSON; python wrapper consumes it."""
    import json
    import subprocess

    out = fixture_dir / "py_out"
    eng = None
    from opngx.verify import _engine_binary

    eng = _engine_binary()
    if eng is None:
        pytest.skip("native engine binary not built")
    r = subprocess.run(
        [
            eng,
            "verify",
            str(fixture_dir / "ref_pngs"),
            str(out),
            "--prefix",
            "cam_",
            "--json",
        ],
        capture_output=True,
        text=True,
    )
    data = json.loads(r.stdout.strip().splitlines()[-1])
    assert r.returncode == 0 and data["passed"] is True
    assert data["files_compared"] == 200 and data["mismatched_files"] == 0


def test_verify_survives_colon_in_error_text(fixture_dir):
    """first_error containing ':' must not break report parsing (ADD-5)."""
    import shutil

    out = fixture_dir / "colon_out"
    if out.exists():
        shutil.rmtree(out)
    shutil.copytree(fixture_dir / "py_out", out)
    victim = sorted(out.glob("*.Png"))[3]
    data = bytearray(victim.read_bytes())
    data[-25] ^= 0xFF
    victim.write_bytes(bytes(data))
    rep = opngx.verify(fixture_dir / "ref_pngs", out, prefix="cam_")
    assert not rep.passed and rep.mismatched_files >= 1


def _png_with_filters(path, img, bpp, filters, bd=8, ct=6):
    """Hand-encode a PNG whose row y uses filter filters[y % len]."""
    import zlib as _z

    h, n = img.shape
    prev = np.zeros(n, np.int64)
    raw = bytearray()
    for y in range(h):
        cur = img[y].astype(np.int64)
        ft = filters[y % len(filters)]
        left = np.concatenate([np.zeros(bpp, np.int64), cur[:-bpp]])
        ul = np.concatenate([np.zeros(bpp, np.int64), prev[:-bpp]])
        if ft == 0:
            pred = np.zeros(n, np.int64)
        elif ft == 1:
            pred = left
        elif ft == 2:
            pred = prev
        elif ft == 3:
            pred = (left + prev) >> 1
        else:
            p = left + prev - ul
            pa, pb, pc = abs(p - left), abs(p - prev), abs(p - ul)
            pred = np.where((pa <= pb) & (pa <= pc), left, np.where(pb <= pc, prev, ul))
        raw += bytes([ft]) + ((cur - pred) & 0xFF).astype(np.uint8).tobytes()
        prev = cur

    def chunk(t, d):
        return struct.pack(">I", len(d)) + t + d + struct.pack(">I", _z.crc32(t + d) & 0xFFFFFFFF)

    w = n // bpp
    Path(path).write_bytes(
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, bd, ct, 0, 0, 0))
        + chunk(b"IDAT", _z.compress(bytes(raw)))
        + chunk(b"IEND", b"")
    )


def test_pure_python_verifier_all_png_filters(tmp_path, fixture_dir, monkeypatch):
    """v2.0.1: without the engine CLI (sdist installs) opngx.verify() uses a
    numpy PNG decoder. Its Average/Paeth un-filtering used the still-filtered
    left byte, so it failed 30 of 200 pixel-identical frames. Every filter,
    8- and 16-bit, grey/RGB/RGBA, must decode like PIL; the fixture must
    verify; a one-pixel change must not."""
    import importlib

    vm = importlib.import_module("opngx.verify")
    monkeypatch.setattr(vm, "_engine_binary", lambda: None)
    rng = np.random.default_rng(3)
    cases = [(6, 8, 4, "RGBA"), (2, 8, 3, "RGB"), (0, 8, 1, "L"), (6, 16, 8, None)]
    for ct, bd, bpp, mode in cases:
        w, h = 23, 10
        img = rng.integers(0, 256, (h, w * bpp), dtype=np.uint8)
        for filt in ([0], [1], [2], [3], [4], [4, 3, 1, 2, 0]):
            ref, out = tmp_path / "r", tmp_path / "o"
            for d in (ref, out):
                d.mkdir(exist_ok=True)
                for f in d.glob("*"):
                    f.unlink()
            _png_with_filters(ref / "x_00000.Png", img, bpp, filt, bd, ct)
            _png_with_filters(out / "x_00000.Png", img, bpp, [0], bd, ct)
            if mode:
                dec = np.asarray(Image.open(ref / "x_00000.Png").convert(mode)).reshape(h, -1)
                assert np.array_equal(dec, img), (ct, bd, filt)
            rep = opngx.verify(ref, out, prefix="x_")
            assert rep.passed, (ct, bd, filt, rep)
            bad = img.copy()
            bad[h // 2, 5] ^= 1
            _png_with_filters(out / "x_00000.Png", bad, bpp, filt, bd, ct)
            rep = opngx.verify(ref, out, prefix="x_")
            assert not rep.passed and rep.mismatched_files == 1, (ct, bd, filt)
    # the real fixture (vendor-style reference PNGs) through the python path
    out = fixture_dir / "pyverify_out"
    opngx.extract(str(fixture_dir / "cam_9.9" / "cam_9.9.bin"), str(out), jobs=2, prefix="cam_")
    rep = opngx.verify(fixture_dir / "ref_pngs", out, prefix="cam_")
    assert rep.passed and rep.files_compared == 200, rep


def _png_samples(path):
    """(IHDR, big-endian samples) of an all-filter-0 PNG, no PIL: PIL
    narrows 16-bit RGBA to 8 bits and would hide a 16-bit defect."""
    import zlib as _z

    d = Path(path).read_bytes()
    pos, idat, ihdr = 8, b"", None
    while pos < len(d):
        ln = struct.unpack(">I", d[pos : pos + 4])[0]
        typ = d[pos + 4 : pos + 8]
        if typ == b"IHDR":
            ihdr = struct.unpack(">IIBB", d[pos + 8 : pos + 18])
        elif typ == b"IDAT":
            idat += d[pos + 8 : pos + 8 + ln]
        pos += 12 + ln
    w, h, bd, ct = ihdr
    rows = np.frombuffer(_z.decompress(idat), np.uint8).reshape(h, -1)
    assert (rows[:, 0] == 0).all()
    return ihdr, (rows[:, 1:].view(">u2") if bd == 16 else rows[:, 1:])


@pytest.mark.parametrize("bit_depth", [8, 16])
@pytest.mark.parametrize("channels", [6, 0])
@pytest.mark.parametrize("crop", [None, (5, 7, 30, 20)])
def test_fallback_png_samples_match_native(fixture_dir, native_available, tmp_path, bit_depth, channels, crop):
    """Every PNG variant from the numpy fallback carries exactly the native
    engine's samples. 16-bit RGBA used to raise ValueError in encode_png
    (and would have written alpha 255 of 65535)."""
    if not native_available:
        pytest.skip("native engine not built")
    from opngx import _fallback

    binp = str(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    kw = dict(mode="custom", brightness=30.0, contrast=40.0, gamma=1.6,
              bit_depth=bit_depth, channels=channels, frames=4, start=3,
              prefix="cam_", jobs=1)
    if crop:
        kw["crop"] = crop
    opngx.extract(binp, str(tmp_path / "nat"), **kw)
    x, y, w, h = crop or (0, 0, 0, 0)
    _fallback.extract_frames(
        binp, str(tmp_path / "fb"), 64, 48, 4, 8 + 64 * 48, "cam_", ".Png",
        30.0, 40.0, 1.6, bit_depth, jobs=1, channels=channels, start=3,
        crop=(x, y, w, h),
    )
    nat = sorted((tmp_path / "nat").glob("cam_*.Png"))
    fb = sorted((tmp_path / "fb").glob("cam_*.Png"))
    assert [p.name for p in nat] == [p.name for p in fb] and len(nat) == 4
    for a, b in zip(nat, fb):
        (ha, sa), (hb, sb) = _png_samples(a), _png_samples(b)
        assert ha == hb, (a.name, ha, hb)
        assert np.array_equal(sa, sb), a.name
        if channels == 6:
            full = 65535 if bit_depth == 16 else 255
            assert (sa.reshape(ha[1], ha[0], 4)[..., 3] == full).all()


def test_timestamps_captured_by_workers_full_and_cancelled(fixture_dir, native_available, tmp_path):
    """v2.0.4: the engine no longer reads every frame header in a serial pass
    BEFORE extracting (the click -> first-frame delay on Windows); workers
    record each header as they go. The CSV must equal the headers exactly,
    in frame order, and after a cancel hold exactly the extracted frames."""
    if not native_available:
        pytest.skip("native engine not built")
    import csv

    binp = fixture_dir / "cam_9.9" / "cam_9.9.bin"
    m = opngx.probe(binp)
    want = opngx.read_timestamps(m.bin_path, m, 17, 150)
    opngx.extract(str(binp), str(tmp_path / "full"), start=17, frames=150, jobs=7,
                  prefix="cam_", export_timestamps=True)
    rows = list(csv.reader(open(tmp_path / "full" / "cam__timestamps.csv", encoding="utf-8")))
    assert rows[0] == ["frame_index", "timestamp_raw", "timestamp_hex"]
    assert [int(r[0]) for r in rows[1:]] == list(range(17, 167))
    assert [int(r[1]) for r in rows[1:]] == [int(t) for t in want]
    assert all(r[2] == f"0x{int(r[1]):016X}" for r in rows[1:])

    # cancel part-way: rows only for frames that exist on disk
    calls = [0]

    def cancel():
        calls[0] += 1
        return calls[0] > 3

    out = tmp_path / "cut"
    try:
        opngx.extract(str(binp), str(out), frames=200, jobs=1, prefix="cam_",
                      export_timestamps=True, should_cancel=cancel)
    except Exception:  # noqa: BLE001 - a cancelled run may report itself as such
        pass
    csvp = out / "cam__timestamps.csv"
    if csvp.exists():
        idx = [int(r[0]) for r in list(csv.reader(open(csvp, encoding="utf-8")))[1:]]
        on_disk = sorted(int(p.stem[4:]) for p in out.glob("cam_*.Png"))
        assert idx == sorted(idx) and set(idx) <= set(range(200))
        assert set(on_disk) <= set(idx)


def test_default_deflate_level_is_fast_everywhere():
    """v2.0.4: level 1 is the default (2.8-4.3x faster than 6, files ~1.5 %
    larger, identical pixels) in the API, the python CLI and the studio."""
    import inspect

    from opngx import cli
    from opngx.extractor import Extractor

    assert inspect.signature(Extractor.extract).parameters["level"].default == 1
    import argparse

    p = argparse.ArgumentParser()
    cli._add_engine_args(p)          # the flags every extract-like command shares
    assert p.parse_args(["-o", "out"]).level == 1
    src = (REPO / "python" / "src" / "opngx" / "ui" / "qt_app.py").read_text(encoding="utf-8")
    assert "self.level_slider.setValue(1)" in src
    hdr = (REPO / "src" / "opngx.h").read_text(encoding="utf-8")
    assert "#define OPNGX_DEFAULT_LEVEL 1" in hdr


@pytest.mark.parametrize("force_fallback", [False, True])
def test_every_format_is_what_it_claims(fixture_dir, native_available, tmp_path, force_fallback, monkeypatch):
    """v2.1: every image format, every bit depth, engine and fallback: the
    files decode (independently) to exactly the expected pixels when the
    format is documented lossless."""
    from opngx import formats
    from opngx.quality import build_lut

    if not force_fallback and not native_available:
        pytest.skip("native engine not built")
    if force_fallback:
        import opngx.extractor as ex_mod

        monkeypatch.setattr(ex_mod, "load_library", lambda: None)
    binp = str(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    m = opngx.probe(binp)
    lut = np.asarray(build_lut(m.brightness, m.contrast, m.gamma), np.uint8)
    raw = np.fromfile(binp, np.uint8)
    crop = (3, 5, 41, 27)  # odd sizes on purpose
    x, y, w, h = crop
    for key, f in formats.FORMATS.items():
        if force_fallback and f.engine != "native":
            continue
        for bits in f.bit_depths:
            out = tmp_path / f"{key}{bits}{int(force_fallback)}"
            opngx.extract(binp, str(out), fmt=key, bit_depth=bits, frames=6, start=2, crop=crop,
                          prefix="cam_", channels=0 if key == "png" else 6)
            files = sorted(p for p in out.iterdir() if p.suffix not in (".csv", ".json") and not p.name.startswith("."))
            dec = list(formats.read_frame(str(files[0]))) if key == "npy" else [formats.read_frame(str(p)) for p in files]
            assert len(dec) == 6, (key, bits, len(dec))
            for i, a in enumerate(dec):
                o = (2 + i) * m.frame_stride + 8
                e = lut[raw[o : o + m.width * m.height].reshape(m.height, m.width)[y : y + h, x : x + w]]
                if bits == 16:
                    e = e.astype(np.uint16) * 257
                r = formats.quality_report(e, np.asarray(a))
                if f.lossless:
                    assert r.get("exact"), (key, bits, force_fallback, r)
                else:
                    assert r.get("psnr_db", 0) > 30, (key, r)


def test_video_codecs_lossless_are_bit_exact_and_errors_surface(fixture_dir, tmp_path):
    """v2.1: FFV1 and GIF decode to exactly the extracted pixels; a bad
    output name reports ffmpeg's own message, not 'Broken pipe'."""
    from opngx import video
    from opngx.quality import build_lut

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    binp = str(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    m = opngx.probe(binp)
    lut = np.asarray(build_lut(m.brightness, m.contrast, m.gamma), np.uint8)
    raw = np.fromfile(binp, np.uint8)
    crop = (1, 2, 33, 21)
    x, y, w, h = crop
    exp = np.stack([lut[raw[i * m.frame_stride + 8 : i * m.frame_stride + 8 + m.width * m.height]
                        .reshape(m.height, m.width)[y : y + h, x : x + w]] for i in range(20)])
    for codec in ("ffv1", "gif"):
        out = tmp_path / f"v{video.CODECS[codec]['ext']}"
        st = video.render_video(binp, str(out), count=20, crop=crop, codec=codec, fps=25)
        assert st["lossless"] and st["frames_written"] == 20
        dec = video.decode_video_gray(str(out), w, h)
        assert np.array_equal(dec, exp), codec
    st = video.render_video(binp, str(tmp_path / "v.mp4"), count=20, crop=crop, codec="h264")
    assert st["frames_written"] == 20 and not st["lossless"]
    with pytest.raises(RuntimeError) as ei:
        video.render_video(binp, str(tmp_path / "bad.notacontainer"), count=200)
    assert "Broken pipe" not in str(ei.value) and "ffmpeg failed" in str(ei.value)


def _read_avi_bi_rgb8(path):
    """Minimal AVI reader written for this test (no ffmpeg): the first video
    stream's BITMAPINFOHEADER + palette and every 'NNdb'/'NNdc' frame chunk,
    across OpenDML 'AVIX' RIFFs. This is what ImageJ, MATLAB or VfW see."""
    import struct

    b = open(path, "rb").read()
    out = {"frames": [], "riffs": []}

    def walk(off, end):
        while off + 8 <= end:
            cid, size = b[off:off + 4], struct.unpack("<I", b[off + 4:off + 8])[0]
            d = off + 8
            if cid in (b"RIFF", b"LIST"):
                if cid == b"RIFF":
                    out["riffs"].append(b[d:d + 4])
                walk(d + 4, d + size)
            elif cid == b"strf" and "bih" not in out:
                f = struct.unpack("<IiiHHIIiiII", b[d:d + 40])
                out["bih"] = dict(w=f[1], h=f[2], bpp=f[4], compression=f[5], size_image=f[6], clr_used=f[9])
                pal = b[d + 40:d + size]
                out["palette"] = [tuple(pal[i:i + 3]) for i in range(0, len(pal) - len(pal) % 4, 4)]
            elif cid[2:] in (b"db", b"dc"):  # AVI video chunks: either id (ffmpeg writes 'dc')
                out["frames"].append(b[d:d + size])
            off = d + size + (size & 1)

    walk(0, len(b))
    return out


def test_video_avi_raw_is_bit_exact_standard_8bit_avi(fixture_dir, tmp_path):
    """cycle 30: uncompressed AVI export. The file must be the classic
    8-bit BI_RGB + 256-grey-palette layout that ImageJ/Fiji, MATLAB and
    Windows read (DWORD-padded rows, every frame in order, pixels exact),
    and opngx must read its own file back exactly: ffmpeg's direct
    pal8->gray conversion is off by one on 36 of 256 levels."""
    from opngx import video
    from opngx.quality import build_lut
    from opngx.videosrc import VideoFrameReader, decode_range, probe_video

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    assert "avi_raw" in video.CODECS and video.CODECS["avi_raw"]["ext"] == ".avi"
    assert video.CODECS["avi_raw"]["lossless"]
    binp = str(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    m = opngx.probe(binp)
    lut = np.asarray(build_lut(m.brightness, m.contrast, m.gamma), np.uint8)
    raw = np.fromfile(binp, np.uint8)
    crop = (1, 2, 33, 21)  # width 33: rows need padding to 36 bytes
    x, y, w, h = crop
    n = 20
    exp = np.stack([lut[raw[i * m.frame_stride + 8: i * m.frame_stride + 8 + m.width * m.height]
                        .reshape(m.height, m.width)[y: y + h, x: x + w]] for i in range(n)])
    out = tmp_path / "v.avi"
    st = video.render_video(binp, str(out), count=n, crop=crop, codec="avi_raw", fps=25)
    assert st["lossless"] and st["frames_written"] == n

    # what other programs read
    a = _read_avi_bi_rgb8(str(out))
    bih = a["bih"]
    assert (bih["w"], bih["h"], bih["bpp"], bih["compression"]) == (w, h, 8, 0), bih  # h > 0: bottom-up
    assert len(a["palette"]) == 256 and all(e == (i, i, i) for i, e in enumerate(a["palette"]))
    stride = (w + 3) & ~3
    assert len(a["frames"]) == n and all(len(f) == stride * h for f in a["frames"])
    got = np.stack([np.frombuffer(f, np.uint8).reshape(h, stride)[:, :w] for f in a["frames"]])
    if bih["h"] > 0:  # bottom-up DIB
        got = got[:, ::-1]
    assert np.array_equal(got, exp)

    # what opngx reads back: the bit-exact check and the analysis source
    assert np.array_equal(video.decode_video_gray(str(out), w, h), exp)
    info = probe_video(str(out))
    assert info.lossless and info.frames == n and (info.width, info.height) == (w, h)
    assert info.camera_fps == pytest.approx(m.framerate)
    assert info.pix_fmt == "pal8" and info.palette == bytes(range(256))
    rd = VideoFrameReader(str(out), info)  # seeks: ffmpeg drops the palette, indices are mapped
    for k in (0, 7, n - 1):
        assert np.array_equal(rd.gray(k), exp[k]), k
    info.palette = None  # a pal8 source whose palette cannot be read: decoded from the start
    rd2 = VideoFrameReader(str(out), info)
    for k in (0, n - 1):
        assert np.array_equal(rd2.gray(k), exp[k]), k
    dst = tmp_path / "dec.raw"
    assert decode_range(info, 0, 1, n, str(dst)) == n
    rec = np.fromfile(dst, np.uint8).reshape(n, 8 + w * h)[:, 8:].reshape(n, h, w)
    assert np.array_equal(rec, exp)

    # the command line offers it and writes the same layout
    from opngx import cli

    cpath = tmp_path / "cli.avi"
    assert cli.main(["video", binp, "-o", str(cpath), "-c", "avi_raw", "--frames", "5",
                     "--crop", "1,2,33,21"]) == 0
    c = _read_avi_bi_rgb8(str(cpath))
    assert (c["bih"]["bpp"], c["bih"]["compression"], len(c["frames"])) == (8, 0, 5)


def _fixture_frames(fixture_dir, crop, start, n, raw_mode=False):
    from opngx.quality import build_lut

    binp = str(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    m = opngx.probe(binp)
    lut = np.arange(256, dtype=np.uint8) if raw_mode else np.asarray(build_lut(m.brightness, m.contrast, m.gamma), np.uint8)
    raw = np.fromfile(binp, np.uint8)
    x, y, w, h = crop
    return binp, np.stack([lut[raw[i * m.frame_stride + 8: i * m.frame_stride + 8 + m.width * m.height]
                               .reshape(m.height, m.width)[y: y + h, x: x + w]] for i in range(start, start + n)])


@pytest.mark.parametrize("crop", [(0, 0, 1, 1), (7, 3, 2, 5), (3, 1, 3, 7), (10, 9, 4, 4), (5, 2, 5, 9),
                                  (0, 0, 64, 48), (1, 0, 63, 1)])
def test_avi_raw_every_row_padding_and_start(fixture_dir, tmp_path, crop):
    """cycle 31: widths covering every padding case (w % 4 = 1, 2, 3, 0),
    1-pixel and 1-row frames, a start offset: the stored rows, the frame
    order and ffmpeg's reading all equal the source window."""
    from opngx import video

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    start, n = 13, 9
    binp, exp = _fixture_frames(fixture_dir, crop, start, n)
    x, y, w, h = crop
    out = tmp_path / "p.avi"
    st = video.render_video(binp, str(out), start=start, count=n, crop=crop, codec="avi_raw", fps=7)
    assert st["frames_written"] == n
    a = _read_avi_bi_rgb8(str(out))
    stride = (w + 3) & ~3
    assert (a["bih"]["w"], a["bih"]["h"], len(a["frames"])) == (w, h, n)
    assert all(len(f) == stride * h for f in a["frames"])
    # cycle 31 review: ffmpeg writes biSizeImage = w*h; the stored frames are stride*h
    assert a["bih"]["size_image"] == stride * h, a["bih"]
    got = np.stack([np.frombuffer(f, np.uint8).reshape(h, stride)[::-1, :w] for f in a["frames"]])
    assert np.array_equal(got, exp)
    assert np.array_equal(video.decode_video_gray(str(out), w, h), exp)


def _write_pal8_avi(path, frames, palette_rgb, audio_first=False):
    """An 8-bit palette AVI with an arbitrary palette, built like avi_raw."""
    import subprocess

    from opngx import video

    n, h, w = frames.shape
    hdr = bytearray(video.bmp8_header(w, h))
    hdr[54:54 + 1024] = b"".join(bytes((b, g, r, 0)) for (r, g, b) in palette_rgb)
    pad = ((w + 3) & ~3) - w
    blob = b"".join(bytes(hdr) + np.pad(f, ((0, 0), (0, pad))).tobytes() for f in frames)
    ff = video.resolve_ffmpeg()
    cmd = [ff, "-v", "error", "-y"]
    if audio_first:  # a WAVEFORMATEX 'strf' comes before the video's
        cmd += ["-f", "lavfi", "-i", "anullsrc=r=8000:cl=mono"]
    cmd += ["-f", "image2pipe", "-c:v", "bmp", "-framerate", "25", "-i", "-"]
    if audio_first:
        cmd += ["-map", "0:a", "-map", "1:v", "-shortest", "-c:a", "pcm_u8"]
    cmd += ["-vf", "vflip", "-c:v", "rawvideo", "-flipped_raw_rgb", "1", str(path)]
    subprocess.run(cmd, input=blob, check=True)


def test_pal8_avi_palettes_seek_and_decode_agree(tmp_path):
    """cycle 31: a pal8 AVI's palette is applied identically by the seeking
    preview reader, the sequential analysis decoder and the bit-exact check:
    an inverted grey palette (fast index path), a colour palette (ffmpeg's
    own grey conversion everywhere, so preview == analysed data), and an
    audio stream whose WAVEFORMATEX precedes the video format."""
    from opngx import video
    from opngx.videosrc import VideoFrameReader, avi_palette_gray, decode_range, probe_video

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    rng = np.random.default_rng(31)
    n, h, w = 60, 11, 13
    idx = rng.integers(0, 256, (n, h, w), dtype=np.uint8)
    inv = [(255 - i,) * 3 for i in range(256)]
    colour = [(i, (i * 7) % 256, 255 - i) for i in range(256)]
    cases = {"inv.avi": (inv, False), "colour.avi": (colour, False), "audio.avi": ([(i,) * 3 for i in range(256)], True)}
    for name, (pal, audio) in cases.items():
        p = tmp_path / name
        _write_pal8_avi(p, idx, pal, audio_first=audio)
        info = probe_video(str(p))
        assert info.pix_fmt == "pal8" and info.frames == n, (name, info.pix_fmt, info.frames)
        dst = tmp_path / (name + ".raw")
        assert decode_range(info, 0, 1, n, str(dst)) == n
        seq = np.fromfile(dst, np.uint8).reshape(n, 8 + w * h)[:, 8:].reshape(n, h, w)
        assert np.array_equal(video.decode_video_gray(str(p), w, h), seq), name
        rd = VideoFrameReader(str(p), info)
        for k in (0, 1, 30, 59, 2):  # 30 and 59 are past 1 s: input seeks
            assert np.array_equal(rd.gray(k), seq[k]), (name, k)
        if name == "colour.avi":
            assert avi_palette_gray(str(p)) is None and info.palette is None
        else:
            lut = np.frombuffer(avi_palette_gray(str(p)), np.uint8)
            assert np.array_equal(seq, lut[idx]), name  # the palette really is applied
            if name == "inv.avi":
                assert np.array_equal(seq, 255 - idx)


def test_avi_raw_refuses_other_containers_and_probes_its_pipeline(fixture_dir, tmp_path, monkeypatch):
    """cycle 31 review: (1) -flipped_raw_rgb exists only in the AVI muxer, so
    avi_raw written to .mov/.nut came out upside down yet 'lossless': any
    name but .avi is refused. (2) availability is the real pipeline (BMP
    input, vflip, the AVI option), not just the rawvideo encoder: an ffmpeg
    without -flipped_raw_rgb (< 4.4) must not offer the codec."""
    from opngx import cli, video

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    binp = str(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    for name in ("x.mov", "x.nut", "x.AVI.mp4", "x"):
        with pytest.raises(ValueError, match=r"\.avi"):
            video.render_video(binp, str(tmp_path / name), count=3, codec="avi_raw")
        assert not (tmp_path / name).exists(), name
    assert cli.main(["video", binp, "-o", str(tmp_path / "c.mov"), "-c", "avi_raw", "--frames", "3"]) == 1
    # the CLI reports video errors as a message + exit 1, not a traceback (was: ValueError escaped)
    assert cli.main(["video", binp, "-o", str(tmp_path / "bad.mp4"), "--crop", "0,0,999,999", "--frames", "2"]) == 1
    st = video.render_video(binp, str(tmp_path / "UPPER.AVI"), count=3, codec="avi_raw")  # case-insensitive
    assert st["frames_written"] == 3
    video._ENC_CACHE.clear()
    assert video.available_codecs()["avi_raw"]
    real = video.CODECS["avi_raw"]["args"]
    monkeypatch.setitem(video.CODECS["avi_raw"], "args",
                        lambda q, cw, ch, preset: real(q, cw, ch, preset) + ["-no_such_muxer_option", "1"])
    video._ENC_CACHE.clear()
    try:
        assert not video.available_codecs()["avi_raw"]
    finally:
        video._ENC_CACHE.clear()


def _synthetic_bin(path, w, h, n, seed=1):
    rng = np.random.default_rng(seed)
    fr = rng.integers(0, 256, (n, h, w), dtype=np.uint8)
    with open(path, "wb") as f:
        for i in range(n):
            f.write((1000 + 2000 * i).to_bytes(8, "little"))
            f.write(fr[i].tobytes())
    return fr


@pytest.mark.parametrize("w,h", [(7, 1024), (6, 512), (639, 1024), (8, 1024), (7, 1023)])
def test_avi_raw_ffmpeg_palette_packet_quirk(tmp_path, w, h):
    """cycle 32 review: when (row padding) * height == 1024, ffmpeg's AVI
    muxer takes the rawvideo packet (w*h pixels + 1024-byte palette) for
    rows that are already padded: unpadded rows + palette went into every
    frame and the header palette stayed zero, so the file decoded black yet
    was reported lossless (639x1024 is a crop of a 1280x1024 sensor). opngx
    now repairs such files in place; the controls must stay exact."""
    from opngx import video

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    n = 3
    fr = _synthetic_bin(tmp_path / "r.bin", w, h, n, seed=w * 31 + h)
    out = tmp_path / "q.avi"
    st = video.render_video(str(tmp_path / "r.bin"), str(out), mode="raw", width=w, height=h, count=n, fps=5,
                            codec="avi_raw")
    assert st["lossless"] and st["frames_written"] == n
    a = _read_avi_bi_rgb8(str(out))
    stride = (w + 3) & ~3
    assert len(a["palette"]) == 256 and all(e == (i, i, i) for i, e in enumerate(a["palette"]))
    assert len(a["frames"]) == n and all(len(f) == stride * h for f in a["frames"])
    got = np.stack([np.frombuffer(f, np.uint8).reshape(h, stride)[::-1, :w] for f in a["frames"]])
    assert np.array_equal(got, fr)
    assert np.array_equal(video.decode_video_gray(str(out), w, h), fr)


def test_avi_raw_is_checked_before_it_is_called_lossless(fixture_dir, tmp_path, monkeypatch):
    """cycle 32: every avi_raw file is checked after writing (header palette
    and the first stored frame). A writer that stores the frames wrongly -
    here simulated by dropping vflip, i.e. upside down - must fail loudly
    instead of returning lossless=True."""
    from opngx import video

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    real = video.CODECS["avi_raw"]["args"]
    monkeypatch.setitem(video.CODECS["avi_raw"], "args",
                        lambda q, cw, ch, preset: [a for a in real(q, cw, ch, preset) if a not in ("-vf", "vflip")])
    with pytest.raises(RuntimeError, match="does not hold"):
        video.render_video(str(fixture_dir / "cam_9.9" / "cam_9.9.bin"), str(tmp_path / "bad.avi"), count=4,
                           codec="avi_raw")


def test_avi_raw_cancel_before_the_first_frame(fixture_dir, tmp_path):
    """cycle 32 review: cancelling before any frame was written returned a
    cancelled result for every codec but avi_raw, which raised 'ffmpeg
    failed' (an AVI fed by an empty BMP pipe has no stream)."""
    from opngx import video

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    binp = str(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    for codec in ("ffv1", "avi_raw"):
        out = tmp_path / f"c{video.CODECS[codec]['ext']}"
        st = video.render_video(binp, str(out), count=20, codec=codec, should_cancel=lambda: True)
        assert st["cancelled"] and st["frames_written"] == 0, codec
        assert not (out.exists() and out.stat().st_size == 0), codec  # no empty husk left behind


def test_pal8_seeking_rules_png_fast_and_palette_changes(tmp_path, monkeypatch):
    """cycle 31 review: only rawvideo loses the palette when ffmpeg seeks, so
    a PNG-coded pal8 video keeps the fast seeking preview (it was decoded
    from the start); an AVI whose palette CHANGES mid-stream ('##pc' chunks)
    must not be previewed with the header palette."""
    import subprocess

    from opngx import video, videosrc
    from opngx.videosrc import VideoFrameReader, avi_palette_gray, decode_range, probe_video

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    ff = video.resolve_ffmpeg()
    rng = np.random.default_rng(7)

    def write(path, idx, pal_of_frame, vargs):
        n, h, w = idx.shape
        pad = ((w + 3) & ~3) - w
        blob = b""
        for k in range(n):
            hdr = bytearray(video.bmp8_header(w, h))
            hdr[54:54 + 1024] = pal_of_frame(k)
            blob += bytes(hdr) + np.pad(idx[k], ((0, 0), (0, pad))).tobytes()
        subprocess.run([ff, "-v", "error", "-y", "-f", "image2pipe", "-c:v", "bmp", "-framerate", "25", "-i", "-"]
                       + vargs + [str(path)], input=blob, check=True)

    grey = lambda inv: b"".join(bytes((255 - i if inv else i,) * 3 + (0,)) for i in range(256))  # noqa: E731
    seen = []
    real_run = videosrc.subprocess.run

    def spy(cmd, *a, **k):
        seen.append(list(cmd))
        return real_run(cmd, *a, **k)

    # PNG-coded pal8: the seek path, and it is exact
    idx = rng.integers(0, 256, (60, 9, 11), dtype=np.uint8)
    p = tmp_path / "png_pal8.mkv"
    write(p, idx, lambda k: grey(True), ["-c:v", "png", "-pix_fmt", "pal8"])
    info = probe_video(str(p))
    assert (info.codec, info.pix_fmt) == ("png", "pal8")
    monkeypatch.setattr(videosrc.subprocess, "run", spy)
    rd = VideoFrameReader(str(p), info)
    assert np.array_equal(rd.gray(55), 255 - idx[55])
    assert any("-ss" in c for c in seen), "PNG pal8 preview should seek"
    monkeypatch.setattr(videosrc.subprocess, "run", real_run)
    # other pal8 codecs, checked one by one (cycle 31): MSRLE keeps its palette
    # across a seek (fast path); QuickTime SMC loses it (frames came out BLACK
    # when every non-rawvideo pal8 codec was allowed to seek)
    encs = subprocess.run([ff, "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    for enc, name, must_seek in (("msrle", "msrle.avi", True), ("smc", "smc.mov", False)):
        if f" {enc} " not in encs:
            continue
        idx = rng.integers(0, 256, (90, 12, 16), dtype=np.uint8)
        p = tmp_path / name
        write(p, idx, lambda k: grey(True), ["-c:v", enc])
        info = probe_video(str(p))
        assert (info.codec, info.pix_fmt) == (enc, "pal8"), (info.codec, info.pix_fmt)
        seen.clear()
        monkeypatch.setattr(videosrc.subprocess, "run", spy)
        got = VideoFrameReader(str(p), info).gray(80)  # 3.2 s in
        monkeypatch.setattr(videosrc.subprocess, "run", real_run)
        assert np.array_equal(got, 255 - idx[80]), (name, "black" if not got.any() else "wrong")
        assert any("-ss" in c for c in seen) == must_seek, name
    # rawvideo AVI with a palette change after frame 29
    idx = rng.integers(0, 256, (60, 8, 16), dtype=np.uint8)
    p = tmp_path / "chg.avi"
    write(p, idx, lambda k: grey(k >= 30), ["-vf", "vflip", "-c:v", "rawvideo", "-flipped_raw_rgb", "1"])
    assert open(p, "rb").read().count(b"00pc") >= 1  # ffmpeg really wrote a palette change
    truth = np.where(np.arange(60)[:, None, None] < 30, idx, 255 - idx)
    info = probe_video(str(p))
    assert avi_palette_gray(str(p)) is None and info.palette is None
    dst = tmp_path / "d.raw"
    assert decode_range(info, 0, 1, 60, str(dst)) == 60
    seq = np.fromfile(dst, np.uint8).reshape(60, -1)[:, 8:].reshape(idx.shape)
    assert np.array_equal(seq, truth)
    rd = VideoFrameReader(str(p), info)
    for k in (5, 29, 30, 45, 59):
        assert np.array_equal(rd.gray(k), truth[k]), k


def test_videosrc_stream_parsing_and_palette_reader_edges(tmp_path):
    """cycle 31: the pixel format is read from ffmpeg's stream line for every
    codec family, and the palette reader never raises on odd files."""
    from opngx.videosrc import _pix_fmt_of, avi_palette_gray

    cases = {
        " ([0][0][0][0] / 0x0000), pal8, 33x21, 25 fps": "pal8",
        ", bgra, 256x4, 30 fps": "bgra",
        " (High) (avc1 / 0x31637661), yuv420p(progressive), 256x300": "yuv420p",
        " (FFV1 / 0x31564646), gray, 64x48": "gray",
        " (MPNG / 0x474E504D), gray(pc), 17x30": "gray",
        " (HQ) (apch / 0x68637061), yuv422p10le(tv, progressive), 64x48": "yuv422p10le",
        " (Baseline) (MJPG / 0x47504A4D), yuvj444p(pc, bt470bg/unknown/unknown), 64x48": "yuvj444p",
        "": "",
    }
    for rest, want in cases.items():
        assert _pix_fmt_of(rest) == want, (rest, _pix_fmt_of(rest))
    (tmp_path / "e.avi").write_bytes(b"")
    (tmp_path / "t.avi").write_bytes(b"RIFF\x10\x00\x00\x00AVI LIST")
    (tmp_path / "s.avi").write_bytes(b"RIFF\x00\x00\x00\x00AVI " + b"strf" + b"\xff" * 30)
    (tmp_path / "x.mkv").write_bytes(b"\x1a\x45\xdf\xa3" + bytes(100))
    for f in ("e.avi", "t.avi", "s.avi", "x.mkv", "missing.avi"):
        assert avi_palette_gray(str(tmp_path / f)) is None, f
    assert avi_palette_gray(str(tmp_path)) is None  # a directory


def test_metadata_json_valid_for_odd_paths_via_python(fixture_dir, tmp_path):
    """cycle 30/31: metadata.json written by the native engine through the
    Python API parses for any path, and carries the crop the studio's
    Verify reads back (v2.2.0 wrote paths unescaped)."""
    import json
    import os
    import shutil

    if os.name == "nt":
        pytest.skip("Windows file names cannot hold \\ or \"")
    from opngx._engine import load_library

    if load_library() is None:
        pytest.skip("native engine not built")
    d = tmp_path / 'we\\ird "dir"'
    d.mkdir()
    for ext in (".bin", ".footage"):
        shutil.copy(fixture_dir / "cam_9.9" / f"cam_9.9{ext}", d / f"cam_9.9{ext}")
    out = tmp_path / "o"
    st = opngx.extract(str(d / "cam_9.9.bin"), str(out), frames=3, crop=(2, 3, 20, 10), export_metadata=True)
    assert "python" not in st.backend
    m = json.loads((out / "metadata.json").read_text(encoding="utf-8"))
    assert m["source_bin"] == str(d / "cam_9.9.bin")
    assert m["crop"] == {"x": 2, "y": 3, "w": 20, "h": 10}


def test_every_codec_has_studio_text_and_cli_listing(capsys):
    """cycle 31: a codec added to CODECS shows up with help text in the
    studio and in `opngx formats` (the studio falls back to blank text)."""
    from opngx import cli, video

    assert cli.main(["formats"]) == 0
    listing = capsys.readouterr().out
    for key in video.CODECS:
        assert key in listing, key
    try:
        import PySide6  # noqa: F401
    except ImportError:
        pytest.skip("PySide6 not installed")
    from opngx.ui import video_ui

    for key in video.CODECS:
        assert video_ui._HELP.get(key) and video_ui._USE.get(key), key


def test_studio_tab_bars_have_no_stray_base_line(tmp_path, monkeypatch):
    """cycle 31 (user screenshot): a 1-px white line ran across the whole
    window through the top of the workspace tabs. QTabWidget.setDocumentMode
    (True) also turns the tab bar's drawBase on, which the stylesheet never
    styled. Checked in a dark and a light theme, on the workspace tabs and
    the module editor's file tabs, by pixels right of the last tab."""
    try:
        from PySide6 import QtGui, QtWidgets
    except ImportError:
        pytest.skip("PySide6 not installed")
    import glob
    import os as _os

    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("OPNGX_MODULES_DIR", str(tmp_path / "mods"))
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from opngx.analysis import builtin
    from opngx.ui import qt_app, themes

    module = sorted(glob.glob(_os.path.join(_os.path.dirname(builtin.__file__), "[a-z]*.py")))[0]

    def stray_rows(win, tb):
        img = win.grab().toImage()
        x = tb.mapTo(win, tb.tabRect(tb.count() - 1).topRight()).x() + 8
        top = tb.mapTo(win, tb.rect().topLeft()).y()
        assert x < img.width() - 2, "no free space right of the last tab to inspect"
        ref = QtGui.QColor(img.pixel(x, top + tb.height() // 2))
        rows = []
        for y in range(top, top + tb.height()):
            c = QtGui.QColor(img.pixel(x, y))
            if abs(c.red() - ref.red()) + abs(c.green() - ref.green()) + abs(c.blue() - ref.blue()) > 40:
                rows.append((y - top, c.name()))
        return rows

    try:
        for theme in ("Catppuccin Frappé", "Tokyo Day"):
            qt_app.apply_theme(app, theme)
            w = qt_app.MainWindow()
            try:
                w.resize(1600, 800)
                w.show()
                w.module_editor.tabs.open(module, read_only=True)
                for page, tw in ((3, w.tabs), (4, w.module_editor.tabs.tabs)):
                    w.tabs.setCurrentIndex(page)
                    app.processEvents()
                    assert tw.documentMode() and not tw.tabBar().drawBase(), (theme, page)
                    assert stray_rows(w, tw.tabBar()) == [], (theme, page, stray_rows(w, tw.tabBar()))
            finally:
                w.close()
    finally:
        qt_app.apply_theme(app, themes.DEFAULT)


def test_studio_v21_tabs_icons_and_no_hang(tmp_path, monkeypatch):
    """v2.1 studio: seven tabs in order, every new tab builds, icons render,
    the logo icon is drawn (no file lookup), and a JPEG 2000 export from a
    program without an importable __main__ falls back to threads instead of
    hanging forever."""
    try:
        from PySide6 import QtWidgets
    except ImportError:
        pytest.skip("PySide6 not installed")
    import os as _os

    _os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    monkeypatch.setenv("OPNGX_MODULES_DIR", str(tmp_path / "mods"))
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from opngx.ui import icons, logo, qt_app

    assert not logo.qicon().isNull()
    for name in icons.names():
        assert not icons.icon(name).isNull(), name
    w = qt_app.MainWindow()
    try:
        assert [w.tabs.tabText(i) for i in range(w.tabs.count())] == \
            ["Start", "Extract", "Video", "Analyze", "Editor", "Docs", "System"]
        for i in range(w.tabs.count()):
            assert not w.tabs.tabIcon(i).isNull()
        assert w.extract_btn.text() == "Extract" and not w.extract_btn.icon().isNull()
    finally:
        w.close()
    from opngx import formats

    monkeypatch.setattr(formats, "_processes_usable", lambda: False)
    binp = str(tmp_path / "x.bin")
    with open(binp, "wb") as fh:
        for i in range(10):
            fh.write(struct.pack("<Q", i) + np.full(32 * 24, i * 20, np.uint8).tobytes())
    (tmp_path / "x.footage").write_text("<x><ResolutionX>32</ResolutionX><ResolutionY>24</ResolutionY>"
                                        "<NumberOfImages>10</NumberOfImages></x>", encoding="utf-8")
    st = opngx.extract(binp, str(tmp_path / "j"), fmt="jp2", mode="raw")
    assert st.frames_written == 10


def _tiny_long_recording(tmp_path, n=100_004, w=2, h=1):
    """A recording with more than 100,000 frames, kept tiny (2x1 pixels)."""
    d = tmp_path / "long"
    d.mkdir()
    st = 8 + w * h
    buf = np.zeros((n, st), np.uint8)
    buf[:, :8] = (np.arange(n, dtype="<u8") * 200 + 1_000_000).view(np.uint8).reshape(n, 8)
    buf[:, 8:] = (np.arange(n) % 251)[:, None].astype(np.uint8)
    (d / "long.bin").write_bytes(buf.tobytes())
    (d / "long.footage").write_text(
        f"<x><Footage><ResolutionX>{w}</ResolutionX><ResolutionY>{h}</ResolutionY>"
        f"<NumberOfImages>{n}</NumberOfImages></Footage><SettingsProcessing><Brightness>49</Brightness>"
        "<Contrast>18</Contrast><Gamma>1</Gamma></SettingsProcessing></x>", encoding="utf-8")
    return str(d / "long.bin")


@pytest.mark.parametrize("path", ["native", "fallback", "webp"])
def test_output_files_sort_in_frame_order_by_name_and_by_date(tmp_path, native_available, monkeypatch, path):
    """v2.1.1 field report: extracted frames 'not sequential'. (1) names
    used a fixed 5 digits, so in a 500,000-frame recording brow_100000
    sorted between brow_10000 and brow_10001; (2) parallel writers left the
    file times out of order. Both orders must now equal frame order."""
    import glob
    import os
    import re

    if path == "native" and not native_available:
        pytest.skip("native engine not built")
    binp = _tiny_long_recording(tmp_path)
    if path == "fallback":
        import opngx.extractor as ex_mod

        monkeypatch.setattr(ex_mod, "load_library", lambda: None)
    out = tmp_path / "o"
    fmt = "webp" if path == "webp" else "png"
    # across the 5 -> 6 digit boundary, then an early range into the same run
    opngx.extract(binp, str(out), fmt=fmt, start=99_990, frames=14, jobs=4)
    opngx.extract(binp, str(out), fmt=fmt, start=9_995, frames=10, jobs=4)
    files = [f for f in glob.glob(str(out / "brow_*")) if re.search(r"_\d+\.\w+$", f)]
    num = {f: int(re.search(r"_(\d+)\.\w+$", f).group(1)) for f in files}
    assert {len(re.search(r"_(\d+)\.", os.path.basename(f)).group(1)) for f in files} == {6}
    assert sorted(files) == sorted(files, key=num.get)  # name order == frame order
    # within one run, file times follow frame order
    run2 = sorted((f for f in files if num[f] < 20_000), key=lambda f: (os.stat(f).st_mtime_ns, f))
    assert [num[f] for f in run2] == sorted(num[f] for f in run2)


def test_short_recordings_keep_timeviewers_five_digit_names(fixture_dir, tmp_path):
    out = tmp_path / "s"
    opngx.extract(str(fixture_dir / "cam_9.9" / "cam_9.9.bin"), str(out), frames=3, prefix="cam_")
    assert sorted(p.name for p in out.glob("cam_*.Png")) == ["cam_00000.Png", "cam_00001.Png", "cam_00002.Png"]


@pytest.mark.parametrize("path", ["native", "fallback"])
def test_output_folder_is_never_mixed_silently(fixture_dir, tmp_path, native_available, monkeypatch, path):
    """v2.1.1: two recordings (or two settings) written into one folder
    interleaved silently - e.g. a 5,000-frame run overwrote frames 0-4999 of
    a 50,000-frame one. Now refused unless allow_mixed=True."""
    if path == "native" and not native_available:
        pytest.skip("native engine not built")
    a = str(fixture_dir / "cam_9.9" / "cam_9.9.bin")
    b = _tiny_long_recording(tmp_path, n=50)
    if path == "fallback":
        import opngx.extractor as ex_mod

        monkeypatch.setattr(ex_mod, "load_library", lambda: None)
    out = tmp_path / "mix"
    opngx.extract(a, str(out), frames=5)
    opngx.extract(a, str(out), frames=8)  # same recording + settings: fine
    with pytest.raises(opngx.MixedOutputError, match="ANOTHER recording"):
        opngx.extract(b, str(out), frames=5)
    with pytest.raises(opngx.MixedOutputError, match="OTHER settings"):
        opngx.extract(a, str(out), frames=5, mode="raw")
    opngx.extract(b, str(out), frames=5, allow_mixed=True)
    assert (out / ".opngx-run").read_text(encoding="utf-8").count("recording=") == 1


@pytest.mark.parametrize("n_frames,width", [(10, 5), (99_999, 5), (100_000, 5), (100_001, 6), (1_000_001, 7)])
def test_frame_number_width_follows_the_recording_for_any_length(tmp_path, native_available, monkeypatch,
                                                                n_frames, width):
    """Any number of frames: the width is the digits of the LAST frame index
    (minimum 5, TimeViewer's), the same for every file of a recording and
    identical on the engine and the Python paths, so sorting by name is
    always sorting by frame."""
    import re

    from opngx import _naming

    assert _naming.name_width(n_frames) == width
    binp = _tiny_long_recording(tmp_path, n=n_frames)
    first = max(0, n_frames - 12)
    names = {}
    for path in ("native", "fallback"):
        if path == "native" and not native_available:
            continue
        if path == "fallback":
            import opngx.extractor as ex_mod

            monkeypatch.setattr(ex_mod, "load_library", lambda: None)
        out = tmp_path / path
        opngx.extract(binp, str(out), start=first, frames=12)
        opngx.extract(binp, str(out), start=0, frames=3)
        got = sorted(p.name for p in out.glob("brow_*.Png"))
        assert all(len(re.search(r"_(\d+)\.", g).group(1)) == width for g in got), got
        assert [int(g[5:5 + width]) for g in got] == sorted(int(g[5:5 + width]) for g in got)
        names[path] = got
    if len(names) == 2:
        assert names["native"] == names["fallback"]


# ---------------------------------------------------------------------------
# cycle 34: a 1,500,000-frame extraction on Windows fell to 5 frames/s at
# frame 1,254,800. NTFS gives each long-named file a unique 8.3 name, and
# past ~1 million frames in one folder the search for a free one explodes.
# Frames from LINK_FROM on are therefore written without a short name.
# ---------------------------------------------------------------------------
def _is_wine() -> bool:
    import ctypes

    return os.name == "nt" and hasattr(ctypes.windll.ntdll, "wine_get_version")


@pytest.mark.skipif(os.name != "nt", reason="8.3 short names exist only on Windows")
@pytest.mark.parametrize("switch", ["", "1"])
@pytest.mark.parametrize("path,fmt", [("native", "png"), ("native", "tif"), ("fallback", "png"), ("python", "webp")])
def test_windows_frames_past_100000_have_no_short_name(tmp_path, native_available, monkeypatch, path, fmt, switch):
    from opngx import _naming

    if path == "native" and not native_available:
        pytest.skip("no engine")
    if path == "fallback":
        import opngx.extractor as ex_mod

        monkeypatch.setattr(ex_mod, "load_library", lambda: None)
    binp = _tiny_long_recording(tmp_path, n=100_040)
    first, n = _naming.LINK_FROM - 10, 50
    kw = dict(start=first, frames=n, mode="raw", fmt=fmt, jobs=4)
    monkeypatch.setenv("OPNGX_FRAME_LINKS", "0")
    opngx.extract(binp, str(tmp_path / "plain"), **kw)
    monkeypatch.setenv("OPNGX_FRAME_LINKS", switch)
    out = tmp_path / "out"
    for run in ("new files", "re-run over them"):
        opngx.extract(binp, str(out), **kw)
        names = sorted(p.name for p in out.iterdir())
        assert names == sorted(p.name for p in (tmp_path / "plain").iterdir()), run  # nothing left behind
        frames = [x for x in names if x.startswith("brow_")]
        assert len(frames) == n
        for x in frames:
            assert (out / x).read_bytes() == (tmp_path / "plain" / x).read_bytes(), (run, x)
            assert os.stat(out / x).st_nlink == 1, (run, x)
        shown = [_naming._find(out / x) for x in frames]  # what Explorer shows
        assert [s[1] for s in shown] == [(out / x).stat().st_size for x in frames], run
        assert [b[2] - a[2] for a, b in zip(shown, shown[1:])] == [10_000] * (n - 1), run  # 1 ms apart
    if _is_wine():
        return  # Wine shows an invented short name for every long one
    if not shown[0][0]:
        assert not os.environ.get("CI"), "short names are off here: CI must test where they are on"
        pytest.skip("this volume makes no short names")
    assert all(s[0] for s in shown[:10]) and not any(s[0] for s in shown[10:]), [s[0] for s in shown]


def test_write_frame_links_replaces_and_falls_back(tmp_path, monkeypatch):
    from opngx._naming import LINK_FROM, write_frame

    links = tmp_path / "links"
    links.mkdir()
    calls = []
    real_link = os.link
    monkeypatch.setattr(os, "link", lambda a, b: (calls.append(os.path.basename(a)), real_link(a, b)))

    def put(index, blob, i=7):
        fp = tmp_path / f"brow_{index}.Png"
        write_frame(fp, blob, index, 1_600_000_000_000, i, str(links))
        assert fp.read_bytes() == blob and fp.stat().st_nlink == 1
        assert fp.stat().st_mtime_ns == (1_600_000_000_000 + i) * 1_000_000
        assert not list(links.iterdir())

    put(LINK_FROM - 1, b"plain")
    assert calls == []
    put(LINK_FROM, b"linked")
    assert calls == ["000186A0.TMP"]
    put(LINK_FROM, b"re-run")  # an existing frame is rewritten in place
    assert len(calls) == 1

    def refuse(a, b):
        raise OSError("no hard links here")

    monkeypatch.setattr(os, "link", refuse)
    put(LINK_FROM + 1, b"fallback")


# ---------------------------------------------------------------------------
# cycle 35: long renders are encoded in parts on every core. The frames of the
# finished video must be in recording order whatever order the parts end in.
# Every frame shows its own number as a 4x4 grid of black/white blocks, which
# survives lossy codecs, so the video itself says which frame is where.
# ---------------------------------------------------------------------------
def _numbered_recording(tmp_path, n, w=64, h=48):
    i = np.arange(n)
    rec = np.zeros((n, 8 + w * h), np.uint8)
    rec[:, :8] = (1000 + 200 * i).astype("<u8").view(np.uint8).reshape(n, 8)
    px = rec[:, 8:].reshape(n, h, w)
    for b in range(16):
        y, x = b // 4 * 12, b % 4 * 16
        px[:, y : y + 12, x : x + 16] = np.where((i >> b) & 1, 220, 30)[:, None, None]
    p = tmp_path / "numbered.bin"
    rec.tofile(p)
    return str(p), px


def _numbers_shown(frames):
    k = np.zeros(len(frames), int)
    for b in range(16):
        y, x = b // 4 * 12, b % 4 * 16
        k |= (frames[:, y + 3 : y + 9, x + 4 : x + 12].mean((1, 2)) > 125).astype(int) << b
    return k


@pytest.fixture
def parts_spy(monkeypatch):
    """Render with 4 encoders on any machine; records what each parallel try returned."""
    from opngx import video

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    monkeypatch.setattr(video, "_part_workers", lambda cw, ch: 4)
    monkeypatch.setattr(video, "_PART_PIXELS", 0)  # tiny test frames
    tries, real = [], video._render_parts
    monkeypatch.setattr(video, "_render_parts", lambda *a: tries.append(real(*a)) or tries[-1])
    return tries


@pytest.mark.parametrize("codec,fps", [("h264", 30), ("h264", 500), ("h265", 30), ("ffv1", 30), ("ffv1", 500),
                                       ("mjpeg", 30), ("vp9", 30), ("av1", 500)])
def test_render_in_parts_keeps_every_frame_in_order(tmp_path, monkeypatch, parts_spy, codec, fps):
    import time

    from opngx import video

    if not video.available_codecs()[codec]:
        pytest.skip(f"no {codec} encoder")
    n = 1037  # not a multiple of the parts
    binp, px = _numbered_recording(tmp_path, n + 13)
    ended, real = [], video._feed_ffmpeg

    def late_first(cmd, s0, *a, **k):
        if s0 == 0:
            time.sleep(1.0)  # the first part ends last
        r = real(cmd, s0, *a, **k)
        ended.append(s0)
        return r

    monkeypatch.setattr(video, "_feed_ffmpeg", late_first)
    out = tmp_path / "out" / ("v" + video.CODECS[codec]["ext"])
    done = []
    st = video.render_video(binp, str(out), mode="raw", width=64, height=48, codec=codec, fps=fps, start=13,
                            progress=lambda k, total: done.append((k, total)))
    assert parts_spy == [(n, 0, "")] and st["frames_written"] == n, parts_spy
    assert len(ended) == 4 and ended != sorted(ended)
    frames = video.decode_video_gray(str(out), 64, 48)
    assert list(_numbers_shown(frames)) == list(range(13, n + 13))
    if video.CODECS[codec]["lossless"]:
        assert np.array_equal(frames, px[13:])
    assert done[-1] == (n, n) and done == sorted(done)
    assert [p.name for p in out.parent.iterdir()] == [out.name]  # no parts left behind


def test_render_in_parts_never_accepts_a_wrong_join(tmp_path, monkeypatch, parts_spy):
    """Parts joined in the wrong order must be noticed, and the plain
    one-encoder render must then produce the right file."""
    from opngx import video

    binp, _ = _numbered_recording(tmp_path, 1000)
    real_run = video.subprocess.run

    def swapped(cmd, *a, **k):
        if "concat" in cmd:
            lst = Path(cmd[cmd.index("-i") + 1])
            t = lst.read_text()
            lst.write_text(t.replace("p00001", "X").replace("p00002", "p00001").replace("X", "p00002"))
        return real_run(cmd, *a, **k)

    monkeypatch.setattr(video.subprocess, "run", swapped)
    for codec in ("ffv1", "h264"):
        out = tmp_path / ("w" + video.CODECS[codec]["ext"])
        st = video.render_video(binp, str(out), mode="raw", width=64, height=48, codec=codec, fps=25)
        assert st["frames_written"] == 1000
        assert list(_numbers_shown(video.decode_video_gray(str(out), 64, 48))) == list(range(1000)), codec
    assert parts_spy == [None, None]
    with pytest.raises(RuntimeError, match="ffmpeg failed"):  # the real reason, not a parts error
        video.render_video(binp, str(tmp_path / "bad.notacontainer"), mode="raw", width=64, height=48)


def test_render_in_parts_cancel_keeps_an_unbroken_start(tmp_path, monkeypatch, parts_spy):
    from opngx import video

    binp, _ = _numbered_recording(tmp_path, 4000)
    seen = []
    out = tmp_path / "c.mkv"
    st = video.render_video(binp, str(out), mode="raw", width=64, height=48, codec="ffv1", fps=25,
                            progress=lambda k, total: seen.append(k),
                            should_cancel=lambda: bool(seen) and seen[-1] > 300)
    assert st["cancelled"] and len(parts_spy) == 1 and parts_spy[0] is not None
    if st["frames_written"]:
        got = list(_numbers_shown(video.decode_video_gray(str(out), 64, 48)))
        assert got == list(range(st["frames_written"]))
    assert not list(tmp_path.glob(".opngx-parts-*"))


def test_render_memory_does_not_grow_with_the_recording(tmp_path, monkeypatch):
    """v2.3.0 prepared n/32 frames at a time: gigabytes for 1,500,000 frames."""
    from opngx import video

    if not video.ffmpeg_available():
        pytest.skip("no ffmpeg")
    p = tmp_path / "long.bin"
    with open(p, "wb") as f:
        f.truncate(250_000 * (8 + 64 * 48))
    steps = []
    monkeypatch.setattr(video, "_feed_ffmpeg", lambda cmd, s0, s1, block, step, *a, **k: (
        steps.append((step, len(block(0, step)))), (0, 1, "stop here", b""))[1])
    with pytest.raises(RuntimeError, match="stop here"):
        video.render_video(str(p), str(tmp_path / "v.avi"), mode="raw", width=64, height=48, codec="avi_raw")
    assert steps and all(size <= 16_000_000 for _s, size in steps), steps
