# opngx v2.3.1: million-frame recordings on Windows, video rendering on all cores

**Released:** 2026-12-22 · **ABI:** 5 (unchanged) · **License:** MIT
**Developer:** Shuvam Banerji Seal

Pixel values, frame names and frame order are unchanged from v2.3.0.

## Fixed

- **Windows: very long extractions no longer slow to a crawl.** A
  1,500,000-frame extraction dropped to about 5 frames per second near frame
  1,250,000, with the disk idle. Windows gives every file with a long name a
  second, hidden 8.3 name (`SQ1A2B~1.PNG`) and must find a free one for each new
  file; past about a million similar names in one folder that search takes a
  fifth of a second per file. Frames from number 100,000 on are now written
  without an 8.3 name. File names, contents, order, dates and the single folder
  stay the same. Each run first checks that this works on the output drive and
  otherwise writes files as before. PNG, TIFF, PGM, BMP, JPEG, WebP and JPEG
  2000 are covered.
- **Rendering a long recording no longer needs gigabytes of memory.** v2.3.0
  prepared 1/32 of the recording at a time; now at most 16 MB per block. The
  progress bar and *Cancel* also react sooner on long recordings.

**To finish a stalled extraction:** install v2.3.1 and run it again into the same
folder with the same settings. It starts at the first frame and overwrites the
files already there.

## Faster: video rendering uses all cores

One encoder cannot keep a modern processor busy with small frames: v2.3.0 used 2
to 6 of 16 threads. Long H.264, H.265, VP9, AV1, FFV1 and Motion-JPEG renders are
now cut into consecutive parts. Every core encodes one part and takes the next as
soon as it is done.

Frames per second on 16 threads (Ryzen 7 250), same recording and settings:

| codec | v2.3.0 | v2.3.1 |
|---|---:|---:|
| VP9, 256×300 | 504 | 1,461 |
| AV1, 256×300 | 352 | 976 |
| H.265, 256×300 | 1,623 | 2,193 |
| H.264, 256×300 | 2,219 | 2,934 |
| Motion-JPEG, 256×300 | 4,029 | 4,950 |
| FFV1, 256×300 | 3,332 | 3,624 |
| H.264, 39×47, 400,000 frames | 22,107 | 39,206 |
| Motion-JPEG, 39×47, 400,000 frames | 42,288 | 52,417 |
| FFV1, 39×47, 400,000 frames | 36,260 | 43,803 |

- **Frames stay in recording order.** Parts are joined by their position in the
  recording, never by the order they finish in. The joined file is then checked
  frame by frame against the parts (contents and display times). If anything
  differs, the video is encoded again in one piece.
- **Disk space:** until the join, the parts need as much free space as the video.
- **Cancelling** keeps the video from its first frame up to the first missing one.
- ProRes, uncompressed AVI, GIF and the GPU encoder still use one encoder.

## Verification

- **The Windows slowdown, reproduced and fixed on real NTFS** (GitHub's Windows
  machine, 8.3 names on, 1,500,000 tiny frames into one folder). The
  v2.3.0 method ran at about 500 frames/s, fell to 72 frames/s past 1,000,000 files
  and was stopped at 1,092,920 frames after 45 minutes. v2.3.1 finished all
  1,500,000 in 11 minutes at up to 2,700 frames/s, with names and dates in frame
  order. A smaller check of the same thing runs on Windows with every change.
- **Order at full scale:** 1,500,000 frames, each carrying its own number in its
  pixels, extracted by 16 threads on Linux: every file holds the right frame; name order,
  date order and the timestamp table equal frame order.
- **Video order:** numbered frames read back from finished H.264, H.265, VP9,
  AV1, FFV1 and Motion-JPEG videos, with the first part made to finish last. Parts
  joined in the wrong order on purpose are noticed and the video is made again.
- **Engine suite 57/57** on Linux, 55/55 for the Windows engine under Wine;
  **pytest 155** on Linux.
- The parallel renders were tested on Linux, and for Windows with the bundled
  Windows ffmpeg under Wine.

## Assets

| File | What |
|---|---|
| `opngx-setup-v2.3.1.exe` | Windows installer: studio, engine, ffmpeg, docs, sample modules; uninstaller |
| `opngx-studio-portable-v2.3.1.exe` | Windows studio, single file, no install |
| `opngx-studio-linux-x86_64-v2.3.1` | Linux studio, single file (engine, Qt, ffmpeg) |
| `opngx-engine-v2.3.1.exe` | Windows CLI engine only |
| `opngx-2.3.1-py3-none-manylinux2014_x86_64.manylinux_2_17_x86_64.whl` | Python package + C engine, Linux x86_64 |
| `opngx-2.3.1-py3-none-win_amd64.whl` | Python package + C engine, Windows amd64 |
| `opngx-2.3.1.tar.gz` | Python sdist (numpy fallback) |
| `opngx-2.3.1-linux-x86_64.tar.gz` | static Linux engine + docs |
| `opngx_2.3.1_amd64.deb` | Debian/Ubuntu package of the engine |
| `SHA256SUMS` | checksums for all of the above |
