#!/bin/sh
# Acceptance S3 (E12): standalone Slingshot with a fixed seed is reproducible.
#
#   run A (seed 0) = run B (seed 0) byte for byte, and both = reference (expected.sha256)
#   run C (seed 10) differs
#
# Model: models/Minimum_Project (case study), 20000 s simulated time; its upstream files are fetched
# by tools/fetch_models.py. Requires slingshot/build.sh. Usage: slingshot/test/determinism.sh [work dir]
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)
OUT=${MLPS_SLINGSHOT_OUT:-$ROOT/slingshot/build}
WORK=${1:-$OUT/test-determinism}
CP=$(tr '\n' ':' < "$OUT/classpath.txt")
M=$ROOT/models/Minimum_Project
python3 "$ROOT/tools/fetch_models.py" --models "$ROOT/models"

run() { # $1 name, $2 seed
  rm -rf "${WORK:?}/$1"
  java -Dlog4j.configuration="file:$HERE/log4j.properties" -cp "$CP" \
    org.palladiosimulator.analyzer.slingshot.standalone.SlingshotStandalone \
    --model "$M/default.allocation" --model "$M/fallstudie.usagemodel" --model "$M/mlps.monitorrepository" \
    --simTime 20000 --seed "$2" --out "$WORK/$1" 2>&1 | grep -v '^Picked up JAVA_TOOL_OPTIONS' | grep 'Simulation' || true
  ls "$WORK/$1"/*.csv >/dev/null 2>&1 || { echo "ERROR: run $1 has no results" >&2; exit 1; }
}
sums() { (cd "$WORK/$1" && sha256sum *.csv); }

mkdir -p "$WORK"
run a 0
run b 0
run c 10
fail=0
if [ "$(sums a)" = "$(sums b)" ]; then echo "OK   A = B (seed 0, $(ls "$WORK/a" | wc -l) CSV files byte-identical)"
else echo "FAIL A != B with the same seed"; fail=1; fi
if (cd "$WORK/a" && sha256sum -c --quiet "$HERE/expected.sha256"); then echo "OK   A = reference (expected.sha256)"
else echo "FAIL A differs from the reference"; fail=1; fi
if [ "$(sums a)" != "$(sums c)" ]; then echo "OK   C != A (seed 10)"
else echo "FAIL C = A despite a different seed"; fail=1; fi
exit $fail
