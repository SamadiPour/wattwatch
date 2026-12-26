"""A simulated inverter and stick, for `wattwatch demo` and development. Every value is made up.

House: a load with a daily rhythm and a power cut about every other day, carried by the battery.
SimStick: connects to wattwatch like the real stick (MQTT, plain TCP for the demo), answers wattwatch's
reads from a register bank and sends the periodic upload, all read-only.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import math
import random
import re
import time
from pathlib import Path

from .core.events import duration, settings_diff, settings_of
from .protocol import modbus, registers, stick
from .storage.db import Database
from .storage.rollup import catch_up
from .transports import mqtt as m

STICK_ID = "1235856371187654656"
STICK_PASSWORD = "0123456789abcdef0123456789abcdef"
PREFIX = f"/sys/1_18ec3b61229/{STICK_ID}/"
SERIAL = "80250900000001"

SETTINGS = {"constant_charge_voltage": 54.0, "float_charge_voltage": 54.0, "back_to_grid_voltage": 49.6,
            "back_to_battery_voltage": 53.2, "grid_low_voltage": 185, "grid_high_voltage": 264,
            "output_priority": "GPB", "operating_mode": "UPS", "charging_priority": "PNG",
            "ac_charging_current": "20A", "battery_low_voltage": 48.0, "battery_shutdown_voltage": 43.2,
            "equalization_voltage": 58.4, "equalization_time": 0, "equalization_delay": 120,
            "equalization_interval": 30, "dual_output_cutoff_voltage": 48.0, "feed_in_power": 6.0,
            "output_voltage_setting": "230V", "output_frequency_setting": "50Hz", "max_charging_current": "100A",
            "battery_type": "LiFePO4", "equalization": "off", "equalize_now": "off", "dual_output_time": "off",
            "bms_protocol": "Voltronic", "bms_id": "auto", "shutdown_soc": "20%", "back_to_battery_soc": "90%",
            "back_to_grid_soc": "50%", "charging_off": "off", "screen_auto_off": "on",
            "overtemperature_restart": "on", "overload_restart": "on", "overload_bypass": "off",
            "power_saving": "off", "soft_start_after_relay": "off", "battery_open_alarm": "off",
            "feed_in_mode": "off", "buzzer_muted": "off", "return_to_main_screen": "on", "input_change_warning": "on",
            "max_discharging_current": "off"}


class House:
    """A made-up house: load with a daily rhythm, cuts of 1.5-2.5 h on about every other morning (local time)."""

    def __init__(self, start: float, seed: int = 7) -> None:
        self.rng = random.Random(seed)
        self.soc = 100.0
        self.counters = {"grid_import_total": 0.0, "output_energy_total": 0.0}
        self.cuts: list[tuple[float, float]] = []
        lt = time.localtime(start)
        day = start - (lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec)  # local midnight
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
            "fan_speed": min(100, round(load / 9)),
            "pv_total_power": 0, "pv_total_voltage": 4.8, "pv_energy_total_all": 0.0,
            "grid_import_total": round(self.counters["grid_import_total"], 2),
            "output_energy_total": round(self.counters["output_energy_total"], 2),
            "grid_feed_in_total": 0.0, **SETTINGS,
            "bms_charge_current_limit": 1.0 if self.soc >= 99.5 else 50.0, "bms_discharge_current_limit": 100.0,
            "bms_soc_realtime": round(self.soc), "bms_cell_temperature_max": 23.0,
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
        label, raw = reading[s.key], {v: k for k, v in s.options.items()}
        words[s.address] = raw[label] if label in raw else int(re.sub(r"\D", "", label))
    serial = SERIAL.encode().ljust(2 * registers.SERIAL_WORDS, b"\0")
    words.update({registers.SERIAL_ADDR + i: int.from_bytes(serial[2 * i:2 * i + 2], "big")
                  for i in range(registers.SERIAL_WORDS)})
    words.update({registers.PROTOCOL_ADDR: 1, registers.PROTOCOL_ADDR + 1: 6, registers.FIRMWARE_ADDR: 0x0100,
                  registers.FIRMWARE_ADDR + 1: 40})
    for k in ("today", "month", "year"):  # rough "today/month/year" counters from the totals
        for total, key in (("grid_import_total", f"grid_import_{k}"), ("output_energy_total", f"output_energy_{k}")):
            reg = registers.BY_KEY[key]
            raw = int(reading[total] / {"today": 40, "month": 2, "year": 1}[k] / reg.scale)
            words[reg.address], words[reg.address + 1] = raw >> 16, raw & 0xFFFF
    return words


async def seed(data: Path, days: float, house: House, step: float = 60.0) -> float:
    """Fill a new database with `days` of made-up history, one reading a minute."""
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
                await db.add_event("inverter", t, "grid", "info", f"Grid back after {duration(gone)}",
                                   {"outage_s": round(gone), "at": {k: r[k] for k in ("grid_voltage", "battery_soc")}})
            was_off = off
        if len(db._pending) > 5000:
            await db.flush()
        t += step
    # The settings as wattwatch reads them from the fake stick (which answers 0 for the unnamed registers), so
    # its first live read matches the stored history instead of adding a change.
    lo, hi = registers.SETTINGS_RANGE
    unnamed = {a: 0 for (start, count), _ in registers.SLOW for a in range(start, start + count) if lo <= a < hi}
    final = settings_of(registers.decode(unnamed | encode(r))) or SETTINGS
    first, changed = {**final, "float_charge_voltage": 53.6}, time.time() - days * 43200
    await db.add_config("inverter", "settings", first, time.time() - days * 86400)
    await db.add_config("inverter", "settings", final, changed)
    changes = settings_diff(first, final)  # as if changed from the vendor app half-way through
    await db.add_event("inverter", changed, "settings", "warning", "Inverter settings changed: " + "; ".join(changes),
                       {"changes": changes, "old": first, "new": final})
    await db.flush()
    await catch_up(db)
    await db.close()
    return t


class SimStick:
    """The stick's side of the protocol: answers passthrough reads (0x03 only) from `words`, uploads every
    `upload_every` seconds."""

    def __init__(self, port: int, words: dict[int, int], upload_every: float = 300.0) -> None:
        self.words = words
        self.upload_every = upload_every
        self.client = m.MqttClient("127.0.0.1", port, client_id=STICK_ID, username=STICK_ID,
                                   password=STICK_PASSWORD, keepalive=420, tls=False)
        self.client.on_message = self._on_message
        self._tasks: set[asyncio.Task] = set()

    def answer(self, frame: bytes) -> bytes:
        req = modbus.parse_read_request(frame)
        if req is None:  # anything but a read: Modbus exception 1
            body = bytes([frame[0], frame[1] | 0x80, 0x01])
            return body + modbus.crc16(body)
        slave, function, start, count = req
        data = b"".join(self.words.get(start + i, 0).to_bytes(2, "big") for i in range(count))
        body = bytes([slave, function, len(data)]) + data
        return body + modbus.crc16(body)

    async def start(self) -> None:
        await self.client.connect()
        await self.client.subscribe([PREFIX + stick.REQUEST_SUFFIX + "+"], qos=1)
        await self._up({"method": stick.METHOD_STICK_UP, "params": {"funcKey": stick.FUNC_STATUS, "data": {
            "networkConnectWay": "WLAN", "ssid": "demo", "signalStrength": -55, "deviceIdentifier": SERIAL,
            "dataUploadCycle": int(self.upload_every // 60) or 1}}})
        self._spawn(self._uploads())

    async def close(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        await self.client.close()

    def _spawn(self, coro) -> None:
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _up(self, message: dict) -> None:
        message.setdefault("deviceId", STICK_ID)
        await self.client.publish(PREFIX + stick.UP_SUFFIX, json.dumps(message), qos=1)

    async def _uploads(self) -> None:
        reads = [(0x0042, 0x08), (0x0050, 0x0E), (0x0080, 0x0C), (0x01B7, 0x10), (0x0221, 0x08)]
        while True:
            await asyncio.sleep(self.upload_every)
            content = [{"cmd": f.hex().upper(), "data": self.answer(f).hex()}
                       for f in (modbus.build_read(s, c) for s, c in reads)]
            await self._up({"method": stick.METHOD_UP, "params": {
                "mainDeviceId": "demo", "localDateTime": dt.datetime.now().isoformat(timespec="seconds"),
                "content": content}})

    def _on_message(self, topic: str, payload: bytes) -> None:
        self._spawn(self._handle(payload))

    async def _handle(self, payload: bytes) -> None:
        message = json.loads(payload)
        if message.get("method") != stick.METHOD_DOWN:
            return
        params = message["params"]
        content = [{"cmd": c, "data": self.answer(bytes.fromhex(c)).hex()} for c in params["cmds"]]
        await self._up({"method": stick.METHOD_UP, "params": {
            "mainDeviceId": "demo", "content": content, "executeId": params["executeId"],
            "localDateTime": dt.datetime.now().isoformat(timespec="seconds")}, "traceId": message.get("traceId")})


async def run_demo(data: Path, port: int, days: float = 14, listen: str = "127.0.0.1") -> None:
    """Seed `days` of history in `data`, then run wattwatch with the dashboard and a simulated stick."""
    from . import config
    from .core.app import App

    house = House(time.time() - days * 86400)
    await seed(data, days, house)
    cfg = config.Config(data_dir=str(data))
    cfg.server = config.Server(listen="127.0.0.1:0", tls=False)
    cfg.cloud = config.Cloud(mode="off")
    cfg.poll = config.Poll(interval=5, medium_every=30, slow_every=60, settle_seconds=1)
    cfg.devices = [config.Device("*", "inverter")]
    cfg.web = config.Web(enabled=True, listen=f"{listen}:{port}", auth="none")
    cfg.alerts = config.Alerts(on=[])
    app = App(cfg)
    await app.start()
    sim = SimStick(app.server.port, encode(house.reading(time.time(), 5)), upload_every=60)
    await sim.start()
    print(f"wattwatch demo: http://{listen}:{port}/  (simulated inverter, made-up data in {data})", flush=True)
    try:
        while True:
            await asyncio.sleep(5)
            sim.words.update(encode(house.reading(time.time(), 5)))
    finally:
        with contextlib.suppress(Exception):
            await sim.close()
        await app.stop()
