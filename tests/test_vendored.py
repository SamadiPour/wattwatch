import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_integration_carries_the_current_library():
    r = subprocess.run([sys.executable, str(ROOT / "scripts" / "vendor_into_integration.py"), "--check"],
                       capture_output=True, text=True)
    assert r.returncode == 0, "run scripts/vendor_into_integration.py:\n" + r.stdout
