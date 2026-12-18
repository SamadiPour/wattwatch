"""The static demo build (scripts/build_pages.py): it runs, captures what the dashboard needs, and keeps the
build machine out of the published files."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _module():
    spec = importlib.util.spec_from_file_location("build_pages", ROOT / "scripts" / "build_pages.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_column_encoding_round_trip_shapes() -> None:
    bp = _module()
    assert bp.encode_column([1, 1, 1]) == {"r": [[0, 1]]}
    ramp = [round(0.1 * i, 1) for i in range(40)]
    enc = bp.encode_column(ramp)
    assert enc["d"] == 1 and "dr" in enc  # a steady step is stored as one run of equal deltas
    noisy = [float(v) for v in (3, 9, 4, 12, 7, 15, 2, 11, 5, 13)]
    assert bp.encode_column(noisy) == {"d": 0, "dv": [3, 6, -5, 8, -5, 8, -13, 9, -6, 8]}
    assert bp.encode_column([[], [], ["a"]] * 4)["r"][0] == [0, []]  # anything else: run-length


async def test_build(tmp_path: Path) -> None:
    bp = _module()
    out = tmp_path / "site"
    index = await bp.build(out, days=2)
    html = (out / "index.html").read_text()
    assert '<meta name="wattwatch-static" content="data/"' in html and f"app.js?v={int(index['built'])}" in html
    assert (out / ".nojekyll").exists()
    data = json.loads((out / "data" / "index.json").read_text())
    dev = data["devices"]["inverter"]
    assert dev["now"]["reading"]["firmware_version"] and data["registers"] and data["measurements"]
    assert {"ts", "last_ok"} <= set(data["ts_keys"])
    assert any(e["kind"] == "grid" for e in data["events"])
    assert len(dev["config"]["history"]) == 2  # the seeded history matches the live read: no empty "change"
    samples = json.loads((out / "data" / dev["samples"]).read_text())
    live = json.loads((out / "data" / dev["live"]).read_text())
    assert samples["n"] > 2 * 1440 and "grid_power" in samples["cols"] and live["n"] == bp.LIVE
    text = "".join(p.read_text() for p in (out / "data").iterdir())
    assert "127.0.0.1" not in text and str(tmp_path) not in text and "/tmp/" not in text
