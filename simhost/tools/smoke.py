"""Smoke test of a running simulator service (run from the source tree).

    python simhost/tools/smoke.py 127.0.0.1:50051 coarse

Equivalent to ``mlps-simhost --probe 127.0.0.1:50051 --level coarse``.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from mlps_simhost.probe import probe  # noqa: E402

if __name__ == "__main__":
    sys.exit(probe(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ""))
