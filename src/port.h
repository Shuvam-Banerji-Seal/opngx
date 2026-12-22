/* port.h — thin platform layer so the engine compiles unchanged on
 * Linux, Windows (MinGW/MSVC), macOS and anywhere POSIX-ish.
 *
 *  - file mapping (mmap / CreateFileMapping)
 *  - atomic whole-file writes
 *  - recursive mkdir
 *  - GPU enumeration (sysfs on Linux, EnumDisplayDevices on Windows)
 */
#ifndef OPNGX_PORT_H
#define OPNGX_PORT_H
#include <stdio.h>
#include <stddef.h>
#include <stdint.h>

#ifdef _WIN32
#  define WIN32_LEAN_AND_MEAN
#  include <windows.h>
#else
#  include <sys/stat.h>
#endif

typedef struct {
    const void *map;      /* read-only view of the whole file   */
    size_t      len;
    void       *_handle;  /* platform handle (fd or mapping)    */
    void       *_handle2;
} opngx_mapped_file;

/* Map `path` read-only. Returns 0 and fills `out` on success. */
int port_map_file(const char *path, opngx_mapped_file *out);
void port_unmap_file(opngx_mapped_file *m);

/* UTF-8 directory enumeration (Windows uses FindFirstFileW; POSIX wraps
 * opendir/readdir). Name stays valid until the next readdir call. */
typedef struct port_dir port_dir;
port_dir *port_opendir(const char *u8path);
const char *port_readdir_utf8(port_dir *d);
void port_closedir(port_dir *d);

/* fopen that accepts UTF-8 paths on Windows (ANSI-codepage safe). */
FILE *port_fopen_u8(const char *path, const char *mode);

/* Size in bytes of the regular file at `path` (UTF-8, symlinks followed),
 * 64-bit on every platform; -1 if it cannot be read or is not a file. */
int64_t port_file_size(const char *path);

/* Write `s` as a JSON string literal (escaped; invalid UTF-8 -> U+FFFD).
 * Defined in util.c; shared by metadata.json and the --json reports. */
void opngx_json_fputs(FILE *fp, const char *s);

/* Write the entire buffer to a new/truncated file. Returns 0 on success. */
int port_write_whole_file(const char *path, const void *buf, size_t n);
/* Same, then set the file's modification time to mtime_ms (milliseconds
 * since the Unix epoch; < 0 = leave it). v2.1.1: frames are written by many
 * threads at once, so their natural mtimes were out of frame order and any
 * tool sorting by date mixed the sequence up. */
/* Mark a file hidden (Windows attribute; no-op elsewhere: a leading dot
 * already hides it). Best effort. */
void port_set_hidden(const char *path, int hidden);
int port_write_whole_file_t(const char *path, const void *buf, size_t n, int64_t mtime_ms);

/* Frames past PORT_LINK_FROM, written without an 8.3 short name (cycle 34).
 *
 * NTFS gives every file created under a long name a second, unique 8.3 name
 * (SQ1A2B~1.PNG) by trying candidates until one is free. Frame names differ
 * only in their number, so the candidates run out: ~10 tries per file at
 * 200,000 files, ~20,000 at 1.2 million, ~100,000 at 1.3 million, one thread
 * at a time. A 1,500,000-frame extraction fell to 5 frames/s at frame
 * 1,254,800 with the disk idle. A name added as a hard link gets no short
 * name ([MS-FSA] FileLinkInformation), so each such frame is written under a
 * short temporary name, linked to its real one, and the temporary removed.
 *
 * open:  NULL when not needed or not possible here (short names off, exFAT,
 *        a share without hard links, not Windows): write the plain way.
 * write: `tag` must be unique among the frames being written at one time.
 *        Falls back to the plain way for a file that cannot be linked. */
#define PORT_LINK_FROM 100000
typedef struct port_linkdir port_linkdir;
port_linkdir *port_linkdir_open(const char *out_dir);
int port_linkdir_write(port_linkdir *l, uint32_t tag, const char *path,
                       const void *buf, size_t n, int64_t mtime_ms);
void port_linkdir_close(port_linkdir *l);

/* mkdir -p equivalent. Returns 0 on success (or already exists). */
int port_mkdir_p(const char *path);

/* Newline-separated GPU descriptions into buf; returns count found.
 * Portable: sysfs (Linux) / EnumDisplayDevices (Windows) / stub elsewhere. */
int port_detect_gpus(char *buf, size_t cap);

/* Remove a directory that contains only regular files (bench scratch dirs).
 * Returns 0 on success. */
int port_remove_flat_dir(const char *path);

/* Monotonic seconds for timing. */
double port_now_s(void);

/* Ask the OS to start reading [addr, addr+len) of a mapped file now
 * (asynchronous, best effort, never fails). Windows: PrefetchVirtualMemory
 * (8+); POSIX: madvise(MADV_WILLNEED). Mapped-file page faults alone give
 * 4-64 KB reads, one per thread at a time - far below what an SSD can do. */
void port_prefetch(const void *addr, size_t len);

/* Number of online CPUs. */
int port_cpu_count(void);

/* ---- cooperative worker pool (replaces the OpenMP dependency) ----
 * Runs `jobs` OS threads (>=1). Each invocation of `fn` receives a stable
 * worker index [0..jobs) plus the caller's shared pointer. Threads that
 * throw nothing and simply return end their shift. */
typedef struct { int index; } port_worker_ctx;
void port_spawn_workers(int jobs,
                        void (*fn)(const port_worker_ctx *, void *shared),
                        void *shared);

#endif
