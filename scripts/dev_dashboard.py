"""Run the dashboard against a simulated inverter, for development and screenshots. Not for production.

    python scripts/dev_dashboard.py [--days 42] [--port 8090] [--data /tmp/wattwatch-dev]

Seeds the database with synthetic history (a house load with a daily rhythm, a power cut about every other
day carried by the battery, then the battery recharging), then starts wattwatch with the web dashboard and a
fake stick (from tests/fakes.py) whose registers keep changing. Every value is made up.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import random
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "tests")]

from fakes import FakeStick, RegisterBank  # noqa: E402

from wattwatch import config  # noqa: E402
from wattwatch.core.app import App  # noqa: E402
from wattwatch.protocol import registers  # noqa: E402
from wattwatch.storage.db import Database  # noqa: E402
from wattwatch.storage.rollup import catch_up  # noqa: E402

SETTINGS = {"constant_charge_voltage": 54.0, "float_charge_voltage": 54.0, "back_to_grid_voltage": 49.6,
            "back_to_battery_voltage": 53.2, "grid_low_voltage": 185, "grid_high_voltage": 264,
            "output_priority": "GPB", "operating_mode": "UPS", "charging_priority": "PNG",
            "ac_charging_current": "20A"}


class House:
    """A made-up house: load with a daily rhythm, cuts of 1.5-2.5 h about every other day."""

    def __init__(self, start: float, seed: int = 7) -> None:
        self.rng = random.Random(seed)
        self.soc = 100.0
        self.counters = {"grid_import_total": 0.0, "output_energy_total": 0.0}
        self.cuts: list[tuple[float, float]] = []
        day = start - start % 86400
        while day < time.time() + 86400:
            if self.rng.random() < 0.55:
                begin = day + self.rng.uniform(5.5, 9) * 3600
                self.cuts.append((begin, begin + self.rng.uniform(1.4, 2.6) * 3600))
            day += 86400

    def grid_off(self, t: float) -> bool:
        return any(a <= t < b for a, b in self.cuts)

    def reading(self, t: float, dt: float) -> dict:
        hour = time.localtime(t).tm_hour + time.localtime(t).tm_min / 60
        load = 380 + 260 * math.exp(-((hour - 20.5) ** 2) / 6) + 160 * math.exp(-((hour - 8) ** 2) / 3)
        load = max(120.0, load + self.rng.gauss(0, 35))
        off = self.grid_off(t)
        if off:
            battery = load / 0.93
            self.soc = max(12.0, self.soc - battery * dt / 3600 / 5220 * 100)
            grid = 0.0
        else:
            battery = -min(900.0, (100 - self.soc) * 60) if self.soc < 99.5 else 0.0
            self.soc = min(100.0, self.soc - battery * 0.95 * dt / 3600 / 5220 * 100)
            grid = load / 0.96 - battery
        self.counters["grid_import_total"] += grid * dt / 3.6e6
        self.counters["output_energy_total"] += load * dt / 3.6e6
        volts = 0.0 if off else 226 + self.rng.gauss(0, 2.5)
        return {
            "ts": round(t, 1), "source": "poll", "inverter_state": "battery_mode" if off else "grid_mode",
            "charge_stage": "constant_voltage" if battery < -5 else "not_charging",
            "faults": [], "alarms": [], "fault_code": 0, "alarm_code": 0, "problem": False,
            "grid_voltage": round(volts, 1), "grid_frequency": 0.0 if off else round(50 + self.rng.gauss(0, .03), 2),
            "grid_power": round(grid), "grid_current": round(grid / 228, 2),
            "load_power": round(load), "load_voltage": 229.5, "load_frequency": 50.0,
            "load_apparent_power": round(load * 1.06), "load_percentage": round(load / 6500 * 100, 1),
            "output_power": round(load * 0.96), "output_voltage": 229.8, "output_frequency": 50.0,
            "output_current": round(load / 230, 2),
            "battery_voltage": round(50 + self.soc / 25 + (-0.6 if battery > 5 else 0.4 if battery < -5 else 0), 1),
            "battery_power": round(battery), "battery_current": round(battery / 52, 1),
            "battery_soc": round(self.soc), "bms_soc": round(self.soc), "bms_voltage": 53.0,
            "bms_temperature": round(23 + abs(battery) / 400 + self.rng.gauss(0, .3), 1),
            "inverter_temperature": round(36 + load / 120 + self.rng.gauss(0, .5), 1),
            "ambient_temperature": round(30 + load / 300, 1), "pv_temperature": 35.0, "charger_temperature": 25.0,
            "pv_total_power": 0, "pv_total_voltage": 4.8, "pv_energy_total_all": 0.0,
            "grid_import_total": round(self.counters["grid_import_total"], 2),
            "output_energy_total": round(self.counters["output_energy_total"], 2),
            "grid_feed_in_total": 0.0, **SETTINGS,
        }


def encode(reading: dict) -> dict[int, int]:
    """Register words for a reading (the inverse of registers.decode, for the fake stick)."""
    words: dict[int, int] = {}
    for reg in registers.REGISTERS:
        v = reading.get(reg.key)
        if v is None:
            continue
        raw = round(v / reg.scale)
        if reg.words == 2:
            raw &= 0xFFFFFFFF
            words[reg.address], words[reg.address + 1] = raw >> 16, raw & 0xFFFF
        else:
            words[reg.address] = raw & 0xFFFF
    words[registers.STATE_ADDR] = {v: k for k, v in registers.STATES.items()}[reading["inverter_state"]]
    words[registers.CHARGE_STAGE_ADDR] = {v: k for k, v in registers.CHARGE_STAGES.items()}[reading["charge_stage"]]
    for a in (registers.FAULT1_ADDR, registers.FAULT2_ADDR, registers.ALARM1_ADDR, registers.ALARM2_ADDR):
        words[a] = 0
    for s in registers.ENUM_SETTINGS:
        words[s.address] = {v: k for k, v in s.options.items()}[reading[s.key]]
    for k in ("today", "month", "year"):  # rough "today/month/year" counters from the totals
        for total, key in (("grid_import_total", f"grid_import_{k}"), ("output_energy_total", f"output_energy_{k}")):
            reg = registers.BY_KEY[key]
            raw = int(reading[total] / {"today": 40, "month": 2, "year": 1}[k] / reg.scale)
            words[reg.address], words[reg.address + 1] = raw >> 16, raw & 0xFFFF
    return words


async def seed(data: Path, days: float, house: House, step: float = 60.0) -> float:
    db = Database(data / "wattwatch.db")
    await db.open()
    await db.upsert_device("inverter", "inverter", "1235856371187654656", "80250900000001")
    t = time.time() - days * 86400
    was_off = False
    while t < time.time() - step:
        r = house.reading(t, step)
        db.add_sample("inverter", r)
        off = house.grid_off(t)
        if off != was_off:
            if off:
                await db.add_event("inverter", t, "grid", "warning", "Grid lost: running on battery",
                                   {"at": {k: r[k] for k in ("inverter_state", "grid_voltage", "load_power",
                                                             "battery_soc", "battery_power")}})
            else:
                gone = next((b - a for a, b in house.cuts if a <= t - step < b + step), 0.0)
                await db.add_event("inverter", t, "grid", "info", f"Grid back after {round(gone / 60)} min",
                                   {"outage_s": round(gone), "at": {k: r[k] for k in ("grid_voltage", "battery_soc")}})
            was_off = off
        if len(db._pending) > 5000:
            await db.flush()
        t += step
    await db.add_config("inverter", "settings", {**SETTINGS, "float_charge_voltage": 53.6}, time.time() - days * 86400)
    await db.add_config("inverter", "settings", SETTINGS, time.time() - days * 43200)
    await db.flush()
    print(f"rolled up {await catch_up(db)} hours")
    await db.close()
    return t


async def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=float, default=42)
    p.add_argument("--port", type=int, default=8090)
    p.add_argument("--data", default="/tmp/wattwatch-dev")
    args = p.parse_args()
    data = Path(args.data)
    shutil.rmtree(data, ignore_errors=True)
    data.mkdir(parents=True)
    house = House(time.time() - args.days * 86400)
    await seed(data, args.days, house)

    cfg = config.Config(data_dir=str(data))
    cfg.server = config.Server(listen="127.0.0.1:0", tls=False)
    cfg.poll = config.Poll(interval=5, medium_every=5, slow_every=30, settle_seconds=1)
    cfg.devices = [config.Device("*", "inverter")]
    cfg.web = config.Web(enabled=True, listen=f"127.0.0.1:{args.port}", token="dev")
    app = App(cfg)
    await app.start()
    bank = RegisterBank(encode(house.reading(time.time(), 5)))
    stick = FakeStick(app.server.port, bank, tls=False)
    await stick.start()
    print(f"dashboard: http://127.0.0.1:{args.port}/  (token: dev)")
    try:
        while True:
            await asyncio.sleep(5)
            bank.words.update(encode(house.reading(time.time(), 5)))
    finally:
        await stick.close()
        await app.stop()


if __name__ == "__main__":
    asyncio.run(main())
