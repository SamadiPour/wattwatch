#!/usr/bin/env python3
"""Build the static demo of the wattwatch dashboard (GitHub Pages) into site/.

It runs wattwatch in-process with the simulated inverter, as `wattwatch demo` does: weeks of seeded history,
then a simulated stick that connects and answers wattwatch's reads. Then it captures the API responses the
dashboard needs into data/*.json next to a copy of the dashboard, plus half an hour of further readings that
the page replays as its live stream. A <meta name="wattwatch-static"> tag in the copied index.html switches
app.js into static mode, which computes history, daily energy and exports from the stored readings.

Nothing here contacts the network: the stick server listens on 127.0.0.1, the cloud relay is off, the web
server and all outputs (MQTT, InfluxDB, notifiers) stay off. All data is simulator output.

    python scripts/build_pages.py [--out site] [--days 30]

Adapted from packwatch's scripts/build_pages.py (SamadiPour/packwatch, MIT).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import itertools
import json
import logging
import os
import shutil
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))  # run from a checkout without installing

import wattwatch  # noqa: E402
from wattwatch import config  # noqa: E402
from wattwatch.core.app import App  # noqa: E402
from wattwatch.simulator import House, SimStick, encode, seed  # noqa: E402
from wattwatch.storage.export import CSV_COLUMNS  # noqa: E402
from wattwatch.storage.schema import MEASUREMENTS  # noqa: E402
from wattwatch.web import api  # noqa: E402
from wattwatch.web.server import STATIC, Request, Router  # noqa: E402

DEVICE = "inverter"
POLL = 5  # seconds between readings while the simulated stick is connected, and in the replay
LIVE = 360  # readings to replay as the live stream: 30 minutes
END_HOUR = 11.0  # local hour at the end of the history: just after a morning power cut
SITE_FILES = ("index.html", "app.js", "app.css", "favicon.svg")
log = logging.getLogger("build_pages")


# ----------------------------------------------------------------- column encoding

def _num(v: Any) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


def _rle(values: list[Any]) -> list[list[Any]]:
    out: list[list[Any]] = []
    for i, v in enumerate(values):
        if i == 0 or v != values[i - 1]:
            out.append([i, v])
    return out


def _changes(values: list[Any]) -> int:
    return sum(1 for a, b in itertools.pairwise(values) if a != b)


def _decimals(values: list[Any]) -> int:
    nums = [v for v in values if v is not None]
    for d in range(5):
        if all(abs(v * 10 ** d - round(v * 10 ** d)) < 1e-6 for v in nums):
            return d
    return 4


def encode_column(values: list[Any]) -> dict[str, Any]:
    """One column of readings, compact: {"r": [[index, value], ...]} for values that seldom change;
    {"d": decimals, "dv": [delta, ...]} (or "dr": run-length deltas) for numbers. app.js decodes both."""
    n = len(values)
    if n < 8 or _changes(values) * 8 < n or not all(v is None or _num(v) for v in values):
        return {"r": _rle(values)}
    dec = _decimals(values)
    deltas: list[int | None] = []
    prev = 0
    for v in values:
        if v is None:
            deltas.append(None)
            continue
        x = round(v * 10 ** dec)
        deltas.append(x - prev)
        prev = x
    if _changes(deltas) * 8 < n:
        return {"d": dec, "dr": _rle(deltas)}
    return {"d": dec, "dv": deltas}


def encode_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Readings by column, keys in the order the first reading has them."""
    keys = list(dict.fromkeys(k for r in rows for k in r if k != "device_id"))
    return {"n": len(rows), "keys": keys, "cols": {k: encode_column([r.get(k) for r in rows]) for k in keys}}


# ------------------------------------------------------------------ simulation

def end_timezone(hour: float) -> None:
    """The simulated house follows the local clock: a morning power cut, an evening peak. Pick the build's
    time zone so that the end of the history, which the page replays live, is `hour` local time, just after
    a cut with the battery recharging. The page moves all times to the visitor's clock anyway."""
    if not hasattr(time, "tzset"):  # Windows: keep the local zone
        return
    utc = time.gmtime()
    minutes = round(((hour - utc.tm_hour - utc.tm_min / 60 + 12) % 24 - 12) * 60)
    sign = "-" if minutes >= 0 else "+"  # POSIX TZ: zones east of UTC have a negative offset
    os.environ["TZ"] = f"DEMO{sign}{abs(minutes) // 60}:{abs(minutes) % 60:02d}"
    time.tzset()


def make_house(days: int) -> House:
    """The simulator's house, with the last day's cut placed so that it ended half an hour before now."""
    t0 = time.time()
    house = House(t0 - days * 86400)
    house.cuts = [c for c in house.cuts if c[1] < t0 - 18 * 3600] + [(t0 - 2.6 * 3600, t0 - 0.55 * 3600)]
    return house


async def wait_for_reads(app: App, timeout: float) -> None:
    """Every tier (live values, counters, settings and identity) is read once after the stick connects."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = app.runners.get(DEVICE)
        if r and r.reading and {"firmware_version", "constant_charge_voltage", "grid_import_today"} <= set(r.reading):
            return
        await asyncio.sleep(0.5)
    raise SystemExit(f"the simulated stick gave no full reading within {timeout:.0f} s")


def ts_keys(data: Any, ref: float, found: set[str] | None = None, key: str = "") -> set[str]:
    """Names of the fields that hold timestamps (epoch seconds near the build time)."""
    found = set() if found is None else found
    if isinstance(data, dict):
        for k, v in data.items():
            ts_keys(v, ref, found, k)
    elif isinstance(data, list):
        for v in data:
            ts_keys(v, ref, found, key)
    elif _num(data) and key and abs(data - ref) < 400 * 86400:
        found.add(key)
    return found


async def build(out: Path, days: int) -> dict[str, Any]:
    data_dir = Path(tempfile.mkdtemp(prefix="wattwatch-pages-"))
    house = make_house(days)
    clock = time.monotonic()
    try:
        await seed(data_dir, days, house)
        print(f"  seeded {days} days of history ({time.monotonic() - clock:.0f} s)", flush=True)

        cfg = config.Config(data_dir=str(data_dir))
        cfg.server = config.Server(listen="127.0.0.1:0", tls=False)
        cfg.cloud = config.Cloud(mode="off")
        cfg.poll = config.Poll(interval=POLL, medium_every=30, slow_every=60, settle_seconds=0.5)
        cfg.devices = [config.Device("*", DEVICE)]
        cfg.web = config.Web(enabled=False, auth="changes")  # the API is called in-process below
        cfg.alerts = config.Alerts()  # the built-in rules, shown on the System page; no notifier is set up
        app = App(cfg)
        await app.start()
        sim = SimStick(app.server.port, encode(house.reading(time.time(), POLL)), upload_every=300)
        try:
            await sim.start()
            await wait_for_reads(app, 60)
            await asyncio.sleep(2)
            await app.db.flush()
            print(f"  simulated stick connected, first reads done ({time.monotonic() - clock:.0f} s)", flush=True)

            router = Router()
            api.register(router, app)

            async def get(path: str, **query: Any) -> Any:
                handler, params, _ = router.match("GET", path)
                resp = await handler(Request("GET", path, {k: str(v) for k, v in query.items()}, {}, b"", params))
                assert isinstance(resp.body, bytes)
                return json.loads(resp.body)

            base = f"/api/v1/devices/{DEVICE}"
            template = dict(app.runners[DEVICE].reading)
            ref = template["ts"]
            index: dict[str, Any] = {
                "format": 1, "built": ref, "version": wattwatch.__version__, "interval": POLL,
                "csv_columns": list(CSV_COLUMNS), "measurements": list(MEASUREMENTS),
                "auth": await get("/api/v1/auth"), "overview": await get("/api/v1/overview"),
                "devices_view": await get("/api/v1/devices"), "registers": await get("/api/v1/registers"),
                "stats": await get("/api/v1/stats"), "events": await get("/api/v1/events", limit=100000),
                "devices": {DEVICE: {"now": await get(base + "/now"), "cloud": await get(base + "/cloud"),
                                     "config": await get(base + "/config", limit=1000),
                                     "samples": f"samples-{DEVICE}.json", "live": f"live-{DEVICE}.json"}},
            }
            stored = await app.db.samples(DEVICE, 0, None, 10_000_000)
        finally:
            with contextlib.suppress(Exception):
                await sim.close()
            await app.stop()
        index["stats"]["path"] = "wattwatch.db"
        default = config.Server()  # the defaults, not the build's throwaway plain-TCP port
        index["overview"]["server"].update(listen=default.listen, tls=default.tls)
        index["ts_keys"] = sorted(ts_keys(index, ref))
        for r in stored:
            r["ts"] = round(r["ts"], 1)
        samples = encode_rows(stored)

        # Readings to replay as the live stream: the same house, a little further on, as full readings.
        t = ref
        live_rows = []
        for _ in range(LIVE):
            t += POLL
            live_rows.append({**template, **house.reading(t, POLL), "ts": round(t, 1)})
        live = encode_rows(live_rows)
        print(f"  {len(stored)} stored readings, {LIVE} to replay ({time.monotonic() - clock:.0f} s)", flush=True)
    finally:
        shutil.rmtree(data_dir, ignore_errors=True)

    write_site(out, index, samples, live)
    return index


# ------------------------------------------------------------------------ site

def repo_url() -> str:
    with (ROOT / "pyproject.toml").open("rb") as f:
        return str(tomllib.load(f)["project"]["urls"]["Homepage"])


def write_site(out: Path, index: dict[str, Any], samples: dict[str, Any], live: dict[str, Any]) -> None:
    if out.exists():
        if any(out.iterdir()) and not (out / "data" / "index.json").exists():
            raise SystemExit(f"{out} is not empty and holds no earlier demo build: not replacing it")
        shutil.rmtree(out)
    (out / "data").mkdir(parents=True)
    for name in SITE_FILES:
        shutil.copy2(STATIC / name, out / name)
    html = (out / "index.html").read_text()
    anchor = '<meta charset="utf-8">'
    for needed in (anchor, 'href="app.css"', 'src="app.js"'):
        if needed not in html:
            raise SystemExit(f"index.html changed: {needed} not found")
    marker = f'<meta name="wattwatch-static" content="data/" data-repo="{repo_url()}">'
    html = html.replace(anchor, f"{anchor}\n  {marker}", 1)
    version = int(index["built"])  # Pages caches files for minutes: a new build must not mix with old scripts
    html = html.replace('href="app.css"', f'href="app.css?v={version}"')
    html = html.replace('src="app.js"', f'src="app.js?v={version}"')
    html = html.replace("wattwatch: local inverter monitor dashboard",
                        "wattwatch demo: the local inverter monitor dashboard with a simulated inverter")
    (out / "index.html").write_text(html)
    (out / ".nojekyll").write_text("")  # serve the files as they are

    def dump(name: str, data: Any) -> None:
        (out / "data" / name).write_text(json.dumps(data, separators=(",", ":"), default=str))

    dump("index.json", index)
    dump(index["devices"][DEVICE]["samples"], samples)
    dump(index["devices"][DEVICE]["live"], live)


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--out", type=Path, default=ROOT / "site", help="output directory (default: site/)")
    p.add_argument("--days", type=int, default=30, help="days of history (default 30)")
    args = p.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    end_timezone(END_HOUR)
    started = time.monotonic()
    print(f"building the demo into {args.out} ...", flush=True)
    index = asyncio.run(build(args.out, args.days))
    size = sum(f.stat().st_size for f in args.out.rglob("*") if f.is_file())
    print(f"  {len(index['events'])} events, timestamp fields: {', '.join(index['ts_keys'])}")
    print(f"done in {time.monotonic() - started:.0f} s: {size / 1e6:.1f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
