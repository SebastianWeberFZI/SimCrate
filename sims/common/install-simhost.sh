#!/bin/sh
# Install the sim host into an existing simulator image (Debian/Ubuntu).
#
#   install-simhost.sh <wheel-directory>
#
# Needs Python >= 3.10 with venv; if missing, it is added via apt. The wheel
# of the sim host is pure Python; pip fetches grpcio/protobuf/pyyaml matching
# the Python version of the image. Result: /opt/simhost/bin/mlps-simhost.
set -eu
WHEELS=$1
if ! python3 -c 'import sys, ensurepip; assert sys.version_info >= (3, 10)' >/dev/null 2>&1; then
  export DEBIAN_FRONTEND=noninteractive
  apt-get update
  apt-get install -y --no-install-recommends python3 python3-venv ca-certificates
  rm -rf /var/lib/apt/lists/*
fi
python3 -m venv /opt/simhost
/opt/simhost/bin/pip install --no-cache-dir "$WHEELS"/*.whl
/opt/simhost/bin/mlps-simhost --help >/dev/null
echo "Sim host installed: $(/opt/simhost/bin/python --version)"
