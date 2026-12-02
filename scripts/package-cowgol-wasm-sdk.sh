#!/bin/bash
set -euo pipefail

# Run on Linux x86-64 with Python 3, GNU binutils, static host GCC libraries,
# a trusted Emscripten 3.1.25 install, and a prewarmed service sysroot.
# Usage: package-cowgol-wasm-sdk.sh SCRATCH [EMSDK [COWGOL [CACHE [NOTICES]]]]
# NOTICES contains the license files from LLVM effd75bda4b1a9b26e554c1cda3e3b4c72fa0aa8
# and Binaryen 52079ae8e, named LLVM and BINARYEN. The producer uses no network.
stage=${1:?scratch directory required}
sdk=${2:-/opt/emsdk-3125}
source=${3:-/opt/brickwright-cowgol-wasm/cowgol}
cache=${4:-/var/cache/brickwright-cowgol-wasm/emscripten}
notices=${5:-$stage/notices}
pin=cd3a20cebc4872c85c71d78d320f0c012e2d08e0
node_version=14.18.2_64bit
root=$stage/bundle
emscripten=$sdk/upstream/emscripten
if [[ -e "$root" ]]; then
    echo "Bundle directory already exists: $root" >&2
    exit 1
fi
printf '%s\n' \
    '8d85c1057d742e597985c7d4e6320b015a9139385cff4cbae06ffc0ebe89afee  LLVM' \
    'b40930bbcf80744c86c46a12bc9da056641d722716c378f5659b9e555ef833e1  BINARYEN' \
    | (cd "$notices"; sha256sum --check --status)
test "$(git -C "$source" rev-parse HEAD)" = "$pin"
test "$(cat "$emscripten/emscripten-version.txt")" = '"3.1.25"'
mkdir -p "$root"/{cowgol,bootstrap,sdk/bin,sdk/lib/clang,sdk/emscripten,sdk/cache/sysroot,licenses} "$stage/bootstrap-bin"
git -C "$source" archive "$pin" -- COPYING README.md scripts bootstrap rt src | tar -xf - -C "$root/cowgol"
printf '%s\n' "$pin" > "$root/source-commit"

# compile.py stamps the compiler argument vector. Keep its default "cc"
# identical at runtime, while this dedicated build wrapper links statically.
cat > "$stage/bootstrap-bin/cc" <<'BOOT'
#!/bin/sh
exec /usr/bin/cc -static "$@"
BOOT
chmod 0755 "$stage/bootstrap-bin/cc"
env PATH="$stage/bootstrap-bin:/usr/bin:/bin" PYTHONDONTWRITEBYTECODE=1 \
    python3 "$root/cowgol/scripts/compile.py" --bootstrap-cc cc --bootstrap-only --build-dir "$root/bootstrap"
for tool in cowfe cowbe cowlink; do
    ! readelf -l "$root/bootstrap/bootstrap/$tool" | grep -q INTERP
    strip --strip-unneeded "$root/bootstrap/bootstrap/$tool"
done

# These are the binaries used by emcc 3.1.25's standalone -O2 pipeline for
# both Cowgol profiles with the frozen cache. Retain each public tool name.
for tool in clang wasm-ld llvm-nm wasm-opt wasm-emscripten-finalize; do
    install -m 0755 "$sdk/upstream/bin/$tool" "$root/sdk/bin/$tool"
done
cp -aL "$sdk/upstream/lib/clang/16.0.0" "$root/sdk/lib/clang/"
install -m 0755 "$sdk/node/$node_version/bin/node" "$root/sdk/node"
for name in emcc emcc.py emscripten-version.txt package.json src tools third_party; do
    cp -aL "$emscripten/$name" "$root/sdk/emscripten/"
done
cp -aL "$emscripten"/*.py "$root/sdk/emscripten/"
find "$root/sdk/emscripten" -depth -type d -name __pycache__ -exec rm -r '{}' +
# Compiler-rt source filenames are enumerated by upstream's system-lib planner;
# precompiled bitcode comes from the authenticated SDK cache below.
mkdir -p "$root/sdk/emscripten/system/lib/compiler-rt/lib"
cp -aL "$emscripten/system/lib/compiler-rt/lib/builtins" "$root/sdk/emscripten/system/lib/compiler-rt/lib/"

cp -aL "$cache/sysroot/include" "$root/sdk/cache/sysroot/"
lib_dst="$root/sdk/cache/sysroot/lib/wasm32-emscripten"
mkdir -p "$lib_dst"
for name in crt1.o libGL.a libal.a libc++-noexcept.a libc++abi-noexcept.a libc.a \
            libcompiler_rt.a libdlmalloc.a libhtml5.a libsockets.a libstandalonewasm.a libstubs.a struct_info.json; do
    cp -aL "$cache/sysroot/lib/wasm32-emscripten/$name" "$lib_dst/"
done
cp -aL "$cache/sysroot_install.stamp" "$root/sdk/cache/"

install -m 0644 "$emscripten/LICENSE" "$root/licenses/EMSCRIPTEN"
install -m 0644 "$sdk/LICENSE" "$root/licenses/EMSDK"
install -m 0644 "$sdk/node/$node_version/LICENSE" "$root/licenses/NODE"
for relative in system/lib/libc/musl/COPYRIGHT system/lib/libcxx/LICENSE.TXT system/lib/libcxxabi/LICENSE.TXT system/lib/compiler-rt/LICENSE.TXT; do
    if [ -f "$emscripten/$relative" ]; then
        install -m 0644 "$emscripten/$relative" "$root/licenses/$(basename "$(dirname "$relative")")"
    fi
done
install -m 0644 /usr/share/doc/libc6/copyright "$root/licenses/GLIBC"
install -m 0644 /usr/share/doc/gcc-13-base/copyright "$root/licenses/GCC"
install -m 0644 "$notices/LLVM" "$root/licenses/LLVM"
install -m 0644 "$notices/BINARYEN" "$root/licenses/BINARYEN"

cat > "$root/sdk/.emscripten" <<'CONFIG'
import os
root = os.path.dirname(os.environ['EM_CONFIG'])
NODE_JS = [root + '/node']
LLVM_ROOT = root + '/bin'
BINARYEN_ROOT = root
EMSCRIPTEN_ROOT = root + '/emscripten'
COMPILER_ENGINE = NODE_JS
JS_ENGINES = [NODE_JS]
FROZEN_CACHE = True
CONFIG
cat > "$root/emcc" <<'WRAPPER'
#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
export EM_CONFIG="$root/sdk/.emscripten"
export EM_CACHE="$root/sdk/cache"
export PYTHONDONTWRITEBYTECODE=1
unset _PYTHON_SYSCONFIGDATA_NAME
exec python3 -EB "$root/sdk/emscripten/emcc.py" "$@"
WRAPPER
chmod 0755 "$root/emcc"
if find "$root" ! -type f ! -type d -print -quit | grep -q .; then
    echo 'Unexpected non-regular file in archive root' >&2
    exit 1
fi
{
    printf 'cowgol %s\n' "$pin"
    "$root/emcc" --version | sed -n '1p'
    "$root/sdk/bin/clang" --version | sed -n '1p'
    "$root/sdk/bin/wasm-opt" --version
    printf 'sdk node '; "$root/sdk/node" --version
    printf 'bootstrap host cc '; /usr/bin/cc -dumpfullversion
} > "$root/toolchain-versions"
(cd "$root"; find . -type f ! -name SHA256SUMS -print0 | LC_ALL=C sort -z | xargs -0 sha256sum > SHA256SUMS)
archive="$stage/cowgol-wasm-sdk-linux-x86_64.tar.xz"
tar --sort=name --format=gnu --owner=0 --group=0 --numeric-owner --mtime='@0' \
    -C "$root" -cf - SHA256SUMS bootstrap cowgol emcc licenses sdk source-commit toolchain-versions \
    | xz -T2 -6 > "$archive"
sha256sum "$archive"
stat -c 'Archive bytes: %s' "$archive"
printf 'Uncompressed bundle files: '
find "$root" -type f -printf '%s\n' | awk '{n+=$1} END{print n}'
