#!/usr/bin/env sh
# SimCrate: build the images locally, start the services, check them and run the example client.
#
#   sh setup.sh                  hub + coarse, detailed, renode, dramsys, renode_dramsys (30-60 min first time)
#   sh setup.sh --quick          hub + coarse only (a few minutes)
#   sh setup.sh --with-gem5      also gem5 (its base image builds from source in 2-4 h)
#   sh setup.sh example [LEVEL] [client options]   example client against one service (default coarse)
#   sh setup.sh bench [--quick] [LEVEL ...]        benchmark client, results in results/bench-<time>/
#   sh setup.sh fingerprints                       example client (seed 1, 300 jobs) against every service;
#                                                  compare results/fingerprints.txt with the README
#   sh setup.sh status | logs [SERVICE] | down
#
# Needs Docker with Compose v2 or Podman with "podman compose", network access for the base images
# and simulator sources, and about 15 GB of disk (40 GB with gem5). Nothing else on the host:
# the clients run in a container. Report: setup-report.txt, full log: setup.log.
# Settings: environment or .env next to compose.yml (see compose.yml); SIMCRATE_ENGINE=docker|podman.
set -u
cd "$(dirname "$0")" || exit 2
PODMAN_COMPOSE_WARNING_LOGS=false; export PODMAN_COMPOSE_WARNING_LOGS

LOG=setup.log
REPORT=setup-report.txt
HUB=http://127.0.0.1:8090

# --- helpers ------------------------------------------------------------------------------
die() { echo "ERROR: $*" >&2; exit 2; }

find_engine() {
  case "${SIMCRATE_ENGINE:-}" in
    docker|podman) ENGINE=$SIMCRATE_ENGINE
      "$ENGINE" compose version >/dev/null 2>&1 || die "'$ENGINE compose' does not work" ;;
    '')
      if command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
        ENGINE=docker
      elif command -v podman >/dev/null 2>&1 && podman compose version >/dev/null 2>&1; then
        ENGINE=podman
      else
        die "Neither a running Docker with 'docker compose' (v2) nor Podman with 'podman compose' was found.
       Install Docker Engine or Docker Desktop (https://docs.docker.com/get-docker/) or Podman
       (https://podman.io/docs/installation) and start it, then run this script again."
      fi ;;
    *) die "SIMCRATE_ENGINE must be docker or podman" ;;
  esac
}

compose() { "$ENGINE" compose -f compose.yml "$@"; }

# user for the client container: it writes into ./results on the host
client_user() {
  if [ "$ENGINE" = podman ]; then echo 0:0; else echo "$(id -u):$(id -g)"; fi
}

sha256() { # $1 file -> hex digest (empty without a tool)
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -c1-64
  elif command -v shasum >/dev/null 2>&1; then shasum -a 256 "$1" | cut -c1-64
  fi
}

# checksum of a base folder (16 hex digits): every file, sorted by path
base_hash() {
  ( cd "$1" && find . -type f ! -path '*/__pycache__/*' | LC_ALL=C sort | while read -r f; do
      printf '%s  %s\n' "$(sha256 "$f")" "$f"; done ) | {
    if command -v sha256sum >/dev/null 2>&1; then sha256sum; else shasum -a 256; fi; } | cut -c1-16
}

RESULTS=$(mktemp 2>/dev/null || echo "/tmp/simcrate-results.$$")
FAILED=0
result() { # $1 = 0 (ok) or not, $2 = check, $3 = detail
  if [ "$1" -eq 0 ]; then tag=OK; else tag=FAIL; FAILED=$((FAILED + 1)); fi
  line=$(printf '%-5s %-36s %s' "$tag" "$2" "$3")
  echo "$line"; echo "$line" >> "$RESULTS"
}
logged() { echo "===== $* ($(date '+%Y-%m-%d %H:%M:%S'))" >> "$LOG"; "$@" >> "$LOG" 2>&1; }

# --- base images of the simulators --------------------------------------------------------
# localhost/simcrate/<name>:latest from sims/<name>/base, labelled with the checksum of that
# folder; rebuilt when the folder changes. Upstream simulators come at pinned releases.
base_image() { # $1 name
  img=${SIMCRATE_IMAGES:-localhost/simcrate}; img="${img%/*}/simcrate/$1:latest"
  case "$1" in
    renode) [ -z "${SIMCRATE_RENODE_IMAGE:-}" ] || img=$SIMCRATE_RENODE_IMAGE ;;
    dramsys) [ -z "${SIMCRATE_DRAMSYS_IMAGE:-}" ] || img=$SIMCRATE_DRAMSYS_IMAGE ;;
    gem5) [ -z "${SIMCRATE_GEM5_IMAGE:-}" ] || img=$SIMCRATE_GEM5_IMAGE ;;
  esac
  want=$(base_hash "sims/$1/base")
  if "$ENGINE" image inspect "$img" >/dev/null 2>&1; then
    have=$("$ENGINE" image inspect --format '{{ index .Config.Labels "org.simcrate.base" }}' "$img" 2>/dev/null || true)
    if [ -z "$want" ] || [ "$have" = "$want" ]; then result 0 "Base image $1" "present ($img)"; return 0; fi
    echo "Base image $img is from an older sims/$1/base - rebuilding ..."
  else
    case "$1" in
      gem5) echo "Building the gem5 base image from source (2-4 h) ..." ;;
      dramsys) echo "Building the DRAMSys base image from source (10-30 min) ..." ;;
      *) echo "Building the $1 base image ..." ;;
    esac
  fi
  t0=$(date +%s)
  if logged "$ENGINE" build -t "$img" --label "org.simcrate.base=$want" "sims/$1/base"; then
    result 0 "Base image $1" "built in $(( $(date +%s) - t0 )) s"
  else
    result 1 "Base image $1" "build failed - see $LOG"; return 1
  fi
}

# --- jar mirror of the Slingshot build (detailed) -----------------------------------------
slingshot_mirror() {
  # shellcheck disable=SC1091
  . slingshot/fork.env
  id=$(sha256 slingshot/lock.json | cut -c1-12)
  [ -n "$id" ] || { result 0 "Slingshot jar mirror" "skipped (no sha256 tool) - jars from the update sites"; return 0; }
  zip="slingshot/mirror/slingshot-lib-$id.zip"
  if [ -f "$zip" ] && [ "$(sha256 "$zip")" = "$SLINGSHOT_LIB_SHA256" ]; then
    result 0 "Slingshot jar mirror" "present ($zip)"; return 0
  fi
  url=$(printf '%s' "$SLINGSHOT_LIB_URL" | sed "s/{id}/$id/g")
  mkdir -p slingshot/mirror; rm -f "$zip.part"
  echo "Downloading the Slingshot jar mirror (56 MB) ..."
  if command -v curl >/dev/null 2>&1; then curl -fsSL -o "$zip.part" "$url" >> "$LOG" 2>&1
  elif command -v wget >/dev/null 2>&1; then wget -q -O "$zip.part" "$url" >> "$LOG" 2>&1
  else false; fi
  if [ -f "$zip.part" ] && [ "$(sha256 "$zip.part")" = "$SLINGSHOT_LIB_SHA256" ]; then
    mv "$zip.part" "$zip"; result 0 "Slingshot jar mirror" "downloaded, SHA-256 checked"
  else
    rm -f "$zip.part"
    result 0 "Slingshot jar mirror" "not available - the build fetches the jars from the update sites"
  fi
}

# --- checks -------------------------------------------------------------------------------
hub_get() { # $1 path below /api/v1 -> body (from inside the stack, no tools needed on the host)
  compose exec -T hub python -c "import sys, urllib.request as u; sys.stdout.write(u.urlopen('http://127.0.0.1:8090/api/v1/$1', timeout=5).read().decode())" 2>/dev/null
}

wait_hub() {
  i=0
  while [ $i -lt 60 ]; do
    hub_get info >/dev/null && return 0
    sleep 2; i=$((i + 1))
  done
  return 1
}

port_of() { sed -n 's/^port: *\([0-9]*\).*/\1/p' "$1" | head -n 1; }

probe() { # $1 service, $2 level, $3 port
  i=0
  while :; do
    out=$(compose exec -T "$1" mlps-simhost --probe "127.0.0.1:$3" --level "$2" 2>&1); rc=$?
    [ $rc -eq 0 ] || [ $i -ge 12 ] && break
    sleep 5; i=$((i + 1))
  done
  echo "$out" >> "$LOG"
  result $rc "Probe $1 (127.0.0.1:$3)" "$(echo "$out" | grep '^Describe:' | head -n 1)"
}

# fixed commands to the DRAMSys harness, answers as stored in sims/dramsys/test/harness-referenz.txt
dramsys_reference() {
  ref=sims/dramsys/test/harness-referenz.txt
  want=$(sed -e '/^#/d' -e '/^$/d' -e 's/.* -> //' "$ref" | tr '\n' ' ' | sed 's/ $//')
  got=$(sed -e '/^#/d' -e '/^$/d' -e 's/ -> .*//' "$ref" |
        { cat; echo QUIT; } |
        compose exec -T sim-dramsys sh -c 'cd /opt/dramsys && timeout 120 bin/mlps-dramsys-harness configs/ddr3-example.json' 2>>"$LOG" |
        grep -E '^(PONG|TIME|ERR)' | tr '\n' ' ' | sed 's/ $//')
  [ "$got" = "$want" ]; result $? "DRAMSys answers = reference" "${got:-no answer}"
}

run_client() { # client script and its arguments
  mkdir -p results
  compose --profile tools run --rm -T --user "$(client_user)" client "$@"
}

# --- commands -----------------------------------------------------------------------------
cmd_setup() {
  QUICK=0; GEM5=0; NOCACHE=
  for a in "$@"; do
    case "$a" in
      --quick) QUICK=1 ;; --with-gem5) GEM5=1 ;; --no-cache) NOCACHE=--no-cache ;;
      *) die "unknown option: $a (see the head of setup.sh)" ;;
    esac
  done
  START=$(date +%s)
  echo "setup.sh $(date '+%Y-%m-%d %H:%M:%S')" > "$LOG"
  echo "Engine: $("$ENGINE" --version)"
  if [ $QUICK -eq 1 ]; then SIMS="sim-coarse"
  else SIMS="sim-coarse sim-detailed sim-renode sim-dramsys"; fi
  [ $GEM5 -eq 1 ] && SIMS="$SIMS sim-gem5"
  PROFILE=; [ $GEM5 -eq 1 ] && PROFILE="--profile gem5"

  for b in renode dramsys gem5; do
    case " $SIMS " in *" sim-$b "*) base_image "$b" || SIMS=$(echo " $SIMS " | sed "s/ sim-$b / /") ;; esac
  done
  case " $SIMS " in *" sim-detailed "*) slingshot_mirror ;; esac

  BUILT=
  for svc in hub $SIMS; do
    t0=$(date +%s)
    # shellcheck disable=SC2086 # PROFILE and NOCACHE are empty or one word
    if logged compose $PROFILE build $NOCACHE "$svc"; then
      result 0 "Image $svc" "$(( $(date +%s) - t0 )) s"; BUILT="$BUILT $svc"
    else
      result 1 "Image $svc" "build failed - see $LOG"
    fi
  done
  case " $BUILT " in *" hub "*) ;; *) finish; return 1 ;; esac
  # the composite runs in the hub image and needs both of its parts
  case " $BUILT " in *" sim-renode "*) case " $BUILT " in *" sim-dramsys "*) BUILT="$BUILT sim-renode-dramsys" ;; esac ;; esac

  logged compose --profile gem5 down
  # shellcheck disable=SC2086
  logged compose $PROFILE up -d netns $BUILT; result $? "Start services" "$(echo $BUILT | wc -w | tr -d ' ') containers"
  if wait_hub; then result 0 "Hub answers" "$HUB/api/v1/status"; else result 1 "Hub answers" "no answer after 120 s"; finish; return 1; fi

  for svc in $BUILT; do
    case "$svc" in
      sim-renode-dramsys) probe "$svc" renode_dramsys "$(port_of sims/composite/renode-dramsys.yaml)" ;;
      sim-*) lvl=${svc#sim-}; probe "$svc" "$lvl" "$(port_of "sims/$lvl/simhost.yaml")" ;;
    esac
  done
  case " $BUILT " in *" sim-dramsys "*) dramsys_reference ;; esac

  echo "Running the example client against coarse (FMI 3.0 over gRPC, state moved to a second slot) ..."
  out=$(run_client /opt/simcrate/examples/fmi_client.py --hub "$HUB" --level coarse --check reference 2>&1); rc=$?
  echo "$out" >> "$LOG"; echo "$out" | sed 's/^/  /'
  verdict=$(echo "$out" | sed -n 's/^check .* -> //p' | head -n 1)
  fp=$(echo "$out" | sed -n 's/^fingerprint *//p' | head -n 1 | cut -c1-12)
  result $rc "Example client coarse = reference" "${verdict:-no result} (fingerprint ${fp:-?}...)"
  finish
}

finish() {
  {
    echo "SimCrate setup.sh - $(date '+%Y-%m-%d %H:%M')"
    echo "Engine:   $("$ENGINE" --version 2>/dev/null)"
    echo "Revision: $(git rev-parse --short=12 HEAD 2>/dev/null || echo unknown)"
    echo "Host:     $(uname -sm), $(getconf _NPROCESSORS_ONLN 2>/dev/null || echo '?') cores"
    echo "Duration: $(( $(date +%s) - START )) s"
    echo ""; echo "Checks:"; cat "$RESULTS"; echo ""
    if [ $FAILED -eq 0 ]; then echo "Result: all OK"; else echo "Result: $FAILED failed (details in $LOG)"; fi
  } > "$REPORT"
  rm -f "$RESULTS"
  echo ""
  cat "$REPORT"
  if [ $FAILED -eq 0 ]; then
    cat <<EOF

Next steps:
  sh setup.sh example detailed --check repeat   the example client against another service
  sh setup.sh bench --quick                     a short run of the benchmark client
  sh setup.sh fingerprints                      fingerprints of all running services (compare with README)
  sh setup.sh status                            slots, leases and resources of the hub
  sh setup.sh down                              stop the services (images and data stay)
EOF
  fi
  [ $FAILED -eq 0 ]
}

cmd_example() {
  level=coarse
  case "${1:-}" in ''|-*) ;; *) level=$1; shift ;; esac
  case " $* " in *" --check "*) ;; *) [ "$level" = coarse ] && set -- --check reference "$@" || set -- --check repeat "$@" ;; esac
  run_client /opt/simcrate/examples/fmi_client.py --hub "$HUB" --level "$level" "$@"
}

cmd_bench() {
  stamp=$(date +%Y-%m-%d-%H%M%S)
  run_client /opt/simcrate/examples/client_bench.py --hub "$HUB" --out "/out/bench-$stamp" "$@"
  rc=$?
  echo "Results: results/bench-$stamp/"
  return $rc
}

cmd_fingerprints() {
  out=results/fingerprints.txt
  mkdir -p results; : > "$out"
  for lvl in coarse detailed dramsys renode renode_dramsys gem5; do
    check=repeat; [ "$lvl" = coarse ] && check=reference
    o=$(run_client /opt/simcrate/examples/fmi_client.py --hub "$HUB" --level "$lvl" --jobs 300 --seed 1 \
          --check "$check" --wait 30 2>&1)
    fp=$(echo "$o" | sed -n 's/^fingerprint *//p' | head -n 1)
    verdict=$(echo "$o" | sed -n 's/^check .* -> //p' | head -n 1)
    printf '%-15s %s %s\n' "$lvl" "${fp:-(service not running)}" "$verdict" | tee -a "$out"
  done
  echo "Written: $out"
}

cmd_status() {
  hub_get status | {
    if command -v python3 >/dev/null 2>&1; then python3 -m json.tool; else cat; fi; } || die "hub not reachable - is the stack running (sh setup.sh)?"
}

find_engine
case "${1:-}" in
  example) shift; cmd_example "$@" ;;
  bench) shift; cmd_bench "$@" ;;
  fingerprints) cmd_fingerprints ;;
  status) cmd_status ;;
  logs) shift; compose logs --tail 100 "$@" ;;
  down) compose --profile gem5 --profile tools down ;;
  setup) shift; cmd_setup "$@" ;;
  ''|-*) cmd_setup "$@" ;;
  *) die "unknown command: $1 (setup, example, bench, fingerprints, status, logs, down)" ;;
esac
