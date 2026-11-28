#!/bin/sh
# translate one C++ file/dir, print stubs, build with mojo and run; compare with clang++
# usage: scripts/try.sh tests/cases/t02_operators.cpp [outdir]
set -e
SRC=$1
OUT=${2:-${TMPDIR:-/tmp}/cpp2mojo-try}
MOJO=${MOJO:-$HOME/.venvs/mojo/bin/mojo}
rm -rf "$OUT"; mkdir -p "$OUT"
CPP2MOJO_DEBUG=1 python3 -m cpp2mojo "$SRC" -o "$OUT"
"$MOJO" build -I "$OUT" -o "$OUT/m.out" "$OUT/main.mojo" 2>&1 | grep -v Crashpad | grep -E "error|warning: .*never" -A3 | head -${LINES_SHOWN:-40} || true
if [ -d "$SRC" ]; then SRCS=$(ls "$SRC"/*.cpp); else SRCS=$SRC; fi
clang++ -std=c++17 -O1 -w -o "$OUT/c.out" $SRCS
"$OUT/c.out" > "$OUT/c.txt"; echo "c++ rc=$?"
[ -x "$OUT/m.out" ] && { "$OUT/m.out" > "$OUT/m.txt" 2>"$OUT/m.err"; echo "mojo rc=$?"; diff "$OUT/c.txt" "$OUT/m.txt" | head -30; head -3 "$OUT/m.err"; }
