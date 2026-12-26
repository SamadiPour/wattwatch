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
    relay: bool = False  # read by a Bluetooth relay only (RELAY_PLAN), not through the stick


def _energy(key: str, name: str, addr: int, relay: bool = False) -> Reg:
    return Reg(key, name, addr, 0.01, False, "kWh", "energy", "total_increasing", 2, relay=relay)


def _setting(key: str, name: str, addr: int, scale: float, unit: str, device_class: str | None = "voltage") -> Reg:
    return Reg(key, name, addr, scale, False, unit, device_class, None, 1, True)


def _code(key: str, name: str, addr: int) -> Reg:
    """A raw status or bit-field word, kept as a number next to the values (diagnostic)."""
    return Reg(key, name, addr, 1, False, None, None, "measurement", 1, True)


# Registers inside the settings block that are not settings: the inverter's clock (seconds, minutes, hours, day,
# month, two-digit year; it runs by itself) and the stick's Wi-Fi state.
CLOCK_ADDR = 0x4134
WIFI_STATUS_ADDR = 0x4143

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
    # The BMS's remaining and full capacity (10 mAh steps); see NO_CAPACITY.
    Reg("bms_remaining_capacity", "BMS remaining capacity", 0x0198, 0.01, False, "Ah", None),
    Reg("bms_full_capacity", "BMS full charge capacity", 0x0199, 0.01, False, "Ah", None),
    # The charge voltage the BMS asks for (the map's "CV point"); the inverter follows it with BMS protocols.
    Reg("bms_charge_voltage_limit", "BMS charge voltage request", 0x019A, 0.1, True, "V", "voltage"),
    # The BMS link's raw words: 0x008F-0x0092 in the main block, 0x01A1-0x01A2 in the BMS block. Bit meanings
    # are not documented, so they stay numbers; a change of any of them is worth a look after a stop.
    _code("bms_comm_status", "BMS communication status", 0x008F),
    # The inverter's link to the BMS: 0 searching for the BMS ID, 1 remote lock, 2 locked (per the map).
    _code("bms_link_state", "BMS link state", 0x0191),
    _code("bms_fault_code", "BMS fault code", 0x0091),
    _code("bms_alarm_code", "BMS alarm code", 0x0092),
    _code("bms_alarm2_code", "BMS alarm code 2", 0x01A1),
    _code("bms_fault2_code", "BMS fault code 2", 0x01A2),
    # --- Inverter internals ---------------------------------------------------
    # The DC bus between the battery converter and the inverter stage (about 440 V on grid, 455 V on battery):
    # fault 3 "Bus undervoltage" is this value falling below its limit.
    Reg("bus_voltage", "DC bus voltage", 0x0154, 0.1, True, "V", "voltage"),
    # What the charger aims for right now, after the BMS's wishes; the settings block has what was set by hand.
    Reg("charge_voltage_target", "Charge voltage target", 0x0177, 0.1, False, "V", "voltage", relay=True),
    Reg("float_voltage_target", "Float voltage target", 0x0178, 0.1, False, "V", "voltage", relay=True),
    Reg("charge_current_target", "Charge current target", 0x0179, 0.1, False, "A", "current", relay=True),
    Reg("float_current_target", "Float current target", 0x017A, 0.1, False, "A", "current", relay=True),
    # The inverter stage itself (0x02AA-0x02B9), which feeds the house while the grid is away. Its energy is what it
    # delivered from battery and PV: on a MARSRIVA 0.68 kWh after a day with one power cut, in which the output
    # counter rose by 0.73 kWh with a few minutes of grid at each end (2026-12-26).
    Reg("inverter_voltage", "Inverter stage voltage", 0x02AA, 0.1, False, "V", "voltage", relay=True),
    Reg("inverter_frequency", "Inverter stage frequency", 0x02AB, 0.01, False, "Hz", "frequency", relay=True),
    Reg("inverter_current", "Inverter stage current", 0x02AC, 0.01, False, "A", "current", relay=True),
    Reg("inverter_dc_offset", "Inverter stage DC component", 0x02AD, 1, True, "mV", "voltage", diagnostic=True,
        relay=True),
    _energy("inverter_energy_today", "Energy from the inverter stage today", 0x02B4, True),
    _energy("inverter_energy_month", "Energy from the inverter stage this month", 0x02B6, True),
    _energy("inverter_energy_total", "Energy from the inverter stage, total", 0x02B8, True),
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
    # Non-zero means stalled, per the map; some units read 3 while the fan is simply off.
    _code("fan_status", "Fan status", 0x0321),
    # The stick's Wi-Fi state, kept by the inverter in the settings block (changes by itself, so not a setting).
    _code("wifi_status", "Wi-Fi status", WIFI_STATUS_ADDR),
    # --- Settings, shown read-only (wattwatch never writes them) ------------
    _setting("battery_low_voltage", "Battery low voltage (setting)", 0x4108, 0.1, "V"),
    _setting("battery_shutdown_voltage", "Battery shutdown voltage (setting)", 0x4109, 0.1, "V"),
    _setting("constant_charge_voltage", "Constant charge voltage (setting)", 0x410A, 0.1, "V"),
    _setting("float_charge_voltage", "Float charge voltage (setting)", 0x410B, 0.1, "V"),
    _setting("back_to_grid_voltage", "Switch to grid voltage (setting)", 0x410C, 0.1, "V"),
    _setting("back_to_battery_voltage", "Switch to battery voltage (setting)", 0x410D, 0.1, "V"),
    _setting("grid_low_voltage", "Grid low voltage (setting)", 0x410E, 1, "V"),
    _setting("grid_high_voltage", "Grid high voltage (setting)", 0x410F, 1, "V"),
    _setting("equalization_voltage", "Equalization voltage (setting)", 0x4113, 0.1, "V"),
    _setting("equalization_time", "Equalization time (setting)", 0x4114, 1, "min", "duration"),
    _setting("equalization_delay", "Equalization delay (setting)", 0x4115, 1, "min", "duration"),
    _setting("equalization_interval", "Equalization interval (setting)", 0x4116, 1, "d", "duration"),
    _setting("dual_output_cutoff_voltage", "Dual output cutoff voltage (setting)", 0x4118, 0.1, "V"),
    _setting("feed_in_power", "Grid feed-in power (setting)", 0x412F, 0.1, "kW", "power"),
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
    other: str | None = None  # format for a value not in options, e.g. "{}%"; None: "unknown_<value>"

    def label(self, raw: int) -> str:
        if raw in self.options:
            return self.options[raw]
        return self.other.format(raw) if self.other else f"unknown_{raw}"


# Settings as the vendor app shows them. 0xFFF1 and 0xFFF2 are the inverter's "off" and "unlimited" markers.
OFF, UNLIMITED = 0xFFF1, 0xFFF2
_ON_OFF = {0: "off", 1: "on"}
_AC_CURRENT = {2: "2A"} | {a: f"{a}A" for a in range(10, 130, 10)}
_SOC = {OFF: "off"}


def _switch(key: str, name: str, addr: int) -> EnumSetting:
    return EnumSetting(key, f"{name} (setting)", addr, _ON_OFF)


ENUM_SETTINGS: tuple[EnumSetting, ...] = (
    EnumSetting("output_voltage_setting", "Output voltage (setting)", 0x4100,
                {0: "208V", 1: "220V", 2: "230V", 3: "240V"}),
    EnumSetting("output_frequency_setting", "Output frequency (setting)", 0x4101, {0: "50Hz", 1: "60Hz"}),
    EnumSetting("output_priority", "Output priority (setting)", 0x4102,
                {0: "GPB", 1: "PGB", 2: "PBG", 3: "MKS"}),
    EnumSetting("operating_mode", "Operating mode (setting)", 0x4103, {0: "APP", 1: "UPS", 2: "GEN"}),
    EnumSetting("charging_priority", "Charging priority (setting)", 0x4104, {0: "PNG", 1: "OPV", 2: "PVF"}),
    EnumSetting("ac_charging_current", "AC charging current (setting)", 0x4105, _AC_CURRENT),
    EnumSetting("max_charging_current", "Maximum charging current (setting)", 0x4106,
                {0: "2A"} | {i: f"{10 * i}A" for i in range(1, 13)}),
    EnumSetting("battery_type", "Battery type (setting)", 0x4107,
                {0: "Lead-acid", 1: "Flooded", 2: "Ternary lithium", 3: "LiFePO4", 4: "User-defined"}),
    _switch("equalization", "Equalization charging", 0x4112),
    _switch("equalize_now", "Equalize now", 0x4117),
    EnumSetting("dual_output_time", "Dual output time (setting)", 0x4119, {OFF: "off", UNLIMITED: "unlimited"},
                "{} min"),
    EnumSetting("bms_protocol", "BMS protocol (setting)", 0x411E,
                {0: "off", 1: "CVTE", 2: "Growatt", 3: "Voltronic", 4: "Pylon", 5: "China Tower", 6: "PACE"}),
    EnumSetting("bms_id", "BMS ID (setting)", 0x411F, {OFF: "auto"}, "{}"),
    EnumSetting("shutdown_soc", "Low SOC shutdown (setting)", 0x4120, _SOC, "{}%"),
    EnumSetting("back_to_battery_soc", "Switch to battery SOC (setting)", 0x4121, _SOC, "{}%"),
    EnumSetting("back_to_grid_soc", "Switch to grid SOC (setting)", 0x4122, _SOC, "{}%"),
    _switch("charging_off", "Turn off charging", 0x4124),
    _switch("screen_auto_off", "Screen auto off", 0x4125),
    _switch("overtemperature_restart", "Restart after overtemperature", 0x4127),
    _switch("overload_restart", "Restart after overload", 0x4128),
    _switch("overload_bypass", "Bypass on overload", 0x4129),
    _switch("power_saving", "Low power mode", 0x412A),
    _switch("soft_start_after_relay", "Soft start after output relay", 0x412C),
    _switch("battery_open_alarm", "Battery disconnected alarm", 0x412D),
    EnumSetting("feed_in_mode", "Grid feed-in (setting)", 0x412E, {0: "off", 1: "INT", 2: "CT", 3: "MET"}),
    _switch("buzzer_muted", "Buzzer muted", 0x4130),
    _switch("return_to_main_screen", "Return to main screen", 0x4131),
    _switch("input_change_warning", "Input change warning", 0x4132),
    EnumSetting("max_discharging_current", "Maximum discharging current (setting)", 0x4142,
                {OFF: "off", UNLIMITED: "unlimited"} | {i: f"{10 + 5 * i}A" for i in range(31)}),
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
    out.update({CLOCK_ADDR + i: f"inverter_clock ({part})"
                for i, part in enumerate(("second", "minute", "hour", "day", "month", "year"))})
    return out

# --- Read plan --------------------------------------------------------------------------------------
# (span, member blocks). A span is read as one frame; if the inverter keeps rejecting it (a read that
# crosses unmapped addresses), the poller falls back to the member blocks. Spans verified on hardware
# by wattseek-wifi or on a VMH6KU-class unit; each member block <= 16 registers.
Span = tuple[int, int]
FAST: tuple[tuple[Span, tuple[Span, ...]], ...] = (
    ((0x0042, 0x5C), ((0x0042, 0x08), (0x0050, 0x0E), (0x0080, 0x0C), (0x008F, 0x04), (0x0096, 0x08))),
    # 0x11, not wattseek-wifi's 0x10: output_energy_total is 32-bit at 0x0227-0x0228.
    ((0x0218, 0x11), ((0x0218, 0x0F), (0x0227, 0x02))),
    ((0x0260, 0x0F), ((0x0260, 0x0F),)),
)
# Every poll asks the stick for these three reads only, as up to 0.3.3. Reading the DC bus and the BMS block
# every poll as well (0.4.0-0.4.2) coincided with the stick freezing and rebooting itself about 25 minutes after
# each power-on, twice in a row (2026-12-18), where it had run for hours with the lighter poll; they are read
# every few minutes instead.
MEDIUM: tuple[tuple[Span, tuple[Span, ...]], ...] = (
    # DC bus voltage: it shows a failing bus before fault 3 stops the output.
    ((0x0150, 0x08), ((0x0150, 0x08),)),
    # The BMS block: limits, charge voltage request, SOC, SOH, temperature, alarm and fault words.
    ((0x0190, 0x13), ((0x0190, 0x10), (0x01A0, 0x03))),
    ((0x01B7, 0x10), ((0x01B7, 0x10),)),
    ((0x0320, 0x02), ((0x0320, 0x02),)),
    ((0x0330, 0x06), ((0x0330, 0x06),)),
    ((CHARGE_STAGE_ADDR, 0x01), ((CHARGE_STAGE_ADDR, 0x01),)),
)
MEDIUM += (
    ((0x0275, 0x08), ((0x0275, 0x08),)),  # the vendor app's PV statistics
)
SLOW: tuple[tuple[Span, tuple[Span, ...]], ...] = (
    ((0x4100, 0x44), ((0x4100, 0x10), (0x4110, 0x10), (0x4120, 0x10), (0x4130, 0x10), (0x4140, 0x04))),
    # The rest of the settings block, with the dual output cutoff SOC (0x414B) the vendor app reads. A one-register
    # read of 0x414B alone went unanswered whenever it came in the first poll's long batch.
    ((0x4144, 0x09), ((0x4144, 0x09),)),
    ((0x0000, 0x1C), ((0x0000, 0x0A), (0x0010, 0x02), (0x001A, 0x02))),  # serial, protocol and firmware version
)
TIERS = {"fast": FAST, "medium": MEDIUM, "slow": SLOW}

# What a Bluetooth relay reads (transports/relay.py): `live` spans with every reading, `settings` and `identity`
# less often. Bluetooth takes the merged spans that upset the stick's passthrough: a Bluetooth logger read
# 0x0042+92, 0x0150+8 and 0x0190+19 every 2-7 s for a week on a MARSRIVA without trouble (2026-12). The relay reads
# everything every 30 s, about 20 reads a minute, a fraction of the stick's own 170. Every span here was answered by
# a MARSRIVA MR-SPF6.5K over Bluetooth (2026-12-26).
RELAY_PLAN: dict[str, tuple[Span, ...]] = {
    "live": ((0x0042, 0x5C), (0x0190, 0x13), (0x0150, 0x34), (0x01B7, 0x10), (0x0218, 0x11), (0x0260, 0x0F),
             (0x0270, 0x0D), (0x02AA, 0x10), (0x0320, 0x02), (0x0330, 0x06)),
    "settings": ((0x4100, 0x44), (0x4144, 0x09)),
    # In two: a MARSRIVA answers 0x0000+0x1C, which crosses unmapped addresses, with exception 04.
    "identity": ((0x0000, 0x0A), (0x0010, 0x0C)),
}


def _ranges() -> tuple[tuple[int, int], ...]:
    """Half-open address ranges our own reads may touch: exactly the spans and blocks above."""
    out: set[tuple[int, int]] = set()
    for plan in TIERS.values():
        for span, members in plan:
            out.add((span[0], span[0] + span[1]))
            out.update((s, s + c) for s, c in members)
    out.update((s, s + c) for spans in RELAY_PLAN.values() for s, c in spans)
    return tuple(sorted(out))


ALLOWED_READ_RANGES = _ranges()

_SENTINELS = (0x7FFF, 0xFFFF)  # value of a 16-bit register the inverter has no data for
# The BMS's capacities are markers from here up, not Ah: with the BMS protocol on Pylon, which does not carry them,
# a MARSRIVA answers 0xFFF6 for both (seen 2026-12-22), which would read as a 655 Ah battery.
NO_CAPACITY = 0xFFF0
_CAPACITY_KEYS = ("bms_remaining_capacity", "bms_full_capacity")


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
        if hi in _SENTINELS or (hi >= NO_CAPACITY and reg.key in _CAPACITY_KEYS):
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
            out[setting.key] = setting.label(raw)
    out.update(identity(words))
    raw_settings = {f"0x{a:04X}": v for a, v in sorted(words.items())
                    if SETTINGS_RANGE[0] <= a < SETTINGS_RANGE[1] and a not in _NOT_RAW_SETTINGS}
    if raw_settings:
        out["settings_raw"] = raw_settings
    return out


# What the inverter runs on. A reading with all of them near 0 V is the answer of an inverter switching
# off (its last breath, or an upload the stick took then and replays later): nothing real, so it is dropped.
SOURCE_VOLTAGES = ("grid_voltage", "battery_voltage", "bms_voltage", "pv1_voltage", "pv2_voltage")
DEAD_VOLTS = 5.0


def powered_down(reading: dict[str, object]) -> bool:
    """True for a reading of an inverter switching off, which is never a real state:

    - grid, battery and PV all at (near) 0 V: a running inverter always has one of them to run on;
    - or no grid, no output, SOC 0 and SOH 0: the BMS's values are gone (SOH is never 0 on a working battery)
      while the battery side still shows a draining voltage, as when the battery is switched off with it.

    A partial reading (one block) is never judged: the values each test needs must all be present."""
    def dead(key: str) -> bool:
        v = reading.get(key)
        return isinstance(v, int | float) and abs(v) < DEAD_VOLTS

    if reading.get("grid_voltage") is not None and reading.get("battery_voltage") is not None and all(
            reading.get(k) is None or dead(k) for k in SOURCE_VOLTAGES):
        return True
    return (dead("grid_voltage") and dead("load_voltage")
            and reading.get("battery_soc") == 0 and reading.get("bms_soh") == 0)


# Settings-block addresses that never appear as raw settings: the named ones, the clock and the Wi-Fi state.
_NOT_RAW_SETTINGS = frozenset({r.address for r in REGISTERS if SETTINGS_RANGE[0] <= r.address < SETTINGS_RANGE[1]}
                              | {s.address for s in ENUM_SETTINGS} | set(range(CLOCK_ADDR, CLOCK_ADDR + 6)))


def inverter_clock(words: dict[int, int]) -> str | None:
    """The inverter's own clock (0x4134-0x4139) as "YYYY-MM-DD HH:MM:SS", or None if unread or not a time."""
    parts = [words.get(CLOCK_ADDR + i) for i in range(6)]
    if any(p is None for p in parts):
        return None
    sec, minute, hour, day, month, year = parts
    if not (sec < 60 and minute < 60 and hour < 24 and 1 <= day <= 31 and 1 <= month <= 12 and year < 100):
        return None
    return f"{2000 + year:04d}-{month:02d}-{day:02d} {hour:02d}:{minute:02d}:{sec:02d}"


def identity(words: dict[int, int]) -> dict[str, str]:
    """Serial number, protocol and firmware version, as the vendor app shows them; the inverter's clock."""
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
    if (clock := inverter_clock(words)) is not None:
        out["inverter_clock"] = clock
    return out
