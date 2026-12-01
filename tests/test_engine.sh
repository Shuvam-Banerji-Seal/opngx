#!/usr/bin/env bash
# test_engine.sh — end-to-end + edge-case tests for the opngx-engine CLI.
# Requires: bash, python3 (numpy+PIL for fixture generation), built binary.
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
ENGINE="${ENGINE:-$HERE/../build/opngx-engine}"
TMP="$(mktemp -d /tmp/opngxtest.XXXXXX)"
trap 'rm -rf "$TMP"' EXIT

PASS=0; FAIL=0
ok()   { PASS=$((PASS+1)); echo "  PASS: $1"; }
bad()  { FAIL=$((FAIL+1)); echo "  FAIL: $1"; }
check(){ if [ $? -eq 0 ]; then ok "$1"; else bad "$1"; fi }

echo "== T-1: synthetic fixture, full pipeline =="
python3 "$HERE/gen_fixture.py" "$TMP/fix" >/dev/null || { echo "fixture gen failed"; exit 1; }
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
                  --footage "$TMP/fix/cam_9.9/cam_9.9.footage" \
                  --out "$TMP/fix/out" --prefix cam_ --timestamps --metadata -v 2>/dev/null
check "extract runs on synthetic bin"
VOUT=$("$ENGINE" verify "$TMP/fix/ref_pngs" "$TMP/fix/out" --prefix cam_ 2>&1)
if [ $? -eq 0 ]; then ok "pixel-exact vs independently computed refs"; else bad "pixel-exact vs independently computed refs"; echo "$VOUT" | sed 's/^/    | /'; fi

echo "== T-2: timestamps CSV correctness =="
python3 - "$TMP/fix/out/cam__timestamps.csv" << 'EOF'
import sys, csv
rows = list(csv.reader(open(sys.argv[1])))
assert rows[0] == ["frame_index","timestamp_raw","timestamp_hex"], rows[0]
assert len(rows) == 201, f"expected 200 rows+header, got {len(rows)}"
for i, r in enumerate(rows[1:]):
    assert int(r[0]) == i and int(r[1]) == 10_000_000 + i*2000, (i, r)
EOF
check "timestamps: index/tick math exact for all 200 frames"

echo "== T-3: metadata.json validity =="
python3 -c "
import json,sys
m=json.load(open('$TMP/fix/out/metadata.json'))
assert m['width']==64 and m['height']==48 and m['frames']==200
assert m['effective_fps_from_timestamps']==500.0, m['effective_fps_from_timestamps']
"
check "metadata.json parses; geometry + derived fps correct"

echo "== T-4: jobs=1 vs jobs=16 determinism =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/fix/out_j1" --prefix cam_ -j 1 --timestamps --metadata 2>/dev/null
if diff -rq <(cd "$TMP/fix/out" && md5sum *.Png | awk '{print $1}') \
            <(cd "$TMP/fix/out_j1" && md5sum *.Png | awk '{print $1}') >/dev/null; then
  # byte-level compare too
  if diff -r "$TMP/fix/out" "$TMP/fix/out_j1" >/dev/null 2>&1; then
    check "jobs=1 output byte-identical to jobs=default"
  else
    bad "jobs=1 byte-identical"
  fi
else
  bad "jobs=1 md5 sets equal"
fi

echo "== T-5: truncated bin clamps frame count =="
head -c $((8 + 64*48)) "$TMP/fix/cam_9.9/cam_9.9.bin" > "$TMP/trunc.bin"   # XML claims 200 frames, file has 1
"$ENGINE" extract --bin "$TMP/trunc.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/trunc_out" --prefix cam_ 2>/dev/null
N=$(ls "$TMP/trunc_out" | wc -l)
[ "$N" -eq 1 ]; check "truncated bin extracts exactly 1 frame (got $N)"

echo "== T-6: missing footage + no geometry => clear error =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --out "$TMP/noft_out" 2>"$TMP/err.txt"
RC=$?
grep -q "footage\|geometry" "$TMP/err.txt" && [ $RC -ne 0 ]
check "errors with guidance when geometry unknown (rc=$RC)"

echo "== T-7: explicit geometry overrides missing footage =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --out "$TMP/geo_out" --prefix cam_ --width 64 --height 48 --mode raw 2>/dev/null
[ $? -eq 0 ] && [ "$(ls "$TMP/geo_out" | wc -l)" -eq 200 ]
check "raw mode + explicit geometry works"

echo "== T-8: level bounds clamp (0 and 99) =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/lv0" --prefix cam_ -l 0 2>/dev/null && \
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/lv99" --prefix cam_ -l 99 2>/dev/null
check "extreme levels accepted (clamped internally)"

echo "== T-9: 16-bit mode produces valid deeper PNGs =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/bit16" --prefix cam_ --bit-depth 16 2>/dev/null
python3 -c "
import struct, zlib
import numpy as np
from PIL import Image

def read_png_raw(path):
    d=open(path,'rb').read()
    assert d[:8]==b'\x89PNG\r\n\x1a\n'
    pos=8; idat=b''; ihdr=None
    while pos<len(d):
        ln=struct.unpack('>I',d[pos:pos+4])[0]; typ=d[pos+4:pos+8]
        if typ==b'IHDR': ihdr=struct.unpack('>IIBBBBB',d[pos+8:pos+21])
        elif typ==b'IDAT': idat+=d[pos+8:pos+8+ln]
        pos+=12+ln
    return ihdr, zlib.decompress(idat)

ihdr, raw = read_png_raw('$TMP/bit16/cam_00000.Png')
w,h,bd,ct = ihdr[0],ihdr[1],ihdr[2],ihdr[3]
assert (bd,ct)==(16,6), (bd,ct)
stride=w*8+1
assert len(raw)==h*stride, (len(raw), h*stride)
# all filter bytes zero (our writer)
assert all(raw[y*stride]==0 for y in range(h))
px=np.frombuffer(bytearray(raw),dtype=np.uint8).reshape(h,stride)[:,1:].reshape(h,w,4,2)
r16=(px[:,:,0,0].astype(np.uint32)<<8)|px[:,:,0,1]
a16=(px[:,:,3,0].astype(np.uint32)<<8)|px[:,:,3,1]
# expected straight from source bytes + verified vendor formula
src=open('$TMP/fix/cam_9.9/cam_9.9.bin','rb').read()
gray=np.frombuffer(src[8:8+w*h],dtype=np.uint8).reshape(h,w)
lut=np.clip(np.floor((np.arange(256)+49)*1.36+0.5),0,255).astype(np.uint32)
exp=lut[gray]*257
assert np.array_equal(r16, exp), 'R16 mismatch'
assert np.array_equal(a16, np.full((h,w),65535,np.uint32)), 'A16 mismatch'
"
check "16-bit PNGs structurally valid; channels exactly 257x the 8-bit values"

echo "== T-10: raw mode is identity (no clipping) =="
python3 -c "
import numpy as np, struct
from PIL import Image
raw=open('$TMP/fix/cam_9.9/cam_9.9.bin','rb').read()
gray=np.frombuffer(raw[8:8+64*48],dtype=np.uint8).reshape(48,64)
img=np.array(Image.open('$TMP/geo_out/cam_00000.Png'))
assert np.array_equal(img[...,0], gray) and np.all(img[...,3]==255)
"
check "raw mode reproduces source bytes exactly"

echo "== T-11: custom mode B/C applied per formula =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/custom" --prefix cam_ -m custom --brightness 10 --contrast 20 2>/dev/null
python3 -c "
import numpy as np
from PIL import Image
lut=np.clip(np.floor((np.arange(256)+10)*1.4+0.5),0,255).astype(np.uint8)
raw=open('$TMP/fix/cam_9.9/cam_9.9.bin','rb').read()
gray=np.frombuffer(raw[8:8+64*48],dtype=np.uint8).reshape(48,64)
img=np.array(Image.open('$TMP/custom/cam_00000.Png'))
assert np.array_equal(img[...,0], lut[gray])
"
check "custom B=10 C=20 matches independent formula"

echo "== T-12: batch mode walks directory =="
mkdir -p "$TMP/batchroot"
"$ENGINE" batch --in-dir "$TMP/fix" --out-root "$TMP/batchroot" --prefix cam_ 2>/dev/null
[ -d "$TMP/batchroot/cam_9_9" ] && [ "$(ls "$TMP/batchroot/cam_9_9" | wc -l)" -eq 200 ]
check "batch creates cam_9_9 (dot->underscore) with 200 files"

echo "== T-13: verify detects corruption =="
cp -r "$TMP/fix/out" "$TMP/corrupt"
python3 -c "
p='$TMP/corrupt/cam_00007.Png'
d=bytearray(open(p,'rb').read()); d[-40]^=0xFF; open(p,'wb').write(bytes(d))
"
"$ENGINE" verify "$TMP/fix/ref_pngs" "$TMP/corrupt" --prefix cam_ >/dev/null 2>&1
[ $? -ne 0 ]; check "verify fails on corrupted pixel data"

echo "== T-14: grayscale fast path =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/grayout" --prefix cam_ --channels gray -j 4 2>/dev/null
python3 -c "
import struct, zlib
import numpy as np
d=open('$TMP/grayout/cam_00009.Png','rb').read()
w,h,bd,ct=struct.unpack('>IIBB', d[16:26])
assert ct==0 and bd==8, (ct,bd)
pos,idat=8,b''
while pos<len(d):
    ln=struct.unpack('>I',d[pos:pos+4])[0]; typ=d[pos+4:pos+8]
    if typ==b'IDAT': idat+=d[pos+8:pos+8+ln]
    pos+=12+ln
raw=zlib.decompress(idat)
stride=w+1
px=np.frombuffer(bytearray(raw),dtype=np.uint8).reshape(h,stride)[:,1:]
lut=np.clip(np.floor((np.arange(256)+49)*1.36+0.5),0,255).astype(np.uint8)
src=open('$TMP/fix/cam_9.9/cam_9.9.bin','rb').read()
off=9*(8+w*h)+8
gray=np.frombuffer(src[off:off+w*h],dtype=np.uint8).reshape(h,w)
assert np.array_equal(px,lut[gray]), 'gray pixel mismatch'
"
check "grayscale PNGs (colortype 0) pixel-exact per formula"

echo "== T-15: RGBA default preserved after gray runs =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/rgbadef" --prefix cam_ -j 4 2>/dev/null
python3 -c "
import struct
d=open('$TMP/rgbadef/cam_00000.Png','rb').read()
w,h,bd,ct=struct.unpack('>IIBB', d[16:26])
assert ct==6, ct
"
check "default channels remain RGBA"

echo "== T-16: zlib backend end-to-end (audit #1/#2 regression) =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/zout" --prefix cam_ -j 4 --backend zlib 2>/dev/null
[ "$(ls "$TMP/zout" | wc -l)" -eq 200 ]
check "explicit --backend zlib extracts all frames on libdeflate builds"
python3 -c "
import struct, zlib
import numpy as np
from PIL import Image
a=np.array(Image.open('$TMP/fix/ref_pngs/cam_00003.Png'))
b=np.array(Image.open('$TMP/zout/cam_00003.Png'))
assert np.array_equal(a,b), 'zlib-backend pixels differ'
d=open('$TMP/zout/cam_00003.Png','rb').read()
pos,idat=8,b''
while pos<len(d):
    ln=struct.unpack('>I',d[pos:pos+4])[0]; typ=d[pos+4:pos+8]
    if typ==b'IDAT': idat+=d[pos+8:pos+8+ln]
    pos+=12+ln
raw=zlib.decompress(idat)
assert len(raw)==48*(64*4+1)
"
check "zlib backend output decodes cleanly (no double wrapper)"

echo "== T-17: --start subrange parity (audit #5) =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/full" --prefix cam_ -j 4 2>/dev/null
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/sub" --prefix cam_ --start 100 --frames 50 2>/dev/null
ok=1
for i in $(seq 100 149); do
  cmp -s "$TMP/full/cam_$(printf %05d $i).Png" "$TMP/sub/cam_$(printf %05d $i).Png" || { ok=0; break; }
done
[ $ok -eq 1 ]
check "--start 100 --frames 50 produces byte-identical slice of full run"


echo "== T-18: output directory containing spaces (Windows-user pattern) =="
SPDIR="$TMP/Download 10-02-2025"
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
                  --footage "$TMP/fix/cam_9.9/cam_9.9.footage" \
                  --out "$SPDIR/SQ_100_s1_png" --prefix SQ_100_ --timestamps -j 4 2>/dev/null
[ "$(ls "$SPDIR/SQ_100_s1_png" | wc -l)" -eq 201 ]
check "spaces in output path: 200 PNGs + timestamps CSV"
"$ENGINE" verifybin --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
    --footage "$TMP/fix/cam_9.9/cam_9.9.footage" \
    "$SPDIR/SQ_100_s1_png" --prefix SQ_100_ --json 2>/dev/null | grep -q '"passed":true'
check "spaces in output path: verifybin PASS"


echo "== T-19: Windows-style backslash + drive-letter output path =="
W32OUT='C:\opngx_t19\SQ 100 out'
rm -rf "$W32OUT"   # a fixed relative path: start clean every run
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
                  --footage "$TMP/fix/cam_9.9/cam_9.9.footage" \
                  --out "$W32OUT" --prefix SQ_100_ -j 4 2>"$TMP/t19err.txt"
RC=$?
if [ "$ENGINE" = "/tmp/opencode/wine-engine.sh" ] || echo "$ENGINE" | grep -q "wine\|\.exe"; then
  [ $RC -eq 0 ] || { cat "$TMP/t19err.txt"; false; }
  N=$(find "$(winepath -u 'C:\opngx_t19\SQ 100 out' 2>/dev/null || echo "$TMP/t19fallback")" -name '*.Png' 2>/dev/null | wc -l)
  [ "${N:-0}" -ge 200 ] || { ls "$TMP/t19fallback" 2>/dev/null; false; }
else
  # POSIX: literal directory name with backslashes must still work
  [ $RC -eq 0 ] && [ "$(ls "$W32OUT" | wc -l)" -eq 200 ]
fi
check "backslash+drive-letter output path (mkdir_p drive skip)"
rm -rf "$W32OUT"


echo "== T-20: non-ASCII (UTF-8) output directory =="
case "$ENGINE" in
  *wine*|*.exe) UDIR="$TMP/brow ünïcode" ;;   # wine argv is ACP-mangled
  *)            UDIR="$TMP/brow ünïcode भीम" ;;  # real Windows: wmain UTF-16 argv
esac
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
                  --footage "$TMP/fix/cam_9.9/cam_9.9.footage" \
                  --out "$UDIR" --prefix cam_ -j 4 2>"$TMP/t20err.txt" || \
                  { cat "$TMP/t20err.txt"; false; }
[ "$(ls "$UDIR" | wc -l)" -eq 200 ]
check "UTF-8 output dir: 200 PNGs (wide-API conversion)"
"$ENGINE" verifybin --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
    --footage "$TMP/fix/cam_9.9/cam_9.9.footage" \
    "$UDIR" --prefix cam_ --json 2>/dev/null | grep -q '"passed":true'
check "UTF-8 output dir: verifybin PASS"


echo "== T-21: batch --layout format (v1.6 tree: <out>/<stem>/<FMT>/) =="
mkdir -p "$TMP/batch16"
"$ENGINE" batch --in-dir "$TMP/fix" --out-root "$TMP/batch16" \
    --layout format --format jpg --prefix cam_ -j 4 2>/dev/null
[ -d "$TMP/batch16/cam_9_9/JPG" ]
[ "$(ls "$TMP/batch16/cam_9_9/JPG" | wc -l)" -eq 200 ]
check "batch layout=format: 200 JPGs under cam_9_9/JPG"
python3 -c "
from PIL import Image
im = Image.open('$TMP/batch16/cam_9_9/JPG/cam_00000.jpg')
assert im.size == (64, 48)
"
check "batch layout=format: JPG decodes at fixture geometry"
mkdir -p "$TMP/batch16flat"
"$ENGINE" batch --in-dir "$TMP/fix" --out-root "$TMP/batch16flat" --prefix cam_ -j 4 2>/dev/null
[ "$(ls "$TMP/batch16flat/cam_9_9" | wc -l)" -eq 200 ]
check "batch layout=flat (default): back-compat 200 PNGs"


echo "== T-22: batch honours EVERY quality flag (cycle-22 FIX-2) =="
# The engine's batch subcommand used to hardcode gamma=1.0 and reject
# --brightness/--contrast/--gamma/--channels/--bit-depth entirely, so a
# batch run could never apply the settings the studio shows.
mkdir -p "$TMP/b22root"
"$ENGINE" batch --in-dir "$TMP/fix" --out-root "$TMP/b22root" --prefix cam_ \
    --mode custom --brightness 20 --contrast 30 --gamma 2.0 --channels gray -j 4 2>"$TMP/t22err.txt"
RC=$?
[ $RC -eq 0 ] || { cat "$TMP/t22err.txt"; false; }
check "batch accepts --brightness/--contrast/--gamma/--channels"
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
    --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/b22ref" --prefix cam_ \
    --mode custom --brightness 20 --contrast 30 --gamma 2.0 --channels gray -j 4 2>/dev/null
BATCHOUT="$TMP/b22root/cam_9_9"
[ -d "$BATCHOUT" ] || BATCHOUT="$TMP/b22root/cam_9_9/PNG"
# the hidden run record names the source path, whose separators differ
# between batch and extract when the engine is given Windows paths
if diff -r -x .opngx-run "$TMP/b22ref" "$BATCHOUT" >/dev/null 2>&1; then
  check "batch pixels == single-extract pixels for the same B/C/G"
else
  bad "batch pixels == single-extract pixels for the same B/C/G"
fi
"$ENGINE" batch --in-dir "$TMP/fix" --out-root "$TMP/b22d16" --prefix cam_ \
    --bit-depth 16 --channels gray -j 4 2>/dev/null
D16="$TMP/b22d16/cam_9_9"
[ -d "$D16" ] || D16="$TMP/b22d16/cam_9_9/PNG"
python3 -c "
from PIL import Image
im = Image.open('$D16/cam_00000.Png')
assert im.mode in ('I;16','I;16B','I;16L','I'), im.mode
"
check "batch --bit-depth 16 writes 16-bit PNGs"


echo "== T-23: ROI crop is pixel-exact and verifybin agrees (cycle-22 FEAT-1) =="
# Crop must be a pure source-window selection: output pixel (x,y) == LUT(src[crop_x+x, crop_y+y])
# and the whole verifier pipeline must re-derive with the SAME crop or it false-fails.
CX=8; CY=4; CW=20; CH=12
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
    --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/crop" --prefix cam_ \
    --crop $CX,$CY,$CW,$CH -j 4 2>"$TMP/t23err.txt"
RC=$?
[ $RC -eq 0 ] || { cat "$TMP/t23err.txt"; false; }
check "extract --crop x,y,w,h runs"
python3 - "$TMP/crop/cam_00000.Png" "$TMP/fix/cam_9.9/cam_9.9.bin" $CX $CY $CW $CH << 'EOF'
import sys
import numpy as np
from PIL import Image
out_p, bin_p, cx, cy, cw, ch = sys.argv[1], sys.argv[2], *map(int, sys.argv[3:7])
im = Image.open(out_p)
assert im.size == (cw, ch), f"cropped size {im.size} != {(cw, ch)}"
got = np.asarray(im.convert("L"))
full = np.frombuffer(open(bin_p, "rb").read()[8:8 + 64 * 48], dtype=np.uint8).reshape(48, 64)
# gamma=1, B=49 C=18 -> independent LUT, same verified formula
mul = 1 + 18 / 50
lut = np.clip(np.floor((np.arange(256, dtype=np.float64) + 49) * mul + 0.5), 0, 255).astype(np.uint8)
want = lut[full[cy:cy + ch, cx:cx + cw]]
assert np.array_equal(got, want), f"crop mismatch: {np.abs(got.astype(int)-want.astype(int)).max()}"
EOF
check "crop pixels == independent source window + LUT"
"$ENGINE" verifybin --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
    --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --crop $CX,$CY,$CW,$CH \
    "$TMP/crop" --prefix cam_ --json 2>/dev/null | grep -q '"passed":true'
check "verifybin with matching --crop PASS"
"$ENGINE" verifybin --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
    --footage "$TMP/fix/cam_9.9/cam_9.9.footage" \
    "$TMP/crop" --prefix cam_ --json 2>/dev/null | grep -q '"passed":false'
check "verifybin WITHOUT --crop correctly fails (crop is not invisible)"
# identity: crop 0,0,W,H must equal a normal full-frame extract. Compare the
# PNG payloads only — the reference dir carries timestamp/metadata sidecars
# that the crop run does not request.
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
    --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/cropfull" --prefix cam_ \
    --crop 0,0,64,48 -j 4 2>/dev/null
python3 - "$TMP/fix/out" "$TMP/cropfull" << 'EOF'
import hashlib, os, sys
a, b = sys.argv[1], sys.argv[2]
fa = sorted(f for f in os.listdir(a) if f.endswith(".Png"))
fb = sorted(f for f in os.listdir(b) if f.endswith(".Png"))
assert fa == fb, f"file sets differ: {len(fa)} vs {len(fb)}"
for f in fa:
    da = hashlib.sha256(open(os.path.join(a, f), "rb").read()).hexdigest()
    db = hashlib.sha256(open(os.path.join(b, f), "rb").read()).hexdigest()
    assert da == db, f"{f} differs: {da[:12]} vs {db[:12]}"
EOF
check "crop 0,0,W,H is byte-identical to no-crop extract"


echo "== T-24: crop validation rejects impossible rects =="
# Each case must fail with a CROP-specific diagnostic. A bare
# "unknown option: --crop" also exits non-zero, so checking rc alone
# would let this gate pass against a binary that has no crop at all.
# cycle 23: the v1.7.0 version of this block called `check` right after
# `... || CROPBAD=1`, so `check` saw the exit status of the ASSIGNMENT
# (always 0) and all three gates passed unconditionally. It also
# "rejected" 0,0,0,0, which is the documented spelling of "full frame".
crop_rejected() {  # $1 = crop spec, $2 = label
    "$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
        --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/cropbad" \
        --prefix cam_ --crop "$1" 2>"$TMP/t24.txt"
    local rc=$?
    [ $rc -ne 0 ] && grep -qi "crop" "$TMP/t24.txt" && ! grep -qi "unknown option" "$TMP/t24.txt"
    check "$2"
}
crop_rejected 0,0,999,999 "crop larger than frame is rejected with a crop-specific error"
crop_rejected 60,0,10,10  "crop overflowing the right edge is rejected"
crop_rejected 0,40,10,10  "crop overflowing the bottom edge is rejected"
crop_rejected 64,0,0,0    "crop origin outside the frame is rejected"
crop_rejected 1,2,3       "malformed crop spec is rejected"

echo "== T-25: crop W/H = 0 means 'to the frame edge'; tiny crops in every format (cycle 23) =="
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
    --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/cropedge" --prefix cam_ \
    --crop 10,5,0,0 --frames 2 2>/dev/null
check "--crop 10,5,0,0 is accepted (v1.7.0 rejected it)"
python3 - "$TMP/cropedge/cam_00000.Png" << 'EOF'
import sys
from PIL import Image
assert Image.open(sys.argv[1]).size == (54, 43), Image.open(sys.argv[1]).size
EOF
check "--crop 10,5,0,0 encodes the 54x43 window up to the edges"
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
    --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/cropfull0" --prefix cam_ \
    --crop 0,0,0,0 --frames 2 2>/dev/null
cmp -s "$TMP/cropfull0/cam_00001.Png" "$TMP/cropfull/cam_00001.Png"
check "--crop 0,0,0,0 == full frame"
for F in bmp tif jpg; do
    "$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" \
        --footage "$TMP/fix/cam_9.9/cam_9.9.footage" --out "$TMP/tiny_$F" --prefix cam_ \
        --crop 33,7,17,9 --format $F --frames 3 2>/dev/null
    [ "$(ls "$TMP/tiny_$F" | wc -l)" -ge 3 ]
    check "17x9 crop encodes as $F (v1.7.0: encoder buffer overflow, 0 frames)"
done

echo "== T-26: info sizes recordings past 2/4 GiB exactly (cycle 30) =="
# v2.2.0 read the size with ftell() into a `long`, which is 32-bit on
# Windows: every real recording (> 2 GiB) printed a negative bin_size and
# capacity there. A sparse 5 GiB file costs no disk space on Linux and under
# Wine; on real Windows NTFS it is not sparse and needs ~5 GiB free (cycle 31).
BIG="$TMP/big.bin"
python3 -c "open(r'$BIG', 'wb').truncate(5 * 1024**3)"
INFO=$("$ENGINE" info --bin "$BIG" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" 2>&1)
EXP_CAP=$(( 5 * 1024 * 1024 * 1024 / (8 + 64 * 48) ))
echo "$INFO" | grep -q "bin_size:     5368709120 bytes" && echo "$INFO" | grep -q "capacity $EXP_CAP frames"
check "info: 5 GiB recording -> bin_size 5368709120, capacity $EXP_CAP frames"
rm -f "$BIG"
# an empty (truncated) recording is exactly when `info` is used to diagnose:
# v2.2.0 printed 0 here; the first cycle-30 fix (size via a mapping, which
# fails on 0 bytes) printed nothing
: > "$TMP/empty.bin"
INFO=$("$ENGINE" info --bin "$TMP/empty.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" 2>&1)
echo "$INFO" | grep -q "bin_size:     0 bytes" && echo "$INFO" | grep -q "capacity 0 frames"
check "info: 0-byte recording -> bin_size 0, capacity 0"
INFO=$("$ENGINE" info --bin "$TMP/does-not-exist.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" 2>&1)
echo "$INFO" | grep -q "bin_size:     unreadable"
check "info: missing recording says so instead of printing nothing"
mkdir -p "$TMP/adir.bin"
INFO=$("$ENGINE" info --bin "$TMP/adir.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" 2>&1)
echo "$INFO" | grep -q "bin_size:     unreadable"
check "info: a directory is not sized as a recording"
case "$ENGINE" in
  *wine*|*.exe) ;;  # a Windows symlink needs privileges; Wine follows host links anyway
  *)
    ln -s "$TMP/big.bin.target" "$TMP/link.bin" 2>/dev/null
    python3 -c "open(r'$TMP/big.bin.target', 'wb').truncate(3 * 1024**3)"
    INFO=$("$ENGINE" info --bin "$TMP/link.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" 2>&1)
    echo "$INFO" | grep -q "bin_size:     3221225472 bytes"
    check "info: a symlinked recording is sized by its target (as extraction reads it)"
    rm -f "$TMP/link.bin" "$TMP/big.bin.target"
    ;;
esac

echo "== T-27: metadata.json is valid JSON for any path (cycle 30) =="
# v2.2.0 wrote source_bin unescaped: every Windows path (C:\Users\...) made
# the file invalid JSON, and the studio's Verify then silently fell back to
# the CURRENT crop instead of the run's. POSIX names may hold \ and ", which
# reproduces the same failure here.
case "$ENGINE" in
  *wine*|*.exe) JDIR="$TMP/json dir" ;;
  *)            JDIR="$TMP/json \\ \"q\" dir" ;;  # POSIX: \ and " are legal in names
esac
mkdir -p "$JDIR"
cp "$TMP/fix/cam_9.9/cam_9.9.bin" "$TMP/fix/cam_9.9/cam_9.9.footage" "$JDIR/" 2>/dev/null
JBIN="$JDIR/cam_9.9.bin"
case "$ENGINE" in
  # cycle 31 review: make sure a BACKSLASH path really reaches the engine
  # (a wrapper may pass /tmp/... through unchanged)
  *wine*|*.exe) command -v winepath >/dev/null && JBIN="$(winepath -w "$JDIR/cam_9.9.bin" 2>/dev/null)" ;;
esac
"$ENGINE" extract --bin "$JBIN" --footage "$JDIR/cam_9.9.footage" \
    --out "$TMP/t27" --prefix cam_ --frames 2 --metadata 2>/dev/null
python3 - "$TMP/t27/metadata.json" "$JBIN" << 'EOF'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))
assert m["source_bin"] == sys.argv[2], (m["source_bin"], sys.argv[2])   # exact round trip
assert "\\" in m["source_bin"], m["source_bin"]                            # a backslash was escaped
EOF
check "metadata.json parses and source_bin round-trips exactly a path holding \\ (and \" on POSIX)"

echo "== T-32: a refused run prints the engine's reason and exits 1 (cycle 32) =="
# cmd_extract printed opngx_job_errstr(job) AFTER opngx_job_free(job): a
# heap-use-after-free on every failed run (AddressSanitizer: main.c:247).
# Normal builds usually still printed the text, so this gate bites under ASan.
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" \
    --out "$TMP/t32" --prefix cam_ --frames 2 -m raw >/dev/null 2>&1
"$ENGINE" extract --bin "$TMP/fix/cam_9.9/cam_9.9.bin" --footage "$TMP/fix/cam_9.9/cam_9.9.footage" \
    --out "$TMP/t32" --prefix cam_ --frames 2 >/dev/null 2>"$TMP/t32err.txt"
RC=$?
[ $RC -eq 1 ] && grep -q "would mix two sequences" "$TMP/t32err.txt" && ! grep -q "AddressSanitizer" "$TMP/t32err.txt"
check "same folder, other curve: refused with the engine's reason, exit 1 (no use-after-free)"

echo "== T-30: name width at the exact 100,000 / 100,001-frame boundary (cycle 31) =="
# frame i stores i (little-endian) in its 2x2 pixels, so a name pointing at
# the wrong frame is caught, not only a wrong width
mk_rec() {  # mk_rec DIR NFRAMES W H [SPARSE_PATTERN_FRAMES...]
python3 - "$@" << 'EOF'
import os, re, sys
import numpy as np
d, n, w, h = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
special = [int(x) for x in sys.argv[5:]]
os.makedirs(d, exist_ok=True)
stride = 8 + w * h
binp = os.path.join(d, "rec.bin")
if not special:                                  # dense: every frame carries its index
    rec = np.zeros(n, dtype=[("ts", "<u8"), ("px", "u1", (w * h,))])
    rec["ts"] = 1000 + 2000 * np.arange(n, dtype=np.uint64)
    idx = np.arange(n, dtype="<u4").view(np.uint8).reshape(n, 4)
    rec["px"][:, :4] = idx
    rec.tofile(binp)
else:                                            # sparse: only the listed frames are written
    with open(binp, "wb") as f:
        f.truncate(n * stride)
        for k in special:
            f.seek(k * stride)
            f.write((1000 + 2000 * k).to_bytes(8, "little"))
            f.write(((np.arange(w * h) * 7 + k) % 251).astype(np.uint8).tobytes())
src = open(os.environ["FOOT"], encoding="utf-8-sig").read()
for k, v in (("ResolutionX", w), ("ResolutionY", h), ("NumberOfImages", n)):
    src = re.sub(r"<%s>[^<]*<" % k, "<%s>%d<" % (k, v), src)
open(os.path.join(d, "rec.footage"), "w", encoding="utf-8").write(src)
EOF
}
export FOOT="$TMP/fix/cam_9.9/cam_9.9.footage"
for NF in 100000 100001; do
    mk_rec "$TMP/b$NF" $NF 2 2
    "$ENGINE" extract --bin "$TMP/b$NF/rec.bin" --footage "$TMP/b$NF/rec.footage" --out "$TMP/b$NF/out" \
        -m raw --channels gray --start $((NF - 2)) --frames 2 2>/dev/null
    python3 - "$TMP/b$NF/out" $NF << 'EOF'
import os, sys
import numpy as np
from PIL import Image
d, n = sys.argv[1], int(sys.argv[2])
width = 5 if n <= 100000 else 6
want = [f"brow_{i:0{width}d}.Png" for i in (n - 2, n - 1)]
got = sorted(x for x in os.listdir(d) if x.endswith(".Png"))
assert got == want, (got, want)
for i, name in zip((n - 2, n - 1), want):
    px = np.asarray(Image.open(os.path.join(d, name))).ravel()[:4]
    assert int.from_bytes(px.tobytes(), "little") == i, (name, list(px))
EOF
    check "$NF frames: last two named with the right width and holding frames $((NF - 2)), $((NF - 1))"
done

echo "== T-31: frames past 4 GiB come from the right offset (sparse file, cycle 31) =="
# every real recording before Set B was < 4 GiB, so a 32-bit offset bug could
# never have shown; this pins it for good (sparse on Linux/Wine; on real
# Windows NTFS this needs ~4.3 GiB free)
K=$(( (1 << 32) / (8 + 64 * 48) + 5 ))
NB=$(( K + 10 ))
mk_rec "$TMP/big4" $NB 64 48 $K $((K + 1)) $((NB - 1))
"$ENGINE" extract --bin "$TMP/big4/rec.bin" --footage "$TMP/big4/rec.footage" --out "$TMP/big4/a" \
    -m raw --channels gray --start $K --frames 2 2>/dev/null &&
"$ENGINE" extract --bin "$TMP/big4/rec.bin" --footage "$TMP/big4/rec.footage" --out "$TMP/big4/b" \
    -m raw --channels gray --start $((NB - 1)) --frames 1 2>/dev/null
python3 - "$TMP/big4" $K $NB << 'EOF'
import os, sys
import numpy as np
from PIL import Image
d, k, n = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
width = max(5, len(str(n - 1)))
for sub, idxs in (("a", (k, k + 1)), ("b", (n - 1,))):
    for i in idxs:
        p = os.path.join(d, sub, f"brow_{i:0{width}d}.Png")
        want = ((np.arange(64 * 48) * 7 + i) % 251).astype(np.uint8).reshape(48, 64)
        assert np.array_equal(np.asarray(Image.open(p)), want), p
EOF
check "frames $K, $((K + 1)) (past 4 GiB) and the last of $NB frames are exact and correctly named"
rm -f "$TMP/big4/rec.bin"

case "$ENGINE" in
  *wine*|*.exe) ;;  # Windows hands the engine UTF-8 converted from UTF-16: always valid
  *)
    echo "== T-29: metadata.json stays valid UTF-8 JSON for a non-UTF-8 POSIX path (cycle 31) =="
    BDIR="$TMP/bad$(printf '\377')name"
    mkdir -p "$BDIR"
    cp "$TMP/fix/cam_9.9/cam_9.9.bin" "$TMP/fix/cam_9.9/cam_9.9.footage" "$BDIR/" 2>/dev/null
    "$ENGINE" extract --bin "$BDIR/cam_9.9.bin" --footage "$BDIR/cam_9.9.footage" \
        --out "$TMP/t29" --prefix cam_ --frames 2 --metadata 2>/dev/null
    python3 - "$TMP/t29/metadata.json" << 'EOF'
import json, sys
m = json.load(open(sys.argv[1], encoding="utf-8"))   # strict UTF-8, strict JSON
assert "bad�name" in m["source_bin"], m["source_bin"]
EOF
    check "invalid UTF-8 byte in the path becomes U+FFFD; metadata.json still parses"
    ;;
esac
echo
echo "RESULTS: $PASS passed, $FAIL failed"
[ $FAIL -eq 0 ]

