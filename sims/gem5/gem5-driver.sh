#!/bin/sh
# Oracle driver for Gem5Harness (mlps.gem5.cmd), in the same container.
# Corresponds to gem5-container.cmd of the Eclipse prototype without "run": the
# driver inherits the MLPS_GEM5_* variables directly from the environment.
exec /usr/bin/python3 /opt/gem5/mlps/mlps-driver.py "$@"
