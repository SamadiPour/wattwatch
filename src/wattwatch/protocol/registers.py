"""Inverter register map: JSD Solar 3KU family (WattSeek / CVTE / MAXHUB hybrid inverters).

Addresses, scales, signedness and 16/32-bit widths follow the map used by the ESPHome JSDSolar project
as validated in dimagord/wattseek-wifi and wattseek-ble (MIT). 32-bit values are high word first.
Plain data, no I/O: the same table drives decoding, the read plan, the read-only guard's allowlist,
MQTT discovery and the Home Assistant integration.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Reg:
    key: str
    name: str
    address: int
    scale: float = 1.0
    signed: bool = False
    unit: str | None = None
    device_class: str | None = None
    state_class: str | None = "measurement"
    words: int = 1  # 1 = 16-bit, 2 = 32-bit (high word first)
    diagnostic: bool = False


def _energy(key: str, name: str, addr: int) -> Reg:
    return Reg(key, name, addr, 0.01, False, "kWh", "energy", "total_increasing", 2)


def _setting(key: str, name: str, addr: int, scale: float, unit: str) -> Reg:
    return Reg(key, name, addr, scale, False, unit, "voltage", None, 1, True)


REGISTERS: tuple[Reg, ...] = (
    # --- Grid ---------------------------------------------------------------
    Reg("grid_voltage", "Grid voltage", 0x0050, 0.1, False, "V", "voltage"),
    Reg("grid_current", "Grid current", 0x0051, 0.01, False, "A", "current"),
    Reg("grid_frequency", "Grid frequency", 0x0052, 0.01, False, "Hz", "frequency"),
    # The inverter reports grid power negative while importing; scale -1 makes import positive.
    Reg("grid_power", "Grid power", 0x0053, -1, True, "W", "power"),
    # --- Load (inverter output side) ----------------------------------------
    Reg("load_voltage", "Load voltage", 0x0058, 0.1, False, "V", "voltage"),
    Reg("load_current", "Load current", 0x0059, 0.01, False, "A", "current"),
    Reg("load_frequency", "Load frequency", 0x005A, 0.01, False, "Hz", "frequency"),
    Reg("load_power", "Load power", 0x005B, 1, True, "W", "power"),
    Reg("load_apparent_power", "Load apparent power", 0x005C, 1, True, "VA", "apparent_power"),
    Reg("load_percentage", "Load percentage", 0x005D, 0.1, False, "%", None),
    # --- Battery, as the inverter measures it and as the BMS reports it ------
    Reg("battery_voltage", "Battery voltage", 0x0080, 0.1, False, "V", "voltage"),
    Reg("battery_current", "Battery current", 0x0081, 0.1, True, "A", "current"),
    Reg("battery_soc", "Battery state of charge", 0x0084, 1, False, "%", "battery"),
    Reg("battery_power", "Battery power", 0x0085, 1, True, "W", "power"),
    Reg("bms_voltage", "BMS voltage", 0x0088, 0.1, False, "V", "voltage"),
    Reg("bms_current", "BMS current", 0x0089, 0.1, True, "A", "current"),
    Reg("bms_soc", "BMS state of charge", 0x008A, 1, False, "%", "battery"),
    # 0.1 °C: checked on hardware against the vendor cloud (raw 232 = 23.2 °C); wattseek-wifi has scale 1.
    Reg("bms_temperature", "BMS temperature", 0x008B, 0.1, True, "°C", "temperature"),
    # BMS values the vendor app shows, matched against it on hardware (the stick uploads 0x0195+3, 0x019B+2):
    # the BMS's own charge and discharge current limits (0.1 A; the charge limit drops to ~1 A when full).
    Reg("bms_cell_temperature_max", "BMS highest cell temperature", 0x0195, 0.1, True, "°C", "temperature"),
    Reg("bms_soc_realtime", "BMS real-time state of charge", 0x0196, 1, False, "%", "battery"),
    Reg("bms_soh", "BMS state of health", 0x0197, 1, False, "%", None),
    Reg("bms_charge_current_limit", "BMS charge current limit", 0x019B, 0.1, False, "A", "current"),
    Reg("bms_discharge_current_limit", "BMS discharge current limit", 0x019C, 0.1, False, "A", "current"),
    # --- PV -----------------------------------------------------------------
    Reg("pv1_voltage", "PV1 voltage", 0x0096, 0.1, False, "V", "voltage"),
    Reg("pv1_current", "PV1 current", 0x0097, 0.01, False, "A", "current"),
    Reg("pv1_power", "PV1 power", 0x0098, 1, True, "W", "power"),
    Reg("pv2_voltage", "PV2 voltage", 0x0099, 0.1, False, "V", "voltage"),
    Reg("pv2_current", "PV2 current", 0x009A, 0.01, False, "A", "current"),
    Reg("pv2_power", "PV2 power", 0x009B, 1, True, "W", "power"),
    Reg("pv_energy_today", "PV energy today", 0x009C, 0.1, False, "kWh", "energy", "total_increasing"),
    Reg("pv_energy_total", "PV energy total", 0x009D, 0.1, False, "kWh", "energy", "total_increasing"),
    Reg("pv_total_voltage", "PV total voltage", 0x0260, 0.1, False, "V", "voltage"),
    Reg("pv_total_power", "PV total power", 0x0263, 1, True, "W", "power"),
    _energy("pv_energy_today_all", "PV energy today (all strings)", 0x0267),
    _energy("pv_energy_month_all", "PV energy this month (all strings)", 0x0269),
    _energy("pv_energy_year_all", "PV energy this year (all strings)", 0x026B),
    _energy("pv_energy_total_all", "PV energy total (all strings)", 0x026D),
    # The vendor app's PV statistics come from this block of the stick's upload (not verified with PV yet).
    _energy("pv_generation_today", "PV generation today", 0x0275),
    _energy("pv_generation_month", "PV generation this month", 0x0277),
    _energy("pv_generation_year", "PV generation this year", 0x0279),
    _energy("pv_generation_total", "PV generation total", 0x027B),
    # --- Output -------------------------------------------------------------
    Reg("output_voltage", "Output voltage", 0x0218, 0.1, False, "V", "voltage"),
    Reg("output_frequency", "Output frequency", 0x0219, 0.01, False, "Hz", "frequency"),
    Reg("output_current", "Output current", 0x021A, 0.01, False, "A", "current"),
    Reg("output_power", "Output power", 0x021C, 1, True, "W", "power"),
    Reg("output_percentage", "Output load percentage", 0x0220, 0.1, False, "%", None),
    _energy("output_energy_today", "Output energy today", 0x0221),
    _energy("output_energy_month", "Output energy this month", 0x0223),
    _energy("output_energy_year", "Output energy this year", 0x0225),
    _energy("output_energy_total", "Output energy total", 0x0227),
    # --- Grid counters ------------------------------------------------------
    _energy("grid_feed_in_today", "Grid feed-in today", 0x01B7),
    _energy("grid_feed_in_month", "Grid feed-in this month", 0x01B9),
    _energy("grid_feed_in_year", "Grid feed-in this year", 0x01BB),
    _energy("grid_feed_in_total", "Grid feed-in total", 0x01BD),
    _energy("grid_import_today", "Grid import today", 0x01BF),
    _energy("grid_import_month", "Grid import this month", 0x01C1),
    _energy("grid_import_year", "Grid import this year", 0x01C3),
    _energy("grid_import_total", "Grid import total", 0x01C5),
    # --- Temperatures and cooling ------------------------------------------
    Reg("pv_temperature", "PV temperature", 0x0330, 0.1, True, "°C", "temperature", diagnostic=True),
    Reg("inverter_temperature", "Inverter temperature", 0x0331, 0.1, True, "°C", "temperature", diagnostic=True),
    Reg("charger_temperature", "Charger temperature", 0x0332, 0.1, True, "°C", "temperature", diagnostic=True),
    Reg("charger2_temperature", "Charger 2 temperature", 0x0333, 0.1, True, "°C", "temperature", diagnostic=True),
    Reg("ambient_temperature", "Ambient temperature", 0x0334, 0.1, True, "°C", "temperature", diagnostic=True),
    Reg("discharge_temperature", "Discharge temperature", 0x0335, 0.1, True, "°C", "temperature", diagnostic=True),
    Reg("fan_speed", "Fan speed", 0x0320, 1, False, "%", None, diagnostic=True),
    # --- Settings, shown read-only (wattwatch never writes them) ------------
    _setting("constant_charge_voltage", "Constant charge voltage (setting)", 0x410A, 0.1, "V"),
    _setting("float_charge_voltage", "Float charge voltage (setting)", 0x410B, 0.1, "V"),
    _setting("back_to_grid_voltage", "Switch to grid voltage (setting)", 0x410C, 0.1, "V"),
    _setting("back_to_battery_voltage", "Switch to battery voltage (setting)", 0x410D, 0.1, "V"),
    _setting("grid_low_voltage", "Grid low voltage (setting)", 0x410E, 1, "V"),
    _setting("grid_high_voltage", "Grid high voltage (setting)", 0x410F, 1, "V"),
)

# Identity, as the vendor app shows it: serial number (ASCII, 0x0000-0x0006), protocol version (0x0010-0x0011,
# V1.0.6 = 1, 0x0006) and firmware version (0x001A-0x001B, V1.0.40 = 0x0100, 40).
SERIAL_ADDR, SERIAL_WORDS = 0x0000, 7
PROTOCOL_ADDR = 0x0010
FIRMWARE_ADDR = 0x001A
# The inverter's settings block: every register here goes into the settings history, named or not.
SETTINGS_RANGE = (0x4100, 0x4150)

# Raw diagnostic codes, published as plain numbers next to the decoded text.
STATE_ADDR = 0x0042
FAULT1_ADDR, FAULT2_ADDR = 0x0046, 0x0047
ALARM1_ADDR, ALARM2_ADDR = 0x0048, 0x0049
CHARGE_STAGE_ADDR = 0x0176

STATES: dict[int, str] = {
    0: "power_on", 1: "initialization", 2: "standby", 3: "grid_mode", 4: "solar_mode", 5: "battery_mode",
    6: "generator_mode", 7: "fault", 8: "power_off", 9: "factory_mode", 10: "upgrade",
}
CHARGE_STAGES: dict[int, str] = {0: "not_charging", 1: "constant_voltage", 2: "float", 3: "equalize"}

FAULT1 = (
    "Mains soft start failure", "Bus overvoltage", "Bus undervoltage", "Battery overcurrent", "Overtemperature",
    "Battery overvoltage", "Battery soft start failure", "Bus short circuit", "Inverter soft start failure",
    "Inverter overvoltage", "Inverter undervoltage", "Inverter short circuit", "Negative power protection",
    "Overload failure", "Model/hardware incompatibility", "No bootloader",
)
FAULT2 = (
    "Programming in progress", "PV reverse connection", "Parallel serial number abnormal",
    "Parallel communication abnormal", "Parallel battery voltage difference", "Parallel mains voltage difference",
    "Parallel mains frequency difference", "Parallel phase loss", "Parallel output sync lost", "BMS fault",
    "MCU fault", None, "Inverter load abnormal",
)
ALARM1 = (
    "Battery not connected", "Battery undervoltage", "Battery low voltage", "Charger short circuit", None,
    "Battery overcharge", "BMS lost", "Overtemperature", "Fan stalled", "EEPROM fault", "Overload",
    "Generator waveform abnormal", "Weak PV energy", "Parallel sync signal lost", "Parallel phase loss",
    "Parallel version incompatible",
)
ALARM2 = (
    "Parallel communication error", "Parallel voltage/frequency difference", "Low SOC shutdown", "Low SOC alarm",
    "Parallel battery difference", "Battery short circuit", "Battery below starting voltage", "Generator overload",
    "Generator undervoltage", "Generator overvoltage", "CT reverse connection", "Unstable mains power",
)
FAULT_SPEC = ((FAULT1_ADDR, FAULT1), (FAULT2_ADDR, FAULT2))
ALARM_SPEC = ((ALARM1_ADDR, ALARM1), (ALARM2_ADDR, ALARM2))


@dataclass(frozen=True, slots=True)
class EnumSetting:
    key: str
    name: str
    address: int
    options: dict[int, str]


_AC_CURRENT = {2: "2A"} | {a: f"{a}A" for a in range(10, 130, 10)}
ENUM_SETTINGS: tuple[EnumSetting, ...] = (
    EnumSetting("output_priority", "Output priority (setting)", 0x4102,
                {0: "GPB", 1: "PGB", 2: "PBG", 3: "MKS"}),
    EnumSetting("operating_mode", "Operating mode (setting)", 0x4103, {0: "APP", 1: "UPS", 2: "GEN"}),
    EnumSetting("charging_priority", "Charging priority (setting)", 0x4104, {0: "PNG", 1: "OPV", 2: "PVF"}),
    EnumSetting("ac_charging_current", "AC charging current (setting)", 0x4105, _AC_CURRENT),
)

# Readings split in two: values that change all the time (stored with every reading) and the inverter's
# settings (stored only when they change, and an event when they do).
SETTING_KEYS: tuple[str, ...] = (*(r.key for r in REGISTERS if r.state_class is None),
                                 *(s.key for s in ENUM_SETTINGS))
MEASUREMENT_KEYS: tuple[str, ...] = tuple(r.key for r in REGISTERS if r.state_class is not None)
BY_KEY: dict[str, Reg] = {r.key: r for r in REGISTERS}


def address_keys() -> dict[int, str]:
    """Which reading key each register address feeds (for raw views)."""
    out: dict[int, str] = {}
    for r in REGISTERS:
        out[r.address] = r.key
        if r.words == 2:
            out[r.address + 1] = f"{r.key} (low word)"
    out.update({STATE_ADDR: "inverter_state", CHARGE_STAGE_ADDR: "charge_stage", FAULT1_ADDR: "faults (1)",
                FAULT2_ADDR: "faults (2)", ALARM1_ADDR: "alarms (1)", ALARM2_ADDR: "alarms (2)"})
    out.update({s.address: s.key for s in ENUM_SETTINGS})
    return out

# --- Read plan --------------------------------------------------------------------------------------
# (span, member blocks). A span is read as one frame; if the inverter keeps rejecting it (a read that
# crosses unmapped addresses), the poller falls back to the member blocks. Spans verified on hardware
# by wattseek-wifi; each member block <= 16 registers.
Span = tuple[int, int]
FAST: tuple[tuple[Span, tuple[Span, ...]], ...] = (
    ((0x0042, 0x5C), ((0x0042, 0x08), (0x0050, 0x0E), (0x0080, 0x0C), (0x0096, 0x08))),
    # 0x11, not wattseek-wifi's 0x10: output_energy_total is 32-bit at 0x0227-0x0228.
    ((0x0218, 0x11), ((0x0218, 0x0F), (0x0227, 0x02))),
    ((0x0260, 0x0F), ((0x0260, 0x0F),)),
)
MEDIUM: tuple[tuple[Span, tuple[Span, ...]], ...] = (
    ((0x01B7, 0x10), ((0x01B7, 0x10),)),
    ((0x0320, 0x02), ((0x0320, 0x02),)),
    ((0x0330, 0x06), ((0x0330, 0x06),)),
    ((CHARGE_STAGE_ADDR, 0x01), ((CHARGE_STAGE_ADDR, 0x01),)),
)
MEDIUM += (
    ((0x0195, 0x08), ((0x0195, 0x03), (0x019B, 0x02))),  # BMS limits, SOC, SOH, cell temperature
    ((0x0275, 0x08), ((0x0275, 0x08),)),  # the vendor app's PV statistics
)
SLOW: tuple[tuple[Span, tuple[Span, ...]], ...] = (
    ((0x4100, 0x44), ((0x4100, 0x10), (0x4110, 0x10), (0x4120, 0x10), (0x4142, 0x02))),
    ((0x414B, 0x01), ((0x414B, 0x01),)),  # an output setting the vendor app reads
    ((0x0000, 0x1C), ((0x0000, 0x0A), (0x0010, 0x02), (0x001A, 0x02))),  # serial, protocol and firmware version
)
TIERS = {"fast": FAST, "medium": MEDIUM, "slow": SLOW}


def _ranges() -> tuple[tuple[int, int], ...]:
    """Half-open address ranges our own reads may touch: exactly the spans and blocks above."""
    out: set[tuple[int, int]] = set()
    for plan in TIERS.values():
        for span, members in plan:
            out.add((span[0], span[0] + span[1]))
            out.update((s, s + c) for s, c in members)
    return tuple(sorted(out))


ALLOWED_READ_RANGES = _ranges()

_SENTINELS = (0x7FFF, 0xFFFF)  # value of a 16-bit register the inverter has no data for


def decode_reg(reg: Reg, words: dict[int, int]) -> float | int | None:
    hi = words.get(reg.address)
    if hi is None:
        return None
    if reg.words == 2:
        lo = words.get(reg.address + 1)
        if lo is None:
            return None
        raw = (hi << 16) | lo
        if reg.signed and raw >= 0x80000000:
            raw -= 0x100000000
    else:
        if hi in _SENTINELS:
            return None
        raw = hi
        if reg.signed and raw >= 0x8000:
            raw -= 0x10000
    if float(reg.scale).is_integer():
        return int(raw * reg.scale)
    return round(raw * reg.scale, 3) + 0.0  # + 0.0 turns -0.0 into 0.0


def active_bits(words: dict[int, int], spec: tuple[tuple[int, tuple], ...]) -> list[str] | None:
    out: list[str] = []
    for addr, names in spec:
        raw = words.get(addr)
        if raw is None:
            return None
        for bit in range(16):
            if raw & (1 << bit):
                out.append(names[bit] if bit < len(names) and names[bit] else f"bit {bit} @ {addr:#06x}")
    return out


def decode(words: dict[int, int]) -> dict[str, object]:
    """Flat reading from a {address: word} map; keys with no data are left out."""
    out: dict[str, object] = {}
    for reg in REGISTERS:
        v = decode_reg(reg, words)
        if v is not None:
            out[reg.key] = v
    if (s := words.get(STATE_ADDR)) is not None:
        out["inverter_state"] = STATES.get(s, f"unknown_{s}")
        out["inverter_state_code"] = s
    if (c := words.get(CHARGE_STAGE_ADDR)) is not None:
        out["charge_stage"] = CHARGE_STAGES.get(c, f"unknown_{c}")
    for key, spec, raw_addrs in (("faults", FAULT_SPEC, (FAULT1_ADDR, FAULT2_ADDR)),
                                 ("alarms", ALARM_SPEC, (ALARM1_ADDR, ALARM2_ADDR))):
        bits = active_bits(words, spec)
        if bits is not None:
            out[key] = bits
            out[f"{key[:-1]}_code"] = (words[raw_addrs[0]] << 16) | words[raw_addrs[1]]
    if "faults" in out or "alarms" in out:
        out["problem"] = bool(out.get("faults")) or bool(out.get("alarms"))
    for setting in ENUM_SETTINGS:
        if (raw := words.get(setting.address)) is not None:
            out[setting.key] = setting.options.get(raw, f"unknown_{raw}")
    out.update(identity(words))
    named = {r.address for r in REGISTERS if r.key in SETTING_KEYS} | {s.address for s in ENUM_SETTINGS}
    raw_settings = {f"0x{a:04X}": v for a, v in sorted(words.items())
                    if SETTINGS_RANGE[0] <= a < SETTINGS_RANGE[1] and a not in named}
    if raw_settings:
        out["settings_raw"] = raw_settings
    return out


def identity(words: dict[int, int]) -> dict[str, str]:
    """Serial number, protocol and firmware version, as the vendor app shows them."""
    out: dict[str, str] = {}
    serial = [words.get(SERIAL_ADDR + i) for i in range(SERIAL_WORDS)]
    if all(w is not None for w in serial):
        text = b"".join(w.to_bytes(2, "big") for w in serial).split(b"\0")[0].decode("ascii", "replace").strip()
        if text:
            out["inverter_serial"] = text
    p0, p1 = words.get(PROTOCOL_ADDR), words.get(PROTOCOL_ADDR + 1)
    if p0 is not None and p1 is not None:
        out["protocol_version"] = f"V{p0}.{p1 >> 8}.{p1 & 0xFF}"
    f0, f1 = words.get(FIRMWARE_ADDR), words.get(FIRMWARE_ADDR + 1)
    if f0 is not None and f1 is not None:
        out["firmware_version"] = f"V{f0 >> 8}.{f0 & 0xFF}.{f1}"
    return out
