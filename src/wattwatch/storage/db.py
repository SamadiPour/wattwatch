"""SQLite storage (WAL). All blocking work runs in threads; the async API never blocks the event loop.

Why SQLite: one file, no server, safe against power cuts (WAL), fast range queries by device and time, and
every tool can read it. Exports (CSV, JSON, InfluxDB line protocol) come from here.
Adapted from packwatch's storage (SamadiPour/packwatch, MIT).
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import Any

from ..protocol import registers
from .schema import HISTORY_FIELDS, MEASUREMENTS, MIGRATIONS, ROLLUP_FIELDS, SAMPLE_COLUMNS

log = logging.getLogger(__name__)

NICE_BUCKETS = (1, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400)
SEVERITIES = {"info": 0, "warning": 1, "critical": 2}


def _json(v: Any) -> str | None:
    if v is None or v == {}:
        return None
    return json.dumps(v, separators=(",", ":"), sort_keys=True, default=str)


def reading_row(device_id: str, r: dict[str, Any]) -> tuple:
    lst = lambda v: json.dumps(v, separators=(",", ":")) if isinstance(v, list) else None  # noqa: E731
    problem = r.get("problem")
    return (device_id, r["ts"], r.get("source"), r.get("inverter_state"), r.get("charge_stage"),
            lst(r.get("faults")), lst(r.get("alarms")), r.get("fault_code"), r.get("alarm_code"),
            None if problem is None else int(bool(problem)), *(r.get(k) for k in MEASUREMENTS))


def row_reading(row: sqlite3.Row) -> dict[str, Any]:
    """A stored row as a reading dict (keys with no value left out, like a live reading)."""
    keys = row.keys()
    out: dict[str, Any] = {"device_id": row["device_id"], "ts": row["ts"], "source": row["source"]}
    for k in ("inverter_state", "charge_stage", "fault_code", "alarm_code"):
        if row[k] is not None:
            out[k] = row[k]
    for k in ("faults", "alarms"):
        if row[k] is not None:
            out[k] = json.loads(row[k])
    if row["problem"] is not None:
        out["problem"] = bool(row["problem"])
    for k in MEASUREMENTS:
        if k in keys and row[k] is not None:
            v = row[k]
            out[k] = int(v) if isinstance(v, float) and v.is_integer() and abs(v) < 1e15 else v
    return out


def nice_bucket(span: float, points: int) -> float:
    bucket = max(1.0, span / max(points, 1))
    for nice in NICE_BUCKETS:
        if bucket <= nice * 1.01:  # a hair over (clock skew between the caller's from/to) stays in this size
            return float(nice)
    return float(int(bucket / 86400 + 1) * 86400)


def local_midnight(days_back: int = 0, now: float | None = None) -> float:
    """Epoch of local midnight `days_back` days before today."""
    d = dt.datetime.fromtimestamp(now if now is not None else time.time()).date() - dt.timedelta(days=days_back)
    return dt.datetime.combine(d, dt.time()).timestamp()


class Database:
    """Async facade over one SQLite file."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._conn: sqlite3.Connection | None = None
        self._lock = threading.Lock()
        self._pending: list[tuple] = []
        self._pending_raw: list[tuple] = []
        self._flush_task: asyncio.Task | None = None
        self.flush_seconds = 2.0

    # ----- lifecycle -----

    def open_sync(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA temp_store=MEMORY")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > len(MIGRATIONS):
            raise RuntimeError(f"database schema {version} is newer than this wattwatch ({len(MIGRATIONS)})")
        for i in range(version, len(MIGRATIONS)):
            log.info("migrating database to schema %d", i + 1)
            conn.executescript("BEGIN;" + MIGRATIONS[i] + f"; PRAGMA user_version={i + 1}; COMMIT;")
        have = {r[1] for r in conn.execute("PRAGMA table_info(samples)")}
        for col in MEASUREMENTS:
            if col not in have:
                conn.execute(f"ALTER TABLE samples ADD COLUMN {col} REAL")
        conn.commit()
        self._add_rollups(conn)
        self._conn = conn

    @staticmethod
    def _add_rollups(conn: sqlite3.Connection) -> None:
        """Columns for values summarised per hour since this database was made, filled from the stored readings."""
        have = {r[1] for r in conn.execute("PRAGMA table_info(rollup_hourly)")}
        new = [f for f in ROLLUP_FIELDS if f"{f}_avg" not in have]
        if not new:
            return
        log.info("adding %s to the hourly summaries", ", ".join(new))
        conn.execute("BEGIN")  # columns and values together: a stop half-way starts over
        for col in (f"{f}_{s}" for f in new for s in ("avg", "min", "max")):
            conn.execute(f"ALTER TABLE rollup_hourly ADD COLUMN {col} REAL")
        conn.execute(
            f"UPDATE rollup_hourly SET ({', '.join(f'{f}_avg, {f}_min, {f}_max' for f in new)}) = "
            f"(SELECT {', '.join(f'ROUND(AVG({f}), 3), MIN({f}), MAX({f})' for f in new)} FROM samples "
            "WHERE device_id = rollup_hourly.device_id AND ts >= hour AND ts < hour + 3600)")
        conn.commit()

    async def open(self) -> None:
        await asyncio.to_thread(self.open_sync)
        self._flush_task = asyncio.create_task(self._flusher(), name="db-flush")

    async def close(self) -> None:
        if self._flush_task:
            self._flush_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._flush_task
        await self.flush()
        await asyncio.to_thread(self._close_sync)

    def _close_sync(self) -> None:
        # Under the lock: closing while another thread runs a statement on the connection crashes sqlite3.
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    @property
    def is_open(self) -> bool:
        return self._conn is not None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("database not open")
        return self._conn

    def _run(self, sql: str, params: Sequence | dict = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self.conn.execute(sql, params).fetchall()

    def _write(self, sql: str, params: Sequence | dict = ()) -> int:
        with self._lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur.lastrowid or 0

    async def query(self, sql: str, params: Sequence | dict = ()) -> list[dict[str, Any]]:
        rows = await asyncio.to_thread(self._run, sql, params)
        return [dict(r) for r in rows]

    # ----- readings (batched) -----

    def add_sample(self, device_id: str, reading: dict[str, Any]) -> None:
        self._pending.append(reading_row(device_id, reading))

    def add_raw(self, device_id: str, ts: float, direction: str, kind: str, topic: str, data: bytes) -> None:
        self._pending_raw.append((device_id, ts, direction, kind, topic, data))

    def _flush_sync(self, rows: list[tuple], raw: list[tuple]) -> None:
        cols = ",".join(SAMPLE_COLUMNS)
        marks = ",".join("?" * len(SAMPLE_COLUMNS))
        with self._lock:
            if rows:
                self.conn.executemany(f"INSERT INTO samples ({cols}) VALUES ({marks})", rows)
            if raw:
                self.conn.executemany("INSERT INTO raw_frames (device_id, ts, direction, kind, topic, data) "
                                      "VALUES (?,?,?,?,?,?)", raw)
            self.conn.commit()

    async def flush(self) -> None:
        if (not self._pending and not self._pending_raw) or self._conn is None:
            return
        rows, self._pending = self._pending, []
        raw, self._pending_raw = self._pending_raw, []
        await asyncio.to_thread(self._flush_sync, rows, raw)

    async def _flusher(self) -> None:
        while True:
            await asyncio.sleep(self.flush_seconds)
            try:
                await self.flush()
            except Exception:
                log.exception("writing readings failed")

    # ----- other writes -----

    async def upsert_device(self, device_id: str, name: str, stick_id: str = "", inverter_sn: str | None = None,
                            info: dict[str, Any] | None = None) -> None:
        now = time.time()
        await asyncio.to_thread(self._write, """
            INSERT INTO devices (id, name, stick_id, inverter_sn, info, first_seen, last_seen)
            VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                stick_id=COALESCE(NULLIF(excluded.stick_id,''), devices.stick_id),
                inverter_sn=COALESCE(excluded.inverter_sn, devices.inverter_sn),
                info=COALESCE(excluded.info, devices.info), last_seen=excluded.last_seen
        """, (device_id, name, stick_id, inverter_sn, _json(info), now, now))

    async def add_event(self, device_id: str, ts: float, kind: str, severity: str, message: str,
                        data: dict[str, Any] | None = None) -> int:
        return await asyncio.to_thread(
            self._write, "INSERT INTO events (device_id, ts, kind, severity, message, data) VALUES (?,?,?,?,?,?)",
            (device_id, ts, kind, severity, message, _json(data)))

    async def add_config(self, device_id: str, kind: str, data: dict[str, Any], ts: float | None = None) -> bool:
        """Store a configuration snapshot only when it differs from the last one. True if stored."""
        text = _json(data) or "{}"
        digest = hashlib.sha256(text.encode()).hexdigest()[:16]

        def work() -> bool:
            with self._lock:
                last = self.conn.execute(
                    "SELECT hash FROM config_history WHERE device_id=? AND kind=? ORDER BY ts DESC, id DESC LIMIT 1",
                    (device_id, kind)).fetchone()
                if last and last[0] == digest:
                    return False
                self.conn.execute("INSERT INTO config_history (device_id, ts, kind, data, hash) VALUES (?,?,?,?,?)",
                                  (device_id, ts or time.time(), kind, text, digest))
                self.conn.commit()
                return True

        return await asyncio.to_thread(work)

    async def set_kv(self, key: str, value: Any) -> None:
        await asyncio.to_thread(self._write, "INSERT OR REPLACE INTO kv (key, value, ts) VALUES (?,?,?)",
                                (key, json.dumps(value), time.time()))

    async def get_kv(self, key: str, default: Any = None) -> Any:
        rows = await asyncio.to_thread(self._run, "SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(rows[0][0]) if rows else default

    # ----- reads -----

    async def devices(self) -> list[dict[str, Any]]:
        rows = await self.query("SELECT * FROM devices ORDER BY id")
        for r in rows:
            r["info"] = json.loads(r["info"]) if r["info"] else {}
        return rows

    async def latest(self, device_id: str) -> dict[str, Any] | None:
        rows = await asyncio.to_thread(
            self._run, "SELECT * FROM samples WHERE device_id=? ORDER BY ts DESC LIMIT 1", (device_id,))
        return row_reading(rows[0]) if rows else None

    async def last_full_capacity(self, device_id: str) -> float | None:
        """The BMS's full capacity (Ah) when the inverter last reported one, however long ago: it stops when the BMS
        protocol is changed to one without it. Rows from before 0.7.2 can hold the inverter's marker (655 Ah)."""
        rows = await asyncio.to_thread(
            self._run, "SELECT bms_full_capacity AS ah FROM samples WHERE device_id=? AND bms_full_capacity > 0 "
                       "AND bms_full_capacity < ? ORDER BY ts DESC LIMIT 1",
            (device_id, registers.NO_CAPACITY * registers.BY_KEY["bms_full_capacity"].scale))
        return rows[0]["ah"] if rows else None

    async def samples(self, device_id: str, start: float = 0, end: float | None = None,
                      limit: int = 10000) -> list[dict[str, Any]]:
        rows = await asyncio.to_thread(
            self._run, "SELECT * FROM samples WHERE device_id=? AND ts>=? AND ts<=? ORDER BY ts LIMIT ?",
            (device_id, start, end or time.time() + 1, limit))
        return [row_reading(r) for r in rows]

    async def history(self, device_id: str, start: float, end: float, points: int = 600,
                      fields: Sequence[str] = ("grid_power", "load_power", "battery_power", "battery_soc"),
                      ) -> dict[str, Any]:
        """Bucketed history: avg/min/max per bucket, sized so there are about `points` buckets. Buckets of an
        hour or more come from the hourly rollups when every field has one (fast for months, and they outlive
        reading retention). Buckets follow the local clock: a day bucket starts at local midnight."""
        fields = [f for f in dict.fromkeys(fields) if f in HISTORY_FIELDS]
        bucket = nice_bucket(end - start, points)
        params = {"b": bucket, "d": device_id, "s": start, "e": end, "o": time.localtime(end).tm_gmtoff}
        if bucket >= 3600 and fields and all(f in ROLLUP_FIELDS for f in fields):
            agg = ", ".join(
                f"SUM({f}_avg * n) / SUM(CASE WHEN {f}_avg IS NOT NULL THEN n END) AS {f}, "
                f"MIN({f}_min) AS {f}_min, MAX({f}_max) AS {f}_max" for f in fields)
            rows = await self.query(
                f"SELECT CAST((hour + :o) / :b AS INTEGER) * :b - :o AS t, SUM(n) AS n, "
                f"MAX(hour) + 3600 AS last_ts, {agg} "
                "FROM rollup_hourly WHERE device_id=:d AND hour>=:s - 3599 AND hour<=:e GROUP BY 1 ORDER BY 1",
                params)
            return {"bucket": bucket, "source": "hourly", "fields": fields, "rows": rows}
        agg = ", ".join(f"AVG({f}) AS {f}, MIN({f}) AS {f}_min, MAX({f}) AS {f}_max" for f in fields)
        rows = await self.query(
            f"SELECT CAST((ts + :o) / :b AS INTEGER) * :b - :o AS t, COUNT(*) AS n, MAX(ts) AS last_ts"
            f"{', ' + agg if agg else ''} "
            "FROM samples WHERE device_id=:d AND ts>=:s AND ts<=:e GROUP BY 1 ORDER BY 1", params)
        return {"bucket": bucket, "source": "samples", "fields": fields, "rows": rows}

    async def events(self, device_id: str | None = None, start: float = 0, end: float | None = None,
                     limit: int = 500, kinds: Sequence[str] = (), min_severity: str = "info") -> list[dict[str, Any]]:
        allowed = [s for s, v in SEVERITIES.items() if v >= SEVERITIES.get(min_severity, 0)]
        where = ["ts>=?", "ts<=?", f"severity IN ({','.join('?' * len(allowed))})"]
        params: list[Any] = [start, end or time.time() + 1, *allowed]
        if device_id:
            where.append("device_id=?")
            params.append(device_id)
        if kinds:
            where.append(f"kind IN ({','.join('?' * len(kinds))})")
            params.extend(kinds)
        rows = await self.query(
            f"SELECT * FROM events WHERE {' AND '.join(where)} ORDER BY ts DESC, id DESC LIMIT ?",
            (*params, limit))
        for r in rows:
            r["data"] = json.loads(r["data"]) if r["data"] else {}
        return rows

    async def config(self, device_id: str, kind: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        if kind:
            rows = await self.query("SELECT ts, kind, data FROM config_history WHERE device_id=? AND kind=? "
                                    "ORDER BY ts DESC, id DESC LIMIT ?", (device_id, kind, limit))
        else:
            rows = await self.query("SELECT ts, kind, data FROM config_history WHERE device_id=? "
                                    "ORDER BY ts DESC, id DESC LIMIT ?", (device_id, limit))
        return [{"ts": r["ts"], "kind": r["kind"], "data": json.loads(r["data"])} for r in rows]

    async def daily(self, device_id: str, days: int = 30) -> list[dict[str, Any]]:
        """Per local day: energy (the inverter's counters where it has them, else integrated), battery in and
        out, time without grid, and the day's extremes. Built from the hourly rollups."""
        since = local_midnight(max(days, 1) - 1)
        counted = ", ".join(
            f"ROUND(COALESCE(SUM({col}), SUM({fallback}) / 1000.0), 3) AS {col}"
            for col, fallback in (("grid_import_kwh", "grid_in_wh"), ("grid_export_kwh", "grid_out_wh"),
                                  ("output_kwh", "load_wh"), ("pv_kwh", "pv_wh")))
        return await self.query(f"""
            SELECT date(hour, 'unixepoch', 'localtime') AS day, SUM(n) AS samples, {counted},
                   ROUND(SUM(load_wh) / 1000.0, 3) AS load_kwh,
                   ROUND(SUM(battery_charge_wh) / 1000.0, 3) AS battery_charge_kwh,
                   ROUND(SUM(battery_discharge_wh) / 1000.0, 3) AS battery_discharge_kwh,
                   ROUND(SUM(grid_off_s)) AS grid_off_s,
                   MIN(battery_soc_min) AS soc_min, MAX(battery_soc_max) AS soc_max,
                   MIN(grid_voltage_min) AS grid_voltage_min, MAX(grid_voltage_max) AS grid_voltage_max,
                   MAX(load_power_max) AS load_power_max, ROUND(AVG(load_power_avg)) AS load_power_avg,
                   MAX(inverter_temperature_max) AS inverter_temperature_max,
                   MAX(bms_temperature_max) AS bms_temperature_max
            FROM rollup_hourly WHERE device_id=? AND hour>=? GROUP BY day ORDER BY day""",
                                (device_id, since))

    async def raw(self, device_id: str, start: float = 0, end: float | None = None, limit: int = 500,
                  kinds: Sequence[str] = (), direction: str | None = None) -> list[dict[str, Any]]:
        """Stored raw messages, newest first; JSON payloads parsed, anything else as hex."""
        where, params = ["device_id=?", "ts>=?", "ts<=?"], [device_id, start, end or time.time() + 1]
        if kinds:
            where.append(f"kind IN ({','.join('?' * len(kinds))})")
            params.extend(kinds)
        if direction:
            where.append("direction=?")
            params.append(direction)
        rows = await self.query(f"SELECT ts, direction, kind, topic, data FROM raw_frames WHERE {' AND '.join(where)} "
                                "ORDER BY ts DESC, id DESC LIMIT ?", (*params, limit))
        for r in rows:
            data = bytes(r.pop("data"))
            try:
                r["message"] = json.loads(data)
            except ValueError:
                r["hex"] = data.hex()
        return rows

    async def stats(self) -> dict[str, Any]:
        def work() -> dict[str, Any]:
            out: dict[str, Any] = {"path": self.path}
            with self._lock:
                for t in ("devices", "samples", "events", "config_history", "rollup_hourly", "raw_frames"):
                    out[t] = self.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                r = self.conn.execute("SELECT MIN(ts), MAX(ts) FROM samples").fetchone()
                out["first_sample"], out["last_sample"] = r[0], r[1]
                r = self.conn.execute("SELECT MIN(hour), MAX(hour) FROM rollup_hourly").fetchone()
                out["first_hour"], out["last_hour"] = r[0], r[1]
                out["schema"] = self.conn.execute("PRAGMA user_version").fetchone()[0]
                pages = self.conn.execute("PRAGMA page_count").fetchone()[0]
                size = self.conn.execute("PRAGMA page_size").fetchone()[0]
                out["size_bytes"] = pages * size
            return out

        return await asyncio.to_thread(work)

    # ----- maintenance -----

    async def prune(self, samples_days: float = 0, events_days: float = 0, raw_days: float = 0) -> dict[str, int]:
        now = time.time()

        def work() -> dict[str, int]:
            out = {}
            with self._lock:
                for table, days in (("samples", samples_days), ("events", events_days), ("raw_frames", raw_days)):
                    if days > 0:
                        cur = self.conn.execute(f"DELETE FROM {table} WHERE ts < ?",
                                                (now - days * 86400,))
                        out[table] = cur.rowcount
                self.conn.commit()
            return out

        return await asyncio.to_thread(work)

    async def vacuum(self) -> None:
        def work() -> None:
            with self._lock:
                self.conn.execute("VACUUM")

        await asyncio.to_thread(work)

    async def backup(self, dest: str | Path) -> None:
        """A consistent copy while wattwatch keeps writing."""
        await self.flush()

        def work() -> None:
            target = sqlite3.connect(str(dest))
            with self._lock:
                self.conn.backup(target)
            target.close()

        await asyncio.to_thread(work)

    def iter_samples_sync(self, device_id: str | None, start: float, end: float,
                          chunk: int = 2000) -> Iterator[dict[str, Any]]:
        """Every reading in a range, oldest first, read with its own connection (for exports)."""
        own = self.path != ":memory:"
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True) if own else self.conn
        conn.row_factory = sqlite3.Row
        try:
            last_id = 0
            while True:
                if device_id:
                    rows = conn.execute("SELECT * FROM samples WHERE id>? AND device_id=? AND ts>=? AND ts<=? "
                                        "ORDER BY id LIMIT ?", (last_id, device_id, start, end, chunk)).fetchall()
                else:
                    rows = conn.execute("SELECT * FROM samples WHERE id>? AND ts>=? AND ts<=? ORDER BY id LIMIT ?",
                                        (last_id, start, end, chunk)).fetchall()
                if not rows:
                    return
                for r in rows:
                    yield row_reading(r)
                last_id = rows[-1]["id"]
        finally:
            if own:
                conn.close()

