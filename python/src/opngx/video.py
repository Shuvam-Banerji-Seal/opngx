"""Video rendering — stream LUT-mapped frames straight into ffmpeg.

Transformed grayscale frames are piped to ffmpeg's rawvideo input. Long
renders run several encoders at once, each on one consecutive part of the
recording, and join the parts in order (`_render_parts`); the parts live in a
hidden folder next to the output until then. The codecs are in `CODECS`
(H.264, H.265, VP9, AV1, lossless FFV1, ProRes, MJPEG, uncompressed AVI,
GIF, or a GPU H.264 encoder). The uncompressed AVI is fed as 8-bit BMPs, the
only way to give ffmpeg an exact grey palette. The ffmpeg used is the one
bundled with the studio, else one on PATH.
"""

from __future__ import annotations

import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional

from .footage import probe
from .quality import build_lut


_FFCACHE: Optional[str] = None


def resolve_ffmpeg() -> Optional[str]:
    """Find an ffmpeg executable. Checks bundled binary first, then PATH."""
    global _FFCACHE
    if _FFCACHE:
        return _FFCACHE
    import sys, os

    search_dirs = []
    _mei = getattr(sys, "_MEIPASS", None)
    if _mei:
        search_dirs.append(_mei)
    try:
        search_dirs.append(os.path.dirname(os.path.abspath(sys.executable)))
    except Exception:
        pass
    try:
        search_dirs.append(os.path.dirname(os.path.abspath(__file__)))
    except Exception:
        pass
    import glob as _g

    for _d in search_dirs:
        for _name in (
            "_bundled_ffmpeg.exe",
            "_bundled_ffmpeg",
            "_ffmpeg.exe",
            "_ffmpeg",
        ):
            _cand = os.path.join(_d, _name)
            if os.path.isfile(_cand):
                _FFCACHE = _cand
                return _FFCACHE
    # glob fallback: any file starting with _bundled_ffmpeg or _ffmpeg
    for _d in search_dirs:
        try:
            for _pat in ("_bundled_ffmpeg*", "_ffmpeg*"):
                for _cand in _g.glob(os.path.join(_d, _pat)):
                    if os.path.isfile(_cand):
                        _FFCACHE = _cand
                        return _FFCACHE
        except Exception:
            pass
    # PyInstaller imageio_ffmpeg hook puts the binary at
    # _MEIPASS/imageio_ffmpeg/binaries/ffmpeg-*.exe
    if _mei:
        _iio_bin = os.path.join(_mei, "imageio_ffmpeg", "binaries")
        try:
            for _f in os.listdir(_iio_bin):
                if "ffmpeg" in _f.lower() and (_f.endswith(".exe") or not "." in _f):
                    _cand = os.path.join(_iio_bin, _f)
                    if os.path.isfile(_cand):
                        _FFCACHE = _cand
                        return _FFCACHE
        except Exception:
            pass
    # also check the module dir's imageio_ffmpeg subpath
    try:
        _mod_dir = os.path.dirname(os.path.abspath(__file__))
        _iio_bin2 = os.path.join(_mod_dir, "imageio_ffmpeg", "binaries")
        for _f in os.listdir(_iio_bin2):
            if "ffmpeg" in _f.lower() and (_f.endswith(".exe") or not "." in _f):
                _cand = os.path.join(_iio_bin2, _f)
                if os.path.isfile(_cand):
                    _FFCACHE = _cand
                    return _FFCACHE
    except Exception:
        pass
    exe = shutil.which("ffmpeg")
    if exe:
        _FFCACHE = exe
        return _FFCACHE
    try:
        import imageio_ffmpeg

        c = imageio_ffmpeg.get_ffmpeg_exe()
        if c and Path(c).exists():
            _FFCACHE = c
            return _FFCACHE
    except Exception:
        pass
    return None


def ffmpeg_available() -> bool:
    return resolve_ffmpeg() is not None


def _popen_kwargs() -> dict:
    """No console window for ffmpeg when started from the windowed studio."""
    from ._proc import no_window

    return no_window()


# --------------------------------------------------------------------------
# Codecs (v2.1). Each entry: container, encoder, whether it is lossless for
# 8-bit grey input, the quality knob (name, default, range, better-is) and a
# function building the encoder arguments for a quality value.
# --------------------------------------------------------------------------
def _even_pad(cw: int, ch: int) -> list:
    # 4:2:0 codecs need even sizes: pad ONE black row/column, never trim
    return ["-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2:0:0:black"] if (cw % 2 or ch % 2) else []


CODECS: dict[str, dict[str, Any]] = {
    "h264": dict(label="H.264 MP4 (plays everywhere)", ext=".mp4", encoder="libx264", parts=True, lossless=False,
                 knob=("CRF", 18, 0, 51, "lower"),
                 args=lambda q, cw, ch, preset: _even_pad(cw, ch) + ["-c:v", "libx264", "-preset", preset, "-crf", str(q),
                                                                     "-pix_fmt", "yuv420p", "-movflags", "+faststart"]),
    "h265": dict(label="H.265/HEVC MP4 (about half the size of H.264)", ext=".mp4", encoder="libx265", parts=True, lossless=False,
                 knob=("CRF", 22, 0, 51, "lower"),
                 args=lambda q, cw, ch, preset: _even_pad(cw, ch) + ["-c:v", "libx265", "-preset", preset, "-crf", str(q),
                                                                     "-pix_fmt", "yuv420p", "-tag:v", "hvc1",
                                                                     "-x265-params", "log-level=error", "-movflags", "+faststart"]),
    "vp9": dict(label="VP9 WebM (open, for the web)", ext=".webm", encoder="libvpx-vp9", parts=True, lossless=False,
                knob=("CRF", 30, 0, 63, "lower"),
                args=lambda q, cw, ch, preset: _even_pad(cw, ch) + ["-c:v", "libvpx-vp9", "-crf", str(q), "-b:v", "0",
                                                                    "-row-mt", "1", "-deadline", "good", "-cpu-used", "2",
                                                                    "-pix_fmt", "yuv420p"]),
    "av1": dict(label="AV1 MKV (smallest, slow to encode)", ext=".mkv", encoder="libaom-av1", parts=True, lossless=False,
                knob=("CRF", 30, 0, 63, "lower"),
                args=lambda q, cw, ch, preset: _even_pad(cw, ch) + ["-c:v", "libaom-av1", "-crf", str(q), "-b:v", "0",
                                                                    "-cpu-used", "6", "-row-mt", "1", "-pix_fmt", "yuv420p"]),
    "ffv1": dict(label="FFV1 MKV (lossless, bit-exact archive)", ext=".mkv", encoder="ffv1", parts=True, lossless=True,
                 knob=None,
                 args=lambda q, cw, ch, preset: ["-c:v", "ffv1", "-level", "3", "-g", "1", "-slices", "16",
                                                 "-slicecrc", "1", "-pix_fmt", "gray"]),
    "prores": dict(label="ProRes 422 HQ MOV (video editors)", ext=".mov", encoder="prores_ks", lossless=False,
                   knob=None,
                   args=lambda q, cw, ch, preset: _even_pad(cw, ch) + ["-c:v", "prores_ks", "-profile:v", "3",
                                                                       "-pix_fmt", "yuv422p10le", "-vendor", "apl0"]),
    "mjpeg": dict(label="Motion-JPEG AVI (frame-accurate, old software)", ext=".avi", encoder="mjpeg", parts=True, lossless=False,
                  knob=("q", 2, 2, 31, "lower"),
                  args=lambda q, cw, ch, preset: ["-c:v", "mjpeg", "-q:v", str(q), "-pix_fmt", "yuvj444p"]),
    # cycle 30: the classic 8-bit BI_RGB + grey-palette AVI that ImageJ/Fiji,
    # MATLAB ('Grayscale AVI') and Windows read. ffmpeg cannot make an exact
    # grey palette from grey input (its pal8 conversion is lossy), so frames
    # go in as 8-bit BMPs that carry the identity palette (input="bmp").
    "avi_raw": dict(label="Uncompressed AVI (lossless, bit-exact; ImageJ, MATLAB)", ext=".avi", encoder="rawvideo",
                    lossless=True, knob=None, input="bmp",
                    # -flipped_raw_rgb exists only in the AVI muxer: written to
                    # .mov/.nut the frames came out upside down yet "lossless"
                    # (cycle 31 review), so only .avi names are accepted
                    require_ext=".avi",
                    # bottom-up rows (positive biHeight): the conventional DIB
                    # layout every AVI reader handles; ffmpeg's default is top-down.
                    # -flipped_raw_rgb only changes the header's sign, so the
                    # rows are flipped by vflip (checked by an independent
                    # parser in the tests: without vflip every frame is upside down)
                    args=lambda q, cw, ch, preset: ["-vf", "vflip", "-c:v", "rawvideo", "-flipped_raw_rgb", "1"]),
    "gif": dict(label="Animated GIF (slides, chat; 256 greys)", ext=".gif", encoder="gif", lossless=True,
                knob=None,
                args=lambda q, cw, ch, preset: ["-c:v", "gif", "-pix_fmt", "gray", "-loop", "0"]),
    "h264_gpu": dict(label="H.264 MP4 on the GPU (NVIDIA / Intel / AMD)", ext=".mp4", encoder=None, lossless=False,
                     knob=("QP", 20, 0, 51, "lower"), args=None),
}

_GPU_ENCODERS = ("h264_nvenc", "h264_qsv", "h264_amf", "h264_mf")
_ENC_CACHE: dict = {}


def _encoder_works(enc: str) -> bool:
    """Encode 8 tiny frames with `enc` to /dev/null: listed encoders can
    still fail (no GPU, no driver), so test them for real, once."""
    if enc in _ENC_CACHE:
        return _ENC_CACHE[enc]
    ff = resolve_ffmpeg()
    ok = False
    if ff:
        try:
            r = subprocess.run([ff, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                                "color=gray:s=256x256:d=0.3", "-frames:v", "8", "-c:v", enc, "-f", "null", "-"],
                               capture_output=True, timeout=30, **_popen_kwargs())
            ok = r.returncode == 0
        except Exception:  # noqa: BLE001
            ok = False
    _ENC_CACHE[enc] = ok
    return ok


def gpu_encoder() -> Optional[str]:
    """The first working hardware H.264 encoder, or None."""
    for enc in _GPU_ENCODERS:
        if _encoder_works(enc):
            return enc
    return None


def _input_args(codec: str, cw: int, ch: int, fps) -> list:
    """ffmpeg's input side of a render: raw grey frames, or 8-bit BMPs for a
    codec fed that way (avi_raw). One definition for the render and the probe."""
    if CODECS[codec].get("input") == "bmp":
        return ["-f", "image2pipe", "-c:v", "bmp", "-framerate", str(fps), "-i", "-"]
    return ["-f", "rawvideo", "-pix_fmt", "gray", "-s", f"{cw}x{ch}", "-r", str(fps), "-i", "-"]


def _pipeline_works(codec: str) -> bool:
    """Run the codec's REAL command on 2 tiny frames into a temporary file,
    once. Needed where the encoder alone proves nothing: avi_raw also needs
    the bmp decoder, vflip and the AVI muxer's -flipped_raw_rgb (FFmpeg 4.4+)."""
    key = ("pipeline", codec)
    if key in _ENC_CACHE:
        return _ENC_CACHE[key]
    import os
    import tempfile

    ff, ok = resolve_ffmpeg(), False
    if ff:
        c, w, h = CODECS[codec], 5, 3
        frame = bmp8_header(w, h) + bytes(((w + 3) & ~3) * h)
        try:
            with tempfile.TemporaryDirectory(prefix="opngx_probe_") as td:
                out = os.path.join(td, "probe" + c["ext"])
                cmd = [ff, "-hide_banner", "-loglevel", "error", "-y"] + _input_args(codec, w, h, 5)
                cmd += c["args"](None, w, h, "medium") + [out]
                r = subprocess.run(cmd, input=frame * 2, capture_output=True, timeout=30, **_popen_kwargs())
                ok = r.returncode == 0 and os.path.getsize(out) > 0
        except Exception:  # noqa: BLE001
            ok = False
    _ENC_CACHE[key] = ok
    return ok


def available_codecs() -> dict[str, bool]:
    """{codec key: usable with this ffmpeg}. Encoders are probed once."""
    out = {}
    for key, c in CODECS.items():
        if key == "h264_gpu":
            out[key] = gpu_encoder() is not None
        elif c.get("input") == "bmp":
            out[key] = _pipeline_works(key)
        else:
            out[key] = _encoder_works(c["encoder"])
    return out


def codec_args(codec: str, quality: Optional[int], cw: int, ch: int, preset: str = "medium") -> list:
    c = CODECS[codec]
    if codec == "h264_gpu":
        enc = gpu_encoder()
        if not enc:
            raise RuntimeError("no working GPU H.264 encoder (NVENC / Quick Sync / AMF / MediaFoundation)")
        q = c["knob"][1] if quality is None else int(quality)
        rc = {"h264_nvenc": ["-rc", "constqp", "-qp", str(q)], "h264_qsv": ["-global_quality", str(q)],
              "h264_amf": ["-rc", "cqp", "-qp_i", str(q), "-qp_p", str(q)], "h264_mf": ["-quality", "100"]}[enc]
        return _even_pad(cw, ch) + ["-c:v", enc] + rc + ["-pix_fmt", "yuv420p" if enc != "h264_qsv" else "nv12",
                                                       "-movflags", "+faststart"]
    q = None if c["knob"] is None else (c["knob"][1] if quality is None else int(quality))
    return c["args"](q, cw, ch, preset)


def bmp8_header(width: int, height: int) -> bytes:
    """Header of an 8-bit top-down BMP with the identity grey palette, for
    frames of `width` x `height` whose rows are padded to 4 bytes. Feeding
    frames as these BMPs is how `avi_raw` gets an exact grey palette."""
    import struct

    stride = (int(width) + 3) & ~3
    img = stride * int(height)
    off = 14 + 40 + 1024
    pal = b"".join(bytes((i, i, i, 0)) for i in range(256))
    return (b"BM" + struct.pack("<IHHI", off + img, 0, 0, off)
            + struct.pack("<IiiHHIIiiII", 40, int(width), -int(height), 1, 8, 0, img, 2835, 2835, 256, 256) + pal)


_GREY_PAL_FILE = b"".join(bytes((i, i, i, 0)) for i in range(256))     # RGBQUADs in the header
_GREY_PAL_PACKET = b"".join(bytes((i, i, i, 255)) for i in range(256))  # ffmpeg's in-packet palette


def _finish_avi_raw(path: str, w: int, h: int, first_frame: bytes, frames: int) -> None:
    """Make an avi_raw file right, then check it before it is called lossless.

    ffmpeg's rawvideo encoder sends each 8-bit palette frame as w*h pixel
    bytes + a 1024-byte palette. When (row padding) * h == 1024 that packet
    has exactly the size of a padded frame, and the AVI muxer stores it as
    if it were one: every frame chunk holds the UNPADDED rows followed by the
    palette, and the header palette stays zero (black, scrambled frames; e.g.
    a 639x1024 crop). Such a file is repaired in place - the chunk sizes do
    not change, so the indexes stay valid. Every file is then checked (grey
    header palette, first stored frame == first frame sent) and a mismatch
    raises instead of returning a 'lossless' file that is not (cycle 32)."""
    from .videosrc import avi_frame_chunks, avi_video_format

    stride = (w + 3) & ~3
    frame_bytes = stride * h
    fmt = avi_video_format(path)
    if fmt is None:
        raise RuntimeError(f"the uncompressed AVI does not hold a readable video stream: {path}")
    off, strf, _pc = fmt
    pal_off = off + 40
    if strf[40:40 + 1024] == bytes(1024) and (stride - w) * h == 1024:
        chunks = list(avi_frame_chunks(path))
        with open(path, "r+b") as fh:
            for co, cs in chunks:  # check every chunk before changing any
                fh.seek(co + w * h)
                if cs != frame_bytes or fh.read(1024) != _GREY_PAL_PACKET:
                    raise RuntimeError(f"the uncompressed AVI does not hold the expected frames (chunk at {co})")
            for co, _cs in chunks:
                fh.seek(co)
                rows = fh.read(w * h)
                fh.seek(co)
                fh.write(b"".join(rows[r * w:(r + 1) * w] + bytes(stride - w) for r in range(h)))
            fh.seek(pal_off)
            fh.write(_GREY_PAL_FILE)
        strf = strf[:40] + _GREY_PAL_FILE + strf[40 + 1024:]
    _fix_avi_size_image(path, frame_bytes)
    # the check: header palette, then the first stored frame (bottom-up rows)
    bad = strf[40:40 + 1024] != _GREY_PAL_FILE
    if not bad:
        walk = avi_frame_chunks(path)
        co, cs = next(walk, (None, 0))
        walk.close()  # closes the file now (Windows keeps open files locked)
        with open(path, "rb") as fh:
            fh.seek(co or 0)
            stored = fh.read(cs) if co is not None else b""
        want = b"".join(first_frame[r * stride:(r + 1) * stride] for r in range(h - 1, -1, -1))
        bad = cs != frame_bytes or stored != want
    if bad:
        raise RuntimeError(f"the uncompressed AVI written by ffmpeg does not hold the frames sent to it "
                           f"({w}x{h}); please report this with your ffmpeg version: {path}")


def _fix_avi_size_image(path: str, frame_bytes: int) -> None:
    """ffmpeg writes biSizeImage = width*height for an 8-bit AVI, but the
    stored frames are DWORD-padded rows (stride*height). Readers that trust
    the field would misread widths that are not a multiple of 4: set it to
    the real frame size (cycle 31 review). Only an 8-bit BI_RGB header whose
    field is plainly the unpadded size is touched."""
    from .videosrc import avi_video_format

    fmt = avi_video_format(path)
    if fmt is None:
        return
    off, strf, _pc = fmt
    if len(strf) < 40:
        return
    w = int.from_bytes(strf[4:8], "little", signed=True)
    h = int.from_bytes(strf[8:12], "little", signed=True)
    bpp, comp = int.from_bytes(strf[14:16], "little"), int.from_bytes(strf[16:20], "little")
    size = int.from_bytes(strf[20:24], "little")
    if bpp != 8 or comp != 0 or size == frame_bytes or size not in (0, abs(w) * abs(h)):
        return
    with open(path, "r+b") as fh:
        fh.seek(off + 20)
        fh.write(int(frame_bytes).to_bytes(4, "little"))


def decode_video_gray(path: str, width: int, height: int) -> "Any":
    """Decode a video back to (frames, height, width) uint8 grey with the
    same ffmpeg - used to prove the lossless codecs are bit-exact."""
    import numpy as np

    from .videosrc import gray_filters, stream_pix_fmt

    ff = resolve_ffmpeg()
    r = subprocess.run([ff, "-v", "error", "-i", str(path)] + gray_filters(stream_pix_fmt(str(path)))
                       + ["-f", "rawvideo", "-pix_fmt", "gray", "-"],
                       capture_output=True, check=True, **_popen_kwargs())
    a = np.frombuffer(r.stdout, np.uint8)
    return a.reshape(-1, height, width)


def resolve_transform(
    meta,
    mode: str = "reference",
    brightness: Optional[float] = None,
    contrast: Optional[float] = None,
    gamma: Optional[float] = None,
) -> tuple[float, float, float]:
    """The (B, C, G) a mode resolves to — one rule for previews, video and
    extraction. `None` means "from this recording's .footage" in reference
    mode and the identity value in custom mode."""
    b, c, g = brightness, contrast, gamma
    if mode == "raw":
        return 0.0, 0.0, 1.0
    if mode == "custom":
        return (
            0.0 if b is None else float(b),
            0.0 if c is None else float(c),
            1.0 if not g else float(g),
        )
    return (
        float(meta.brightness if b is None else b),
        float(meta.contrast if c is None else c),
        float(meta.gamma if g is None else g),
    )


def read_frame_gray(
    bin_path: str,
    meta,
    index: int,
    mode: str = "reference",
    brightness: Optional[float] = None,
    contrast: Optional[float] = None,
    gamma: Optional[float] = None,
) -> bytes:
    """Decode one frame into LUT-mapped grayscale bytes (for previews)."""
    b, c, g = resolve_transform(meta, mode, brightness, contrast, gamma)
    lut = bytes(build_lut(b, c, g))
    with open(bin_path, "rb") as f:
        f.seek(index * meta.frame_stride + 8)
        buf = f.read(meta.width * meta.height)
    return buf.translate(lut)


class FrameReader:
    """Random-access frame decoder for interactive previews (cycle 23).

    The studio used to reopen the multi-GB .bin and rebuild the LUT for
    every scrub step. This keeps one read-only memmap per recording and a
    small LUT cache, so scrubbing costs one strided copy plus one gather.
    """

    def __init__(self, meta) -> None:
        import numpy as np

        self.meta = meta
        self.width, self.height = int(meta.width), int(meta.height)
        self.frames = int(meta.capacity_frames)
        self._np = np
        self._mm = None
        if self.frames > 0 and self.width > 0 and self.height > 0:
            self._mm = np.memmap(
                meta.bin_path,
                dtype=np.uint8,
                mode="r",
                shape=(self.frames, int(meta.frame_stride)),
            )
        self._luts: dict[tuple[float, float, float], Any] = {}

    def lut(self, mode="reference", brightness=None, contrast=None, gamma=None):
        key = resolve_transform(self.meta, mode, brightness, contrast, gamma)
        lut = self._luts.get(key)
        if lut is None:
            if len(self._luts) > 32:
                self._luts.clear()
            lut = self._np.asarray(build_lut(*key), dtype=self._np.uint8)
            self._luts[key] = lut
        return lut

    def raw(self, index: int):
        """(H, W) uint8 view of the untransformed sensor bytes."""
        if self._mm is None:
            raise ValueError("recording has no decodable frames")
        index = max(0, min(int(index), self.frames - 1))
        return self._mm[index, 8 : 8 + self.width * self.height].reshape(
            self.height, self.width
        )

    def gray(self, index: int, crop=None, **transform):
        """Contiguous (h, w) uint8 frame through the resolved LUT, optionally
        restricted to an (x, y, w, h) crop."""
        px = self.raw(index)
        if crop:
            x, y, w, h = crop
            px = px[y : y + h, x : x + w]
        return self._np.take(self.lut(**transform), px)

    def close(self) -> None:
        self._mm = None


# --------------------------------------------------------------------------
# Rendering on every core (cycle 35)
#
# One encoder cannot fill a modern processor with small frames: measured on 16
# threads, H.264 kept 3-6 of them busy, VP9 and AV1 about 2. So a long render is
# cut into consecutive parts; every worker encodes one part with its own
# single-threaded ffmpeg and takes the next part as soon as it is done. The
# parts are joined by number, never by the order they finished in, and the
# joined file is compared with the parts before it is accepted.
# --------------------------------------------------------------------------
# A part must be worth starting an encoder for (~50 ms): at least x264/x265's
# own keyframe distance, so parts add no size, and 8 million pixels.
_PART_MIN, _PART_PIXELS = 250, 8_000_000


def _feed_ffmpeg(cmd, s0, s1, block, step, cancel_now, on_frames=None, total=0, ahead=3):
    """Run one ffmpeg on frames s0..s1, fed in order. Returns (frames fed,
    exit code, its messages, the first block's bytes)."""
    import tempfile
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor

    # stderr goes to a temp file: a PIPE nobody reads until the end blocks
    # ffmpeg (and so this writer) once it holds ~64 KB of messages
    errf = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=errf, **_popen_kwargs())
    written, head = 0, b""
    ranges = iter([(a, min(a + step, s1)) for a in range(s0, s1, step)])
    try:
        # `ahead` blocks are prepared while this thread writes; the deque
        # hands them over in frame order whatever order they finish in
        with ThreadPoolExecutor(max_workers=max(1, ahead)) as ex:
            waiting = deque()

            def more():
                r = next(ranges, None)
                if r is not None:
                    waiting.append((r, ex.submit(block, *r)))

            for _ in range(ahead + 1):
                more()
            while waiting and not cancel_now():
                (a, b), fut = waiting.popleft()
                data = fut.result()
                more()
                if not written:
                    head = data
                try:
                    proc.stdin.write(data)
                except (BrokenPipeError, OSError):
                    # ffmpeg exited early (bad output path/container, read-only
                    # folder...): stop feeding and report ITS message instead
                    # of "Broken pipe" / "[Errno 22] Invalid argument"
                    break
                written += b - a
                if on_frames:
                    on_frames(written, total)
    finally:
        try:
            proc.stdin.close()
        except Exception:  # noqa: BLE001 - the pipe may already be broken
            pass
        # no timeout: slow codecs (AV1, VP9) legitimately need minutes to
        # flush after the last frame; the old 60 s limit raised mid-flush
        rc = proc.wait()
        errf.seek(0)
        err = errf.read().decode(errors="replace")[-800:]
        errf.close()
    return written, rc, err, head


def _part_workers(cw: int, ch: int) -> int:
    """How many encoders to run at once: one per core, but never more than
    half of the free memory holds (measured: up to ~90 MB + 230 bytes/pixel)."""
    import os

    from .sysmon import mem_available

    cores = os.cpu_count() or 1
    free = mem_available()
    return min(cores, int(free / 2 // (90e6 + 230 * cw * ch))) if free else min(cores, 4)


class _Packets:
    """The video packets of a file in stored order, read back by ffmpeg
    without decoding: display time and size + checksum of each."""

    def __init__(self, path: str):
        self.tb = 0.0  # seconds per timestamp unit
        self._p = subprocess.Popen([resolve_ffmpeg(), "-v", "error", "-i", path, "-map", "0:v:0", "-c", "copy",
                                    "-f", "framecrc", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                   bufsize=1 << 20, **_popen_kwargs())
        self._lines = self._packet_lines()

    def _packet_lines(self):
        for line in self._p.stdout:  # "stream, dts, pts, duration, size, checksum[, ...]"
            if not line.startswith(b"#"):
                yield line
            elif line.startswith(b"#tb"):
                num, den = line.split(b":")[1].split(b"/")
                self.tb = int(num) / int(den)

    def take(self, k=None):
        """(timestamps, digest of sizes and checksums) of the next k packets."""
        import hashlib
        from itertools import islice

        rows = [ln.split(b",", 6) for ln in islice(self._lines, k)]
        what = b"".join([r[4] + r[5].strip() for r in rows])
        return [int(r[2]) for r in rows], hashlib.sha1(what).digest()

    def close(self) -> None:
        self._p.stdout.close()
        self._p.wait()


def _fingerprint(path: str):
    """(packets, digest) of one part."""
    r = _Packets(path)
    try:
        times, digest = r.take()
    finally:
        r.close()
    return len(times), digest


def _joined_in_order(joined: str, parts: list, fps) -> bool:
    """True only if `joined` holds every part's packets, in the parts' order,
    and frame k is shown at k/fps. `parts` = the parts' _fingerprint()s."""
    r, first = _Packets(joined), 0
    try:
        for frames, digest in parts:
            times, got = r.take(frames)
            if len(times) != frames or got != digest:
                return False
            times.sort()  # B-frames are stored out of display order
            if any(abs(t * r.tb - j / fps) > 1.5 * r.tb + 1e-6 for j, t in enumerate(times, first)):
                return False
            first += frames
        return not r.take(1)[0]
    finally:
        r.close()


def _render_parts(cmd, codec, out, fps, n, cw, ch, block, step, progress, cancel_now):
    """Encode frames 0..n in parts on all cores and join them into `out`.
    Returns (frames written, exit code, messages), or None when one encoder
    should do the whole render: a short one, too little memory, or anything
    unexpected - the plain path then produces the file or the real error."""
    import os
    import shutil as _sh
    import tempfile
    from concurrent.futures import ThreadPoolExecutor, wait

    workers = _part_workers(cw, ch)
    n_parts = min(n // max(_PART_MIN, _PART_PIXELS // (cw * ch)), workers * 4)
    if workers < 2 or n_parts < 4:
        return None
    if n_parts > workers:  # whole rounds: no last round with one part and idle cores
        n_parts -= n_parts % workers
    try:
        tmp = tempfile.mkdtemp(prefix=".opngx-parts-", dir=os.path.dirname(os.path.abspath(out)))
    except OSError:
        return None
    ext = os.path.splitext(out)[1]
    edges = [i * n // n_parts for i in range(n_parts + 1)]
    names = [f"p{i:05d}{ext}" for i in range(n_parts)]  # numbered by position in the recording
    one = ["-threads", "1"]
    if codec == "h265":  # x265 has its own thread pools
        i = cmd.index("-x265-params") + 1
        cmd = cmd[:i] + [cmd[i] + ":pools=none:frame-threads=1"] + cmd[i + 1 :]
    fed = [0] * n_parts
    failed = threading.Event()

    def encode(i: int):
        if failed.is_set() or cancel_now():
            return 0, None

        def on_frames(k, _total):
            fed[i] = k

        path = os.path.join(tmp, names[i])
        w, rc, _err, _head = _feed_ffmpeg(
            cmd[:-1] + one + [path], edges[i], edges[i + 1], block, step,
            lambda: failed.is_set() or cancel_now(), on_frames, ahead=1)
        mark = _fingerprint(path) if w and not rc else (0, b"")  # here, so all cores share the reading
        if rc or mark[0] != w or (w < edges[i + 1] - edges[i] and not cancel_now()):
            failed.set()
        return w, mark

    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            try:
                futs = [ex.submit(encode, i) for i in range(n_parts)]
                left, shown = set(futs), 0
                while left:
                    _d, left = wait(left, timeout=0.1)
                    now = sum(fed)
                    if progress and now > shown:
                        shown = now
                        progress(now, n)
                res = [f.result() for f in futs]
            except BaseException:
                failed.set()  # let the running encoders end before raising
                raise
        if failed.is_set():
            return None
        # a cancelled render keeps the frames from the start up to the first gap
        good = []
        for i, (w, mark) in enumerate(res):
            if w:
                good.append((names[i], mark))
            if w < edges[i + 1] - edges[i]:
                break
        if not good:
            return 0, 0, ""
        lst = os.path.join(tmp, "parts.txt")
        with open(lst, "w", encoding="ascii") as f:
            f.write("ffconcat version 1.0\n")
            for name, (w, _digest) in good:
                f.write(f"file {name}\nduration {w / fps:.9f}\n")
        # auto_convert 0: copy every packet untouched (ffmpeg would otherwise
        # repeat H.264's headers at each joint)
        join = [cmd[0], "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-auto_convert", "0",
                "-i", lst, "-map", "0:v:0", "-c", "copy"]
        for opt in ("-movflags", "-tag:v", "-vendor", "-metadata"):
            if opt in cmd:
                join += [opt, cmd[cmd.index(opt) + 1]]
        r = subprocess.run(join + [out], capture_output=True, **_popen_kwargs())
        if r.returncode or not _joined_in_order(out, [fp for _name, fp in good], fps):
            return None
        return sum(w for _name, (w, _digest) in good), 0, ""
    except (OSError, RuntimeError, ValueError):
        return None
    finally:
        _sh.rmtree(tmp, ignore_errors=True)


def render_video(
    bin_path: str,
    out_path: str,
    *,
    mode: str = "reference",
    brightness: Optional[float] = None,
    contrast: Optional[float] = None,
    gamma: Optional[float] = None,
    width: int = 0,
    height: int = 0,
    start: int = 0,
    count: Optional[int] = None,
    fps: int = 30,
    crf: Optional[int] = None,
    preset: str = "medium",
    codec: str = "h264",
    crop: Optional[tuple[int, int, int, int]] = None,
    progress: Optional[Callable[[int, int], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    footage: Optional[str] = None,
) -> dict:
    """Render a range of frames into a video with the same verified
    transform as image extraction. `codec` is a key of CODECS (default
    H.264); `crf` is that codec's quality value (CRF, q or QP - see the
    codec's knob), None = its default. Returns stats."""
    if codec not in CODECS:
        raise ValueError(f"unknown codec '{codec}' (choose from {', '.join(CODECS)})")
    need = CODECS[codec].get("require_ext")
    if need and Path(out_path).suffix.lower() != need:
        raise ValueError(f"the {CODECS[codec]['label'].split(' (')[0]} export must be written to a {need} file, "
                         f"not '{Path(out_path).name}'")
    if not ffmpeg_available():
        raise RuntimeError(
            "ffmpeg was not found on PATH — required for video rendering.\n"
            "Install it (e.g. 'winget install ffmpeg' / 'pacman -S ffmpeg') "
            "and try again."
        )

    meta = probe(bin_path, footage)
    if width and height:
        meta.width = int(width)
        meta.height = int(height)
        meta.frame_stride = 8 + meta.width * meta.height
        meta.capacity_frames = meta.file_size // meta.frame_stride
    if meta.width == 0 or meta.height == 0:
        raise ValueError("unknown geometry; a .footage sidecar is required")

    b, c, g = resolve_transform(meta, mode, brightness, contrast, gamma)
    import numpy as np

    lut = bytes(build_lut(b, c, g))

    # region of interest (cycle 22): the MP4 must carry the SAME window the
    # PNGs do, or the two outputs of one run disagree.
    W, H = int(meta.width), int(meta.height)
    if crop is None:
        cx = cy = cw = ch = 0
    else:
        cx, cy, cw, ch = (int(v) for v in crop)
    if cw == 0:
        cw = W - cx
    if ch == 0:
        ch = H - cy
    if cx < 0 or cy < 0 or cw < 1 or ch < 1 or cx + cw > W or cy + ch > H:
        raise ValueError(
            f"crop {cx},{cy} {cw}x{ch} does not fit inside the {W}x{H} frame"
        )

    n = count if count is not None else meta.capacity_frames - start
    n = max(0, min(n, meta.capacity_frames - start))
    if n == 0:
        raise ValueError("empty frame range")

    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    # CRITICAL: use the RESOLVED ffmpeg (bundled _MEIPASS copy, app dir,
    # or PATH). Passing the bare name "ffmpeg" made Windows fail with
    # WinError 2 "The system cannot find the file specified" whenever the
    # user had no ffmpeg on PATH — even though the installer bundles one.
    ffmpeg_bin = resolve_ffmpeg()
    if not ffmpeg_bin:
        raise RuntimeError(
            "ffmpeg was not found (bundled copy missing and not on PATH).\n"
            "Reinstall opngx, or install ffmpeg and try again."
        )
    bmp_in = CODECS[codec].get("input") == "bmp"
    if bmp_in:  # avi_raw: 8-bit BMPs carrying the identity grey palette
        bmp_hdr, bmp_pad = bmp8_header(cw, ch), ((cw + 3) & ~3) - cw
    cmd = [ffmpeg_bin, "-y", "-loglevel", "error"] + _input_args(codec, cw, ch, fps)
    # 4:2:0 codecs need even dimensions; a hand-dragged crop is odd half the
    # time and ffmpeg refused it outright (cycle 23): codec_args pads ONE
    # black column/row rather than trimming, so every selected pixel is kept.
    cmd += codec_args(codec, crf, cw, ch, preset)
    # v2.2: the camera rate and the true picture size travel with the video,
    # so analysing it later gets real seconds (not the playback rate) and
    # drops the padding row/column of an odd crop
    from .videosrc import export_tag

    cam = next((float(v) for v in (meta.framerate, meta.framerate_real) if v and v > 0), 0.0)
    if cam > 0:
        cmd += ["-metadata", "comment=" + export_tag(cam, cw, ch, start)]
    cmd += [str(out)]
    # A read-only memmap viewed as (frames, stride) turns the crop into one
    # strided slice + one bytes.translate per block; v1.7.0 built every
    # cropped frame from `ch` separate Python byte slices (cycle 23).
    frames_arr = np.memmap(bin_path, dtype=np.uint8, mode="r",
                           shape=(meta.capacity_frames, meta.frame_stride))
    fb = (len(bmp_hdr) + (cw + bmp_pad) * ch) if bmp_in else cw * ch

    def block(s0: int, s1: int) -> bytes:
        """Frames s0..s1 of this render exactly as ffmpeg reads them."""
        px = frames_arr[start + s0 : start + s1, 8 : 8 + W * H]
        flat = np.ascontiguousarray(px.reshape(-1, H, W)[:, cy : cy + ch, cx : cx + cw]).tobytes().translate(lut)
        if not bmp_in:
            return flat
        a = np.zeros((s1 - s0, fb), np.uint8)  # BMP rows are padded to 4 bytes
        a[:, : len(bmp_hdr)] = np.frombuffer(bmp_hdr, np.uint8)
        a[:, len(bmp_hdr) :].reshape(s1 - s0, ch, cw + bmp_pad)[:, :, :cw] = np.frombuffer(flat, np.uint8).reshape(-1, ch, cw)
        return a.tobytes()

    # blocks of at most 16 MB: v2.3.0 cut every render into 2 x cores chunks,
    # so a 1,500,000-frame recording took gigabytes of RAM per chunk and
    # showed no progress until a whole one was encoded (cycle 35)
    step = max(1, min(16_000_000 // fb, n // 32))
    stop = threading.Event()

    def cancel_now() -> bool:
        if not stop.is_set() and should_cancel is not None and should_cancel():
            stop.set()
        return stop.is_set()

    t0 = time.perf_counter()
    first_frame = b""  # avi_raw: the first frame as sent, to check the written file
    done = None
    if CODECS[codec].get("parts"):
        done = _render_parts(cmd, codec, str(out), fps, n, cw, ch, block, step, progress, cancel_now)
    if done is not None:
        written, rc, err = done
    else:
        written, rc, err, head = _feed_ffmpeg(cmd, 0, n, block, step, cancel_now, progress, n)
        first_frame = head[len(bmp_hdr) : fb] if bmp_in else b""

    dt = time.perf_counter() - t0
    out_path = Path(out)
    cancelled = bool(should_cancel and should_cancel())
    if cancelled and written == 0:
        # nothing was written: a cancellation, not an error, for every codec.
        # An AVI fed by an empty BMP pipe has no stream and ffmpeg refuses it
        # (cycle 32 review); remove what such a failed run leaves behind.
        if rc != 0 and out_path.exists():
            out_path.unlink()
        return {"frames_written": 0, "seconds": dt, "output": str(out), "cancelled": True,
                "fps_effective": 0.0, "codec": codec, "lossless": bool(CODECS[codec]["lossless"])}
    if (
        rc != 0
        or not out_path.exists()
        or (out_path.stat().st_size == 0 and not cancelled)
    ):
        raise RuntimeError(
            f"ffmpeg failed (rc={rc}, frames={written}): {err or 'no output produced'}"
        )
    if bmp_in:
        _finish_avi_raw(str(out), cw, ch, first_frame, written)
    return {
        "frames_written": written,
        "seconds": dt,
        "output": str(out),
        "cancelled": cancelled,
        "fps_effective": written / max(dt, 1e-9),
        "codec": codec,
        "lossless": bool(CODECS[codec]["lossless"]),
    }
