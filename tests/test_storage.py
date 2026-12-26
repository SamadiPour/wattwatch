"""Storage: readings in and out, hourly rollups (energy from counters and from power, time without grid),
daily energy, bucketed history, settings history, exports and pruning."""

from __future__ import annotations

import json
import sqlite3
import time

import pytest

from wattwatch.storage import export as ex
from wattwatch.storage.db import Database, local_midnight, nice_bucket
from wattwatch.storage.rollup import catch_up, hour_start, rollup
from wattwatch.storage.schema import MEASUREMENTS

HOUR = 3600


def reading(ts: float, **values) -> dict:
    base = {"ts": ts, "source": "poll", "inverter_state": "grid_mode", "charge_stage": "not_charging",
            "faults": [], "alarms": [], "fault_code": 0, "alarm_code": 0, "problem": False,
            "grid_voltage": 230.0, "grid_power": 500, "load_power": 480, "battery_power": 0, "battery_soc": 100,
            "pv_total_power": 0, "grid_import_total": 100.0, "output_energy_total": 90.0}
    return base | values


@pytest.fixture
async def db(tmp_path):
    d = Database(tmp_path / "w.db")
    await d.open()
    yield d
    await d.close()


async def test_reading_round_trip_and_columns(db):
    r = reading(1000.0, faults=["Overload failure"], problem=True, bms_temperature=23.4)
    db.add_sample("inverter", r)
    await db.flush()
    back = await db.latest("inverter")
    assert back["faults"] == ["Overload failure"] and back["problem"] is True
    assert back["bms_temperature"] == 23.4 and back["grid_power"] == 500
    assert "pv1_voltage" not in back  # no value stored: left out, like a live reading
    cols = {row[1] for row in db.conn.execute("PRAGMA table_info(samples)")}
    assert set(MEASUREMENTS) <= cols
    assert "float_charge_voltage" not in cols  # settings live in config_history


async def test_last_full_capacity_skips_the_marker_and_has_no_age_limit(db):
    assert await db.last_full_capacity("inverter") is None
    now = time.time()
    db.add_sample("inverter", reading(now - 400 * 86400, bms_full_capacity=102.0))
    db.add_sample("inverter", reading(now - 600, bms_full_capacity=655.26))  # stored by a version before 0.7.2
    db.add_sample("inverter", reading(now))
    await db.flush()
    assert await db.last_full_capacity("inverter") == 102.0


async def test_new_register_gets_its_column_on_open(tmp_path):
    path = tmp_path / "old.db"
    d = Database(path)
    await d.open()
    await d.close()
    conn = sqlite3.connect(path)
    conn.execute("ALTER TABLE samples DROP COLUMN fan_speed")  # as if the database predates that register
    conn.commit()
    conn.close()
    d = Database(path)
    await d.open()
    assert "fan_speed" in {row[1] for row in d.conn.execute("PRAGMA table_info(samples)")}
    await d.close()


async def test_new_hourly_value_is_filled_from_stored_readings(tmp_path):
    path = tmp_path / "old.db"
    hour = hour_start(time.time()) - 5 * HOUR
    d = Database(path)
    await d.open()
    for i, fan in enumerate((20, 40, 60)):
        d.add_sample("inverter", reading(hour + i * 60, fan_speed=fan))
    d.add_sample("other", reading(hour + 60, fan_speed=99))
    d.add_sample("inverter", reading(hour + HOUR, fan_speed=0))
    await d.flush()
    await catch_up(d)
    await d.close()
    conn = sqlite3.connect(path)
    for s in ("avg", "min", "max"):  # as if the database predates the fan's summaries
        conn.execute(f"ALTER TABLE rollup_hourly DROP COLUMN fan_speed_{s}")
    conn.execute("INSERT INTO rollup_hourly (device_id, hour, n, load_power_avg) VALUES ('inverter', ?, 9, 400)",
                 (hour - 99 * HOUR,))  # an hour whose readings are pruned
    conn.commit()
    conn.close()
    d = Database(path)
    await d.open()
    rows = await d.query("SELECT fan_speed_avg AS a, fan_speed_min AS lo, fan_speed_max AS hi, load_power_avg AS w "
                         "FROM rollup_hourly WHERE device_id='inverter' ORDER BY hour")
    assert [(r["a"], r["lo"], r["hi"]) for r in rows] == [(None, None, None), (40, 20, 60), (0, 0, 0)]
    assert rows[0]["w"] == 400  # the rest of a summary stays
    long = await d.history("inverter", hour - 40 * 86400, time.time(), 500, ["load_power", "fan_speed"])
    assert long["source"] == "hourly"
    await d.close()


async def test_rollup_energy_outage_and_daily(db):
    hour = int(local_midnight(1) + 10 * HOUR)  # yesterday 10:00 local
    # Two hours at one reading a minute. In the first hour the grid is down for 30 minutes (minutes 10-39):
    # the battery carries 600 W; the import counter does not move then.
    imp, out = 100.0, 90.0
    for i in range(120):
        ts = hour + i * 60
        off = 10 <= i < 40
        r = reading(ts, grid_voltage=0.0 if off else 230.0, grid_power=0 if off else 500,
                    battery_power=600 if off else 0, grid_import_total=round(imp, 2),
                    output_energy_total=round(out, 2))
        db.add_sample("inverter", r)
        imp += 0 if off else 500 / 60 / 1000
        out += 480 / 60 / 1000
    await db.flush()
    assert await rollup(db, "inverter", hour, hour + 2 * HOUR - 1) == 2
    first = (await db.query("SELECT * FROM rollup_hourly WHERE hour=?", (hour,)))[0]
    assert first["n"] == 60
    assert first["grid_off_s"] == pytest.approx(30 * 60)
    assert first["battery_discharge_wh"] == pytest.approx(300, rel=0.05)  # 600 W for 30 min
    assert first["battery_charge_wh"] == 0
    # counter: 59 steps of the first hour's readings, 29 of them on grid at 500 W/min
    assert first["grid_import_kwh"] == pytest.approx(29 * 500 / 60 / 1000, abs=0.011)
    assert first["grid_power_min"] == 0 and first["grid_power_max"] == 500
    second = (await db.query("SELECT * FROM rollup_hourly WHERE hour=?", (hour + HOUR,)))[0]
    assert second["grid_off_s"] == 0
    assert second["grid_import_kwh"] == pytest.approx(60 * 500 / 60 / 1000, abs=0.011)  # from the last reading before

    days = await db.daily("inverter", 3)
    day = days[-1] if days[-1]["samples"] else days[-2]
    assert day["grid_off_s"] == pytest.approx(30 * 60)
    assert day["grid_import_kwh"] == pytest.approx(first["grid_import_kwh"] + second["grid_import_kwh"], abs=0.002)
    assert day["battery_discharge_kwh"] == pytest.approx(0.3, rel=0.05)
    assert day["soc_min"] == 100


async def test_counter_reset_and_long_gap(db):
    hour = hour_start(time.time() - 30 * HOUR)
    db.add_sample("inverter", reading(hour + 60, grid_import_total=50.0))
    db.add_sample("inverter", reading(hour + 120, grid_import_total=50.5))
    # 10 hours later: longer than COUNTER_GAP, so the gap's energy is not put into one hour
    later = hour + 10 * HOUR
    db.add_sample("inverter", reading(later + 60, grid_import_total=60.0))
    db.add_sample("inverter", reading(later + 120, grid_import_total=60.2))
    # the counter went back (reset): only this hour's own movement counts
    db.add_sample("inverter", reading(later + HOUR + 60, grid_import_total=1.0))
    db.add_sample("inverter", reading(later + HOUR + 120, grid_import_total=1.3))
    await db.flush()
    assert await catch_up(db) >= 3
    rows = {r["hour"]: r for r in await db.query("SELECT hour, grid_import_kwh FROM rollup_hourly")}
    assert rows[hour]["grid_import_kwh"] == pytest.approx(0.5)
    assert rows[later]["grid_import_kwh"] == pytest.approx(0.2)
    assert rows[later + HOUR]["grid_import_kwh"] == pytest.approx(0.3)


async def test_history_buckets_and_source(db):
    now = time.time()
    start = now - 6 * HOUR
    for i in range(6 * 60):
        db.add_sample("inverter", reading(start + i * 60, load_power=400 + i % 10))
    await db.flush()
    await rollup(db, "inverter", start, now)
    short = await db.history("inverter", now - HOUR, now, 60, ["load_power", "pv1_voltage", "nope"])
    assert short["source"] == "samples" and short["bucket"] == 60
    assert short["fields"] == ["load_power", "pv1_voltage"]
    assert all(r["load_power_min"] <= r["load_power"] <= r["load_power_max"] for r in short["rows"])
    long = await db.history("inverter", now - 30 * 86400, now, 500, ["load_power", "battery_soc"])
    assert long["source"] == "hourly" and long["bucket"] >= HOUR
    assert sum(r["n"] for r in long["rows"]) == 6 * 60
    mixed = await db.history("inverter", now - 30 * 86400, now, 500, ["load_power", "pv1_voltage"])
    assert mixed["source"] == "samples"  # pv1_voltage has no rollup
    assert nice_bucket(86400, 600) == 300 and nice_bucket(10, 600) == 1


async def test_settings_stored_only_on_change(db):
    s = {"float_charge_voltage": 54.0, "output_priority": "GPB"}
    assert await db.add_config("inverter", "settings", s, 1.0)
    assert not await db.add_config("inverter", "settings", dict(s), 2.0)
    assert await db.add_config("inverter", "settings", s | {"float_charge_voltage": 53.6}, 3.0)
    rows = await db.config("inverter", "settings")
    assert [r["data"]["float_charge_voltage"] for r in rows] == [53.6, 54.0]


async def test_exports(db, tmp_path):
    now = time.time()
    for i in range(3):
        db.add_sample("inverter", reading(now - 300 + i * 60, faults=["A", "B"] if i == 2 else []))
    await db.add_event("inverter", now - 100, "grid", "warning", "Grid lost: running on battery", {"at": {"x": 1}})
    await db.add_config("inverter", "settings", {"float_charge_voltage": 54.0}, now - 50)
    text = "".join(await ex.export(db, "csv", "samples", "inverter", now - 3600, now + 1))
    lines = text.splitlines()
    assert lines[0].startswith("time,ts,device_id,source,inverter_state") and len(lines) == 4
    assert "A; B" in lines[3]
    jl = [json.loads(x) for x in "".join(await ex.export(db, "jsonl", "samples")).splitlines()]
    assert len(jl) == 3 and jl[0]["grid_power"] == 500
    lp = "".join(await ex.export(db, "influx", "samples"))
    assert lp.startswith("inverter,device=inverter ") and 'inverter_state="grid_mode"' in lp
    events = "".join(await ex.export(db, "csv", "events"))
    assert "Grid lost" in events
    settings = json.loads("".join(await ex.export(db, "json", "settings", "inverter")))
    assert settings[0]["float_charge_voltage"] == 54.0
    with pytest.raises(ValueError):
        await ex.export(db, "influx", "events")
    with pytest.raises(ValueError):
        await ex.export(db, "csv", "daily")  # needs a device
    assert await ex.export(db, "sqlite", path=tmp_path / "copy.db") == 3
    assert sqlite3.connect(tmp_path / "copy.db").execute("SELECT COUNT(*) FROM samples").fetchone()[0] == 3


async def test_prune_keeps_rollups(db):
    old = time.time() - 40 * 86400
    db.add_sample("inverter", reading(old))
    db.add_sample("inverter", reading(time.time() - 60))
    await db.flush()
    await rollup(db, "inverter", old, old)
    assert (await db.prune(30, 0)) == {"samples": 1}
    st = await db.stats()
    assert st["samples"] == 1 and st["rollup_hourly"] == 1


async def test_import_round_trip_and_influx_sink(db, tmp_path):
    from types import SimpleNamespace

    from wattwatch.config import Influx
    from wattwatch.core.bus import Bus
    from wattwatch.sinks.influx import InfluxSink

    now = time.time()
    for i in range(3):
        db.add_sample("inverter", reading(now - 300 + i * 60, faults=["A"] if i else []))
    out = tmp_path / "x.csv"
    await ex.export(db, "csv", "samples", path=out)
    back = list(ex.read_file(out))
    assert len(back) == 3 and back[0][0] == "inverter" and back[1][1]["faults"] == ["A"]
    assert back[0][1]["grid_power"] == 500 and isinstance(back[0][1]["grid_power"], int)
    jl = tmp_path / "x.jsonl"
    await ex.export(db, "jsonl", "samples", path=jl)
    assert [r["ts"] for _, r in ex.read_file(jl)] == [r["ts"] for _, r in back]

    sink = InfluxSink(SimpleNamespace(bus=Bus()), Influx(measurement="inv"))
    sink._on_reading(("inverter", reading(now)))
    sink._on_event(("inverter", "grid", 'Grid "lost"', {"severity": "warning"}))
    assert sink.buffer[0].startswith("inv,device=inverter ") and "grid_power=500.0" in sink.buffer[0]
    assert sink.buffer[1].startswith("inv_events,device=inverter,kind=grid,severity=warning ")
    sink.enabled = False
    sink._on_reading(("inverter", reading(now)))
    assert len(sink.buffer) == 2
