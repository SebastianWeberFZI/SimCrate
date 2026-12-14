#!/usr/bin/env sh
# Counts the integration size of every service as in Table II of the paper (physical lines):
#   Cfg.     sims/<s>/simhost.yaml (composite: sims/composite/renode-dramsys.yaml)
#   Cont.    sims/<s>/Containerfile
#   Adapter  sims/<s>/src (Java wrapper child or C library)
#   Base     sims/<s>/base (Dockerfile and harness of the base image)
set -eu
cd "$(dirname "$0")/.."
lines() { if [ -e "$1" ]; then find "$@" -type f -exec cat {} + | wc -l | tr -d ' '; else echo -; fi; }
printf '%-16s %5s %5s %8s %6s\n' service Cfg. Cont. Adapter Base
for s in coarse detailed dramsys renode gem5; do
  printf '%-16s %5s %5s %8s %6s\n' "$s" "$(lines "sims/$s/simhost.yaml")" "$(lines "sims/$s/Containerfile")" \
    "$(lines "sims/$s/src")" "$(lines "sims/$s/base")"
done
printf '%-16s %5s %5s %8s %6s\n' renode_dramsys "$(lines sims/composite/renode-dramsys.yaml)" - - -
