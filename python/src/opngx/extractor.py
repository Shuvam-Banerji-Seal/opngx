"""High-level extraction API with progress reporting and cancellation."""

from __future__ import annotations

import ctypes
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import numpy as np

from ._engine import (
    OpngxParams,
    OpngxStats,
    BACKEND_AUTO,
    BACKEND_LIBDEFLATE,
    BACKEND_ZLIB,
    MODE_CUSTOM,
    MODE_RAW,
    load_library,
)
from .footage import FootageMetadata, probe, read_timestamps
from .quality import QualityMode


@dataclass
class ExtractStats:
    frames_written: int
    frames_total: int
    bytes_written: int
    seconds: float
    mib_per_s_in: float
    frames_per_s: float
    backend: str
    cancelled: bool = False

    def __str__(self) -> str:
        return (
            f"{self.frames_written}/{self.frames_total} frames in "
            f"{self.seconds:.2f}s | {self.frames_per_s:.0f} fps | "
            f"{self.mib_per_s_in:.1f} MiB/s | {self.backend}"
        )


def normalize_crop(
    crop: Optional[tuple[int, int, int, int]], width: int, height: int
) -> tuple[int, int, int, int]:
    """Validate an (x, y, w, h) crop against a width x height frame.

    Returns a concrete rect (0, 0, W, H for "whole frame"); w/h of 0 mean
    "to the frame edge". Raises ValueError for anything that does not fit —
    never clamps silently. Same rules as opngx_job_create in C, and the one
    function the studio uses to decide whether a crop fits a recording.
    """
    W, H = int(width), int(height)
    if crop is None:
        return (0, 0, W, H)
    if len(crop) != 4:
        raise ValueError("crop must be (x, y, w, h)")
    x, y, w, h = (int(v) for v in crop)
    if x < 0 or y < 0:
        raise ValueError(f"crop origin must be >= 0, got ({x}, {y})")
    if x >= W or y >= H:
        raise ValueError(f"crop origin {x},{y} lies outside the {W}x{H} frame")
    if w == 0:
        w = W - x
    if h == 0:
        h = H - y
    if w < 1 or h < 1:
        raise ValueError(f"crop {x},{y} {w}x{h} is empty")
    if x + w > W or y + h > H:
        raise ValueError(f"crop {x},{y} {w}x{h} does not fit inside the {W}x{H} frame")
    return (x, y, w, h)


class Extractor:
    """Extract PNGs from an Optronis .bin.

    Uses the native engine when available; falls back to a numpy/zlib engine.
    """

    def __init__(
        self,
        bin_path: str | Path,
        footage_path: str | Path | None = None,
        *,
        width: int = 0,
        height: int = 0,
    ):
        self.meta: FootageMetadata = probe(bin_path, footage_path)
        # manual geometry override — for recordings without a .footage
        # sidecar the user supplies width/height (remembered by the UI)
        if width and height:
            self.meta.width = int(width)
            self.meta.height = int(height)
            self.meta.frame_stride = 8 + self.meta.width * self.meta.height
            self.meta.capacity_frames = self.meta.file_size // self.meta.frame_stride

    # ------------------------------------------------------------------ #
    def extract(
        self,
        out_dir: str | Path,
        *,
        mode: str | QualityMode = QualityMode.REFERENCE,
        brightness: Optional[float] = None,
        contrast: Optional[float] = None,
        gamma: Optional[float] = None,
        bit_depth: int = 8,
        channels: int = 6,  # 6 RGBA or 0 grayscale fast path
        fmt: str = "png",  # see opngx.formats.FORMATS: png tif pgm bmp jpg webp jp2 npy
        jpeg_quality: int = 90,
        webp_quality: int = 100,  # 100 = lossless WebP (default); below = lossy
        allow_mixed: bool = False,  # write into a folder holding another run's frames
        backend: str = "auto",  # auto | libdeflate | zlib
        jobs: int = 0,
        level: int = 1,
        prefix: str = "brow_",
        ext: str = ".Png",
        start: int = 0,
        frames: Optional[int] = None,
        export_timestamps: bool = False,
        export_metadata: bool = False,
        crop: Optional[tuple[int, int, int, int]] = None,
        progress: Optional[Callable[[int, int], None]] = None,
        should_cancel: Optional[Callable[[], bool]] = None,
    ) -> ExtractStats:
        mode = QualityMode(mode)
        if mode is QualityMode.REFERENCE and not self.meta.has_processing:
            raise ValueError("reference mode requires a .footage sidecar")
        if self.meta.width == 0 or self.meta.height == 0:
            raise ValueError("unknown geometry; provide a .footage sidecar")
        crop = self._resolve_crop(crop)

        # Resolve transform defaults ONCE so native and fallback paths
        # always produce identical pixels for the same call (audit #13).
        #
        # FIX-1 (cycle 22): an EXPLICIT user transform is always honoured.
        # Previously `reference` overwrote brightness/contrast/gamma with
        # the sidecar's, so a user who set gamma=2.0 in the studio got
        # sidecar B49/C18/G1 output while the frame viewer — which honours
        # the spins — showed the gamma-ed result. The preview lied about
        # the file, in batch exactly as in single scope. Sidecar values are
        # now used only when the caller supplies none, which keeps
        # reference mode's vendor-parity purpose intact.
        brightness, contrast, gamma = self._resolve_transform(mode, brightness, contrast, gamma)

        from . import formats as _formats

        finfo = _formats.get(fmt)  # ValueError for an unknown format
        fmt = finfo.key
        self._allow_mixed = bool(allow_mixed)
        lib = load_library() if finfo.engine == "native" else None
        if lib is None:
            # Python writers: the same output-folder guard as the engine's
            # (v2.1.1) - never mix two recordings / settings in one folder
            from . import _naming

            rec, st_ = self._identity(finfo, brightness, contrast, gamma, bit_depth, channels,
                                      jpeg_quality, webp_quality, prefix, ext, crop)
            _naming.output_guard(str(out_dir), self.meta.bin_path, rec, st_, allow_mixed)
        if finfo.engine == "python":
            return self._run_python_format(
                finfo, out_dir, mode, brightness, contrast, gamma, bit_depth,
                webp_quality, jobs, prefix, ext, start, frames,
                export_timestamps, export_metadata, progress, should_cancel, crop,
            )

        if lib is not None:
            return self._run_native(
                lib,
                out_dir,
                mode,
                brightness,
                contrast,
                gamma,
                bit_depth,
                channels,
                fmt,
                jpeg_quality,
                backend,
                jobs,
                level,
                prefix,
                ext,
                start,
                frames,
                export_timestamps,
                export_metadata,
                progress,
                should_cancel,
                crop=crop,
            )
        return self._run_fallback(
            out_dir,
            mode,
            brightness,
            contrast,
            gamma,
            bit_depth,
            channels,
            backend,
            fmt,
            jpeg_quality,
            jobs,
            prefix,
            ext,
            start,
            frames,
            export_timestamps,
            export_metadata,
            progress,
            should_cancel,
            crop=crop,
        )

    # ------------------------------------------------------------------ #
    def _resolve_transform(self, mode, brightness, contrast, gamma):
        """The curve a run really uses (one rule for extract() and the
        output-folder pre-check)."""
        mode = QualityMode(mode)
        if mode is QualityMode.RAW:
            return 0.0, 0.0, 1.0
        if mode is QualityMode.CUSTOM:
            return (brightness if brightness is not None else 0.0,
                    contrast if contrast is not None else 0.0,
                    gamma if gamma is not None else 1.0)
        return (self.meta.brightness if brightness is None else brightness,
                self.meta.contrast if contrast is None else contrast,
                self.meta.gamma if gamma is None else gamma)

    def _identity(self, finfo, brightness, contrast, gamma, bit_depth, channels,
                  jpeg_quality, webp_quality, prefix, ext, crop):
        """The (recording, settings) record a run writes - identical to the
        C engine's for the same run (src/extract.c run_identity)."""
        from . import _naming
        from .quality import build_lut

        eff_ext = ext if (ext and not (ext == ".Png" and finfo.key != "png")) else finfo.ext
        bits_eff = bit_depth if 16 in finfo.bit_depths else 8
        q = webp_quality if finfo.key == "webp" else jpeg_quality
        return _naming.run_identity(
            self.meta.bin_path, self.meta.frame_stride, self.meta.width, self.meta.height,
            build_lut(brightness, contrast, gamma), bits_eff, channels, finfo.key, q, crop, prefix, eff_ext)

    def output_conflict(self, out_dir, *, mode="reference", brightness=None, contrast=None, gamma=None,
                        bit_depth=8, channels=6, fmt="png", jpeg_quality=90, webp_quality=100,
                        prefix="brow_", ext=".Png", crop=None, **_ignored) -> Optional[str]:
        """Why extract(out_dir, ...) with these settings would be refused -
        the folder holds frames of another recording or other settings - or
        None. Lets a UI ask the user BEFORE starting (v2.1.1)."""
        from . import _naming
        from . import formats as _formats

        finfo = _formats.get(fmt)
        b, c, g = self._resolve_transform(mode, brightness, contrast, gamma)
        rec, st = self._identity(finfo, b, c, g, bit_depth, channels, jpeg_quality, webp_quality,
                                 prefix, ext, self._resolve_crop(crop))
        return _naming.conflict(str(out_dir), rec, st)

    def _resolve_crop(
        self, crop: Optional[tuple[int, int, int, int]]
    ) -> tuple[int, int, int, int]:
        """Validate/normalise a crop rect against this recording's geometry.

        Returns (x, y, w, h) always concrete (0,0,W,H for "whole frame") so
        every consumer — engine, fallback, metadata, verify — agrees on one
        representation. Same rules as opngx_job_create in C.
        """
        return normalize_crop(crop, self.meta.width, self.meta.height)

    # ------------------------------------------------------------------ #
    def _run_native(
        self,
        lib,
        out_dir,
        mode,
        brightness,
        contrast,
        gamma,
        bit_depth,
        channels,
        fmt,
        jpeg_quality,
        backend,
        jobs,
        level,
        prefix,
        ext,
        start,
        frames,
        export_timestamps,
        export_metadata,
        progress,
        should_cancel,
        crop=(0, 0, 0, 0),
    ) -> ExtractStats:
        p = OpngxParams()
        p.bin_path = self.meta.bin_path.encode()
        p.footage_path = (self.meta.footage_path or "").encode() or None
        p.width = self.meta.width
        p.height = self.meta.height
        p.num_frames = -1
        p.frame_stride = -1
        p.mode = {"reference": 0, "raw": 1, "custom": 2}[mode.value]
        p.brightness = brightness
        p.contrast = contrast
        p.gamma = gamma
        # the transform is already resolved here, so the engine must not
        # substitute the sidecar values (FIX-1)
        p.use_sidecar_transform = 0
        p.bit_depth = bit_depth
        p.channels = channels
        p.crop_x, p.crop_y, p.crop_w, p.crop_h = crop
        from . import formats as _formats

        p.format = _formats.native_code(fmt)
        p.jpeg_quality = jpeg_quality
        if 16 not in _formats.get(fmt).bit_depths:
            p.bit_depth = min(p.bit_depth, 8)  # BMP / JPEG are 8-bit containers
        p.out_dir = str(out_dir).encode()
        p.prefix = prefix.encode()
        # b"" (not "") — a str here raised TypeError for every non-PNG
        # extract that kept the default ext (cycle 23)
        p.ext = b"" if (ext == ".Png" and str(fmt).lower() != "png") else ext.encode()
        p.jobs = jobs or os.cpu_count() or 1
        p.level = level
        p.backend = {
            "auto": BACKEND_AUTO,
            "libdeflate": BACKEND_LIBDEFLATE,
            "zlib": BACKEND_ZLIB,
        }.get(backend, BACKEND_AUTO)
        p.export_timestamps = int(export_timestamps)
        p.export_metadata = int(export_metadata)
        p.verbose = 0

        err = ctypes.create_string_buffer(512)
        job = lib.opngx_job_create(ctypes.byref(p), err, len(err))
        if not job:
            raise RuntimeError(f"engine rejected job: {err.value.decode()}")
        if hasattr(lib, "opngx_job_allow_mixed"):
            lib.opngx_job_allow_mixed(job, int(getattr(self, "_allow_mixed", False)))

        try:
            total = lib.opngx_progress_total(job)
            if start or frames is not None:
                total = lib.opngx__set_range(
                    job, start, -1 if frames is None else frames
                )
                if total < 0:
                    raise ValueError("invalid frame range")

            # Run the engine on a worker thread so this thread can stream
            # progress and forward cancellations. ctypes releases the GIL for
            # every native call, so concurrent polling is safe.
            import threading

            holder: dict[str, int] = {}

            def runner() -> None:
                holder["rc"] = lib.opngx_job_run(job)

            t = threading.Thread(target=runner, name="opngx-engine", daemon=True)
            t.start()
            try:
                while t.is_alive():
                    t.join(timeout=0.1)
                    if progress:
                        progress(
                            lib.opngx_progress_done(job),
                            lib.opngx_progress_total(job),
                        )
                    if should_cancel is not None and should_cancel():
                        lib.opngx_cancel(job)
            except BaseException:
                # never free the job while the engine thread still runs:
                # request a clean stop, wait, then re-raise on this thread
                lib.opngx_cancel(job)
                t.join(timeout=5.0)
                raise
            if progress:
                progress(lib.opngx_progress_done(job), total)

            rc = holder.get("rc", -1)
            stats_ptr = lib.opngx_job_stats(job)
            st = stats_ptr.contents if stats_ptr else None
            result = ExtractStats(
                frames_written=st.frames_written if st else 0,
                frames_total=st.frames_total if st else total,
                bytes_written=st.bytes_written if st else 0,
                seconds=st.seconds if st else 0.0,
                mib_per_s_in=st.mib_per_s_in if st else 0.0,
                frames_per_s=st.frames_per_s if st else 0.0,
                backend=(st.backend_used.decode().strip("\x00") if st else "native"),
            )
            if rc == 2:
                result.cancelled = True
            elif rc != 0:
                # run-phase failures live in the job's OWN error string —
                # the create-time buffer is empty here, which produced the
                # useless "native run failed: unknown" on Windows.
                job_err = ""
                try:
                    raw = lib.opngx_job_errstr(job)
                    if raw:
                        job_err = raw.decode(errors="replace")
                except Exception:
                    pass
                if not job_err:
                    job_err = err.value.decode(errors="replace")
                detail = f" (rc={rc})" if rc not in (0, 1) else ""
                if "would mix two sequences" in job_err:
                    from ._naming import MixedOutputError

                    raise MixedOutputError(job_err)
                raise RuntimeError(
                    f"native run failed{detail}: {job_err or 'no detail from engine'}"
                )
            return result
        finally:
            lib.opngx_job_free(job)

    # ------------------------------------------------------------------ #
    def _run_python_format(
        self, finfo, out_dir, mode, brightness, contrast, gamma, bit_depth,
        quality, jobs, prefix, ext, start, frames, export_timestamps,
        export_metadata, progress, should_cancel, crop,
    ) -> ExtractStats:
        """WebP / JPEG 2000 / NumPy stack: same pixels, Pillow or numpy
        writes them (v2.1)."""
        from . import _naming
        from . import formats as _formats
        from .quality import build_lut

        lut = np.asarray(build_lut(brightness, contrast, gamma), dtype=np.uint8)
        n = frames if frames is not None else self.meta.capacity_frames - start
        n = max(0, min(n, self.meta.capacity_frames - start))
        quality = max(1, min(100, int(quality)))
        links = None if finfo.key == "npy" else _naming.link_dir_open(out_dir, start + n)
        try:
            res = _formats.extract_python_format(
                self.meta.bin_path, str(out_dir), fmt=finfo.key,
                width=self.meta.width, height=self.meta.height,
                stride=self.meta.frame_stride, start=start, count=n, lut8=lut,
                bit_depth=bit_depth if 16 in finfo.bit_depths else 8,
                quality=quality if finfo.key == "webp" else 100, crop=crop,
                prefix=prefix, ext=None if ext in ("", ".Png") else ext, jobs=jobs,
                progress=progress, should_cancel=should_cancel, links=links,
            )
        finally:
            _naming.link_dir_close(links)
        written = res["frames_written"]
        dt = res["seconds"]
        if export_timestamps:
            ts = read_timestamps(self.meta.bin_path, self.meta, start, written)
            import csv

            with open(Path(out_dir) / f"{prefix}_timestamps.csv", "w", newline="", encoding="utf-8") as f:
                wcsv = csv.writer(f)
                wcsv.writerow(["frame_index", "timestamp_raw", "timestamp_hex"])
                for i, t_ in enumerate(ts):
                    wcsv.writerow([start + i, int(t_), f"0x{int(t_):016X}"])
        if export_metadata:
            meta = dict(self.meta.to_dict())
            meta.update(engine=f"python ({finfo.label})", format=finfo.key, lossless=finfo.lossless,
                        frames_extracted=written, output_width=crop[2], output_height=crop[3],
                        crop={"x": crop[0], "y": crop[1], "w": crop[2], "h": crop[3]},
                        transform={"brightness": brightness, "contrast": contrast, "gamma": gamma})
            with open(Path(out_dir) / "metadata.json", "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)
        inb = written * (8 + self.meta.pixels_per_frame)
        return ExtractStats(
            frames_written=written, frames_total=n, bytes_written=inb, seconds=dt,
            mib_per_s_in=inb / 1048576 / max(dt, 1e-9), frames_per_s=written / max(dt, 1e-9),
            backend=f"python-{finfo.key}", cancelled=bool(res["cancelled"]),
        )

    # ------------------------------------------------------------------ #
    def _run_fallback(
        self,
        out_dir,
        mode,
        brightness,
        contrast,
        gamma,
        bit_depth,
        channels,
        backend,
        fmt,
        jpeg_quality,
        jobs,
        prefix,
        ext,
        start,
        frames,
        export_timestamps,
        export_metadata,
        progress,
        should_cancel,
        crop=(0, 0, 0, 0),
    ) -> ExtractStats:
        from . import _fallback

        b = (
            brightness
            if brightness is not None
            else (self.meta.brightness if mode is QualityMode.REFERENCE else 0.0)
        )
        c = (
            contrast
            if contrast is not None
            else (self.meta.contrast if mode is QualityMode.REFERENCE else 0.0)
        )
        g = gamma if gamma is not None else self.meta.gamma
        if mode is QualityMode.RAW:
            b = c = 0.0
            g = 1.0

        n = frames if frames is not None else self.meta.capacity_frames - start
        n = max(0, min(n, self.meta.capacity_frames - start))
        t0 = time.perf_counter()

        done = [0]

        def cb(k: int) -> None:
            done[0] = k
            if progress:
                progress(k, n)

        res = _fallback.extract_frames(
            self.meta.bin_path,
            str(out_dir),
            self.meta.width,
            self.meta.height,
            n,
            self.meta.frame_stride,
            prefix,
            ext,
            b,
            c,
            g,
            bit_depth,
            jobs,
            # v1.7.0 dropped all four of these, so the fallback always
            # started at frame 0 and always wrote RGBA PNG (cycle 23)
            channels=channels,
            start=start,
            fmt=str(fmt).lower(),
            jpeg_quality=jpeg_quality,
            crop=crop,
            progress=cb,
            cancelled=should_cancel,
        )

        dt = time.perf_counter() - t0
        written = res["frames_written"]
        if export_timestamps:
            ts = read_timestamps(self.meta.bin_path, self.meta, start, written)
            import csv

            # same name as the engine writes ("<prefix>_timestamps.csv"); the
            # fallback used to drop the underscore, so the file name depended
            # on which path ran
            with open(Path(out_dir) / f"{prefix}_timestamps.csv", "w", newline="", encoding="utf-8") as f:
                wcsv = csv.writer(f)
                wcsv.writerow(["frame_index", "timestamp_raw", "timestamp_hex"])
                for i, t in enumerate(ts):
                    wcsv.writerow([start + i, int(t), f"0x{int(t):016X}"])
        if export_metadata:
            meta = dict(self.meta.to_dict())
            meta.update(
                engine="python-fallback",
                frames_extracted=written,
                output_width=crop[2],
                output_height=crop[3],
                crop={"x": crop[0], "y": crop[1], "w": crop[2], "h": crop[3]},
            )
            with open(Path(out_dir) / "metadata.json", "w", encoding="utf-8") as f:
                json.dump(meta, f, indent=2)

        return ExtractStats(
            frames_written=written,
            frames_total=n,
            bytes_written=written * (8 + self.meta.pixels_per_frame),
            seconds=dt,
            mib_per_s_in=(written * (8 + self.meta.pixels_per_frame))
            / 1048576
            / max(dt, 1e-9),
            frames_per_s=written / max(dt, 1e-9),
            backend=res["backend"],
        )


def extract(bin_path: str | Path, out_dir: str | Path, **kwargs) -> ExtractStats:
    """Convenience one-shot wrapper: Extractor(bin).extract(out, ...)."""
    return Extractor(bin_path).extract(out_dir, **kwargs)
