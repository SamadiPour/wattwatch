"""Copy the wattwatch library into the Home Assistant integration, so HACS installs need nothing from PyPI.

    python scripts/vendor_into_integration.py          # refresh the copy
    python scripts/vendor_into_integration.py --check  # exit 1 if the copy is out of date (CI)

The library only uses relative imports, so it works unchanged as custom_components.wattwatch.wattwatch.
The command line (cli/, __main__.py) and the demo simulator are left out.
"""

from __future__ import annotations

import filecmp
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "wattwatch"
DST = ROOT / "custom_components" / "wattwatch" / "wattwatch"
SKIP = {"cli", "__main__.py", "__pycache__", "simulator.py"}


def wanted(path: Path) -> bool:
    rel = path.relative_to(SRC)
    return not any(part in SKIP for part in rel.parts) and path.suffix == ".py"


def files(base: Path) -> dict[str, Path]:
    return {str(p.relative_to(base)): p for p in base.rglob("*.py") if base is not SRC or wanted(p)}


def check() -> list[str]:
    src, dst = files(SRC), files(DST) if DST.exists() else {}
    problems = [f"missing {k}" for k in src.keys() - dst.keys()] + [f"extra {k}" for k in dst.keys() - src.keys()]
    problems += [f"differs {k}" for k in src.keys() & dst.keys() if not filecmp.cmp(src[k], dst[k], shallow=False)]
    return sorted(problems)


def main() -> int:
    if "--check" in sys.argv:
        problems = check()
        for p in problems:
            print(p)
        return 1 if problems else 0
    if DST.exists():
        shutil.rmtree(DST)
    for rel, path in files(SRC).items():
        target = DST / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    print(f"copied {len(files(SRC))} files to {DST.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
