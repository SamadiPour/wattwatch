"""Exports and imports.

Formats: csv, jsonl, json, influx (InfluxDB line protocol, for backfilling), parquet (needs pyarrow:
wattwatch[parquet]) and sqlite (a consistent copy of the whole database); the last two only to a file.
Tables: samples (every reading), events, daily (per-day energy and extremes), settings (the inverter's
settings, one row per change). `read_file` reads csv, jsonl and json exports of readings back (wattwatch import).
Adapted from packwatch's exports (SamadiPour/packwatch, MIT).
"""

from __future__ import annotations

import asyncio
import csv
import datetime as dt
import io
import json
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from .db import Database
from .schema import MEASUREMENTS

FORMATS = ("csv", "jsonl", "json", "influx", "parquet", "sqlite")
TABLES = ("samples", "events", "daily", "settings")
CSV_COLUMNS = ("time", "ts", "device_id", "source", "inverter_state", "charge_stage", "faults", "alarms",
               "fault_code", "alarm_code", "problem", *MEASUREMENTS)


def iso(ts: float, utc: bool = False) -> str:
    return dt.datetime.fromtimestamp(ts, dt.UTC if utc else None).isoformat(timespec="seconds")


def _csv_line(values: Iterable[Any]) -> str:
    buf = io.StringIO()
    csv.writer(buf, lineterminator="\n").writerow(["" if v is None else v for v in values])
    return buf.getvalue()


def flat(r: dict[str, Any], utc: bool = False) -> dict[str, Any]:
    d = dict(r)
    d["time"] = iso(r["ts"], utc)
    for k in ("faults", "alarms"):
        if isinstance(d.get(k), list):
            d[k] = "; ".join(d[k])
    if d.get("problem") is not None:
        d["problem"] = int(d["problem"])
    return d


def samples_csv(rows: Iterable[dict[str, Any]], utc: bool = False) -> Iterator[str]:
    yield _csv_line(CSV_COLUMNS)
    for r in rows:
        d = flat(r, utc)
        yield _csv_line(d.get(c) for c in CSV_COLUMNS)


def samples_jsonl(rows: Iterable[dict[str, Any]]) -> Iterator[str]:
    for r in rows:
        yield json.dumps(r, separators=(",", ":"), default=str) + "\n"


def samples_json(rows: Iterable[dict[str, Any]]) -> Iterator[str]:
    yield "["
    first = True
    for r in rows:
        yield ("" if first else ",") + "\n" + json.dumps(r, separators=(",", ":"), default=str)
        first = False
    yield "\n]\n"


def _lp_escape(v: str) -> str:
    return v.replace(",", r"\,").replace(" ", r"\ ").replace("=", r"\=")


def influx_line(r: dict[str, Any], measurement: str = "inverter") -> str:
    fields: list[str] = [f"{k}={float(r[k])}" for k in MEASUREMENTS if r.get(k) is not None]
    for k in ("inverter_state", "charge_stage"):
        if r.get(k) is not None:
            fields.append(f'{k}="{r[k]}"')
    for k in ("fault_code", "alarm_code"):
        if r.get(k) is not None:
            fields.append(f"{k}={int(r[k])}i")
    if r.get("problem") is not None:
        fields.append(f"problem={'true' if r['problem'] else 'false'}")
    if not fields:
        return ""
    return f"{_lp_escape(measurement)},device={_lp_escape(r['device_id'])} {','.join(fields)} {int(r['ts'] * 1e9)}\n"


def samples_influx(rows: Iterable[dict[str, Any]], measurement: str = "inverter") -> Iterator[str]:
    for r in rows:
        if line := influx_line(r, measurement):
            yield line


def table_rows_csv(rows: list[dict[str, Any]], utc: bool = False) -> Iterator[str]:
    if not rows:
        return
    cols = list(rows[0].keys())
    if "ts" in cols:
        cols = ["time", *cols]
    yield _csv_line(cols)
    for r in rows:
        r = dict(r)
        if "ts" in r:
            r["time"] = iso(r["ts"], utc)
        yield _csv_line(json.dumps(r[c]) if isinstance(r.get(c), dict | list) else r.get(c) for c in cols)


async def export(db: Database, fmt: str, table: str = "samples", device_id: str | None = None,
                 start: float = 0, end: float | None = None, path: str | Path | None = None,
                 utc: bool = False, measurement: str = "inverter") -> Iterator[str] | int:
    """For text formats without a path: an iterator of text chunks. With a path: the row count written."""
    end = end or time.time() + 1
    if fmt not in FORMATS:
        raise ValueError(f"format must be one of {', '.join(FORMATS)}")
    if table not in TABLES:
        raise ValueError(f"table must be one of {', '.join(TABLES)}")
    await db.flush()
    if fmt == "sqlite":
        if not path:
            raise ValueError("sqlite export needs an output path")
        await db.backup(path)
        return (await db.stats())["samples"]
    if fmt == "parquet":
        if not path or table != "samples":
            raise ValueError("parquet export is for readings, to a file (-o)")
        return await asyncio.to_thread(write_parquet, db.iter_samples_sync(device_id, start, end), path, utc)
    if table == "samples":
        rows = db.iter_samples_sync(device_id, start, end)
        chunks = {"csv": lambda: samples_csv(rows, utc), "jsonl": lambda: samples_jsonl(rows),
                  "json": lambda: samples_json(rows), "influx": lambda: samples_influx(rows, measurement)}[fmt]()
    else:
        if fmt == "influx":
            raise ValueError("influx export is for samples only")
        if table == "events":
            data = list(reversed(await db.events(device_id, start, end, limit=10_000_000)))
        elif not device_id:
            raise ValueError(f"{table} export needs a device")
        elif table == "daily":
            data = [d for d in await db.daily(device_id, days=int((end - start) / 86400) + 1)]
        else:
            data = [{"ts": c["ts"], **c["data"]} for c in reversed(await db.config(device_id, "settings", 100000))
                    if start <= c["ts"] <= end]
        if fmt == "csv":
            chunks = table_rows_csv(data, utc)
        elif fmt == "jsonl":
            chunks = (json.dumps(r, default=str) + "\n" for r in data)
        else:
            chunks = iter([json.dumps(data, default=str, indent=1)])
    if path is None:
        return chunks

    def write() -> int:
        n = 0
        with open(path, "w", newline="", encoding="utf-8") as f:
            for c in chunks:
                f.write(c)
                n += 1
        return n - (1 if fmt == "csv" and table == "samples" else 0)

    return await asyncio.to_thread(write)


def write_parquet(rows: Iterable[dict[str, Any]], path: str | Path, utc: bool = False) -> int:
    """Readings to a zstd-compressed Parquet file, one typed column per value. Needs pyarrow."""
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError as e:
        raise ValueError("Parquet export needs pyarrow: pip install 'wattwatch[parquet]'") from e
    writer = None
    n = 0
    batch: list[dict[str, Any]] = []

    def flush() -> None:
        nonlocal writer
        if not batch:
            return
        table = pa.Table.from_pylist(batch)
        if writer is None:
            writer = pq.ParquetWriter(str(path), table.schema, compression="zstd")
        writer.write_table(table.cast(writer.schema))
        batch.clear()

    for r in rows:
        d = flat(r, utc)
        d["time"] = dt.datetime.fromtimestamp(r["ts"], dt.UTC)
        batch.append({c: d.get(c) for c in CSV_COLUMNS})
        n += 1
        if len(batch) >= 50000:
            flush()
    flush()
    if writer:
        writer.close()
    return n


def _num(v: Any) -> float | int | None:
    if v in ("", None):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return int(f) if f.is_integer() and abs(f) < 1e15 else f


def read_file(path: str | Path) -> Iterator[tuple[str | None, dict[str, Any]]]:
    """(device id, reading) from a wattwatch export of readings: CSV, JSON Lines or a JSON array."""
    p = Path(path)
    text = p.read_text(encoding="utf-8")
    if p.suffix == ".csv":
        for row in csv.DictReader(io.StringIO(text)):
            ts = _num(row.get("ts"))
            if ts is None and row.get("time"):
                ts = dt.datetime.fromisoformat(row["time"]).timestamp()
            r: dict[str, Any] = {"ts": float(ts or 0), "source": row.get("source") or "import"}
            for k in ("inverter_state", "charge_stage"):
                if row.get(k):
                    r[k] = row[k]
            for k in ("faults", "alarms"):
                if k in row:
                    r[k] = [x.strip() for x in (row[k] or "").split(";") if x.strip()]
            for k in ("fault_code", "alarm_code", *MEASUREMENTS):
                if (v := _num(row.get(k))) is not None:
                    r[k] = v
            if row.get("problem") not in ("", None):
                r["problem"] = row["problem"] in ("1", "true", "True")
            yield row.get("device_id") or None, r
        return
    lines = [line for line in text.splitlines() if line.strip()]
    items = json.loads(text) if p.suffix == ".json" else [json.loads(line) for line in lines]
    for item in items:
        item = dict(item)
        yield item.pop("device_id", None), item
