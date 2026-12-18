"""Hourly rollups: average, minimum and maximum per hour, energy per hour and time without grid.

Energy comes from two places. Where the inverter keeps a lifetime counter (grid import, feed-in, output, PV),
an hour's energy is how far the counter moved since the last reading before the hour, so the sums match the
inverter's own figures; after a gap of up to COUNTER_GAP the energy of the gap lands in the first hour after
it, a longer gap is not counted. Where it keeps none (battery charge and discharge), energy is integrated from
power between consecutive readings (trapezoid rule); gaps longer than MAX_GAP are not integrated.

Hours follow the local clock (an hour starts at a local :00), so days split cleanly at local midnight also
in time zones offset by half an hour. Rollups stay after readings are pruned, so long-term charts and daily
energy survive any retention.
"""

from __future__ import annotations

import asyncio
import itertools
import sqlite3
import time
from typing import Any

from .db import Database
from .schema import COUNTERS, INTEGRATED, ROLLUP_FIELDS

MAX_GAP = 600.0
COUNTER_GAP = 6 * 3600.0
GRID_OFF_VOLTS = 90.0  # below this the grid counts as gone

_POWER = ("grid_power", "load_power", "battery_power", "pv_total_power")
_COLS = ("ts", *dict.fromkeys((*ROLLUP_FIELDS, *_POWER, "grid_voltage", *COUNTERS.values())))
_IDX = {c: i for i, c in enumerate(_COLS)}


def hour_start(ts: float) -> int:
    """Start of the local clock hour that holds ts, as epoch seconds."""
    off = time.localtime(ts).tm_gmtoff
    return int((ts + off) // 3600 * 3600 - off)


def integrate(points: list[tuple[float, Any]], max_gap: float = MAX_GAP) -> dict[str, float]:
    """points: (ts, row) with the row indexed by _IDX. Wh per direction, and seconds without grid."""
    out = dict.fromkeys(INTEGRATED, 0.0) | {"grid_off_s": 0.0}

    def avg(a: Any, b: Any, key: str) -> float | None:
        x, y = a[_IDX[key]], b[_IDX[key]]
        return None if x is None or y is None else (x + y) / 2

    for (t0, a), (t1, b) in itertools.pairwise(points):
        dt = t1 - t0
        if dt <= 0 or dt > max_gap:
            continue
        h = dt / 3600
        if (g := avg(a, b, "grid_power")) is not None:  # positive = importing
            out["grid_in_wh" if g >= 0 else "grid_out_wh"] += abs(g) * h
        if (p := avg(a, b, "load_power")) is not None:
            out["load_wh"] += max(p, 0.0) * h
        if (bp := avg(a, b, "battery_power")) is not None:  # positive = discharging
            out["battery_discharge_wh" if bp >= 0 else "battery_charge_wh"] += abs(bp) * h
        if (pv := avg(a, b, "pv_total_power")) is not None:
            out["pv_wh"] += max(pv, 0.0) * h
        gv = a[_IDX["grid_voltage"]]
        if gv is not None and gv < GRID_OFF_VOLTS:
            out["grid_off_s"] += dt
    return out


def _counter_delta(conn: sqlite3.Connection, lock: Any, device_id: str, counter: str, hour: float,
                   inside: list[Any]) -> float | None:
    vals = [r[_IDX[counter]] for r in inside if r[_IDX[counter]] is not None]
    if not vals:
        return None
    with lock:
        before = conn.execute(
            f"SELECT {counter} FROM samples WHERE device_id=? AND ts<? AND ts>=? AND {counter} IS NOT NULL "
            "ORDER BY ts DESC LIMIT 1", (device_id, hour, hour - COUNTER_GAP)).fetchone()
    base = before[0] if before else vals[0]
    delta = vals[-1] - base
    if delta < 0:  # the counter went back (reset, replaced inverter): count only this hour's own movement
        delta = max(0.0, vals[-1] - vals[0])
    return round(delta, 3)


def _rollup_sync(db: Database, device_id: str, since: float, until: float) -> int:
    conn: sqlite3.Connection = db.conn
    cols = ", ".join(_COLS)
    done = 0
    hour, last = hour_start(since), hour_start(until)
    while hour <= last:
        nxt = hour_start(hour + 3600 + 60)  # the next local hour, across a clock change too
        with db._lock:
            rows = conn.execute(
                f"SELECT {cols} FROM samples WHERE device_id=? AND ts>=? AND ts<? ORDER BY ts",
                (device_id, hour - MAX_GAP, nxt)).fetchall()
        inside = [r for r in rows if r[0] >= hour]
        if not inside:
            hour = nxt
            continue
        prev = [r for r in rows if r[0] < hour][-1:]
        # clip the integration at the hour's start: the step from the last earlier reading counts from `hour`
        energy = integrate([(max(r[0], hour), r) for r in prev + inside])

        stats: list[float | None] = []
        for f in ROLLUP_FIELDS:
            v = [r[_IDX[f]] for r in inside if r[_IDX[f]] is not None]
            stats += [round(sum(v) / len(v), 3), min(v), max(v)] if v else [None, None, None]
        counters = [_counter_delta(conn, db._lock, device_id, counter, hour, inside) for counter in COUNTERS.values()]
        names = ["device_id", "hour", "n", *(f"{f}_{s}" for f in ROLLUP_FIELDS for s in ("avg", "min", "max")),
                 *COUNTERS, *INTEGRATED, "grid_off_s"]
        values = [device_id, hour, len(inside), *stats, *counters,
                  *(round(energy[k], 3) for k in INTEGRATED), round(energy["grid_off_s"], 1)]
        with db._lock:
            conn.execute(f"INSERT OR REPLACE INTO rollup_hourly ({', '.join(names)}) "
                         f"VALUES ({', '.join('?' * len(names))})", values)
            conn.commit()
        done += 1
        hour = nxt
    return done


async def rollup(db: Database, device_id: str, since: float | None = None, until: float | None = None) -> int:
    """(Re)compute hourly rollups from `since` (default: two hours ago) to `until` (now)."""
    await db.flush()
    now = time.time()
    return await asyncio.to_thread(_rollup_sync, db, device_id, since if since is not None else now - 7200,
                                   until or now)


async def catch_up(db: Database, device_id: str | None = None) -> int:
    """Roll up everything not rolled up yet (after an upgrade, or a restart after a long stop)."""
    devices = [device_id] if device_id else [d["device_id"] for d in
                                             await db.query("SELECT DISTINCT device_id FROM samples")]
    total = 0
    for dev in devices:
        r = await db.query("SELECT MAX(hour) AS h FROM rollup_hourly WHERE device_id=?", (dev,))
        since = r[0]["h"]
        if since is None:
            r = await db.query("SELECT MIN(ts) AS t FROM samples WHERE device_id=?", (dev,))
            since = r[0]["t"]
        if since is not None:
            total += await rollup(db, dev, since)
    return total


async def rollup_all(db: Database, since: float | None = None) -> int:
    """Recompute every device's rollups from `since` (default: from its first reading)."""
    total = 0
    for d in await db.query("SELECT DISTINCT device_id FROM samples"):
        start = since
        if start is None:
            r = await db.query("SELECT MIN(ts) AS t FROM samples WHERE device_id=?", (d["device_id"],))
            start = r[0]["t"] or time.time()
        total += await rollup(db, d["device_id"], start)
    return total
