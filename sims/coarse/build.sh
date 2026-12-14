#!/usr/bin/env sh
# Builds MlpsQueueingRs for Linux. The starting point is the source of the
# Eclipse prototype (wrappers/de.fzi.mlps.wrapper.queueingrs.fmu/src); since
# E26 with observables (vr 11-29), the simulation itself is unchanged.
# __declspec(dllexport) is neutralized by a macro. The source is pinned by
# SHA-256 (SOURCE.sha256).
# -ffp-contract=off: no FMA contraction, same rounding as the Windows build
# (zig cc -O2, x86_64 without FMA).
set -eu
cd "$(dirname "$0")"
CC="${CC:-cc}"
mkdir -p build
sha256sum -c SOURCE.sha256
"$CC" -shared -fPIC -O2 -ffp-contract=off '-D__declspec(x)=' \
  -o build/MlpsQueueingRs.so src/MlpsQueueingRs.c -lm
echo "OK: build/MlpsQueueingRs.so"
