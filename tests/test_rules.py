"""Alert rules (expressions over the reading), identity decoding and the full settings history."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from wattwatch.config import Alerts, Rule
from wattwatch.core.alerts import AlertEngine, parse_duration
from wattwatch.core.bus import Bus
from wattwatch.core.events import settings_diff, settings_of
from wattwatch.core.expr import ExprError, Expression
from wattwatch.protocol import registers


def engine(rules, builtin=False):
    app = SimpleNamespace(bus=Bus())
    events = []
    app.bus.subscribe("event", events.append)
    e = AlertEngine(app, Alerts(rules=rules, builtin_rules=builtin))
    sent = []

    async def record(title, text, **data):
        sent.append((text, data))

    e.notifier.send = record
    return e, events, sent


async def test_rule_fires_after_holding_repeats_and_resolves():
    e, events, sent = engine([Rule("Battery low", "battery_soc < 30 and grid_voltage < 90", "2m", "warning", "1h")])
    r = {"battery_soc": 25, "grid_voltage": 0.0}
    await e._on_reading(("inverter", {"ts": 0, **r}))
    await e._on_reading(("inverter", {"ts": 60, **r}))
    assert events == []  # not yet held for 2 minutes
    await e._on_reading(("inverter", {"ts": 121, **r}))
    assert events[-1][1:3] == ("alert", "Battery low: battery_soc 25; grid_voltage 0")
    assert events[-1][3]["severity"] == "warning" and events[-1][3]["state"] == "firing"
    await e._on_reading(("inverter", {"ts": 600, **r}))
    assert len(events) == 1  # no repeat before an hour
    await e._on_reading(("inverter", {"ts": 121 + 3600, **r}))
    assert events[-1][3]["state"] == "repeat"
    await e._on_reading(("inverter", {"ts": 4000, "battery_soc": 80, "grid_voltage": 230.0}))
    assert events[-1][2] == "Battery low: resolved" and events[-1][3]["severity"] == "info"
    assert [s[1]["state"] for s in sent] == ["firing", "repeat", "resolved"]
    assert e.describe()[0]["active"] == []


async def test_builtin_rules_and_missing_values():
    e, events, _ = engine([], builtin=True)
    assert {r["name"] for r in e.describe()} >= {"Battery low", "Inverter overloaded"}
    await e._on_reading(("inverter", {"ts": 0}))  # nothing known: nothing fires
    await e._on_reading(("inverter", {"ts": 999}))
    assert events == []


def test_expressions():
    get = {"battery_soc": 50, "faults": ["Overload failure"], "inverter_state": "battery_mode"}.get
    assert Expression('inverter_state == "battery_mode" and faults').evaluate(get)
    assert not Expression("battery_soc < 30").evaluate(get)
    assert not Expression("grid_voltage < 90").evaluate(get)  # missing: false
    assert Expression("not (battery_soc < 30)").evaluate(get)
    with pytest.raises(ExprError):
        Expression("battery_soc <")
    assert parse_duration("1h 30m") == 5400 and parse_duration("0") == 0


def test_identity_and_raw_settings():
    words = {0: 0x3830, 1: 0x3235, 2: 0x3039, 3: 0x3031, 4: 0x3030, 5: 0x3032, 6: 0x3639,
             0x10: 1, 0x11: 6, 0x1A: 0x0100, 0x1B: 40, 0x019B: 500, 0x019C: 1000, 0x0197: 0x7FFF}
    r = registers.decode(words)
    assert (r["inverter_serial"], r["protocol_version"], r["firmware_version"]) == ("80250901000269", "V1.0.6",
                                                                                     "V1.0.40")
    assert r["bms_charge_current_limit"] == 50.0 and r["bms_discharge_current_limit"] == 100.0
    assert "bms_soh" not in r  # 0x7FFF: no data
    named = {s.address: 1 for s in registers.ENUM_SETTINGS} | {
        registers.BY_KEY[k].address: 540 for k in registers.SETTING_KEYS if k in registers.BY_KEY}
    old = settings_of(registers.decode(named | {0x4113: 5}))
    new = settings_of(registers.decode(named | {0x4113: 6, 0x4120: 1}))
    assert old["0x4113"] == 5
    assert settings_diff(old, new) == ["Register 0x4113: 5 → 6"]  # 0x4120 is new, not a change
