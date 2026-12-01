#!/bin/sh
# Build the ACK bundle for the optional "toolchain": "ack" route
# (ack_build.py): an ACK staging tree with only the 8051/STC platforms,
# from a pinned CrispStrobe/ack commit, in vendor/ack/ with a manifest.
#
#   scripts/build-ack-bundle.sh [REVISION]
#
# Needs a C compiler, lua, python3, ninja and make. The bundle is not
# committed (.gitignore), like vendor/cowgol; deploying it is a separate,
# deliberate step.
set -eu
REV=${1:-main}
OUT=$(cd "$(dirname "$0")/.." && pwd)/vendor/ack
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

git clone --quiet https://github.com/CrispStrobe/ack "$WORK/ack"
cd "$WORK/ack"
git checkout --quiet "$REV"
SHA=$(git rev-parse HEAD)
mkdir -p .obj/full
sed 's/^PLATS = all$/PLATS = stc12 stc15 stc89 stc15w mcs51/' Makefile > .obj/full/Makefile
make -f .obj/full/Makefile OBJ=.obj/full PREFIX="$WORK/staging" LUA=lua PYTHON=python3 \
    "NINJA=ninja -j4" +all >/dev/null

rm -rf "$OUT"
mkdir -p "$OUT"
cp -a "$WORK/staging/bin" "$WORK/staging/lib" "$WORK/staging/share" "$OUT/"
rm -rf "$OUT/share/ack/examples"
# The debug-data tool of the same commit (listing + address map from a
# -Gline -NL image; ack_build.py runs it for `disassemble` and `symbols`).
# It needs only python3 and the bundle's bin/anm and bin/aslod.
mkdir -p "$OUT/scripts"
cp scripts/i51-debuginfo.py "$OUT/scripts/"
cat > "$OUT/manifest.json" <<JSON
{"source_repository": "https://github.com/CrispStrobe/ack",
 "revision": "$SHA",
 "platforms": ["stc12", "stc15", "stc89", "stc15w", "mcs51"],
 "tools": ["scripts/i51-debuginfo.py"]}
JSON
echo "vendor/ack: ACK $SHA, $(du -sh "$OUT" | cut -f1)"
