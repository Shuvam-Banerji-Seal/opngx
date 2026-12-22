/* port.c — see port.h */
#include "port.h"

#include <stdio.h>
#include <string.h>
#include <errno.h>

/* ------------------------------------------------------------------ */
#ifdef _WIN32
/* ============================ Windows ============================= */
#include <io.h>
#include <fcntl.h>

/* The A-suffixed Win32 APIs use the system ANSI codepage, which is NOT
 * UTF-8: any non-ASCII path (C:\Users\José, D:\भीम\x.bin) would fail or
 * mangle. Python hands us UTF-8, so convert explicitly and use the W
 * APIs everywhere a path crosses into the kernel. */
static wchar_t *win_wpath(const char *u8) {
    /* Python hands us UTF-8, but a Windows ANSI `main` argv arrives in the
     * system codepage. MB_ERR_INVALID_CHARS is essential: without it an
     * invalid-UTF-8 byte "succeeds" as U+FFFD replacements and the correct
     * ACP interpretation never gets a chance (found via Wine: open err=3). */
    UINT cps[2] = { CP_UTF8, CP_ACP };
    UINT flags[2] = { MB_ERR_INVALID_CHARS, 0 };
    static int dbg = -1;
    if (dbg < 0) dbg = getenv("OPNGX_DEBUG_WPATH") ? 1 : 0;
    for (int i = 0; i < 2; i++) {
        int n = MultiByteToWideChar(cps[i], flags[i], u8, -1, NULL, 0);
        if (n <= 0) {
            if (dbg) fprintf(stderr, "[wpath] cp=%u FAILED err=%lu\n",
                             (unsigned)cps[i], (unsigned long)GetLastError());
            continue;
        }
        wchar_t *w = (wchar_t *)malloc((size_t)n * sizeof(wchar_t));
        if (!w) return NULL;
        if (MultiByteToWideChar(cps[i], flags[i], u8, -1, w, n) == n) {
            if (dbg) {
                fprintf(stderr, "[wpath] cp=%u n=%d wide:", (unsigned)cps[i], n);
                for (int k = 0; k < n && k < 24; k++)
                    fprintf(stderr, " %04x", (unsigned)w[k]);
                fprintf(stderr, "\n");
            }
            return w;
        }
        if (dbg) fprintf(stderr, "[wpath] cp=%u second pass failed\n",
                         (unsigned)cps[i]);
        free(w);
    }
    return NULL;
}

FILE *port_fopen_u8(const char *path, const char *mode) {
    /* _wfopen is unreliable (NULL even with a valid wide path on some
     * Windows/Wine msvcrt combinations). Go through the kernel handle:
     * CreateFileW -> _open_osfhandle -> _fdopen. */
    DWORD access = GENERIC_READ;
    DWORD disp = OPEN_EXISTING;
    int oflags = _O_RDONLY;
    if (strchr(mode, 'r')) {
        if (strchr(mode, '+')) { access |= GENERIC_WRITE; oflags = _O_RDWR; }
    } else if (strchr(mode, 'a')) {
        access = GENERIC_WRITE;
        disp = OPEN_ALWAYS;
        oflags = _O_WRONLY | _O_CREAT | _O_APPEND;
    } else { /* 'w' */
        access = GENERIC_WRITE;
        disp = CREATE_ALWAYS;
        oflags = _O_WRONLY | _O_CREAT | _O_TRUNC;
    }
    oflags |= strchr(mode, 'b') ? _O_BINARY : _O_TEXT;

    wchar_t *wp = win_wpath(path);
    if (!wp) return NULL;
    HANDLE h = CreateFileW(wp, access, FILE_SHARE_READ, NULL, disp,
                           FILE_ATTRIBUTE_NORMAL, NULL);
    free(wp);
    if (h == INVALID_HANDLE_VALUE) return NULL;
    int fd = _open_osfhandle((intptr_t)h, oflags);
    if (fd < 0) { CloseHandle(h); return NULL; }
    FILE *fp = _fdopen(fd, mode);
    if (!fp) _close(fd);
    return fp;
}

int64_t port_file_size(const char *path) {
    /* Open the file itself: CreateFileW follows a symbolic link to its
     * target (as extraction does), while GetFileAttributesExW reports the
     * LINK (Microsoft: "returns attributes for the symbolic link"), i.e. size
     * 0 for a symlinked .bin (cycle 31 review). Without
     * FILE_FLAG_BACKUP_SEMANTICS a directory cannot be opened: -1. */
    wchar_t *wp = win_wpath(path);
    if (!wp) return -1;
    HANDLE fh = CreateFileW(wp, FILE_READ_ATTRIBUTES,
                            FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE,
                            NULL, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    free(wp);
    if (fh == INVALID_HANDLE_VALUE) return -1;
    LARGE_INTEGER sz;
    BOOL ok = GetFileSizeEx(fh, &sz);
    CloseHandle(fh);
    return ok ? (int64_t)sz.QuadPart : -1;
}

int port_map_file(const char *path, opngx_mapped_file *out) {
    memset(out, 0, sizeof *out);
    wchar_t *wp = win_wpath(path);
    if (!wp) return -1;
    HANDLE fh = CreateFileW(wp, GENERIC_READ, FILE_SHARE_READ, NULL,
                            OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, NULL);
    free(wp);
    if (fh == INVALID_HANDLE_VALUE) return -1;
    LARGE_INTEGER sz;
    if (!GetFileSizeEx(fh, &sz) || sz.QuadPart <= 0) {
        CloseHandle(fh);
        return -1;
    }
    HANDLE fm = CreateFileMappingA(fh, NULL, PAGE_READONLY,
                                   (DWORD)((uint64_t)sz.QuadPart >> 32),
                                   (DWORD)(uint64_t)sz.QuadPart, NULL);
    if (!fm) { CloseHandle(fh); return -1; }
    void *view = MapViewOfFile(fm, FILE_MAP_READ, 0, 0, 0);
    if (!view) { CloseHandle(fm); CloseHandle(fh); return -1; }
    out->map = view;
    out->len = (size_t)sz.QuadPart;
    out->_handle = fh;
    out->_handle2 = fm;
    return 0;
}

typedef struct { PVOID VirtualAddress; SIZE_T NumberOfBytes; } opx_mem_range;
typedef BOOL (WINAPI *opx_prefetch_fn)(HANDLE, ULONG_PTR, opx_mem_range *, ULONG);

void port_prefetch(const void *addr, size_t len) {
    static opx_prefetch_fn fn = NULL;
    static volatile LONG looked = 0;
    if (!addr || !len) return;
    if (!looked) {           /* benign race: every thread finds the same pointer */
        HMODULE k = GetModuleHandleW(L"kernel32.dll");
        fn = k ? (opx_prefetch_fn)(void (*)(void))GetProcAddress(k, "PrefetchVirtualMemory") : NULL;
        InterlockedExchange(&looked, 1);
    }
    if (!fn) return;         /* Windows 7: page faults only, as before */
    opx_mem_range r = { (PVOID)addr, (SIZE_T)len };
    fn(GetCurrentProcess(), 1, &r, 0);
}

void port_unmap_file(opngx_mapped_file *m) {
    if (m->map) UnmapViewOfFile(m->map);
    if (m->_handle2) CloseHandle((HANDLE)m->_handle2);
    if (m->_handle) CloseHandle((HANDLE)m->_handle);
    memset(m, 0, sizeof *m);
}

void port_set_hidden(const char *path, int hidden) {
    wchar_t *wp = win_wpath(path);
    if (!wp) return;
    DWORD a = GetFileAttributesW(wp);
    if (a != INVALID_FILE_ATTRIBUTES) {
        a = hidden ? (a | FILE_ATTRIBUTE_HIDDEN) : (a & ~(DWORD)FILE_ATTRIBUTE_HIDDEN);
        SetFileAttributesW(wp, a ? a : FILE_ATTRIBUTE_NORMAL);
    }
    free(wp);
}

/* Write a whole file and set its time. Returns 0, or -1 with the Win32 error
 * in *err (may be NULL). `disp` is CREATE_ALWAYS or TRUNCATE_EXISTING. */
static int win_write(const wchar_t *wp, DWORD disp, const void *buf, size_t n,
                     int64_t mtime_ms, DWORD *err) {
    /* NOT_CONTENT_INDEXED: in an indexed folder (Documents, Desktop, ...)
     * Windows Search would otherwise index each of the tens of thousands of
     * frames as they land, competing with the extraction for CPU and disk */
    HANDLE fh = CreateFileW(wp, GENERIC_WRITE, 0, NULL, disp,
                            FILE_ATTRIBUTE_NORMAL | FILE_ATTRIBUTE_NOT_CONTENT_INDEXED, NULL);
    if (fh == INVALID_HANDLE_VALUE) { if (err) *err = GetLastError(); return -1; }
    size_t off = 0;
    while (off < n) {
        DWORD chunk = (n - off > 0x40000000u) ? 0x40000000u : (DWORD)(n - off);
        DWORD written = 0;
        if (!WriteFile(fh, (const char *)buf + off, chunk, &written, NULL) ||
            written != chunk) {
            if (err) *err = GetLastError();
            CloseHandle(fh);
            return -1;
        }
        off += written;
    }
    if (mtime_ms >= 0) {   /* FILETIME: 100 ns ticks since 1601-01-01 */
        ULONGLONG t = (ULONGLONG)mtime_ms * 10000ULL + 116444736000000000ULL;
        FILETIME ft;
        ft.dwLowDateTime = (DWORD)t;
        ft.dwHighDateTime = (DWORD)(t >> 32);
        SetFileTime(fh, NULL, NULL, &ft);         /* best effort */
    }
    CloseHandle(fh);
    return 0;
}

int port_write_whole_file_t(const char *path, const void *buf, size_t n, int64_t mtime_ms) {
    wchar_t *wp = win_wpath(path);
    if (!wp) return -1;
    int rc = win_write(wp, CREATE_ALWAYS, buf, n, mtime_ms, NULL);
    free(wp);
    return rc;
}

/* ---- frames without 8.3 short names (see port.h) ---- */
struct port_linkdir { char dir[1200]; };

static int win_find(const char *path, WIN32_FIND_DATAW *fd) {
    wchar_t *wp = win_wpath(path);
    if (!wp) return -1;
    HANDLE h = FindFirstFileW(wp, fd);
    free(wp);
    if (h == INVALID_HANDLE_VALUE) return -1;
    FindClose(h);
    return 0;
}

/* Does a linked file really come out right in this folder: no short name, and
 * the size and time shown by a directory listing already correct? Asked of
 * the file system itself, so nothing is assumed about drives, network shares
 * or Windows versions. */
static int win_links_work(port_linkdir *l, const char *out_dir) {
    static const char data[4099] = "opngx";       /* > 4 KB: a non-resident file, as real frames */
    const int64_t when = 1000000000000LL;         /* 2001-09-09, visibly not "now" */
    char path[1200];
    if (snprintf(path, sizeof path, "%s/.opngx-link-check-%08lX", out_dir,
                 (unsigned long)GetCurrentProcessId()) >= (int)sizeof path) return 0;
    if (port_linkdir_write(l, 0, path, data, sizeof data, when)) return 0;
    WIN32_FIND_DATAW fd;
    int ok = 0;
    if (win_find(path, &fd) == 0) {
        ULONGLONG t = ((ULONGLONG)fd.ftLastWriteTime.dwHighDateTime << 32) | fd.ftLastWriteTime.dwLowDateTime;
        ok = fd.cAlternateFileName[0] == 0 && fd.nFileSizeHigh == 0 && fd.nFileSizeLow == sizeof data &&
             t == (ULONGLONG)when * 10000ULL + 116444736000000000ULL;
    }
    wchar_t *wp = win_wpath(path);
    if (wp) { DeleteFileW(wp); free(wp); }
    return ok;
}

port_linkdir *port_linkdir_open(const char *out_dir) {
    /* OPNGX_FRAME_LINKS: 0 = never, 1 = always (tests). Not getenv: that sees
     * this C runtime's copy, not what a host process (Python) set later. */
    char env[4] = "";
    GetEnvironmentVariableA("OPNGX_FRAME_LINKS", env, sizeof env);
    if (!strcmp(env, "0")) return NULL;
    int force = !strcmp(env, "1");
    port_linkdir *l = (port_linkdir *)calloc(1, sizeof *l);
    if (!l) return NULL;
    /* one folder per run: two runs may write into the same output folder */
    int len = snprintf(l->dir, sizeof l->dir, "%s/.opngx-tmp-%08lX%08lX", out_dir,
                       (unsigned long)GetCurrentProcessId(), (unsigned long)GetTickCount());
    wchar_t *wp = len < (int)sizeof l->dir ? win_wpath(l->dir) : NULL;
    BOOL made = wp && CreateDirectoryW(wp, NULL);
    free(wp);
    if (!made) { free(l); return NULL; }
    port_set_hidden(l->dir, 1);
    if (!force) {
        WIN32_FIND_DATAW fd;
        /* this folder's own name is not 8.3: it got a short name only if the
         * file system makes them here */
        if (win_find(l->dir, &fd) || fd.cAlternateFileName[0] == 0 || !win_links_work(l, out_dir)) {
            port_linkdir_close(l);
            return NULL;
        }
    }
    return l;
}

int port_linkdir_write(port_linkdir *l, uint32_t tag, const char *path,
                       const void *buf, size_t n, int64_t mtime_ms) {
    char tmp[1232];
    snprintf(tmp, sizeof tmp, "%s/%08lX.TMP", l->dir, (unsigned long)tag);   /* a legal 8.3 name */
    wchar_t *wp = win_wpath(path), *wt = win_wpath(tmp);
    int rc = -1;
    if (wp && wt) {
        DWORD e = 0;
        rc = win_write(wp, TRUNCATE_EXISTING, buf, n, mtime_ms, &e);   /* re-run: keep the file's name */
        if (rc && e == ERROR_FILE_NOT_FOUND) {
            if (win_write(wt, CREATE_ALWAYS, buf, n, mtime_ms, NULL) == 0 &&
                CreateHardLinkW(wp, wt, NULL)) rc = 0;
            DeleteFileW(wt);
        }
        if (rc) rc = win_write(wp, CREATE_ALWAYS, buf, n, mtime_ms, NULL);   /* the plain way */
    }
    free(wp); free(wt);
    return rc;
}

void port_linkdir_close(port_linkdir *l) {
    if (!l) return;
    wchar_t *wp = win_wpath(l->dir);
    if (wp) {
        /* a virus scanner may hold a deleted file for a moment */
        for (int k = 0; k < 20 && !RemoveDirectoryW(wp) && GetLastError() == ERROR_DIR_NOT_EMPTY; k++) {
            if (k == 10) port_remove_flat_dir(l->dir);
            Sleep(25);
        }
        free(wp);
    }
    free(l);
}

int port_write_whole_file(const char *path, const void *buf, size_t n) {
    return port_write_whole_file_t(path, buf, n, -1);
}

int port_mkdir_p(const char *path) {
    char tmp[1024];
    size_t len = strlen(path);
    if (len == 0 || len >= sizeof tmp) return -1;
    memcpy(tmp, path, len + 1);
    for (char *q = tmp + 1; *q; q++)
        if (*q == '/' || *q == '\\') {
            char keep = *q; *q = '\0';
            /* skip drive components ("X:") and empty ones — CreateDirectory
             * on a drive root returns an error that is NOT ALREADY_EXISTS,
             * which made every absolute-Windows-path output dir fail
             * (the field-reported SQ_100_s1 bug) */
            if (!(q - tmp == 2 && tmp[1] == ':') && q != tmp + 1) {
                wchar_t *wc = win_wpath(tmp);
                if (!wc) return -1;
                BOOL okc = CreateDirectoryW(wc, NULL);
                free(wc);
                if (!okc && GetLastError() != ERROR_ALREADY_EXISTS)
                    return -1;
            }
            *q = keep;
        }
    {
        wchar_t *wc = win_wpath(tmp);
        if (!wc) return -1;
        BOOL okc = CreateDirectoryW(wc, NULL);
        free(wc);
        if (!okc && GetLastError() != ERROR_ALREADY_EXISTS)
            return -1;
    }
    return 0;
}

/* GPU enumeration via Display Devices (adapter descriptions). */
int port_detect_gpus(char *buf, size_t cap) {
    int found = 0;
    size_t off = 0;
    for (DWORD i = 0; off < cap; i++) {
        DISPLAY_DEVICEA dd;
        dd.cb = sizeof dd;
        if (!EnumDisplayDevicesA(NULL, i, &dd, 0)) break;
        if (!(dd.StateFlags & DISPLAY_DEVICE_ATTACHED_TO_DESKTOP)) continue;
        int n = snprintf(buf + off, cap - off, "  adapter%lu (%s)\n",
                         (unsigned long)i, dd.DeviceString);
        if (n <= 0 || off + (size_t)n >= cap) break;
        off += (size_t)n;
        found++;
    }
    return found;
}


/* ---------------- UTF-8 directory enumeration (Win32) ---------------- */
struct port_dir {
    HANDLE h;
    char *utf8_cur;                 /* entry RETURNED to the caller */
    char *utf8_next;                /* pre-read ahead entry         */
    int done;
};

port_dir *port_opendir(const char *u8path) {
    wchar_t *wp = win_wpath(u8path);
    if (!wp) return NULL;
    size_t wl = wcslen(wp);
    wchar_t *pattern = (wchar_t *)malloc((wl + 3) * sizeof(wchar_t));
    if (!pattern) { free(wp); return NULL; }
    memcpy(pattern, wp, wl * sizeof(wchar_t));
    pattern[wl] = L'\\'; pattern[wl + 1] = L'*'; pattern[wl + 2] = 0;
    port_dir *d = (port_dir *)calloc(1, sizeof *d);
    if (!d) { free(pattern); free(wp); return NULL; }
    d->utf8_cur = (char *)calloc(1, 1024);
    d->utf8_next = (char *)calloc(1, 1024);
    if (!d->utf8_cur || !d->utf8_next) {
        free(d->utf8_cur); free(d->utf8_next);
        free(d); free(pattern); free(wp);
        return NULL;
    }
    WIN32_FIND_DATAW fd;
    d->h = FindFirstFileW(pattern, &fd);
    free(pattern);
    free(wp);
    if (d->h == INVALID_HANDLE_VALUE) {
        free(d->utf8_cur); free(d->utf8_next); free(d);
        return NULL;
    }
    WideCharToMultiByte(CP_UTF8, 0, fd.cFileName, -1,
                        d->utf8_cur, 1024, NULL, NULL);
    return d;
}

const char *port_readdir_utf8(port_dir *d) {
    if (!d || d->done) return NULL;
    char *rv = d->utf8_cur;         /* the entry we promise to return */
    if (d->h == INVALID_HANDLE_VALUE) { d->done = 1; return NULL; }
    WIN32_FIND_DATAW fd;
    if (!FindNextFileW(d->h, &fd)) {
        FindClose(d->h);
        d->h = INVALID_HANDLE_VALUE;
        d->done = 1;
        return rv;                  /* last entry; next call -> NULL */
    }
    /* decode the NEXT entry into the spare buffer, then swap roles —
     * writing into utf8_cur would clobber the string we just returned */
    WideCharToMultiByte(CP_UTF8, 0, fd.cFileName, -1,
                        d->utf8_next, 1024, NULL, NULL);
    char *tmp = d->utf8_cur;
    d->utf8_cur = d->utf8_next;
    d->utf8_next = tmp;
    return rv;
}

void port_closedir(port_dir *d) {
    if (!d) return;
    if (d->h != INVALID_HANDLE_VALUE) FindClose(d->h);
    free(d->utf8_cur);
    free(d->utf8_next);
    free(d);
}

int port_remove_flat_dir(const char *path) {
    wchar_t *wp = win_wpath(path);
    if (!wp) return -1;
    size_t wl = wcslen(wp);
    wchar_t *pattern = (wchar_t *)malloc((wl + 3) * sizeof(wchar_t));
    if (!pattern) { free(wp); return -1; }
    memcpy(pattern, wp, wl * sizeof(wchar_t));
    pattern[wl] = L'\\'; pattern[wl + 1] = L'*'; pattern[wl + 2] = 0;
    WIN32_FIND_DATAW fd;
    HANDLE h = FindFirstFileW(pattern, &fd);
    free(pattern);
    if (h == INVALID_HANDLE_VALUE) { free(wp); return -1; }
    do {
        if (!wcscmp(fd.cFileName, L".") || !wcscmp(fd.cFileName, L".."))
            continue;
        wchar_t *full = (wchar_t *)malloc((wl + 2 + wcslen(fd.cFileName) + 1)
                                          * sizeof(wchar_t));
        if (!full) continue;
        memcpy(full, wp, wl * sizeof(wchar_t));
        full[wl] = L'\\';
        wcscpy(full + wl + 1, fd.cFileName);
        DeleteFileW(full);
        free(full);
    } while (FindNextFileW(h, &fd));
    FindClose(h);
    BOOL removed = RemoveDirectoryW(wp);
    free(wp);
    return removed ? 0 : -1;
}


/* ------------------------- worker pool (Win32) ------------------- */
typedef struct {
    void (*fn)(const port_worker_ctx *, void *);
    void *shared;
    int index;
} win_job;

static DWORD WINAPI win_worker(LPVOID p) {
    win_job *j = (win_job *)p;
    port_worker_ctx ctx = { j->index };
    j->fn(&ctx, j->shared);
    return 0;
}

/* Full speed while an extraction runs (v2.0.3). Windows 10 1709+/11
 * "power throttling" (EcoQoS) moves the threads of a process whose window
 * is not in front onto low clocks / efficiency cores; on a laptop that
 * reads as "extraction stopped using the CPU's full power". Opt the process
 * and every worker out for the duration of the pool, keep the system from
 * sleeping mid-run, and restore the defaults afterwards. All APIs are
 * resolved at run time: missing on older Windows = silently skipped. */
typedef struct { ULONG Version, ControlMask, StateMask; } opx_power_throttling;
#define OPX_THROTTLE_EXECUTION_SPEED 0x1
#define OPX_ProcessPowerThrottling 4
#define OPX_ThreadPowerThrottling 3
typedef BOOL (WINAPI *opx_set_proc_info_fn)(HANDLE, int, LPVOID, DWORD);
typedef BOOL (WINAPI *opx_set_thread_info_fn)(HANDLE, int, LPVOID, DWORD);
typedef DWORD (WINAPI *opx_active_cpus_fn)(WORD);
typedef WORD (WINAPI *opx_active_groups_fn)(void);
typedef BOOL (WINAPI *opx_set_group_aff_fn)(HANDLE, const GROUP_AFFINITY *, PGROUP_AFFINITY);

static FARPROC opx_k32(const char *name) {
    HMODULE k = GetModuleHandleW(L"kernel32.dll");
    return k ? GetProcAddress(k, name) : NULL;
}

static void opx_throttle(HANDLE h, int is_thread, int full_speed) {
    /* full_speed: ControlMask=EXECUTION_SPEED, StateMask=0 = "never throttle";
     * restore: both masks 0 = "let the system decide" (the default) */
    opx_power_throttling st = { 1, full_speed ? OPX_THROTTLE_EXECUTION_SPEED : 0, 0 };
    if (is_thread) {
        opx_set_thread_info_fn f = (opx_set_thread_info_fn)(void (*)(void))opx_k32("SetThreadInformation");
        if (f) f(h, OPX_ThreadPowerThrottling, &st, sizeof st);
    } else {
        opx_set_proc_info_fn f = (opx_set_proc_info_fn)(void (*)(void))opx_k32("SetProcessInformation");
        if (f) f(h, OPX_ProcessPowerThrottling, &st, sizeof st);
    }
}

/* spread worker i over processor groups (machines with > 64 logical CPUs;
 * Windows 10 keeps a process in ONE group unless told otherwise) */
static void opx_place_in_group(HANDLE th, int i) {
    opx_active_groups_fn ng = (opx_active_groups_fn)(void (*)(void))opx_k32("GetActiveProcessorGroupCount");
    opx_active_cpus_fn nc = (opx_active_cpus_fn)(void (*)(void))opx_k32("GetActiveProcessorCount");
    opx_set_group_aff_fn sa = (opx_set_group_aff_fn)(void (*)(void))opx_k32("SetThreadGroupAffinity");
    if (!ng || !nc || !sa) return;
    WORD groups = ng();
    if (groups < 2) return;
    DWORD total = nc(0xFFFF), slot = (DWORD)i % (total ? total : 1);
    for (WORD g = 0; g < groups; g++) {
        DWORD n = nc(g);
        if (slot < n) {
            GROUP_AFFINITY ga;
            memset(&ga, 0, sizeof ga);
            ga.Group = g;
            ga.Mask = (n >= 64) ? ~(KAFFINITY)0 : (((KAFFINITY)1 << n) - 1);
            sa(th, &ga, NULL);
            return;
        }
        slot -= n;
    }
}

void port_spawn_workers(int jobs,
                        void (*fn)(const port_worker_ctx *, void *),
                        void *shared) {
    if (jobs < 1) jobs = 1;
    EXECUTION_STATE prev_exec = SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED);
    opx_throttle(GetCurrentProcess(), 0, 1);
    opx_throttle(GetCurrentThread(), 1, 1);
    if (jobs == 1) {
        port_worker_ctx ctx = { 0 };
        fn(&ctx, shared);
    } else {
        HANDLE *th = (HANDLE *)calloc((size_t)jobs, sizeof(HANDLE));
        win_job *jb = (win_job *)calloc((size_t)jobs, sizeof(win_job));
        if (!th || !jb) {
            free(th); free(jb);
            port_worker_ctx ctx = { 0 };
            fn(&ctx, shared);
        } else {
            long started = 0;
            for (int i = 1; i < jobs; i++) {
                jb[i].fn = fn; jb[i].shared = shared; jb[i].index = i;
                /* created suspended so throttling + group are set before it runs */
                HANDLE h = CreateThread(NULL, 0, win_worker, &jb[i], CREATE_SUSPENDED, NULL);
                if (!h) continue;
                opx_throttle(h, 1, 1);
                opx_place_in_group(h, i);
                ResumeThread(h);
                th[started++] = h;          /* packed: no NULL holes */
            }
            port_worker_ctx root = { 0 };   /* main thread joins the pool */
            fn(&root, shared);
            /* WaitForMultipleObjects takes at most 64 handles: the old single
             * call failed outright above 65 threads and freed `jb` while the
             * workers still used it */
            for (long k = 0; k < started; k += MAXIMUM_WAIT_OBJECTS) {
                long c = started - k < MAXIMUM_WAIT_OBJECTS ? started - k : MAXIMUM_WAIT_OBJECTS;
                WaitForMultipleObjects((DWORD)c, th + k, TRUE, INFINITE);
            }
            for (long k = 0; k < started; k++) CloseHandle(th[k]);
            free(th); free(jb);
        }
    }
    opx_throttle(GetCurrentThread(), 1, 0);
    opx_throttle(GetCurrentProcess(), 0, 0);
    SetThreadExecutionState(prev_exec ? prev_exec : ES_CONTINUOUS);
}

double port_now_s(void) {
    LARGE_INTEGER f, t;
    QueryPerformanceFrequency(&f);
    QueryPerformanceCounter(&t);
    return (double)t.QuadPart / (double)f.QuadPart;
}

int port_cpu_count(void) {
    /* every logical CPU in every processor group (GetSystemInfo reports only
     * the calling thread's group: at most 64) */
    opx_active_cpus_fn nc = (opx_active_cpus_fn)(void (*)(void))opx_k32("GetActiveProcessorCount");
    if (nc) {
        DWORD all = nc(0xFFFF);              /* ALL_PROCESSOR_GROUPS */
        if (all > 0) return (int)all;
    }
    SYSTEM_INFO si;
    GetSystemInfo(&si);
    int n = (int)si.dwNumberOfProcessors;
    return n > 0 ? n : 1;
}

#else
/* ========================= POSIX / Linux / macOS ==================== */
#include <stdlib.h>
#include <dirent.h>

struct port_dir {
    DIR *dp;
    char name[1024];
};

port_dir *port_opendir(const char *u8path) {
    DIR *dp = opendir(u8path);
    if (!dp) return NULL;
    port_dir *d = (port_dir *)calloc(1, sizeof *d);
    if (!d) { closedir(dp); return NULL; }
    d->dp = dp;
    return d;
}

const char *port_readdir_utf8(port_dir *d) {
    if (!d) return NULL;
    struct dirent *e = readdir(d->dp);
    if (!e) return NULL;
    snprintf(d->name, sizeof d->name, "%s", e->d_name);
    return d->name;
}

void port_closedir(port_dir *d) {
    if (!d) return;
    if (d->dp) closedir(d->dp);
    free(d);
}


#include <time.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <fcntl.h>
#include <unistd.h>
#include <dirent.h>

int64_t port_file_size(const char *path) {
    struct stat st;
    if (stat(path, &st) != 0 || !S_ISREG(st.st_mode)) return -1;
    return (int64_t)st.st_size;
}

int port_map_file(const char *path, opngx_mapped_file *out) {
    memset(out, 0, sizeof *out);
    int fd = open(path, O_RDONLY | O_CLOEXEC);
    if (fd < 0) return -1;
    struct stat st;
    if (fstat(fd, &st) || st.st_size <= 0) { close(fd); errno = EINVAL; return -1; }
    void *p = mmap(NULL, (size_t)st.st_size, PROT_READ, MAP_PRIVATE, fd, 0);
    if (p == MAP_FAILED) { close(fd); return -1; }
    madvise(p, (size_t)st.st_size, MADV_SEQUENTIAL);
#ifdef MADV_HUGEPAGE
    madvise(p, (size_t)st.st_size, MADV_HUGEPAGE);   /* best effort */
#endif
    out->map = p;
    out->len = (size_t)st.st_size;
    out->_handle = (void *)(intptr_t)fd;
    return 0;
}

void port_prefetch(const void *addr, size_t len) {
    if (!addr || !len) return;
    static long pg = 0;
    if (!pg) { pg = sysconf(_SC_PAGESIZE); if (pg <= 0) pg = 4096; }
    uintptr_t a = (uintptr_t)addr & ~(uintptr_t)(pg - 1);   /* madvise wants page alignment */
    madvise((void *)a, len + ((uintptr_t)addr - a), MADV_WILLNEED);
}

void port_unmap_file(opngx_mapped_file *m) {
    if (m->map) munmap((void *)m->map, m->len);
    if (m->_handle) close((int)(intptr_t)m->_handle);
    memset(m, 0, sizeof *m);
}

void port_set_hidden(const char *path, int hidden) { (void)path; (void)hidden; }

/* 8.3 short names exist only on Windows */
port_linkdir *port_linkdir_open(const char *out_dir) { (void)out_dir; return NULL; }
int port_linkdir_write(port_linkdir *l, uint32_t tag, const char *path,
                       const void *buf, size_t n, int64_t mtime_ms) {
    (void)l; (void)tag;
    return port_write_whole_file_t(path, buf, n, mtime_ms);
}
void port_linkdir_close(port_linkdir *l) { (void)l; }

int port_write_whole_file_t(const char *path, const void *buf, size_t n, int64_t mtime_ms) {
    int fd = open(path, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
    if (fd < 0) return -1;
    size_t off = 0;
    while (off < n) {
        ssize_t w = write(fd, (const char *)buf + off, n - off);
        if (w <= 0) {
            if (errno == EINTR) continue;
            close(fd);
            return -1;
        }
        off += (size_t)w;
    }
    if (mtime_ms >= 0) {
        struct timespec ts[2];
        ts[0].tv_sec = 0;
        ts[0].tv_nsec = UTIME_OMIT;              /* keep the access time */
        ts[1].tv_sec = (time_t)(mtime_ms / 1000);
        ts[1].tv_nsec = (long)(mtime_ms % 1000) * 1000000L;
        futimens(fd, ts);                         /* best effort */
    }
    close(fd);
    return 0;
}

int port_write_whole_file(const char *path, const void *buf, size_t n) {
    return port_write_whole_file_t(path, buf, n, -1);
}

FILE *port_fopen_u8(const char *path, const char *mode) {
    return fopen(path, mode);   /* POSIX paths are bytes already */
}

static int mkdir_posix(const char *p) { return mkdir(p, 0755); }

int port_mkdir_p(const char *path) {
    char tmp[1024];
    size_t len = strlen(path);
    if (len == 0 || len >= sizeof tmp) return -1;
    memcpy(tmp, path, len + 1);
    while (len > 1 && tmp[len-1] == '/') tmp[--len] = '\0';
    for (char *q = tmp + 1; *q; q++) {
        if (*q == '/') {
            *q = '\0';
            if (mkdir_posix(tmp) && errno != EEXIST) return -1;
            *q = '/';
        }
    }
    if (mkdir_posix(tmp) && errno != EEXIST) return -1;
    return 0;
}

/* sysfs PCI enumeration (Linux); returns 0 entries elsewhere. */
int port_detect_gpus(char *buf, size_t cap) {
#if defined(__linux__)
    static const struct { unsigned vid; const char *name; } vendors[] = {
        {0x1002, "AMD"}, {0x10de, "NVIDIA"}, {0x8086, "Intel"},
    };
    int found = 0;
    size_t off = 0;
    char seen[16][64];  /* holds a whole "vendor:device" sig (was 32: truncated sigs never matched) */
    int nseen = 0;
    FILE *nv = fopen("/proc/driver/nvidia/version", "r");
    if (nv) {
        char line[256];
        if (fgets(line, sizeof line, nv)) {
            char *p = strstr(line, " NVRM: ");
            if (!p) p = line;
            int n = snprintf(buf + off, cap - off, "  nvidia (%.180s)\n",
                             p + (p != line ? 7 : 0));
            if (n > 0 && off + (size_t)n < cap) { off += (size_t)n; found++; }
        }
        fclose(nv);
    }

    DIR *d = opendir("/sys/class/drm");
    if (!d) return found;
    struct dirent *e;
    while ((e = readdir(d))) {
        /* accept both cardN and renderD* nodes: some setups expose only
         * render nodes for iGPUs */
        if (strncmp(e->d_name, "card", 4) &&
            strncmp(e->d_name, "renderD", 7)) continue;
        char base[512], vpath[600];
        snprintf(base, sizeof base, "/sys/class/drm/%s/device", e->d_name);
        snprintf(vpath, sizeof vpath, "%s/vendor", base);
        FILE *f = fopen(vpath, "r");
        if (!f) continue;
        unsigned vid = 0;
        int ok = fscanf(f, "%x", &vid) == 1;
        fclose(f);
        if (!ok) continue;
        const char *vname = NULL;
        for (size_t k = 0; k < sizeof vendors / sizeof vendors[0]; k++)
            if (vendors[k].vid == vid) { vname = vendors[k].name; break; }
        if (!vname) continue;

        char devid[32] = "";
        snprintf(vpath, sizeof vpath, "%s/device", base);
        f = fopen(vpath, "r");
        if (f) { if (fscanf(f, "%31s", devid) != 1) devid[0] = '\0'; fclose(f); }
        {
            char sig[64];
            snprintf(sig, sizeof sig, "%s:%s", vname, devid);
            int dup = 0;
            for (int k = 0; k < nseen; k++)
                if (!strcmp(seen[k], sig)) { dup = 1; break; }
            if (dup) continue;
            if (nseen < 16) snprintf(seen[nseen++], sizeof seen[0], "%s", sig);
        }
        snprintf(vpath, sizeof vpath, "%s/device", base);
        f = fopen(vpath, "r");
        if (f) { if (fscanf(f, "%31s", devid) != 1) devid[0] = '\0'; fclose(f); }

        int n = snprintf(buf + off, cap - off, "  %s (%s, %s)\n",
                         e->d_name, vname, devid);
        if (n > 0 && off + (size_t)n < cap) off += (size_t)n;
        found++;
    }
    closedir(d);
    return found;
#else
    (void)buf; (void)cap;
    return 0;
#endif
}

int port_remove_flat_dir(const char *path) {
    DIR *d = opendir(path);
    if (!d) return -1;
    struct dirent *e;
    while ((e = readdir(d))) {
        if (!strcmp(e->d_name, ".") || !strcmp(e->d_name, "..")) continue;
        char full[1200];
        snprintf(full, sizeof full, "%s/%s", path, e->d_name);
        unlink(full);
    }
    closedir(d);
    return rmdir(path);
}


/* ------------------------ worker pool (pthreads) ----------------- */
#include <pthread.h>
typedef struct {
    void (*fn)(const port_worker_ctx *, void *);
    void *shared;
    int index;
} px_job;

static void *px_worker(void *p) {
    px_job *j = (px_job *)p;
    port_worker_ctx ctx = { j->index };
    j->fn(&ctx, j->shared);
    return NULL;
}

void port_spawn_workers(int jobs,
                        void (*fn)(const port_worker_ctx *, void *),
                        void *shared) {
    if (jobs < 1) jobs = 1;
    if (jobs == 1) {
        port_worker_ctx ctx = { 0 };
        fn(&ctx, shared);
        return;
    }
    pthread_t *th = calloc((size_t)jobs, sizeof(pthread_t));
    px_job *jb = calloc((size_t)jobs, sizeof(px_job));
    if (!th || !jb) { free(th); free(jb);
        port_worker_ctx ctx = { 0 }; fn(&ctx, shared); return; }
    long started = 0;
    for (int i = 1; i < jobs; i++) {
        jb[i].fn = fn; jb[i].shared = shared; jb[i].index = i;
        if (pthread_create(&th[i], NULL, px_worker, &jb[i]) == 0) started++;
        else th[i] = (pthread_t)0;
    }
    port_worker_ctx root = { 0 };          /* main thread joins the pool */
    fn(&root, shared);
    for (long k = 1; k <= started; k++)
        if (th[k]) pthread_join(th[k], NULL);
    free(th); free(jb);
}

double port_now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + 1e-9 * (double)ts.tv_nsec;
}

int port_cpu_count(void) {
    long n = sysconf(_SC_NPROCESSORS_ONLN);
    return n > 0 ? (int)n : 1;
}
#endif
