import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "simhost" / "src"))

COARSE_SO = ROOT / "sims" / "coarse" / "build" / "MlpsQueueingRs.so"
COARSE_TOKEN = "{4d4c5053-5152-7330-0000-000000000001}"


@pytest.fixture(scope="session")
def coarse_library() -> Path:
    if not COARSE_SO.exists():
        subprocess.run(["sh", str(ROOT / "sims" / "coarse" / "build.sh")], check=True)
    return COARSE_SO
