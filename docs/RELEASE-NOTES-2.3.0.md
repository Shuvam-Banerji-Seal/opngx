# opngx v2.3.0: uncompressed AVI export, and two Windows fixes

**Released:** 2026-12-02 · **ABI:** 5 (unchanged) · **License:** MIT
**Developer:** Shuvam Banerji Seal

Extraction, pixel values, frame names and frame order are unchanged from v2.2.0.
This release was preceded by a full re-check of extraction on every recording
of the project, described under *Verification*.

## New: uncompressed AVI

**Video → Uncompressed AVI** in the studio, `-c avi_raw` on the command line,
`codec="avi_raw"` in Python:

```bash
opngx video recording.bin -o stack.avi -c avi_raw
```

- **What it is:** the standard 8-bit AVI. Each frame is stored as-is, with a
  256-entry grey palette whose index is the grey value, rows bottom-up and
  padded to 4 bytes. Files over 1 GB are written as OpenDML (AVI 2.0). The file
  must be named `.avi` (other names are refused: the bottom-up flag exists only
  in AVI).
- **Opens in ImageJ:** ImageJ 1.54's own AVI reader opens these files as 8-bit
  stacks with every pixel exact: 50-, 3,000-, 5,000- and 50,000-frame (2.56 GB)
  files, crops 3 to 256 pixels wide. ImageJ times its slices with the AVI's
  frame rate, so export with the camera rate (*real time*, or `--fps 500`) to
  see real seconds. MATLAB's `VideoReader` reads indexed and grayscale AVI (not
  tested here).
- **Bit-exact:** every frame equals the extracted pixels, for any crop size
  (including widths that are not a multiple of 4). The *Check the last video is
  bit-exact* button and the packaged video self-test cover it.
- **For ImageJ, use this one, not Motion-JPEG:** ImageJ's AVI reader notes that
  most Motion-JPEG AVIs are not read correctly.
- **Size:** as large as the pixels, about the size of the `.bin`.

Analysing these files (Analyze tab, `opngx analyze`) gives exactly the `.bin`'s
numbers, and the time axis comes from the camera rate written into the file.

## Fixed

- **Windows: `opngx-engine info` printed a negative size** for every real
  recording (for example −454,567,296 bytes for a 3.84 GB `.bin`), because the
  size was read into a 32-bit number. Extraction was not affected. `info` also
  reports an empty recording as 0 bytes again and says when a `.bin` cannot be
  read.
- **Windows: `metadata.json` was not valid JSON.** Paths were written with their
  backslashes unescaped (`"C:\Users\…"`), so JSON readers rejected the file. The
  studio's *Verify vs source bin* reads the run's crop from this file; on
  Windows it silently used the current crop instead, and could report false
  mismatches when the crop had been changed after extracting. Paths are now
  escaped, and a POSIX path holding bytes that are not UTF-8 is written with
  U+FFFD, so the file is always valid. The `--json` reports of `verify` and
  `verifybin` use the same writer.
- **Windows: `info` follows a symbolic link** to the recording it points at, as
  extraction does.
- **Windows setup always installs the docs.** The installer unpacked them by
  starting PowerShell, which on some systems left the docs folder empty; it
  now writes each document itself.
- **`opngx video` reports errors as a message and exit code 1** (a bad crop, a
  wrong file name, ffmpeg's own failure) instead of a Python traceback.
- **The engine no longer reads freed memory after a failed run.** When
  extraction stopped with an error (for example a folder that already holds
  another recording), `opngx-engine extract` printed the reason from memory it
  had just released. It usually printed the right text, but it could print
  garbage or crash.
- **The engine builds with GCC 16 in every CMake build type.** RelWithDebInfo
  and MinSizeRel stopped on harmless truncation warnings turned into errors.
  GCC 12, 14 and 16 and MinGW now build every type without a warning.
- **Uncompressed AVI at one awkward size.** When a frame is 1024 pixels high
  and its width is 3 more than a multiple of 4 (for example a 639×1024 crop of a
  1280×1024 sensor), or 512 high and 2 more than a multiple of 4, ffmpeg stored
  the frames unpadded and left the palette empty, so the file played black. opngx
  repairs such files as it writes them. Every uncompressed AVI is now checked
  after writing; if a future ffmpeg stores frames differently, the export stops
  with an error instead of a wrong "lossless" file.
- **Cancelling an uncompressed AVI before its first frame** returns "cancelled"
  like the other codecs instead of an ffmpeg error.
- **Studio: no more thin line through the top of the tabs.** A 1-pixel line ran
  across the whole window behind the workspace tabs (and the module editor's
  file tabs), in every theme.
- **Reading 8-bit palette videos** (any program's, not only opngx's):
  - ffmpeg's direct palette-to-grey conversion is off by one on 36 of the 256
    grey levels; opngx now converts through RGB, which is exact;
  - ffmpeg loses a raw AVI's palette when it seeks, so preview frames past the
    first second came out black; the preview now maps the palette itself;
  - a colour palette, or a palette that changes during the video, is converted
    by ffmpeg in every path, so the preview equals the analysed data;
  - ffmpeg also drops the palette of raw MOV and QuickTime SMC videos when it
    seeks; those previews are decoded from the start, so they are never black.
    PNG- and Microsoft-RLE-coded palette videos keep their palette and seek fast.

## About the water_engine recordings (gamma 1.75)

v2.1.1 noted that opngx's display curve is verified against TimeViewer only at
B49 / C18 / G1. TimeViewer's manual (v1.4.5+) describes gamma as: *"A gamma
greater 1 spreads bright values and compresses dark ones"*. opngx applies
`255 · (x/255)^(1/gamma)`, which does the opposite for gamma > 1. The same
manual describes brightness as a factor, while the five verified recordings
prove it is an offset, so the manual alone does not settle it. Until a
TimeViewer export of a gamma 1.75 frame has been compared, treat `reference`
images and videos of these recordings as approximate. `raw` mode and all
analysis results do not depend on the curve.

## Verification

- **Extraction re-checked on all 10 recordings** with independent code:
  - every frame header: time order, no dropped or repeated frames;
  - frames past 4, 8 and 16 GiB of the 25.6 GB `engine_10s` byte-exact (Linux and
    Windows engines);
  - names across the 99,999 → 100,000 boundary, partial runs, every image format,
    batch folders;
  - all 5,000 frames of `brow_1V` in the right files;
  - 270 frames identical to TimeViewer's own exports through the engine, the
    Python API and the numpy fallback;
  - frame order through every video codec.
- **Engine suite 57/57** on Linux (static and shared builds; built with GCC 12,
  14 and 16) and 55/55 for the Windows engine under Wine with Windows paths; also
  under AddressSanitizer + UBSan with no reports. New: `info` past 4 GiB, empty,
  missing, directory and symlinked recordings; `metadata.json` for Windows,
  quoted and non-UTF-8 paths; the exact 100,000/100,001-frame name boundary;
  frames past 4 GiB of a sparse recording; a refused run's message (the freed
  memory). Each new gate was shown to fail on the code it guards against.
- **pytest 143/143**, three consecutive runs, deprecation warnings as errors, and
  again against the sanitizer-built library. New: every AVI row-padding case,
  start offsets, grey/colour/audio-first/palette-changing palette AVIs, PNG,
  MS-RLE and QuickTime SMC palette videos through the seeking preview and the
  analysis decoder, stream parsing, palette reader edge cases, `metadata.json`
  through the Python API, studio text for every codec, no line through the tabs.
  Deliberately broken builds of the new code are caught by these tests.
- **Packages:** the wheel (Python 3.12, and 3.14 with the studio) and the sdist
  (numpy fallback) pass the suite from a clean install; the single-file Linux
  studio passes its six self-tests (UI, engine, analysis, batch, video, speed).

## Assets

| File | What |
|---|---|
| `opngx-setup-v2.3.0.exe` | Windows installer: studio, engine, ffmpeg, docs, sample modules; uninstaller |
| `opngx-studio-portable-v2.3.0.exe` | Windows studio, single file, no install |
| `opngx-studio-linux-x86_64-v2.3.0` | Linux studio, single file (engine, Qt, ffmpeg) |
| `opngx-engine-v2.3.0.exe` | Windows CLI engine only |
| `opngx-2.3.0-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl` | Python package + C engine, Linux x86_64 |
| `opngx-2.3.0-py3-none-win_amd64.whl` | Python package + C engine, Windows amd64 |
| `opngx-2.3.0.tar.gz` | Python sdist (numpy fallback) |
| `opngx-2.3.0-linux-x86_64.tar.gz` | static Linux engine + docs |
| `opngx_2.3.0_amd64.deb` | Debian/Ubuntu package of the engine |
| `SHA256SUMS` | checksums for all of the above |
