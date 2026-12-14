#!/usr/bin/env sh
# Generates the Python stubs of the simulator API v1 and the FMI 3.0 API into src/ (not versioned).
set -eu
cd "$(dirname "$0")"
python3 -m grpc_tools.protoc -I ../api/proto \
  --python_out=src --grpc_python_out=src --pyi_out=src \
  ../api/proto/mlps/simulator/v1/simulator.proto ../api/proto/mlps/fmi3/v1/fmi3.proto
