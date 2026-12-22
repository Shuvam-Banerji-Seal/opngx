/*
 * extract.c — parallel extraction engine.
 *
 * Design notes (see plans/plan.md):
 *  - input is mmap'ed read-only; frames are seek-addressable => perfect parallelism
 *  - one thread-local compressor + buffers per worker (no locks in hot path)
 *  - progress via atomics; cooperative cancel checked per frame
 *  - writes are single-shot write() syscalls; kernel page cache absorbs bursts
 */
#include "opngx.h"
#include <time.h>
#include "footage.h"
#include "transform.h"
#include "pngout.h"
#include "compress.h"
#include "port.h"
#include "encode.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <stdatomic.h>
#include <ctype.h>


struct opngx_job {
    /* owned copies */
    char *bin_path, *footage_path, *out_dir, *prefix, *ext;

    opngx_params p;
    uint8_t  lut8[256];
    uint16_t lut16[256];

    int64_t  stride;
    int64_t  frames_total;
    int64_t  start_index;    /* first frame index (for subrange/bench) */
    size_t   raw_len;        /* filtered-scanline bytes */
    int      color_type;     /* PNG color type in use (6 or 0) */
    size_t   idat_cap;
    size_t   file_cap;

    /* region of interest (cycle 22). src_* is the full recorded frame;
     * out_* is the cropped window that is actually encoded. */
    uint32_t src_w, src_h;
    uint32_t out_w, out_h;

    opngx_mapped_file mf;
    uint8_t *map;            /* == mf.map (convenience) */
    size_t   map_len;        /* == mf.len               */

    _Atomic int64_t done;
    _Atomic int     cancel;
    _Atomic int     backend_seen;   /* first worker reports real backend */
    _Atomic long long last_ms;      /* progress throttle (monotonic ms)   */
    _Atomic long long cb_last_ms;   /* push-callback throttle             */

    /* v2.0.4: frame-header timestamps captured by the workers while they
     * extract (NULL unless export_timestamps). The CSV used to be built by
     * a single-threaded pass over all N headers BEFORE extraction started:
     * on Windows (little read-ahead for mapped files) that was 50 000
     * scattered disk reads between clicking Extract and the first frame. */
    uint64_t *ts_buf;
    uint8_t  *ts_have;

    /* v2.1.1: frame-order file names and times. name_width = digits of the
     * recording's last frame index (at least 5, TimeViewer's width): a
     * 500,000-frame recording used 5-digit names, so name order put
     * brow_100000 between brow_10000 and brow_10001. mtime_base_ms: file
     * times follow frame order (the threads wrote them out of order). */
    int      name_width;
    int64_t  mtime_base_ms;
    int      allow_mixed;     /* opngx_job_allow_mixed() */
    port_linkdir *links;      /* Windows, > 100,000 frames: no 8.3 names (port.h) */

    opngx_stats stats;
    char err[512];
};

static void fill_luts(opngx_job *j) {
    double b, c, g;
    switch (j->p.mode) {
    case OPNGX_MODE_RAW:      b = 0; c = 0; g = 1; break;
    case OPNGX_MODE_CUSTOM:   b = j->p.brightness; c = j->p.contrast; g = j->p.gamma; break;
    case OPNGX_MODE_REFERENCE:
    default:                  b = j->p.brightness; c = j->p.contrast; g = j->p.gamma; break;
    }
    opngx_build_lut8(j->lut8, b, c, g);
    opngx_build_lut16(j->lut16, b, c, g);
}

opngx_job *opngx_job_create(const opngx_params *pin, char *err, size_t err_cap) {
    if (err && err_cap) err[0] = '\0';
    opngx_job *j = calloc(1, sizeof(*j));
    if (!j) { if (err) snprintf(err, err_cap, "oom"); return NULL; }

    j->p = *pin;
    /* own the strings */
    j->bin_path   = strdup(pin->bin_path ? pin->bin_path : "");
    j->out_dir    = strdup(pin->out_dir ? pin->out_dir : ".");
    j->prefix     = strdup(pin->prefix ? pin->prefix : "brow_");
    j->ext        = strdup(pin->ext ? pin->ext : ".Png");
    j->footage_path = pin->footage_path ? strdup(pin->footage_path) : NULL;
    j->p.bin_path = j->bin_path; j->p.out_dir = j->out_dir;
    j->p.prefix = j->prefix; j->p.ext = j->ext; j->p.footage_path = j->footage_path;

    /* --- geometry resolution order: explicit > XML > error --- */
    footage_t ft;
    int have_ft = 0;
    if (j->footage_path && j->footage_path[0]) {
        if (footage_load(j->footage_path, &ft) == 0) have_ft = 1;
        else { snprintf(j->err, sizeof j->err, "cannot parse footage '%s'", j->footage_path); goto fail; }
    }
    if (j->p.width == 0 || j->p.height == 0) {
        if (!have_ft) { snprintf(j->err, sizeof j->err,
            "unknown geometry: provide --width/--height or a .footage sidecar"); goto fail; }
        j->p.width = ft.resolution_x;
        j->p.height = ft.resolution_y;
    }
    /* FIX-1 (cycle 22): reference mode takes its B/C/G from the sidecar
     * only when the caller asks for it (`use_sidecar_transform`). Before,
     * an explicit user transform was silently discarded, so
     * `reference --gamma 2.0` produced sidecar B49/C18/G1 pixels while the
     * studio preview — which honours the spins — showed something else.
     * The preview and the file must agree.
     *
     * We cannot infer "user supplied a value" from the struct: the
     * defaults are brightness=0, contrast=0, gamma=1, which are also
     * perfectly meaningful user choices (identity in reference terms).
     * Hence the explicit flag. python/src/opngx/extractor.py resolves the
     * transform itself and always passes use_sidecar_transform = 0. */
    if (j->p.mode == OPNGX_MODE_REFERENCE) {
        if (!have_ft) { snprintf(j->err, sizeof j->err,
            "reference mode needs a .footage sidecar (for Brightness/Contrast)"); goto fail; }
        if (j->p.use_sidecar_transform & 1) j->p.brightness = ft.brightness;
        if (j->p.use_sidecar_transform & 2) j->p.contrast   = ft.contrast;
        if (j->p.use_sidecar_transform & 4) j->p.gamma      = ft.gamma;
        if (!(ft.brightness == 49.0 && ft.contrast == 18.0 && ft.gamma == 1.0))
            fprintf(stderr, "opngx: WARNING: footage settings (B=%.0f C=%.0f G=%g) differ from the "
                    "verified operating point (B=49 C=18 G=1); pixel fidelity not guaranteed.\n",
                    ft.brightness, ft.contrast, ft.gamma);
    }

    /* --- region of interest (cycle 22) -----------------------------------
     * crop is a pure source-window selection: nothing is resampled, so a
     * cropped frame is byte-identical to the corresponding sub-rectangle
     * of an uncropped one. crop_w/crop_h == 0 mean "to the frame edge"
     * (x..W-1 / y..H-1), exactly as the CLI help, the python API and the
     * studio define it. v1.7.0 expanded 0 to the FULL width instead, so
     * `--crop 10,5,0,0` was rejected as "does not fit" (cycle 23). */
    if (j->p.crop_x >= j->p.width || j->p.crop_y >= j->p.height) {
        snprintf(j->err, sizeof j->err,
            "crop origin %u,%u lies outside the %ux%u frame",
            j->p.crop_x, j->p.crop_y, j->p.width, j->p.height);
        goto fail;
    }
    if (j->p.crop_w == 0) j->p.crop_w = j->p.width  - j->p.crop_x;
    if (j->p.crop_h == 0) j->p.crop_h = j->p.height - j->p.crop_y;
    if (
        j->p.crop_w > j->p.width  - j->p.crop_x ||
        j->p.crop_h > j->p.height - j->p.crop_y) {
        snprintf(j->err, sizeof j->err,
            "crop %u,%u %ux%u does not fit inside the %ux%u frame",
            j->p.crop_x, j->p.crop_y, j->p.crop_w, j->p.crop_h,
            j->p.width, j->p.height);
        goto fail;
    }

    j->stride = j->p.frame_stride > 0 ? j->p.frame_stride : (int64_t)(8 + (size_t)j->p.width * j->p.height);
    j->src_w = j->p.width; j->src_h = j->p.height;
    j->out_w = j->p.crop_w; j->out_h = j->p.crop_h;

    /* --- map input --- */
    if (port_map_file(j->bin_path, &j->mf)) {
        snprintf(j->err, sizeof j->err, "cannot map '%s'", j->bin_path);
        goto fail;
    }
    j->map = (uint8_t *)j->mf.map;
    j->map_len = j->mf.len;

    /* --- frame count --- */
    int64_t cap_frames = (int64_t)(j->map_len / (size_t)j->stride);
    if (j->p.num_frames >= 0) j->frames_total = j->p.num_frames < cap_frames ? j->p.num_frames : cap_frames;
    else if (have_ft && ft.num_images > 0) j->frames_total = ft.num_images < cap_frames ? ft.num_images : cap_frames;
    else j->frames_total = cap_frames;
    if (j->frames_total <= 0) { snprintf(j->err, sizeof j->err, "no frames to extract"); goto fail; }
    {
        int digits = 1;
        for (int64_t v = cap_frames > 1 ? cap_frames - 1 : 0; v >= 10; v /= 10) digits++;
        j->name_width = digits > 5 ? digits : 5;
    }

    /* --- buffers sizing --- */
    if (j->p.format < 0 || j->p.format > 4) j->p.format = OPNGX_FMT_PNG;
    if (j->p.jpeg_quality <= 0) j->p.jpeg_quality = 90;
    /* 16-bit containers: PNG, TIFF and PGM (v2.1); BMP/JPEG are 8-bit only */
    if ((j->p.format == OPNGX_FMT_BMP || j->p.format == OPNGX_FMT_JPG) && j->p.bit_depth == 16) {
        fprintf(stderr, "opngx: note: BMP/JPEG are 8-bit containers; using 8-bit.\n");
        j->p.bit_depth = 8;
    }
    /* default extension per format unless caller set one explicitly */
    if (!pin->ext || !pin->ext[0]) {
        static const char *defs[] = { ".Png", ".bmp", ".tif", ".jpg", ".pgm" };
        free(j->ext);
        j->ext = strdup(defs[j->p.format]);
        j->p.ext = j->ext;
    }
    j->color_type = (j->p.channels == 0) ? 0 : 6;   /* 0 = gray fast path */
    size_t bytes_per_px;
    if (j->color_type == 0) bytes_per_px = (j->p.bit_depth == 16) ? 2 : 1;
    else                    bytes_per_px = (j->p.bit_depth == 16) ? 8 : 4;
    /* scanline buffers are sized to the CROPPED window, not the full frame */
    j->raw_len = (size_t)j->out_h * ((size_t)j->out_w * bytes_per_px + 1);

    j->idat_cap = j->raw_len + j->raw_len / 8 + 256; /* >= any deflate bound */
    /* BMP/TIFF/JPEG containers are not bounded by the PNG scanline size:
     * an 8-bit BMP adds a 1078-byte header+palette and 4-byte row padding,
     * JPEG markers/tables ~600 B. For a small crop (e.g. 17x9) that
     * overflowed the old idat_cap+128 bound and every frame failed with
     * mask 0x10 (cycle 23). */
    j->file_cap = j->idat_cap + 128;
    if (j->p.format != OPNGX_FMT_PNG)
        j->file_cap += (size_t)(j->out_w + 4) * j->out_h * (j->p.bit_depth == 16 ? 2 : 1) + 4096;

    fill_luts(j);
    atomic_store(&j->done, 0);
    atomic_store(&j->cancel, 0);
                atomic_store(&j->cb_last_ms, 0);
                memset(&j->stats, 0, sizeof j->stats);
    j->stats.frames_total = j->frames_total;
    return j;

fail:
    if (err && err_cap) { strncpy(err, j->err, err_cap - 1); err[err_cap-1] = '\0'; }
    if (j->mf.map || j->mf._handle) port_unmap_file(&j->mf);
    free(j->bin_path); free(j->out_dir); free(j->prefix); free(j->ext); free(j->footage_path);
    free(j->ts_buf); free(j->ts_have);
    free(j);
    return NULL;
}

/* ---- timestamps pre-pass: read u64 LE headers sequentially ---- */
/* Rows for every frame the workers captured (all of them on success; the
 * extracted ones after a cancel or failure), in frame order. */
static int write_timestamps(opngx_job *j) {
    char path[1200];
    snprintf(path, sizeof path, "%s/%s_timestamps.csv", j->out_dir, j->prefix);
    FILE *fp = port_fopen_u8(path, "w");
    if (!fp) { snprintf(j->err, sizeof j->err, "open %.380s: %s", path, strerror(errno)); return -1; }
    char *buf = malloc(1 << 16);           /* per call: jobs may run concurrently */
    if (buf) setvbuf(fp, buf, _IOFBF, 1 << 16);
    fprintf(fp, "frame_index,timestamp_raw,timestamp_hex\n");
    for (int64_t i = 0; i < j->frames_total; i++) {
        if (!j->ts_have[i]) continue;
        uint64_t ts = j->ts_buf[i];
        fprintf(fp, "%lld,%llu,0x%016llX\n", (long long)(j->start_index + i),
                (unsigned long long)ts, (unsigned long long)ts);
    }
    int bad = ferror(fp);
    bad |= fclose(fp);
    free(buf);                             /* after fclose: the stream used it */
    if (bad) { snprintf(j->err, sizeof j->err, "write %.380s failed", path); return -1; }
    return 0;
}

/* ---- metadata.json ---- */
/* Paths are written with opngx_json_fputs (util.c): every Windows path holds
 * backslashes, and v2.2.0 wrote them raw, so metadata.json was invalid JSON
 * on Windows (cycle 30). */
static int write_metadata(opngx_job *j, const footage_t *ft) {
    char path[1200];
    snprintf(path, sizeof path, "%s/metadata.json", j->out_dir);
    FILE *fp = port_fopen_u8(path, "w");
    if (!fp) { snprintf(j->err, sizeof j->err, "open %.380s: %s", path, strerror(errno)); return -1; }
    fprintf(fp, "{\n");
    fprintf(fp, "  \"engine\": \"opngx %s\",\n", OPNGX_VERSION);
    fputs("  \"source_bin\": ", fp); opngx_json_fputs(fp, j->bin_path); fputs(",\n", fp);
    fprintf(fp, "  \"width\": %u,\n", j->p.width);
    fprintf(fp, "  \"height\": %u,\n", j->p.height);
    fprintf(fp, "  \"output_width\": %u,\n", j->out_w);
    fprintf(fp, "  \"output_height\": %u,\n", j->out_h);
    fprintf(fp, "  \"crop\": {\"x\": %u, \"y\": %u, \"w\": %u, \"h\": %u},\n",
            j->p.crop_x, j->p.crop_y, j->out_w, j->out_h);
    fprintf(fp, "  \"frames\": %lld,\n", (long long)j->frames_total);
    fprintf(fp, "  \"frame_stride_bytes\": %lld,\n", (long long)j->stride);
    fprintf(fp, "  \"mode\": \"%s\",\n",
            j->p.mode == OPNGX_MODE_RAW ? "raw" :
            j->p.mode == OPNGX_MODE_CUSTOM ? "custom" : "reference");
    fprintf(fp, "  \"transform\": {\"brightness\": %.1f, \"contrast\": %.1f, \"gamma\": %g},\n",
            j->p.brightness, j->p.contrast, j->p.gamma);
    fprintf(fp, "  \"bit_depth\": %d,\n", j->p.bit_depth);
    if (ft && ft->camera_name[0]) {
        fputs("  \"camera_name\": ", fp); opngx_json_fputs(fp, ft->camera_name); fputs(",\n", fp);
    }
    if (ft && ft->framerate > 0) fprintf(fp, "  \"framerate_nominal\": %g,\n", ft->framerate);
    if (ft && ft->framerate_real > 0) fprintf(fp, "  \"framerate_real\": %g,\n", ft->framerate_real);
    if (ft && ft->exposure >= 0) fprintf(fp, "  \"exposure_us\": %g,\n", ft->exposure);

    /* timestamp-derived stats */
    if (j->frames_total > 1) {
        uint64_t t0, tN;
        memcpy(&t0, j->map + (size_t)j->start_index * (size_t)j->stride, 8);
        memcpy(&tN, j->map + (size_t)(j->start_index + j->frames_total - 1)
                             * (size_t)j->stride, 8);
        double span = (double)tN - (double)t0;
        if (span > 0) {
            fprintf(fp, "  \"timestamp_first\": %llu,\n", (unsigned long long)t0);
            fprintf(fp, "  \"timestamp_last\": %llu,\n", (unsigned long long)tN);
            fprintf(fp, "  \"effective_fps_from_timestamps\": %.3f,\n",
                    (double)(j->frames_total-1) / (span / 1e6));
        }
    }
    fprintf(fp, "  \"backend\": \"%s\"\n", j->stats.backend_used);
    fprintf(fp, "}\n");
    fclose(fp);
    return 0;
}

/* ---- parallel extraction core (portable worker pool) ---- */
typedef struct {
    opngx_job      *job;
    _Atomic int64_t cursor;   /* dynamic chunk claimer */
    _Atomic int     hard;
    long long       start_ms;
    int64_t         ahead;    /* read-ahead distance in frames (one round of chunks) */
} extract_shared_t;

/* write frame i of this run (its number in the recording decides how) */
static int put_frame(const opngx_job *j, int64_t i, const char *path, const void *buf, size_t n) {
    int64_t index = j->start_index + i;
    if (j->links && index >= PORT_LINK_FROM)
        return port_linkdir_write(j->links, (uint32_t)index, path, buf, n, j->mtime_base_ms + i);
    return port_write_whole_file_t(path, buf, n, j->mtime_base_ms + i);
}

static void extract_worker(const port_worker_ctx *w, void *ud) {
    (void)w;
    extract_shared_t *sh = (extract_shared_t *)ud;
    opngx_job *j = sh->job;

    const int64_t N = j->frames_total;
    const uint32_t W = j->out_w, H = j->out_h;   /* encoded (cropped) size */
    const uint32_t SW = j->src_w;                /* full recorded frame  */
    const uint32_t CX = j->p.crop_x, CY = j->p.crop_y;
    const int cropped = (CX != 0 || CY != 0 || W != SW || H != j->src_h);
    const size_t src_win = (size_t)W * (size_t)H;   /* crop window bytes */
    const int64_t stride = j->stride;
    const int64_t base = j->start_index;
    const int bits16 = (j->p.bit_depth == 16);
    const int fmt = j->p.format;
    const uint8_t *lut8 = j->lut8;

    cctx *c = cctx_create(
        j->p.backend == OPNGX_BACKEND_ZLIB ? C_BACKEND_ZLIB :
        j->p.backend == OPNGX_BACKEND_LIBDEFLATE ? C_BACKEND_LIBDEFLATE :
        C_BACKEND_AUTO, j->p.level);
    uint8_t *scan = malloc(j->raw_len);
    uint8_t *idat = malloc(j->idat_cap);
    uint8_t *filebuf = malloc(j->file_cap);
    /* only allocated when a crop is active; NULL keeps the uncropped path
     * byte-for-byte and allocation-identical to before. */
    uint8_t *win = cropped ? malloc(src_win) : NULL;
    char path[1200];

    if (!c || !scan || !idat || !filebuf || (cropped && !win))
        atomic_fetch_add(&sh->hard, 1);

    if (c && scan && idat && filebuf && (!cropped || win)) {
        /* AR-1 fix: persist the compressor's real backend id. Nothing ever
         * wrote backend_seen before, so opngx_stats.backend_used claimed
         * "libdeflate" unconditionally — a lie on zlib-only builds. */
        atomic_store_explicit(&j->backend_seen, cctx_backend_id(c),
                              memory_order_relaxed);
        const int64_t G = 32;   /* dynamic chunk size */
        for (;;) {
            int64_t i = atomic_fetch_add_explicit(&sh->cursor, G,
                                                  memory_order_relaxed);
            if (i >= N) break;
            int64_t end = i + G < N ? i + G : N;
            /* read-ahead: start the OS reading the chunk that will be claimed
             * one round from now, so storage sees big, deep requests instead
             * of one 4 KB page fault per thread at a time */
            if (i + sh->ahead < N) {
                int64_t pa = i + sh->ahead, pe = pa + G < N ? pa + G : N;
                port_prefetch(j->map + (size_t)(base + pa) * (size_t)stride,
                              (size_t)(pe - pa) * (size_t)stride);
            }
            for (; i < end; i++) {
                if (atomic_load_explicit(&j->cancel, memory_order_relaxed))
                    continue;
                if (atomic_load_explicit(&sh->hard, memory_order_relaxed))
                    continue;

                const uint8_t *frame = j->map +
                    (size_t)(base + i) * (size_t)stride + 8;
                if (j->ts_buf) {      /* the header is already in hand: free */
                    memcpy(&j->ts_buf[i], frame - 8, 8);   /* LE on LE hosts */
                    j->ts_have[i] = 1;
                }

                if (cropped) {
                    /* gather the crop window row-major; no resampling, so
                     * cropped pixels equal the source sub-rectangle. */
                    for (uint32_t y = 0; y < H; y++)
                        memcpy(win + (size_t)y * W,
                               frame + (size_t)(CY + y) * SW + CX, W);
                    frame = win;
                }

                if (fmt != OPNGX_FMT_PNG) {
                    size_t flen2 = 0;
                    if (bits16) {
                        /* 16-bit TIFF / PGM: the same lut16 as 16-bit PNG.
                         * scan holds >= H*(2W+1) bytes whenever bits16 */
                        uint16_t *s16 = (uint16_t *)(void *)scan;
                        for (uint32_t k = 0; k < W * H; k++)
                            s16[k] = j->lut16[frame[k]];
                        flen2 = (fmt == OPNGX_FMT_TIF)
                            ? opngx_encode_tiff16_gray(s16, W, H, filebuf, j->file_cap)
                            : opngx_encode_pgm(NULL, s16, W, H, filebuf, j->file_cap);
                        goto encoded;
                    }
                    /* map then hand to the non-PNG encoder */
                    for (uint32_t k = 0; k < W * H; k++)
                        scan[k] = lut8[frame[k]];
                    switch (fmt) {
                    case OPNGX_FMT_BMP:
                        flen2 = opngx_encode_bmp_gray(scan, W, H,
                                                      filebuf, j->file_cap);
                        break;
                    case OPNGX_FMT_TIF:
                        flen2 = opngx_encode_tiff(scan, W, H, 1,
                                                  filebuf, j->file_cap);
                        break;
                    case OPNGX_FMT_JPG:
                        flen2 = opngx_encode_jpg(scan, W, H,
                                                 j->p.jpeg_quality,
                                                 filebuf, j->file_cap);
                        break;
                    case OPNGX_FMT_PGM:
                        flen2 = opngx_encode_pgm(scan, NULL, W, H,
                                                 filebuf, j->file_cap);
                        break;
                    }
encoded:
                    if (flen2 == 0) { atomic_fetch_add(&sh->hard, 16); continue; }
                    snprintf(path, sizeof path, "%s/%s%0*lld%s", j->out_dir,
                             j->prefix, j->name_width, (long long)(base + i), j->ext);
                    if (put_frame(j, i, path, filebuf, flen2)) {
                        atomic_fetch_add(&sh->hard, 8);
                        continue;
                    }
                    goto progress_bump;
                }

                if (j->color_type == 0) {
                    if (bits16) opngx_expand_gray16(frame, W, H, j->lut16, scan);
                    else        opngx_expand_gray8 (frame, W, H, j->lut8,  scan);
                } else {
                    if (bits16) opngx_expand_rgba16(frame, W, H, j->lut16, scan);
                    else        opngx_expand_rgba8 (frame, W, H, j->lut8,  scan);
                }

                size_t idat_len = cctx_compress(c, scan, j->raw_len,
                                                idat + 6, j->idat_cap - 6);
                if (idat_len == 0) { atomic_fetch_add(&sh->hard, 2); continue; }

                size_t zlen = opngx_zlib_wrap(idat, j->idat_cap,
                                              idat + 6, idat_len,
                                              scan, j->raw_len);
                if (zlen != idat_len + 6) { atomic_fetch_add(&sh->hard, 4); continue; }

                size_t flen = opngx_png_assemble(filebuf, W, H,
                                                 bits16 ? 16 : 8,
                                                 j->color_type, idat, zlen);

                snprintf(path, sizeof path, "%s/%s%0*lld%s", j->out_dir,
                         j->prefix, j->name_width, (long long)(base + i), j->ext);
                if (put_frame(j, i, path, filebuf, flen)) {
                    atomic_fetch_add(&sh->hard, 8);
                    continue;
                }
progress_bump:;
                long long done_now =
                    atomic_fetch_add_explicit(&j->done, 1,
                                              memory_order_relaxed) + 1;

                /* ADD-6: push progress to the caller's callback, throttled
                 * to ~100 ms so bindings get live updates without polling. */
                if (j->p.progress_fn) {
                    long long ms = (long long)(port_now_s() * 1000.0);
                    long long exp = atomic_load(&j->cb_last_ms);
                    if (ms - exp >= 100 &&
                        atomic_compare_exchange_strong(&j->cb_last_ms,
                                                       &exp, ms)) {
                        j->p.progress_fn(done_now, N, j->p.progress_user);
                    }
                }

                /* live progress: any worker may claim the next 250ms slot */
                if (j->p.verbose) {
                    long long ms = (long long)(port_now_s() * 1000.0);
                    long long exp_ms = atomic_load(&j->last_ms);
                    if (ms - exp_ms >= 250 &&
                        atomic_compare_exchange_strong(&j->last_ms,
                                                       &exp_ms, ms)) {
                        double el = (ms - sh->start_ms) / 1000.0;
                        double frac = (double)done_now / (double)N;
                        double eta = frac > 0.004 ? el / frac - el : 0.0;
                        fprintf(stderr,
                                "\ropngx: %lld/%lld (%5.1f%%)  %7.0f fps  eta %4.0fs",
                                done_now, (long long)N, 100.0 * frac,
                                el > 0 ? done_now / el : 0.0, eta);
                        fflush(stderr);
                    }
                }
            }
        }
    }
    cctx_free(c);
    free(scan); free(idat); free(filebuf); free(win);
}


void opngx_job_allow_mixed(opngx_job *j, int allow) { if (j) j->allow_mixed = allow ? 1 : 0; }

static uint64_t fnv1a(const void *p, size_t n, uint64_t h) {
    const uint8_t *b = (const uint8_t *)p;
    for (size_t i = 0; i < n; i++) { h ^= b[i]; h *= 1099511628211ULL; }
    return h;
}

/* The identity of what this run writes: the recording (first frame header,
 * frames in the file, geometry) and every setting that changes pixels or
 * names. Two runs with the same lines may share a folder (re-run, extend);
 * anything else would mix two sequences. */
static void run_identity(const opngx_job *j, char *rec, size_t rcap, char *set, size_t scap) {
    uint64_t ts0 = 0;
    if (j->map_len >= 8) memcpy(&ts0, j->map, 8);
    snprintf(rec, rcap, "recording=first_timestamp %llu, frames %lld, %ux%u",
             (unsigned long long)ts0, (long long)(j->map_len / (size_t)j->stride),
             j->src_w, j->src_h);
    uint64_t h = fnv1a(j->lut8, sizeof j->lut8, 1469598103934665603ULL);
    snprintf(set, scap, "settings=curve %016llx, bits %d, channels %d, format %d, quality %d, "
             "crop %u,%u,%ux%u, names %s#%s",
             (unsigned long long)h, j->p.bit_depth, j->color_type, j->p.format,
             j->p.format == OPNGX_FMT_JPG ? j->p.jpeg_quality : 0,
             j->p.crop_x, j->p.crop_y, j->out_w, j->out_h, j->prefix, j->ext);
}

static int read_line(FILE *fp, const char *key, char *out, size_t cap) {
    char line[1024];
    rewind(fp);
    size_t kl = strlen(key);
    while (fgets(line, sizeof line, fp)) {
        if (!strncmp(line, key, kl)) {
            line[strcspn(line, "\r\n")] = 0;
            snprintf(out, cap, "%s", line);
            return 1;
        }
    }
    return 0;
}

static int output_guard(opngx_job *j) {
    char path[1200], rec[256], set[512], old_rec[1024] = "", old_set[1024] = "", old_src[1024] = "";
    /* a hidden dot-file: frame globbing (`*.png`, glob('*')) never sees it */
    snprintf(path, sizeof path, "%s/.opngx-run", j->out_dir);
    run_identity(j, rec, sizeof rec, set, sizeof set);
    FILE *fp = port_fopen_u8(path, "r");
    if (fp) {
        read_line(fp, "recording=", old_rec, sizeof old_rec);
        read_line(fp, "settings=", old_set, sizeof old_set);
        read_line(fp, "source=", old_src, sizeof old_src);
        fclose(fp);
        int same = !strcmp(old_rec, rec) && !strcmp(old_set, set);
        if (!same && !j->allow_mixed) {
            /* the message is cut to fit j->err on purpose: 171 fixed chars + 38 + 2 x 150
             * = 509 < 512, so GCC 16 no longer flags it (-Werror broke RelWithDebInfo) */
            int n = snprintf(j->err, sizeof j->err,
                     "the output folder already holds frames of %s (%.150s). Writing this run "
                     "there would mix two sequences. Choose an empty folder, or allow mixing "
                     "explicitly (--allow-mixed). Folder: %.150s",
                     strcmp(old_rec, rec) ? "ANOTHER recording" : "the same recording with OTHER settings",
                     old_src[0] ? old_src + 7 : "see .opngx-run", j->out_dir);
            (void)n;
            return -1;
        }
    }
    port_set_hidden(path, 0);  /* a hidden file cannot be rewritten on Windows */
    fp = port_fopen_u8(path, "w");
    if (fp) {  /* best effort: the guard must never block a writable run */
        fprintf(fp, "opngx-run 1 (written by opngx %s; identifies the frames in this folder)\n%s\n%s\nsource=%s\n",
                OPNGX_VERSION, rec, set, j->bin_path ? j->bin_path : "");
        fclose(fp);
        port_set_hidden(path, 1);
    }
    return 0;
}

int opngx_job_run(opngx_job *j) {
    if (!j) return -1;
    if (port_mkdir_p(j->out_dir)) { snprintf(j->err, sizeof j->err, "mkdir %.300s failed", j->out_dir); return -1; }
    if (output_guard(j)) return -1;

    /* timestamps: captured by the workers, written after the pool */
    free(j->ts_buf); free(j->ts_have);
    j->ts_buf = NULL; j->ts_have = NULL;
    if (j->p.export_timestamps && j->frames_total > 0) {
        j->ts_buf = malloc((size_t)j->frames_total * sizeof *j->ts_buf);
        j->ts_have = calloc((size_t)j->frames_total, 1);
        if (!j->ts_buf || !j->ts_have) {
            snprintf(j->err, sizeof j->err, "out of memory for %lld timestamps", (long long)j->frames_total);
            return -1;
        }
    }


    /* geometry sanity for mmap reads */
    const int64_t N = j->frames_total;
    const int64_t stride = j->stride;
    const uint32_t W = j->p.width, H = j->p.height;
    if ((uint64_t)N * (uint64_t)stride > j->map_len) {
        snprintf(j->err, sizeof j->err, "file truncated: need %lld bytes, have %zu",
                 (long long)(N*stride), j->map_len);
        return -1;
    }

    double t0 = port_now_s();
    /* frame i of this run gets mtime base + i ms; the last one "now" */
    j->mtime_base_ms = (int64_t)time(NULL) * 1000 - (N > 0 ? N - 1 : 0);
    atomic_store(&j->done, 0);
    atomic_store(&j->backend_seen, 0);
    atomic_store(&j->last_ms, 0);
    int jobs_effective = j->p.jobs > 0 ? j->p.jobs : port_cpu_count();

    extract_shared_t sh;
    sh.job = j;
    sh.cursor = 0;
    sh.hard = 0;
    sh.start_ms = (long long)(t0 * 1000.0);
    sh.ahead = (int64_t)jobs_effective * 32;   /* G chunks, one per worker */
    /* the first round has nobody "behind" it to prefetch: do it here */
    {
        int64_t first = sh.ahead < N ? sh.ahead : N;
        if (first > 0)
            port_prefetch(j->map + (size_t)j->start_index * (size_t)stride,
                          (size_t)first * (size_t)stride);
    }

    j->links = j->start_index + N > PORT_LINK_FROM ? port_linkdir_open(j->out_dir) : NULL;
    port_spawn_workers(jobs_effective, extract_worker, &sh);
    port_linkdir_close(j->links);
    j->links = NULL;
    if (j->p.verbose)
        fprintf(stderr, "\n");

    int hard_fail = atomic_load(&sh.hard);
    double dt = port_now_s() - t0;
    /* written even after a cancel / failure: rows for what was extracted */
    int ts_fail = j->ts_buf ? write_timestamps(j) : 0;
    snprintf(j->stats.backend_used, sizeof j->stats.backend_used, "%s",
             atomic_load(&j->backend_seen) == C_BACKEND_ZLIB ? "zlib" :
             "libdeflate");
    j->stats.seconds = dt;
    j->stats.frames_written = atomic_load(&j->done);
    j->stats.bytes_written = j->stats.frames_written *
        (uint64_t)(8 + (int64_t)W * H); /* input bytes consumed */
    j->stats.mib_per_s_in = dt > 0 ? (double)j->stats.bytes_written / (1048576.0 * dt) : 0;
    j->stats.frames_per_s = dt > 0 ? (double)j->stats.frames_written / dt : 0;
    if (j->p.verbose)
        fprintf(stderr, "\ropngx: %lld/%lld (100.0%%)%*s\n",
                (long long)j->stats.frames_written, (long long)N, 20, "");

    /* ADD-6: guaranteed final push with the true end state */
    if (j->p.progress_fn)
        j->p.progress_fn(j->stats.frames_written, N, j->p.progress_user);

    if (hard_fail) {
        const char *what =
            (hard_fail & 16) ? "encoder buffer/encode failure" :
            (hard_fail & 8)  ? "file write failure (disk full? permission? "
                               "output path unavailable?)" :
            (hard_fail & 4)  ? "zlib container wrap failure" :
            (hard_fail & 2)  ? "deflate compression failure" :
            (hard_fail & 1)  ? "worker buffer allocation failure (out of memory)"
                             : "unknown worker error";
        snprintf(j->err, sizeof j->err,
                 "extraction aborted: %s (mask 0x%x, %lld frame(s) written "
                 "of %lld). Output dir: %.260s",
                 what, hard_fail,
                 (long long)j->stats.frames_written, (long long)N,
                 j->out_dir ? j->out_dir : "");
        return -1;
    }
    if (ts_fail) return -1;
    if (atomic_load(&j->cancel)) return 2; /* cancelled */

    /* metadata last (needs backend name) */
    if (j->p.export_metadata) {
        footage_t ft; int ok = (j->footage_path && footage_load(j->footage_path, &ft) == 0);
        if (write_metadata(j, ok ? &ft : NULL)) return -1;
    }
    return 0;
}

void opngx_job_free(opngx_job *j) {
    if (!j) return;
    if (j->mf.map || j->mf._handle) port_unmap_file(&j->mf);
    free(j->bin_path); free(j->out_dir); free(j->prefix); free(j->ext); free(j->footage_path);
    free(j->ts_buf); free(j->ts_have);
    free(j);
}

const char *opngx_job_errstr(const opngx_job *j) { return j ? j->err : ""; }
int64_t opngx_progress_done(const opngx_job *j) { return j ? atomic_load(&j->done) : 0; }
int64_t opngx_progress_total(const opngx_job *job) { return job ? job->frames_total : 0; }
void opngx_cancel(opngx_job *j) { if (j) atomic_store(&j->cancel, 1); }
const opngx_stats *opngx_job_stats(const opngx_job *j) { return j ? &j->stats : NULL; }

int opngx_extract(const opngx_params *p, opngx_stats *stats, char *err, size_t err_cap) {
    opngx_job *j = opngx_job_create(p, err, err_cap);
    if (!j) return -1;
    int rc = opngx_job_run(j);
    if (rc != 0 && err && err_cap) { strncpy(err, j->err, err_cap-1); err[err_cap-1]='\0'; }
    if (stats) *stats = j->stats;
    opngx_job_free(j);
    return rc;
}

const char *opngx_version(void) { return OPNGX_VERSION; }

/* subrange support for CLI bench/subset extraction */
int64_t opngx__set_range(opngx_job *j, int64_t start, int64_t frames) {
    if (!j) return -1;
    int64_t cap = (int64_t)(j->map_len / (size_t)j->stride);
    if (start < 0 || start >= cap) return -1;
    j->start_index = start;
    int64_t avail = cap - start;
    j->frames_total = (frames >= 0 && frames <= avail) ? frames : avail;
    j->stats.frames_total = j->frames_total;
    return j->frames_total;
}

int opngx_cpu_count(void) { return port_cpu_count(); }
