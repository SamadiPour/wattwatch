"""The change detector: events in words, with severity and the inverter's state at that moment."""

from __future__ import annotations

from types import SimpleNamespace

from wattwatch.core.bus import Bus
from wattwatch.core.events import ChangeDetector, default_severity, duration, settings_diff
from wattwatch.simulator import SETTINGS  # every named setting: a reading has settings only once all are read


def setup():
    app = SimpleNamespace(bus=Bus())
    events: list = []
    app.bus.subscribe("event", events.append)
    return ChangeDetector(app), events


def r(ts, **kw):
    return {"ts": ts, "inverter_state": "grid_mode", "charge_stage": "not_charging", "grid_voltage": 229.0,
            "battery_soc": 100, "load_power": 500, "faults": [], "alarms": [], **kw}


def test_first_reading_is_only_a_baseline():
    det, events = setup()
    det.on_reading(("inverter", r(0, grid_voltage=0.0, inverter_state="battery_mode", **SETTINGS)))
    assert events == []


def test_grid_lost_and_back_with_the_outage_length():
    det, events = setup()
    det.on_reading(("inverter", r(0)))
    det.on_reading(("inverter", r(30, grid_voltage=0.0, inverter_state="battery_mode", battery_power=520)))
    det.on_reading(("inverter", r(60, grid_voltage=120.0, inverter_state="battery_mode")))  # sagging: not back
    det.on_reading(("inverter", r(30 + 6300, grid_voltage=228.0)))
    kinds = [(e[1], e[2], e[3]["severity"]) for e in events]
    assert kinds == [
        ("grid", "Grid lost: running on battery", "warning"),
        ("state", "Inverter state: grid mode → battery mode", "info"),
        ("grid", "Grid back after 1 h 45 min", "info"),
        ("state", "Inverter state: battery mode → grid mode", "info"),
    ]
    assert events[0][3]["at"]["battery_power"] == 520
    assert events[2][3]["outage_s"] == 6300


def test_faults_settings_and_charge_stage():
    det, events = setup()
    det.on_reading(("inverter", r(0, **SETTINGS)))
    det.on_reading(("inverter", r(30, faults=["Overload failure"], charge_stage="float",
                                  **(SETTINGS | {"float_charge_voltage": 53.6, "output_priority": "PBG"}))))
    by_kind = {e[1]: e for e in events}
    assert by_kind["fault"][3]["severity"] == "critical" and by_kind["fault"][3]["active"] == ["Overload failure"]
    assert by_kind["charge"][2] == "Charge stage: not charging → float"
    changes = by_kind["settings"][3]["changes"]
    assert "Float charge voltage: 54.0 V → 53.6 V" in changes and "Output priority: GPB → PBG" in changes
    assert by_kind["settings"][3]["severity"] == "warning"
    det.on_reading(("inverter", r(60, faults=[], charge_stage="float",
                                  **(SETTINGS | {"float_charge_voltage": 53.6, "output_priority": "PBG"}))))
    assert events[-1][1:3] == ("fault", "Inverter faults cleared") and events[-1][3]["cleared"] == ["Overload failure"]


def test_stick_and_cloud_transitions():
    det, events = setup()
    up = {"stick_connected": True, "cloud_mode": "mirror", "cloud": {"state": "connected"}}
    det.on_status(("inverter", up))
    det.on_status(("inverter", up | {"cloud": {"state": "error", "error": "timed out"}}))
    det.on_status(("inverter", up))
    det.on_status(("inverter", {"stick_connected": False, "cloud_mode": "mirror", "cloud": {"state": "stopped"}}))
    det.on_status(("inverter", up | {"cloud": {"state": "connecting"}}))
    assert [e[2] for e in events] == ["Cloud relay down (error: timed out)", "Cloud relay connected",
                                      "Stick disconnected", "Stick connected"]


def test_words():
    assert duration(45) == "45 s" and duration(600) == "10 min" and duration(7200) == "2 h"
    assert default_severity("guard", "x") == "critical"
    assert default_severity("cloud", "dropped a cloud message (write)") == "warning"
    assert settings_diff({"grid_low_voltage": 185}, {"grid_low_voltage": 170}) == ["Grid low voltage: 185 V → 170 V"]


def test_a_register_read_for_the_first_time_is_no_settings_event():
    det, events = setup()
    det.on_reading(("inverter", r(0, **SETTINGS, settings_raw={"0x4126": 1})))
    det.on_reading(("inverter", r(30, **SETTINGS, settings_raw={"0x4126": 1, "0x414B": 20})))
    assert not [e for e in events if e[1] == "settings"]
