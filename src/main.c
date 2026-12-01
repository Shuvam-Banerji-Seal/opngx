/*
 * main.c — opngx-engine CLI
 *
 * Subcommands:
 *   extract  — extract PNGs from one .bin (+ optional sidecars)
 *   batch    — walk a directory of .bin files, extract each
 *   verify   — pixel-exact comparison of two directories
 *   info     — show metadata for a bin/footage pair + machine capabilities
 *   bench    — timed extraction on a frame subrange
 */
#include "opngx.h"
#include "footage.h"
#include "verify.h"
#include "cpu.h"
#include "port.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <errno.h>
#include <dirent.h>
#ifndef _WIN32
#include <unistd.h>
#else
#include <process.h>
#endif

static void usage(void) {
    fputs(
"opngx-engine " OPNGX_VERSION " — Optronis .bin -> PNG extraction engine\n"
"\n"
"Usage:\n"
"  opngx-engine extract --bin FILE [--footage FILE] --out DIR [options]\n"
"  opngx-engine batch   --in-dir DIR --out-root DIR [--layout flat|format]\n"
"                       [--format png|jpg|bmp|tif] [options]\n"
"  opngx-engine verify  REF_DIR OUT_DIR [--prefix brow] [--ext .Png]\n"
"  opngx-engine verifybin --bin FILE OUT_DIR [--footage F] [-m MODE]\n"
"                       [--prefix brow_] [--ext .Png] [--crop X,Y,W,H] [--json]\n"
"  opngx-engine info    [--bin FILE] [--footage FILE]\n"
"  opngx-engine bench   --bin FILE [--frames N] [--jobs N] [--level N]\n"
"                       [--backend auto|libdeflate|zlib] [--repeat R]\n"
"\n"
"Extract options (also accepted by `batch`):\n"
"  -m, --mode MODE        reference | raw | custom      (default: reference)\n"
"      --brightness F     custom brightness            (default 0)\n"
"      --contrast F       custom contrast              (default 0)\n"
"      --gamma F          custom gamma (1 = off)       (default 1)\n"
"      --sidecar-transform  reference mode takes B/C/G from the .footage\n"
"                           instead of the values above (default: use the\n"
"                           values above, i.e. an explicit transform wins)\n"
"      --crop X,Y,W,H     region of interest; W/H of 0 mean 'to the frame\n"
"                         edge'. Output is exactly this source window,\n"
"                         with no resampling.\n"
"      --bit-depth N      8 or 16 (png, tif, pgm)      (default 8)\n"
"      --channels C       rgba (6, default) or gray (0 fast path)\n"
"      -F, --format F     png | tif | pgm | bmp | jpg          (default: png)\n"
"      -q, --jpeg-quality N                                (default: 90)\n"
"      --prefix S         output filename prefix       (default: brow_)\n"
"      --ext S            output extension             (default: .Png)\n"
"  -j, --jobs N           worker threads               (default: all cores)\n"
"  -l, --level N          deflate level 1-12           (default: 1)\n"
"      --backend B        auto | libdeflate | zlib\n"
"      --width N --height N  override geometry (else from footage)\n"
"      --start N          first frame index            (default 0)\n"
"      --frames N         number of frames             (default: all)\n"
"      --timestamps       export per-frame timestamps CSV\n"
"      --metadata         export metadata.json\n"
"  -v, --verbose          progress output\n"
"      --allow-mixed      write into a folder that holds frames of another\n"
"                         recording / other settings (normally refused)\n"
"  -h, --help\n", stderr);
}

typedef struct { int64_t start, frames; } range_t;

/* subrange support (bench/extract/batch/verifybin) — defined in extract.c */
extern int64_t opngx__set_range(opngx_job *job, int64_t start, int64_t frames);


static int parse_i64(const char *s, int64_t *out) {
    char *end; long long v = strtoll(s, &end, 10);
    if (!s[0] || *end) return -1;
    *out = v; return 0;
}
static int parse_mode(const char *s, opngx_mode *m) {
    if (!strcasecmp(s, "reference")) *m = OPNGX_MODE_REFERENCE;
    else if (!strcasecmp(s, "raw") || !strcasecmp(s, "linear")) *m = OPNGX_MODE_RAW;
    else if (!strcasecmp(s, "custom")) *m = OPNGX_MODE_CUSTOM;
    else return -1;
    return 0;
}
static int parse_backend(const char *s, opngx_backend *b) {
    if (!strcasecmp(s, "auto")) *b = OPNGX_BACKEND_AUTO;
    else if (!strcasecmp(s, "libdeflate")) *b = OPNGX_BACKEND_LIBDEFLATE;
    else if (!strcasecmp(s, "zlib")) *b = OPNGX_BACKEND_ZLIB;
    else return -1;
    return 0;
}

/* --crop X,Y,W,H  (cycle 22). W or H may be 0 to mean "to the frame edge",
 * which is what the studio emits when the user drags a box that runs to
 * the border. Negative or malformed input is a hard error. */
static int parse_crop(const char *s, opngx_params *p) {
    unsigned long long v[4];
    const char *q = s;
    for (int i = 0; i < 4; i++) {
        if (!*q) return -1;
        char *end;
        errno = 0;
        v[i] = strtoull(q, &end, 10);
        if (end == q || errno == ERANGE) return -1;
        q = end;
        if (i < 3) {
            if (*q != ',') return -1;
            q++;
        }
    }
    if (*q) return -1;
    p->crop_x = (uint32_t)v[0]; p->crop_y = (uint32_t)v[1];
    p->crop_w = (uint32_t)v[2]; p->crop_h = (uint32_t)v[3];
    return 0;
}

static void print_stats(const opngx_stats *st) {
    fprintf(stderr,
        "opngx: %lld/%lld frames in %.2fs | %.0f frames/s | %.1f MiB/s input | backend=%s\n",
        (long long)st->frames_written, (long long)st->frames_total, st->seconds,
        st->frames_per_s, st->mib_per_s_in, st->backend_used);
}

/* ---- extract ---- */
static int cmd_extract(int argc, char **argv) {
    opngx_params p; memset(&p, 0, sizeof p);
    p.num_frames = -1; p.frame_stride = -1; p.mode = OPNGX_MODE_REFERENCE;
    p.jobs = opngx_cpu_count(); p.level = OPNGX_DEFAULT_LEVEL; p.backend = OPNGX_BACKEND_AUTO;
    p.bit_depth = 8; p.gamma = 1.0;
    p.channels = 6;
    /* FIX-1: in reference mode each of B/C/G defaults to the sidecar value;
     * a flag the user actually typed clears its bit so their number wins. */
    p.use_sidecar_transform = 1 | 2 | 4;
    const char *bin = NULL, *footage = NULL, *outdir = NULL;
    range_t rng = {0, -1};
    int verbose = 0, allow_mixed = 0;
    int ext_given = 0;   /* set when --ext/--format provided */

    for (int i = 0; i < argc; i++) {
        const char *a = argv[i];
        #define NEXTSTR(var) do { \
            if (++i >= argc) { fprintf(stderr, "missing value after %s\n", a); return 2; } \
            (var) = argv[i]; \
        } while (0)
        #define NEXTFUN(var, fn) do { \
            if (++i >= argc) { fprintf(stderr, "missing value after %s\n", a); return 2; } \
            (var) = fn(argv[i]); \
        } while (0)
        #define NEXTPARSE(var, fn) do { \
            if (++i >= argc) { fprintf(stderr, "missing value after %s\n", a); return 2; } \
            if (fn(argv[i], &(var))) { fprintf(stderr, "bad value for %s: %s\n", a, argv[i]); return 2; } \
        } while (0)
        if (!strcmp(a, "--bin") || !strcmp(a, "-b")) NEXTSTR(bin);
        else if (!strcmp(a, "--footage") || !strcmp(a, "-f")) NEXTSTR(footage);
        else if (!strcmp(a, "--out") || !strcmp(a, "-o")) NEXTSTR(outdir);
        else if (!strcmp(a, "--mode") || !strcmp(a, "-m")) NEXTPARSE(p.mode, parse_mode);
        else if (!strcmp(a, "--brightness")) { NEXTFUN(p.brightness, atof); p.use_sidecar_transform &= ~1; }
        else if (!strcmp(a, "--contrast")) { NEXTFUN(p.contrast, atof);   p.use_sidecar_transform &= ~2; }
        else if (!strcmp(a, "--gamma")) { NEXTFUN(p.gamma, atof);          p.use_sidecar_transform &= ~4; }
        else if (!strcmp(a, "--sidecar-transform")) p.use_sidecar_transform = 1 | 2 | 4;
        else if (!strcmp(a, "--crop")) {
            if (++i >= argc) { fprintf(stderr, "missing value after --crop\n"); return 2; }
            if (parse_crop(argv[i], &p)) {
                fprintf(stderr, "bad --crop '%s' (expected X,Y,W,H)\n", argv[i]);
                return 2;
            }
        }
        else if (!strcmp(a, "--bit-depth")) NEXTFUN(p.bit_depth, atoi);
        else if (!strcmp(a, "--channels")) {
            /* 6 = RGBA (default), 0 = grayscale fast path */
            if (++i >= argc) { fprintf(stderr, "missing value after %s\n", a); return 2; }
            if (!strcmp(argv[i], "gray") || !strcmp(argv[i], "0")) p.channels = 0;
            else if (!strcmp(argv[i], "rgba") || !strcmp(argv[i], "6")) p.channels = 6;
            else { fprintf(stderr, "bad channels: %s\n", argv[i]); return 2; }
        }
        else if (!strcmp(a, "--prefix")) NEXTSTR(p.prefix);
        else if (!strcmp(a, "--ext")) { NEXTSTR(p.ext); ext_given = 1; }
        else if (!strcmp(a, "--jobs") || !strcmp(a, "-j")) NEXTFUN(p.jobs, atoi);
        else if (!strcmp(a, "--level") || !strcmp(a, "-l")) NEXTFUN(p.level, atoi);
        else if (!strcmp(a, "--backend")) NEXTPARSE(p.backend, parse_backend);
        else if (!strcmp(a, "--width")) { int64_t t; NEXTPARSE(t, parse_i64); p.width = (uint32_t)t; }
        else if (!strcmp(a, "--height")) { int64_t t; NEXTPARSE(t, parse_i64); p.height = (uint32_t)t; }
        else if (!strcmp(a, "--start")) NEXTPARSE(rng.start, parse_i64);
        else if (!strcmp(a, "--frames")) NEXTPARSE(rng.frames, parse_i64);
        else if (!strcmp(a, "--format") || !strcmp(a, "-F")) {
            if (++i >= argc) { fprintf(stderr, "missing value after %s\n", a); return 2; }
            const char *f = argv[i];
            if      (!strcasecmp(f, "png")) p.format = OPNGX_FMT_PNG;
            else if (!strcasecmp(f, "bmp")) p.format = OPNGX_FMT_BMP;
            else if (!strcasecmp(f, "tif") || !strcasecmp(f, "tiff")) p.format = OPNGX_FMT_TIF;
            else if (!strcasecmp(f, "jpg") || !strcasecmp(f, "jpeg")) p.format = OPNGX_FMT_JPG;
            else if (!strcasecmp(f, "pgm")) p.format = OPNGX_FMT_PGM;
            else { fprintf(stderr, "bad format: %s\n", f); return 2; }
            if (!p.ext || !p.ext[0] || !ext_given) { ext_given = 1; }
            p.ext = "";   /* sentinel: derive per-format default */
        }
        else if (!strcmp(a, "--jpeg-quality") || !strcmp(a, "-q"))
            NEXTFUN(p.jpeg_quality, atoi);
        else if (!strcmp(a, "--timestamps")) p.export_timestamps = 1;
        else if (!strcmp(a, "--metadata")) p.export_metadata = 1;
        else if (!strcmp(a, "--verbose") || !strcmp(a, "-v")) verbose = 1;
        else if (!strcmp(a, "--allow-mixed")) allow_mixed = 1;
        else if (!strcmp(a, "--help") || !strcmp(a, "-h")) { usage(); return 0; }
        else { fprintf(stderr, "unknown option: %s\n", a); return 2; }
        #undef NEXTSTR
        #undef NEXTFUN
        #undef NEXTPARSE
    }
    if (!bin || !outdir) { usage(); return 2; }
    if (rng.start < 0 || rng.frames < -1) { fprintf(stderr, "bad range\n"); return 2; }

    /* subrange support: wrap params via num_frames + a temp offset is not in the
     * engine API; instead use --start by adjusting num_frames semantics here:
     * engine extracts [0, num_frames). For bench/subset we pass start through
     * a dedicated field below. */
    p.bin_path = bin; p.footage_path = footage; p.out_dir = outdir;
    p.verbose = verbose;

    char err[512] = "";
    opngx_job *job = opngx_job_create(&p, err, sizeof err);
    if (!job) { fprintf(stderr, "opngx: error: %s\n", err); return 1; }

    /* apply range: engine always starts at 0; emulate --start by skipping via
     * num_frames only when start==0. For start>0 we expose it as full run of
     * requested count beginning at start using the public struct: */
    if (rng.start > 0 || rng.frames >= 0)
        opngx__set_range(job, rng.start, rng.frames);

    opngx_job_allow_mixed(job, allow_mixed);
    int rc = opngx_job_run(job);
    print_stats(opngx_job_stats(job));
    /* the job's own message must be printed BEFORE the job is freed; `err`
     * is this function's buffer and outlives it (cycle 32: the old strncpy
     * copy of `err` was redundant and broke -Werror RelWithDebInfo builds) */
    const char *joberr = opngx_job_errstr(job);
    if (rc != 0 && rc != 2)
        fprintf(stderr, "opngx: error: %s\n", joberr[0] ? joberr : (err[0] ? err : "run failed"));
    opngx_job_free(job);
    if (rc == 2) { fprintf(stderr, "opngx: cancelled\n"); return 130; }
    if (rc != 0) return 1;
    return 0;
}

/* ---- batch ---- */
/* FIX-2 (cycle 22): this subcommand used to accept almost nothing —
 * --brightness/--contrast/--gamma/--channels/--bit-depth/--jpeg-quality
 * were all "unknown option", and the per-bin params block hardcoded
 * p.gamma = 1.0. A batch run therefore could never apply the settings the
 * studio shows, which is exactly the field report: "the whole batch is not
 * getting applied". It now mirrors `extract`'s quality surface.
 */
static int cmd_batch(int argc, char **argv) {
    const char *indir = NULL, *outroot = NULL, *prefix = NULL;
    const char *ext = NULL;
    int jobs = opngx_cpu_count(), level = OPNGX_DEFAULT_LEVEL;
    int timestamps = 0, metadata = 0, verbose = 0, allow_mixed = 0;
    int channels = 6, jpeg_quality = 90;
    int ext_given = 0;
    int32_t w_override = 0, h_override = 0;
    opngx_params shared; memset(&shared, 0, sizeof shared);
    shared.gamma = 1.0; shared.format = OPNGX_FMT_PNG;
    shared.bit_depth = 8; shared.jpeg_quality = 90;
    shared.use_sidecar_transform = 1 | 2 | 4;   /* FIX-1, see cmd_extract */
    const char *mode_s = "reference";
    const char *fmt_s = "png";
    int layout_format = 0;   /* v1.6: <out>/<stem>/<FMT>/ instead of flat */
    range_t rng = {0, -1};
    for (int i = 0; i < argc; i++) {
        const char *a = argv[i];
        #define NEXTSTR(var) do { \
            if (++i >= argc) { fprintf(stderr, "missing value after %s\n", a); return 2; } \
            (var) = argv[i]; \
        } while (0)
        if (!strcmp(a, "--in-dir")) NEXTSTR(indir);
        else if (!strcmp(a, "--out-root")) NEXTSTR(outroot);
        else if (!strcmp(a, "--prefix")) NEXTSTR(prefix);
        else if (!strcmp(a, "--ext")) { NEXTSTR(ext); ext_given = 1; }
        else if (!strcmp(a, "--jobs") || !strcmp(a, "-j")) jobs = atoi(argv[++i]);
        else if (!strcmp(a, "--level") || !strcmp(a, "-l")) level = atoi(argv[++i]);
        else if (!strcmp(a, "--mode") || !strcmp(a, "-m")) NEXTSTR(mode_s);
        else if (!strcmp(a, "--brightness")) { shared.brightness = atof(argv[++i]); shared.use_sidecar_transform &= ~1; }
        else if (!strcmp(a, "--contrast")) { shared.contrast = atof(argv[++i]); shared.use_sidecar_transform &= ~2; }
        else if (!strcmp(a, "--gamma")) { shared.gamma = atof(argv[++i]); shared.use_sidecar_transform &= ~4; }
        else if (!strcmp(a, "--bit-depth")) shared.bit_depth = atoi(argv[++i]);
        else if (!strcmp(a, "--channels")) {
            NEXTSTR(ext); /* placeholder replaced below */
            if (!strcasecmp(ext, "gray") || !strcmp(ext, "0")) channels = 0;
            else if (!strcasecmp(ext, "rgba") || !strcmp(ext, "6")) channels = 6;
            else { fprintf(stderr, "bad channels: %s\n", ext); return 2; }
        }
        else if (!strcmp(a, "--jpeg-quality") || !strcmp(a, "-q")) jpeg_quality = atoi(argv[++i]);
        else if (!strcmp(a, "--sidecar-transform")) shared.use_sidecar_transform = 1 | 2 | 4;
        else if (!strcmp(a, "--width")) w_override = (int32_t)atoi(argv[++i]);
        else if (!strcmp(a, "--height")) h_override = (int32_t)atoi(argv[++i]);
        else if (!strcmp(a, "--start")) {
            if (++i >= argc || parse_i64(argv[i], &rng.start)) {
                fprintf(stderr, "bad --start\n"); return 2; }
        }
        else if (!strcmp(a, "--frames")) {
            if (++i >= argc || parse_i64(argv[i], &rng.frames)) {
                fprintf(stderr, "bad --frames\n"); return 2; }
        }
        else if (!strcmp(a, "--crop")) {
            if (++i >= argc) { fprintf(stderr, "missing value after --crop\n"); return 2; }
            if (parse_crop(argv[i], &shared)) {
                fprintf(stderr, "bad --crop '%s' (expected X,Y,W,H)\n", argv[i]);
                return 2;
            }
        }
        else if (!strcmp(a, "--format") || !strcmp(a, "-F")) NEXTSTR(fmt_s);
        else if (!strcmp(a, "--layout")) {
            NEXTSTR(ext);
            if (!strcmp(ext, "format")) layout_format = 1;
            else if (!strcmp(ext, "flat")) layout_format = 0;
            else { fprintf(stderr, "bad layout: %s (flat|format)\n", ext); return 2; }
        }
        else if (!strcmp(a, "--timestamps")) timestamps = 1;
        else if (!strcmp(a, "--metadata")) metadata = 1;
        else if (!strcmp(a, "--verbose") || !strcmp(a, "-v")) verbose = 1;
        else if (!strcmp(a, "--allow-mixed")) allow_mixed = 1;
        else if (!strcmp(a, "--help") || !strcmp(a, "-h")) { usage(); return 0; }
        else { fprintf(stderr, "unknown option: %s\n", a); return 2; }
        #undef NEXTSTR
    }
    if (!indir || !outroot) { usage(); return 2; }
    if (rng.start < 0 || rng.frames < -1) { fprintf(stderr, "bad range\n"); return 2; }
    if (shared.bit_depth != 8 && shared.bit_depth != 16) {
        fprintf(stderr, "bad bit depth: %d (8 or 16)\n", shared.bit_depth); return 2; }
    if (jpeg_quality < 1 || jpeg_quality > 100) {
        fprintf(stderr, "bad jpeg quality: %d (1..100)\n", jpeg_quality); return 2; }
    opngx_mode mode;
    if (parse_mode(mode_s, &mode)) { fprintf(stderr, "bad mode\n"); return 2; }
    int fmt = OPNGX_FMT_PNG;
    const char *fmt_dir = "PNG", *fmt_ext = ".Png";
    if (!strcasecmp(fmt_s, "jpg") || !strcasecmp(fmt_s, "jpeg")) {
        fmt = OPNGX_FMT_JPG; fmt_dir = "JPG"; fmt_ext = ".jpg";
    } else if (!strcasecmp(fmt_s, "bmp")) {
        fmt = OPNGX_FMT_BMP; fmt_dir = "BMP"; fmt_ext = ".bmp";
    } else if (!strcasecmp(fmt_s, "tif") || !strcasecmp(fmt_s, "tiff")) {
        fmt = OPNGX_FMT_TIF; fmt_dir = "TIF"; fmt_ext = ".tif";
    } else if (!strcasecmp(fmt_s, "pgm")) {
        fmt = OPNGX_FMT_PGM; fmt_dir = "PGM"; fmt_ext = ".pgm";
    } else if (!strcasecmp(fmt_s, "png")) {
        /* defaults above */
    } else { fprintf(stderr, "bad format: %s\n", fmt_s); return 2; }

    port_dir *d = port_opendir(indir);
    if (!d) { perror("opendir"); return 1; }
    char bins[256][1024]; int nbins = 0;
    const char *e;
    /* scan indir and one nesting level (vendor layout: <root>/<cam>/<name>.bin) */
    while ((e = port_readdir_utf8(d)) && nbins < 256) {
        if (e[0] == '.') continue;
        char sub[1100];
        snprintf(sub, sizeof sub, "%.900s/%.150s", indir, e);
        port_dir *sd = port_opendir(sub);
        if (sd) {
            const char *se;
            while ((se = port_readdir_utf8(sd)) && nbins < 256) {
                size_t L = strlen(se);
                if (L > 4 && !strcmp(se + L - 4, ".bin"))
                    snprintf(bins[nbins++], sizeof bins[0], "%.900s/%.100s", sub, se);
            }
            port_closedir(sd);
        } else {
            size_t L = strlen(e);
            if (L > 4 && !strcmp(e + L - 4, ".bin"))
                snprintf(bins[nbins++], sizeof bins[0], "%.1000s", sub);
        }
    }
    port_closedir(d);

    int rc_all = 0;
    for (int k = 0; k < nbins; k++) {
        char foot[1200], outdir[1200], stem[1024];
        snprintf(stem, sizeof stem, "%.1020s", bins[k]);
        size_t sl = strlen(stem); if (sl > 4) stem[sl-4] = '\0';
        snprintf(foot, sizeof foot, "%.1190s.footage", stem);
        /* dir name: basename with '.' -> '_' */
        const char *base = strrchr(stem, '/'); base = base ? base+1 : stem;
        if (layout_format)
            snprintf(outdir, sizeof outdir, "%.900s/%.180s/%s",
                     outroot, base, fmt_dir);
        else
            snprintf(outdir, sizeof outdir, "%.1000s/%.180s", outroot, base);
        for (char *q = outdir + strlen(outroot) + 1; *q; q++)
            if (*q == '.') *q = '_';

        fprintf(stderr, "opngx: batch %d/%d: %s -> %s\n", k+1, nbins, bins[k], outdir);
        opngx_params p = shared;   /* carry the parsed quality settings through */
        p.bin_path = bins[k]; p.footage_path = foot; p.out_dir = outdir;
        p.prefix = prefix;
        p.mode = mode; p.jobs = jobs; p.level = level; p.backend = OPNGX_BACKEND_AUTO;
        p.channels = channels;
        p.jpeg_quality = jpeg_quality;
        p.format = fmt;
        p.width  = w_override  > 0 ? (uint32_t)w_override  : 0;
        p.height = h_override > 0 ? (uint32_t)h_override : 0;
        p.ext = ext_given ? ext : (prefix ? NULL : fmt_ext);
        p.num_frames = -1; p.frame_stride = -1;
        p.export_timestamps = timestamps; p.export_metadata = metadata;
        p.verbose = verbose;

        opngx_job *job;
        char err[512] = "";
        job = opngx_job_create(&p, err, sizeof err);
        if (!job) {
            fprintf(stderr, "opngx: error: %s: %s\n", bins[k],
                    err[0] ? err : "cannot prepare job");
            rc_all = 1; continue;
        }
        if (rng.start > 0 || rng.frames >= 0) {
            if (opngx__set_range(job, rng.start, rng.frames) < 0) {
                fprintf(stderr, "opngx: error: bad frame range for %s\n", bins[k]);
                opngx_job_free(job); rc_all = 1; continue;
            }
        }
        opngx_job_allow_mixed(job, allow_mixed);
        int rc = opngx_job_run(job);
        print_stats(opngx_job_stats(job));
        if (rc != 0 && rc != 2) {
            const char *je = opngx_job_errstr(job);
            fprintf(stderr, "opngx: error: %s\n", je[0] ? je : "run failed");
            rc_all = 1;
        }
        opngx_job_free(job);
    }
    return rc_all;
}

/* ---- verify ---- */
static void json_print_str(const char *s) {
    opngx_json_fputs(stdout, s);  /* one escaper for every JSON output (util.c) */
}

static int cmd_verify(int argc, char **argv) {
    const char *ref = NULL, *out = NULL, *prefix = "brow_", *ext = ".Png";
    int positional = 0, subset = 0, as_json = 0;
    for (int i = 0; i < argc; i++) {
        const char *a = argv[i];
        if (!strcmp(a, "--prefix")) prefix = argv[++i];
        else if (!strcmp(a, "--ext")) ext = argv[++i];
        else if (!strcmp(a, "--subset")) subset = 1; /* out must be a correct subset of ref */
        else if (!strcmp(a, "--json")) as_json = 1;  /* machine-readable report */
        else if (!positional) { ref = a; positional++; }
        else if (positional == 1) { out = a; positional++; }
        else { fprintf(stderr, "too many args\n"); return 2; }
    }
    if (!ref || !out) { fprintf(stderr, "usage: opngx-engine verify REF OUT [--prefix P] [--ext E] [--subset] [--json]\n"); return 2; }
    verify_report rep;
    char err[512] = "";
    int rc = opngx_verify(ref, out, prefix, ext, &rep, err, sizeof err);
    printf("ref files:    %lld\n", (long long)rep.files_ref);
    printf("out files:    %lld\n", (long long)rep.files_out);
    printf("compared:     %lld\n", (long long)rep.files_compared);
    printf("bytes equal:  %llu\n", (unsigned long long)rep.bytes_compared);
    printf("mismatches:   %lld\n", (long long)rep.mismatched_files);
    int names_ok = subset ? (rep.files_out <= rep.files_ref && rep.mismatched_files == 0)
                          : rep.set_equal;
    printf("name sets:    %s\n", rep.set_equal ? "EQUAL" :
                                    (names_ok ? "SUBSET-OK" : "DIFFER"));
    if (rc < 0) { fprintf(stderr, "error: %s\n", err); return 1; }
    int pass = (rc == 0 && names_ok && rep.files_out > 0);
    if (as_json) {
        printf("{\"files_ref\":%lld,\"files_out\":%lld,"
               "\"files_compared\":%lld,\"bytes_compared\":%llu,"
               "\"mismatched_files\":%lld,\"set_equal\":%s,"
               "\"names_ok\":%s,\"passed\":%s,\"first_error\":",
               (long long)rep.files_ref, (long long)rep.files_out,
               (long long)rep.files_compared,
               (unsigned long long)rep.bytes_compared,
               (long long)rep.mismatched_files,
               rep.set_equal ? "true" : "false",
               names_ok ? "true" : "false",
               pass ? "true" : "false");
        json_print_str(pass ? "" : (rep.first_error[0] ? rep.first_error : err));
        puts("}");
        return pass ? 0 : 1;
    }
    if (rep.first_error[0]) printf("first error:  %s\n", rep.first_error);
    printf("RESULT: %s%s\n", pass ? "PASS (pixel-exact)" : "FAIL",
           subset ? " [subset mode]" : "");
    return pass ? 0 : 1;
}

/* ---- verifybin (ADD-7): verify an extract dir against its source bin ---- */
static int cmd_verifybin(int argc, char **argv) {
    opngx_params p; memset(&p, 0, sizeof p);
    p.mode = OPNGX_MODE_REFERENCE; p.gamma = 1.0;
    p.bit_depth = 8; p.channels = 6;
    p.use_sidecar_transform = 1 | 2 | 4;   /* FIX-1, see cmd_extract */
    p.num_frames = -1; p.frame_stride = -1;
    const char *outdir = NULL, *mode_s = "reference";
    int positional = 0, as_json = 0;

    for (int i = 0; i < argc; i++) {
        const char *a = argv[i];
        if (!strcmp(a, "--bin")) p.bin_path = argv[++i];
        else if (!strcmp(a, "--footage")) p.footage_path = argv[++i];
        else if (!strcmp(a, "--prefix")) p.prefix = argv[++i];
        else if (!strcmp(a, "--ext")) p.ext = argv[++i];
        else if (!strcmp(a, "--width")) { int64_t t; if (parse_i64(argv[++i], &t)) { fprintf(stderr, "bad width\n"); return 2; } p.width = (uint32_t)t; }
        else if (!strcmp(a, "--height")) { int64_t t; if (parse_i64(argv[++i], &t)) { fprintf(stderr, "bad height\n"); return 2; } p.height = (uint32_t)t; }
        else if (!strcmp(a, "--frames")) {
            if (parse_i64(argv[++i], &p.num_frames)) { fprintf(stderr, "bad frames\n"); return 2; }
        }
        else if (!strcmp(a, "--bit-depth")) p.bit_depth = atoi(argv[++i]);
        else if (!strcmp(a, "--channels")) {
            if (++i >= argc) { fprintf(stderr, "missing value after %s\n", a); return 2; }
            if (!strcasecmp(argv[i], "gray") || !strcmp(argv[i], "0")) p.channels = 0;
            else if (!strcasecmp(argv[i], "rgba") || !strcmp(argv[i], "6")) p.channels = 6;
            else { fprintf(stderr, "bad channels: %s\n", argv[i]); return 2; }
        }
        else if (!strcmp(a, "-m") || !strcmp(a, "--mode")) mode_s = argv[++i];
        else if (!strcmp(a, "--brightness")) { p.brightness = atof(argv[++i]); p.use_sidecar_transform &= ~1; }
        else if (!strcmp(a, "--contrast")) { p.contrast = atof(argv[++i]); p.use_sidecar_transform &= ~2; }
        else if (!strcmp(a, "--gamma")) { p.gamma = atof(argv[++i]); p.use_sidecar_transform &= ~4; }
        else if (!strcmp(a, "--sidecar-transform")) p.use_sidecar_transform = 1 | 2 | 4;
        else if (!strcmp(a, "--crop")) {
            if (++i >= argc) { fprintf(stderr, "missing value after --crop\n"); return 2; }
            if (parse_crop(argv[i], &p)) {
                fprintf(stderr, "bad --crop '%s' (expected X,Y,W,H)\n", argv[i]);
                return 2;
            }
        }
        else if (!strcmp(a, "--json")) as_json = 1;
        else if (!positional) { outdir = a; positional++; }
        else { fprintf(stderr, "too many args\n"); return 2; }
    }
    if (!p.bin_path || !outdir) {
        fprintf(stderr,
            "usage: opngx-engine verifybin --bin FILE OUT_DIR [--footage F]\n"
            "       [--width W --height H] [-m reference|raw|custom]\n"
            "       [--brightness B --contrast C --gamma G] [--bit-depth 8|16]\n"
            "       [--channels rgba|gray] [--prefix P] [--ext E]\n"
            "       [--crop X,Y,W,H] [--sidecar-transform] [--json]\n");
        return 2;
    }
    if (parse_mode(mode_s, &p.mode)) { fprintf(stderr, "bad mode\n"); return 2; }
    if (strcasecmp(mode_s, "reference") == 0 && !p.footage_path) {
        /* default sibling sidecar like info/bench do */
        size_t L = strlen(p.bin_path);
        static char footbuf[1100];
        snprintf(footbuf, sizeof footbuf, "%.*s.footage", (int)(L > 4 ? L - 4 : L), p.bin_path);
        p.footage_path = footbuf;
    }
    p.out_dir = outdir;

    verify_report rep;
    char err[512] = "";
    int rc = opngx_verify_bin(&p, &rep, err, sizeof err);
    int names_ok = (rep.mismatched_files == 0 &&
                    rep.files_compared > 0 &&
                    rep.files_compared == rep.files_out);
    printf("bin frames:   %lld\n", (long long)rep.files_ref);
    printf("out files:    %lld\n", (long long)rep.files_out);
    printf("compared:     %lld\n", (long long)rep.files_compared);
    printf("bytes equal:  %llu\n", (unsigned long long)rep.bytes_compared);
    printf("mismatches:   %lld\n", (long long)rep.mismatched_files);
    if (rc < 0) { fprintf(stderr, "error: %s\n", err); return 1; }
    int pass = (rc == 0 && names_ok && rep.mismatched_files == 0);
    if (as_json) {
        printf("{\"files_ref\":%lld,\"files_out\":%lld,"
               "\"files_compared\":%lld,\"bytes_compared\":%llu,"
               "\"mismatched_files\":%lld,\"set_equal\":%s,"
               "\"names_ok\":%s,\"passed\":%s,\"first_error\":",
               (long long)rep.files_ref, (long long)rep.files_out,
               (long long)rep.files_compared,
               (unsigned long long)rep.bytes_compared,
               (long long)rep.mismatched_files,
               rep.set_equal ? "true" : "false",
               names_ok ? "true" : "false",
               pass ? "true" : "false");
        json_print_str(pass ? "" : (rep.first_error[0] ? rep.first_error : err));
        puts("}");
        return pass ? 0 : 1;
    }
    if (rep.first_error[0]) printf("first error:  %s\n", rep.first_error);
    printf("RESULT: %s [against source bin]\n", pass ? "PASS (pixel-exact)" : "FAIL");
    return pass ? 0 : 1;
}

/* ---- info ---- */
static int cmd_info(int argc, char **argv) {
    const char *bin = NULL, *footage = NULL;
    for (int i = 0; i < argc; i++) {
        if (!strcmp(argv[i], "--bin")) bin = argv[++i];
        else if (!strcmp(argv[i], "--footage")) footage = argv[++i];
    }
    printf("opngx-engine %s\n", opngx_version());
    char cpusum[128];
    opngx_cpu_summary(cpusum, sizeof cpusum);
    printf("cpus:         %d (%s)\n", opngx_cpu_count(), cpusum);
    char gpus[2048];
    if (opngx_detect_gpus(gpus, sizeof gpus) > 0) {
        printf("gpus:\n%s", gpus);
    } else {
        printf("gpus:         none detected\n");
    }
    if (bin) {
        footage_t ft; memset(&ft, 0, sizeof ft);
        char fpath[1200];
        if (!footage) {
            size_t L = strlen(bin);
            snprintf(fpath, sizeof fpath, "%.*s.footage", (int)(L > 4 ? L-4 : L), bin);
            footage = fpath;
        }
        if (footage_load(footage, &ft) == 0) {
            printf("camera:       %s\n", ft.camera_name);
            printf("resolution:   %ux%u\n", ft.resolution_x, ft.resolution_y);
            printf("num_images:   %lld\n", (long long)ft.num_images);
            printf("framerate:    %g\n", ft.framerate);
            if (ft.framerate_real > 0)
                printf("framerate_real: %g (achieved)\n", ft.framerate_real);
            printf("exposure_us:  %g\n", ft.exposure);
            printf("processing:   B=%.0f C=%.0f G=%g (%s)\n", ft.brightness, ft.contrast, ft.gamma,
                   (ft.brightness==49 && ft.contrast==18 && ft.gamma==1) ?
                   "verified operating point" : "UNVERIFIED for fidelity");
        } else {
            printf("footage:      not available (%s)\n", footage);
        }
        if (bin) {
            /* 64-bit size. v2.2.0 used ftell(), whose `long` is 32-bit on
             * Windows: every real recording (> 2 GiB) printed a negative size
             * and capacity there. A mapping cannot size a 0-byte file, so the
             * size comes from the file system (cycle 30/31). */
            long long sz = (long long)port_file_size(bin);
            if (sz < 0) {
                printf("bin_size:     unreadable (%s)\n", bin);
            } else {
                printf("bin_size:     %lld bytes\n", sz);
                if (ft.resolution_x && ft.resolution_y) {
                    long long stride = 8 + (long long)ft.resolution_x*ft.resolution_y;
                    printf("frame_stride: %lld => capacity %lld frames\n",
                           stride, (long long)(sz / stride));
                }
            }
        }
    }
    return 0;
}

/* ---- bench ---- */
static int cmd_bench(int argc, char **argv) {
    const char *bin = NULL, *backend_s = "auto";
    int64_t frames = 2000;
    int jobs = opngx_cpu_count(), level = OPNGX_DEFAULT_LEVEL, repeat = 1;
    for (int i = 0; i < argc; i++) {
        const char *a = argv[i];
        if (!strcmp(a, "--bin")) bin = argv[++i];
        else if (!strcmp(a, "--frames")) frames = strtoll(argv[++i], NULL, 10);
        else if (!strcmp(a, "--jobs") || !strcmp(a, "-j")) jobs = atoi(argv[++i]);
        else if (!strcmp(a, "--level") || !strcmp(a, "-l")) level = atoi(argv[++i]);
        else if (!strcmp(a, "--backend")) backend_s = argv[++i];
        else if (!strcmp(a, "--repeat")) repeat = atoi(argv[++i]);
        else { fprintf(stderr, "unknown option: %s\n", a); return 2; }
    }
    if (!bin) { fprintf(stderr, "bench needs --bin\n"); return 2; }
    opngx_backend be;
    if (parse_backend(backend_s, &be)) { fprintf(stderr, "bad backend\n"); return 2; }

    /* auto-detect sibling .footage so reference mode works */
    char footpath[1100];
    {
        size_t L = strlen(bin);
        snprintf(footpath, sizeof footpath, "%.*s.footage", (int)(L > 4 ? L - 4 : L), bin);
    }

    printf("jobs,level,backend,frames,seconds,frames_per_s,mib_per_s_in\n");
    const char *tmpbase = getenv("TEMP");
    if (!tmpbase) tmpbase = getenv("TMPDIR");
    if (!tmpbase) tmpbase = ".";
    double best = 0;
    for (int r = 0; r < repeat; r++) {
        char outdir[512];
#ifdef _WIN32
        snprintf(outdir, sizeof outdir, "%s\\opngxbench-%lu-%d", tmpbase,
                 (unsigned long)GetCurrentProcessId(), r);
#else
        snprintf(outdir, sizeof outdir, "%s/opngxbench-%ld-%d", tmpbase,
                 (long)getpid(), r);
#endif
        port_mkdir_p(outdir);
        opngx_params p; memset(&p, 0, sizeof p);
        p.bin_path = bin; p.footage_path = footpath; p.out_dir = outdir;
        p.mode = OPNGX_MODE_REFERENCE; p.jobs = jobs; p.level = level; p.backend = be;
        p.bit_depth = 8; p.gamma = 1.0;
        p.num_frames = frames; p.frame_stride = -1;
        char err[512] = "";
        opngx_stats st;
        int rc = opngx_extract(&p, &st, err, sizeof err);
        if (rc != 0) { fprintf(stderr, "bench failed: %s\n", err); return 1; }
        printf("%d,%d,%s,%lld,%.3f,%.1f,%.1f\n", jobs, level, st.backend_used,
               (long long)st.frames_written, st.seconds, st.frames_per_s, st.mib_per_s_in);
        if (st.frames_per_s > best) best = st.frames_per_s;
        port_remove_flat_dir(outdir);
    }
    fprintf(stderr, "best: %.1f frames/s\n", best);
    return 0;
}

static int engine_main(int argc, char **argv);

#ifdef _WIN32
/* True-Unicode argv on Windows: -municode gives us UTF-16 argv; convert
 * each element to UTF-8 so the rest of the engine stays byte-clean. */
static char *wide_to_utf8(const wchar_t *w) {
    int n = WideCharToMultiByte(CP_UTF8, 0, w, -1, NULL, 0, NULL, NULL);
    if (n <= 0) return NULL;
    char *u = (char *)malloc((size_t)n);
    if (!u) return NULL;
    WideCharToMultiByte(CP_UTF8, 0, w, -1, u, n, NULL, NULL);
    return u;
}

int wmain(int argc, wchar_t **argv) {
    char **u8 = (char **)calloc((size_t)argc + 1, sizeof(char *));
    if (!u8) return 2;
    for (int i = 0; i < argc; i++) {
        u8[i] = wide_to_utf8(argv[i]);
        if (!u8[i]) u8[i] = (char *)"";
    }
    int rc = engine_main(argc, u8);
    for (int i = 0; i < argc; i++) free(u8[i]);
    free(u8);
    return rc;
}

#else
int main(int argc, char **argv) { return engine_main(argc, argv); }
#endif

static int engine_main(int argc, char **argv) {
#ifdef _WIN32
    /* Double-clicking the exe in Explorer gives us an empty command line;
     * a console app would flash and vanish (reported as a "crash").
     * Explain instead. */
    if (argc < 2) {
        LPSTR raw = GetCommandLineA();
        if (!raw || !raw[0] || argc == 1) {   /* truly launched bare */
            MessageBoxA(NULL,
                "opngx-engine is the COMMAND-LINE core of opngx.\n\n"
                "Nothing was extracted because no command was given.\n\n"
                "  GUI:        launch \"opngx studio\" from the Start Menu\n"
                "  CLI help:   open a terminal and run:\n"
                "              opngx-engine --help\n\n"
                "Examples:\n"
                "  opngx-engine info D:/footage/cam1.bin\n"
                "  opngx-engine extract D:/footage/cam1.bin -o D:/frames -j 0\n",
                "opngx-engine " OPNGX_VERSION,
                MB_OK | MB_ICONINFORMATION);
            return 2;
        }
    }
#endif
    if (argc < 2) { usage(); return 2; }
    const char *cmd = argv[1];
    if (!strcmp(cmd, "-h") || !strcmp(cmd, "--help") || !strcmp(cmd, "help")) { usage(); return 0; }
    if (!strcmp(cmd, "--version") || !strcmp(cmd, "version")) { puts("opngx-engine " OPNGX_VERSION); return 0; }
    if (!strcmp(cmd, "extract")) return cmd_extract(argc-2, argv+2);
    if (!strcmp(cmd, "batch"))   return cmd_batch(argc-2, argv+2);
    if (!strcmp(cmd, "verify"))  return cmd_verify(argc-2, argv+2);
    if (!strcmp(cmd, "verifybin")) return cmd_verifybin(argc-2, argv+2);
    if (!strcmp(cmd, "info"))    return cmd_info(argc-2, argv+2);
    if (!strcmp(cmd, "bench"))   return cmd_bench(argc-2, argv+2);
    usage();
    return 2;
}
