from types import SimpleNamespace

from wattwatch.config import Alerts
from wattwatch.core.alerts import AlertEngine, at, describe_state
from wattwatch.core.bus import Bus
from wattwatch.core.events import ChangeDetector

READING = {"inverter_state": "battery_mode", "grid_voltage": 0.0, "grid_power": 0, "load_power": 812,
           "battery_soc": 97, "battery_voltage": 52.6, "battery_power": 830, "pv_total_power": 0}


def test_state_in_words():
    assert describe_state(READING) == ("battery mode · grid 0.0 V · load 812 W · "
                                       "battery 97 % 52.6 V, discharging 830 W")
    assert describe_state({"grid_voltage": 231.5, "grid_power": 850}) == "grid 231.5 V, importing 850 W"
    assert describe_state({}) == ""
    assert at({**READING, "faults": ["x"]}) == READING


async def test_fault_alerts_carry_the_state():
    app = SimpleNamespace(bus=Bus())
    events = []
    app.bus.subscribe("event", events.append)
    engine = AlertEngine(app, Alerts())
    sent = []

    async def record(title, text, **data):
        sent.append((title, text, data))

    engine.notifier.send = record
    detector = ChangeDetector(app)

    async def feed(reading):
        n = len(events)
        detector.on_reading(("inverter", reading))
        for e in events[n:]:
            await engine._on_event(e)

    await feed({**READING, "faults": [], "alarms": []})
    assert sent == []  # first reading, nothing active
    await feed({**READING, "faults": ["Overload failure"], "alarms": []})
    title, text, data = sent[-1]
    assert title == "wattwatch inverter"
    assert text.splitlines()[0] == "Inverter fault: Overload failure"
    assert "load 812 W" in text.splitlines()[1]
    assert data["at"]["battery_soc"] == 97 and data["active"] == ["Overload failure"]
    assert events[-1][1:3] == ("fault", "Inverter fault: Overload failure")
    assert events[-1][3]["severity"] == "critical"
    await feed({**READING, "faults": ["Overload failure"], "alarms": []})
    assert len(sent) == 1  # unchanged: no repeat
    await feed({**READING, "faults": [], "alarms": []})
    assert sent[-1][1].startswith("Inverter faults cleared")


async def test_no_stale_alert_right_after_the_stick_connects():
    app = SimpleNamespace(bus=Bus())
    engine = AlertEngine(app, Alerts())
    sent = []

    async def record(title, text, **data):
        sent.append(text)

    engine.notifier.send = record
    await engine._on_status(("inverter", {"stick_connected": True, "reading_age": None, "cloud_mode": "off",
                                          "cloud": {"state": "off"}}))
    assert sent == []
