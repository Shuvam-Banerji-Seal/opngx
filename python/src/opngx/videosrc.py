"""Videos as an analysis source (v2.2).

The analysis runner reads frames from a memory-mapped recording. A video is
decoded once, with the same ffmpeg the studio bundles, into a temporary file
of that layout, holding only the frames being analysed, so every module runs
on it unchanged.

What a video cannot give back:
- the camera clock. Time comes from a frame rate: the camera rate opngx
  writes into the videos it exports, else the container rate (the PLAYBACK
  rate, usually not the camera's), or the one you pass.
- exact pixels, unless the codec is lossless (FFV1, GIF of 8-bit grey,
  PNG/raw video, opngx's uncompressed 8-bit palette AVI). Lossy codecs change
  pixel values, so a .bin stays the right source for measurements.

Colour videos are analysed as luma (ffmpeg's grey conversion).
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np

VIDEO_EXTS = (".mp4", ".m4v", ".mkv", ".mov", ".avi", ".webm", ".gif", ".mpg", ".mpeg", ".wmv", ".mxf")
# pal8 codecs checked (cycle 31, ffmpeg 9.1) to keep their palette across an
# input seek: PNG/APNG carry it in every frame, MSRLE re-reads it. rawvideo
# (AVI, MOV) and QuickTime SMC lose it.
PAL8_SEEK_SAFE = ("png", "apng", "msrle")
LOSSLESS_CODECS = ("ffv1", "rawvideo", "png", "apng", "gif", "utvideo", "huffyuv", "ffvhuff", "qtrle", "zlib")


def is_video(path) -> bool:
    return str(path).lower().endswith(VIDEO_EXTS)


@dataclass
class VideoInfo:
    path: str
    width: int  # the picture, without the padding row/column of odd crops
    height: int
    coded_width: int  # as stored in the file
    coded_height: int
    frames: int
    container_fps: float
    camera_fps: Optional[float]  # from opngx's export tag, if any
    codec: str
    start_time: float = 0.0
    tags: dict = field(default_factory=dict)  # opngx export tag, parsed
    pts: list = field(default_factory=list)  # presentation time of each frame, in time_base units, sorted
    time_base: float = 0.0  # seconds per pts unit
    pix_fmt: str = ""  # as decoded (e.g. pal8 for an 8-bit palette AVI)
    palette: Optional[bytes] = None  # pal8 AVI: palette index -> grey (from the file header)

    @property
    def lossless(self) -> bool:
        return self.codec.lower() in LOSSLESS_CODECS

    @property
    def fps(self) -> float:
        """The frame rate the time axis uses by default."""
        return self.camera_fps or self.container_fps


def _ffmpeg() -> str:
    from .video import resolve_ffmpeg

    ff = resolve_ffmpeg()
    if not ff:
        raise RuntimeError("ffmpeg was not found (bundled copy missing and not on PATH); it is needed to read videos")
    return ff


def _popen_kwargs() -> dict:
    from .video import _popen_kwargs as kw

    return kw()


def export_tag(camera_fps: float, width: int, height: int, start: int, stride: int = 1) -> str:
    """The comment opngx writes into the videos it exports, so analysing one
    later gets the camera's time axis and the true picture size back."""
    return f"opngx camera_fps={camera_fps:g} width={int(width)} height={int(height)} start={int(start)} stride={int(stride)}"


_STREAM_RE = r"Stream #\d+:\d+[^\n]*?: Video: ([A-Za-z0-9_]+)([^\n]*)"


def _pix_fmt_of(rest: str) -> str:
    """The pixel format in the part of ffmpeg's stream line after the codec,
    e.g. ' ([0][0][0][0] / 0x0000), pal8, 33x21' -> 'pal8'."""
    m = re.match(r"[^,]*,\s*([A-Za-z0-9_]+)", rest)
    return m.group(1).lower() if m else ""


def stream_pix_fmt(path: str) -> str:
    """The first video stream's pixel format as ffmpeg decodes it ('' if unknown)."""
    r = subprocess.run([_ffmpeg(), "-hide_banner", "-nostdin", "-i", str(path)], capture_output=True, **_popen_kwargs())
    m = re.search(_STREAM_RE, r.stderr.decode("utf-8", "replace"))
    return _pix_fmt_of(m.group(2)) if m else ""


def _gray_chain(pix_fmt: str) -> list:
    # ffmpeg's direct pal8 -> gray conversion is off by one on 36 of the 256
    # levels; expanding the palette to RGB first is exact for a grey palette
    # (cycle 30: the avi_raw export is pal8)
    return ["format=rgb24"] if pix_fmt == "pal8" else []


def gray_filters(pix_fmt: str) -> list:
    """ffmpeg -vf arguments that make `-pix_fmt gray` exact for this source."""
    ch = _gray_chain(pix_fmt)
    return ["-vf", ",".join(ch)] if ch else []


def _chunks(buf: bytes, off: int, end: int):
    """(id, data offset, size) of the RIFF chunks in buf[off:end]."""
    while off + 8 <= end:
        cid, size = buf[off:off + 4], int.from_bytes(buf[off + 4:off + 8], "little")
        yield cid, off + 8, size
        off += 8 + size + (size & 1)


def avi_video_format(path: str):
    """The first VIDEO stream of an AVI (the one ffmpeg maps as 0:v:0):
    (file offset of its 'strf' data, the 'strf' bytes, palette_changes) where
    palette_changes is True if the idx1 index lists a '##pc' palette-change
    chunk, None if there is no idx1 to tell. None if not an AVI.

    Only the first RIFF's idx1 is read (ffmpeg's large AVIs keep one there);
    a palette change past the first ~1 GB of an OpenDML file is not seen."""
    try:
        fh = open(path, "rb")
    except OSError:
        return None
    with fh:
        top = fh.read(12)
        if len(top) < 12 or top[:4] != b"RIFF" or top[8:12] != b"AVI ":
            return None
        end = min(8 + int.from_bytes(top[4:8], "little"), os.fstat(fh.fileno()).st_size)
        off, strf, pc = 12, None, None
        while off + 8 <= end:
            fh.seek(off)
            h = fh.read(12)
            if len(h) < 8:
                break
            cid, size = h[:4], int.from_bytes(h[4:8], "little")
            if cid == b"LIST" and h[8:12] == b"hdrl" and strf is None:
                hdrl = fh.read(min(size - 4, 1 << 20))
                for cid2, d2, s2 in _chunks(hdrl, 0, len(hdrl)):
                    if cid2 == b"LIST" and hdrl[d2:d2 + 4] == b"strl":
                        kids = {c: (d, s) for c, d, s in _chunks(hdrl, d2 + 4, d2 + s2)}
                        sh, sf = kids.get(b"strh"), kids.get(b"strf")
                        if sh and sf and hdrl[sh[0]:sh[0] + 4] == b"vids":
                            strf = (off + 12 + sf[0], hdrl[sf[0]:sf[0] + sf[1]])
                            break
            elif cid == b"idx1":
                fh.seek(off + 8)
                ix = fh.read(size - size % 16)
                ids = np.frombuffer(ix, dtype="<u4")[0::4]
                pc = bool(np.any((ids >> 16) == (ord("p") | ord("c") << 8)))
            off += 8 + size + (size & 1)
    if strf is None:
        return None
    return strf[0], strf[1], pc


def avi_frame_chunks(path: str, stream: bytes = b"00"):
    """(data offset, size) of every frame chunk ('##db'/'##dc') of `stream`,
    in file order, across the 'AVI ' RIFF and every OpenDML 'AVIX' RIFF."""
    size_total = os.path.getsize(path)
    with open(path, "rb") as fh:
        off = 0
        while off + 12 <= size_total:
            fh.seek(off)
            h = fh.read(12)
            cid, size = h[:4], int.from_bytes(h[4:8], "little")
            if cid == b"RIFF" and h[8:12] in (b"AVI ", b"AVIX"):
                o, end = off + 12, min(off + 8 + size, size_total)
                while o + 12 <= end:
                    fh.seek(o)
                    c = fh.read(12)
                    ccid, csize = c[:4], int.from_bytes(c[4:8], "little")
                    if ccid == b"LIST" and c[8:12] == b"movi":
                        m, mend = o + 12, min(o + 8 + csize, end)
                        while m + 8 <= mend:
                            fh.seek(m)
                            k = fh.read(8)
                            kid, ksize = k[:4], int.from_bytes(k[4:8], "little")
                            if kid[:2] == stream and kid[2:] in (b"db", b"dc"):
                                yield m + 8, ksize
                            m += 8 + ksize + (ksize & 1)
                    o += 8 + csize + (csize & 1)
            off += 8 + size + (size & 1)


def avi_palette_gray(path: str) -> Optional[bytes]:
    """The grey value of each palette index of an 8-bit BI_RGB AVI's first
    video stream if that palette is a full 256-entry GREY palette that never
    changes; else None.

    Needed because ffmpeg loses a rawvideo AVI's palette when it seeks: frames
    read after `-ss` come out black, while their palette INDICES stay
    correct. Colour or partial palettes, palette changes ('##pc' chunks) or
    a file without an idx1 index return None, so ffmpeg decodes those itself
    (from the start) and the preview equals the analysed data. The palette is
    taken as ffmpeg takes it: the last 1024 bytes of the format's extra data."""
    fmt = avi_video_format(path)
    if fmt is None:
        return None
    _off, strf, pc = fmt
    if pc is not False or len(strf) < 40:
        return None
    bih_size = int.from_bytes(strf[0:4], "little")
    bpp, comp = int.from_bytes(strf[14:16], "little"), int.from_bytes(strf[16:20], "little")
    extra = strf[bih_size:] if bih_size >= 40 else b""
    if bpp != 8 or comp != 0 or len(extra) < 1024:
        return None  # not 8-bit BI_RGB, or a partial palette: let ffmpeg decode it
    pal = extra[-1024:]
    lut = bytearray(256)
    for k in range(256):
        b_, g_, r_ = pal[4 * k], pal[4 * k + 1], pal[4 * k + 2]
        if not (r_ == g_ == b_):
            return None  # colour palette: ffmpeg's own grey conversion
        lut[k] = r_
    return bytes(lut)


def probe_video(path: str) -> VideoInfo:
    path = str(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(path)
    ff = _ffmpeg()
    r = subprocess.run([ff, "-hide_banner", "-nostdin", "-i", path], capture_output=True, **_popen_kwargs())
    txt = r.stderr.decode("utf-8", "replace")
    m = re.search(_STREAM_RE, txt)
    if not m:
        raise ValueError(f"no video stream in {os.path.basename(path)}")
    codec, rest = m.group(1), m.group(2)
    sz = re.search(r",\s*(\d+)x(\d+)[\s,\[]", rest + ",")
    if not sz:
        raise ValueError(f"cannot read the picture size of {os.path.basename(path)}")
    cw, chh = int(sz.group(1)), int(sz.group(2))
    fr = re.search(r"([\d.]+)\s*fps", rest) or re.search(r"([\d.]+)\s*tbr", rest)
    container_fps = float(fr.group(1)) if fr else 0.0
    st = re.search(r"start:\s*(-?[\d.]+)", txt)
    tags: dict = {}
    tm = re.search(r"comment\s*:\s*opngx([^\n]*)", txt, re.IGNORECASE)
    if tm:
        for k, v in re.findall(r"(\w+)=([^\s]+)", tm.group(1)):
            tags[k] = v

    def num(k, cast):
        try:
            return cast(tags[k])
        except (KeyError, ValueError):
            return None

    w, h = num("width", int) or cw, num("height", int) or chh
    if not (0 < w <= cw and 0 < h <= chh):  # a tag that does not fit: trust the file
        w, h = cw, chh
    # frame count without decoding: one framecrc line per packet
    r = subprocess.run([ff, "-nostdin", "-v", "error", "-i", path, "-map", "0:v:0", "-c", "copy", "-f", "framecrc", "-"],
                       capture_output=True, **_popen_kwargs())
    pts: list = []
    tb = 0.0
    for ln in r.stdout.decode("ascii", "replace").splitlines():
        if ln.startswith("#tb"):
            mt = re.search(r"(\d+)/(\d+)", ln)
            if mt and int(mt.group(2)):
                tb = int(mt.group(1)) / int(mt.group(2))
        elif ln and not ln.startswith("#"):
            parts = [x.strip() for x in ln.split(",")]
            try:
                pts.append(int(parts[2]))
            except (IndexError, ValueError):
                pts.append(None)
    frames = len(pts)
    if any(p is None for p in pts):
        pts, tb = [], 0.0
    else:
        pts.sort()  # packets come in decode order; frames in pts order
    if frames == 0:
        raise ValueError(f"{os.path.basename(path)} has no video frames")
    return VideoInfo(path=path, width=w, height=h, coded_width=cw, coded_height=chh, frames=frames,
                     container_fps=container_fps, camera_fps=num("camera_fps", float), codec=codec,
                     start_time=float(st.group(1)) if st else 0.0, tags=tags, pts=pts, time_base=tb,
                     pix_fmt=_pix_fmt_of(rest),
                     palette=(avi_palette_gray(path)
                              if _pix_fmt_of(rest) == "pal8" and codec.lower() == "rawvideo" else None))


def video_meta(path: str, fps: Optional[float] = None, info: Optional[VideoInfo] = None):
    """A FootageMetadata for a video: the runner, the crop checks and the
    results take it like a recording's. `fps` overrides the time axis."""
    from .footage import FootageMetadata

    info = info or probe_video(path)
    rate = float(fps) if fps and fps > 0 else float(info.fps or 0.0)
    m = FootageMetadata(bin_path=str(path), width=info.width, height=info.height, num_images=info.frames,
                        framerate=rate if rate > 0 else -1.0, camera_name="video",
                        file_size=os.path.getsize(path), frame_stride=8 + info.width * info.height,
                        capacity_frames=info.frames)
    m.extra = {"source": "video", "video_codec": info.codec, "video_lossless": str(info.lossless).lower(),
               "video_container_fps": f"{info.container_fps:g}",
               "time_axis_fps": f"{rate:g}" if rate > 0 else "",
               "time_axis_from": ("given" if fps and fps > 0 else
                                  "opngx export tag (camera rate)" if info.camera_fps else "container (playback) rate")}
    m.has_processing = False
    return m


def _vf(info_w: int, info_h: int, coded_w: int, coded_h: int, select: Optional[str], pix_fmt: str = "",
        indices: bool = False) -> list:
    """`indices`: keep a pal8 source's palette indices (no grey conversion)."""
    f = []
    if select:
        f.append(f"select='{select}'")
    if not indices:
        f += _gray_chain(pix_fmt)
    if (info_w, info_h) != (coded_w, coded_h):  # odd crops were padded right/bottom on export
        # grey FIRST: cropping 4:2:0 video rounds an odd size down to even
        f.append(f"crop={info_w}:{info_h}:0:0" if indices else f"format=gray,crop={info_w}:{info_h}:0:0")
    return ["-vf", ",".join(f)] if f else []


def decode_range(
    info: VideoInfo,
    start: int,
    stride: int,
    n: int,
    out_path: str,
    progress: Optional[Callable[[int, int], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> int:
    """Decode frames start, start+stride, ... (n of them) into `out_path` as
    consecutive records of 8 zero bytes + W*H grey bytes. Returns how many
    frames the video actually delivered."""
    ff = _ffmpeg()
    path = info.path
    sel = None
    if start > 0 or stride > 1:
        sel = f"gte(n\\,{start})*not(mod(n-{start}\\,{stride}))"
    cmd = [ff, "-nostdin", "-v", "error", "-i", path, "-map", "0:v:0"]
    cmd += _vf(info.width, info.height, info.coded_width, info.coded_height, sel, info.pix_fmt)
    cmd += ["-fps_mode", "passthrough", "-frames:v", str(int(n)), "-f", "rawvideo", "-pix_fmt", "gray", "-"]
    fsz = info.width * info.height
    hdr = bytes(8)
    got = 0
    errf = tempfile.TemporaryFile()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=errf, **_popen_kwargs())
    try:
        with open(out_path, "wb") as out:
            while got < n:
                buf = proc.stdout.read(fsz)
                if not buf or len(buf) < fsz:
                    break
                out.write(hdr)
                out.write(buf)
                got += 1
                if progress is not None and (got % 64 == 0 or got == n):
                    progress(got, n)
                if should_cancel is not None and should_cancel():
                    break
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
        if proc.stdout:
            proc.stdout.close()
    if got == 0:
        errf.seek(0)
        msg = errf.read().decode("utf-8", "replace").strip()
        raise RuntimeError(f"ffmpeg decoded no frames from {os.path.basename(path)}" + (f": {msg[-400:]}" if msg else ""))
    return got


class VideoFrameReader:
    """FrameReader's interface for a video: one frame on demand (for the
    Analyze tab's preview), picked by its exact timestamp."""

    def __init__(self, path: str, info: Optional[VideoInfo] = None) -> None:
        self.path = str(path)
        self.info = info or probe_video(path)
        self.width, self.height = self.info.width, self.info.height
        self.frames = self.info.frames
        self._cache: dict[int, np.ndarray] = {}

    def raw(self, index: int) -> np.ndarray:
        index = max(0, min(int(index), self.frames - 1))
        a = self._cache.get(index)
        if a is not None:
            return a
        ff = _ffmpeg()
        cmd = [ff, "-nostdin", "-v", "error"]
        pts, tb = self.info.pts, self.info.time_base
        # A seek makes ffmpeg drop the palette of many pal8 sources (rawvideo
        # in AVI or MOV, QuickTime SMC: frames come out black). Only codecs
        # checked to keep it seek; a raw AVI with a grey header palette reads
        # palette INDICES and maps them itself; anything else is decoded
        # from the start (slower, exact).
        unsafe_pal8 = self.info.pix_fmt == "pal8" and self.info.codec.lower() not in PAL8_SEEK_SAFE
        pal = self.info.palette if unsafe_pal8 else None
        if pts and tb > 0 and len(pts) == self.frames and (not unsafe_pal8 or pal is not None):
            # seek to a second before the frame (fast), then pick it by its
            # exact timestamp: -copyts keeps the file's pts in the filter
            t = pts[index] * tb
            cmd += ["-ss", f"{max(0.0, t - 1.0):.6f}", "-copyts"]
            sel = f"eq(pts\\,{pts[index]})"
        else:
            sel = f"eq(n\\,{index})"  # exact, decodes from the start
        cmd += ["-i", self.path, "-map", "0:v:0"]
        cmd += _vf(self.width, self.height, self.info.coded_width, self.info.coded_height, sel, self.info.pix_fmt,
                   indices=pal is not None)
        cmd += ["-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "pal8" if pal is not None else "gray", "-"]
        r = subprocess.run(cmd, capture_output=True, **_popen_kwargs())
        need = self.width * self.height
        if len(r.stdout) < need:
            raise ValueError(f"cannot decode frame {index} of {os.path.basename(self.path)}")
        data = r.stdout[:need] if pal is None else r.stdout[:need].translate(pal)
        a = np.frombuffer(data, np.uint8).reshape(self.height, self.width)
        if len(self._cache) > 64:
            self._cache.clear()
        self._cache[index] = a
        return a

    def gray(self, index: int, crop=None, **_transform) -> np.ndarray:
        """The decoded frame; the curve was applied when the video was made."""
        px = self.raw(index)
        if crop:
            x, y, w, h = crop
            px = px[y : y + h, x : x + w]
        return np.ascontiguousarray(px)

    def close(self) -> None:
        self._cache.clear()
