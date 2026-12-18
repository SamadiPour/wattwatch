"""Importing the vendor cloud's history: mapping, overlap and a full run against a fake cloud."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import ClassVar
from zoneinfo import ZoneInfo

import pytest

from wattwatch import cloud_history as ch
from wattwatch.cli.main import main

TEHRAN = ZoneInfo("Asia/Tehran")


def series(day: str, values: dict[str, list[str]]) -> list[dict]:
    times = [f"{day} 09:0{i}:14" for i in range(len(next(iter(values.values()))))]
    return [{"name": name, "unit": "", "timeValues": [{t: v} for t, v in zip(times, vals, strict=True)]}
            for name, vals in values.items()]


DAY = series("2026-12-18", {
    "电网电压": ["232.20", "0.00"],
    "电网功率": ["-1082.00", "0.00"],
    "输出有功功率": ["1010.00", "821.00"],
    "电池电流": ["0.00", "16.30"],
    "电池功率": ["0.00", "1043.00"],
    "电池容量百分比": ["100.00", "98.00"],
    "BMS-单芯最高温度": ["23.20", "--"],
    "总市电用电量": ["59.75", "59.75"],
    "电池低压点": ["44.0", "44.0"],  # a setting: not a reading
})


def test_parse_day_maps_signs_and_times():
    rows = ch.parse_day(DAY, TEHRAN)
    assert [r["source"] for r in rows] == ["cloud", "cloud"]
    first, second = rows
    assert dt.datetime.fromtimestamp(first["ts"], TEHRAN).strftime("%Y-%m-%d %H:%M:%S") == "2026-12-18 09:00:14"
    assert first["grid_power"] == 1082 and isinstance(first["grid_power"], int)  # import is positive here
    assert first["load_power"] == 1010 and first["battery_soc"] == 100
    assert first["bms_cell_temperature_max"] == 23.2 and first["grid_import_total"] == 59.75
    assert second["battery_power"] == 1043 and second["battery_current"] == 16.3  # discharging is positive
    assert second["grid_voltage"] == 0.0
    assert "bms_cell_temperature_max" not in second  # "--" is no value
    assert all("电池低压点" not in r and len(r) <= 10 for r in rows)


def test_english_names_map_the_same():
    english = [{"name": "Grid power", "unit": "W", "timeValues": [{"2026-12-18 09:00:14": "-1082.00"}]},
               {"name": "Battery capacity(Percentage)", "unit": "%", "timeValues": [{"2026-12-18 09:00:14": "98"}]},
               {"name": "Total electricity purchased", "unit": "kWh",
                "timeValues": [{"2026-12-18 09:00:14": "59.75"}]},
               {"name": "Constant voltage", "unit": "V", "timeValues": [{"2026-12-18 09:00:14": "54.0"}]}]
    (r,) = ch.parse_day(english, TEHRAN)
    assert (r["grid_power"], r["battery_soc"], r["grid_import_total"]) == (1082, 98, 59.75)
    assert ch.unknown_names(english) == ["Constant voltage"]
    assert set(ch.SERIES_EN.values()) == set(ch.SERIES.values())


def test_every_mapped_key_is_a_stored_column():
    from wattwatch.storage.schema import MEASUREMENTS
    assert set(ch.SERIES.values()) <= set(MEASUREMENTS)


def test_not_covered_skips_readings_near_stored_ones():
    readings = [{"ts": t} for t in (1000, 1300, 1600, 1900)]
    assert [r["ts"] for r in ch.not_covered(readings, [1010, 1850])] == [1300, 1600]
    assert [r["ts"] for r in ch.not_covered(readings, [])] == [1000, 1300, 1600, 1900]


class FakeCloud(BaseHTTPRequestHandler):
    seen: ClassVar[list[tuple[str, str, str]]] = []

    def log_message(self, *args) -> None:
        pass

    def _send(self, payload: dict, sticky: bool = False) -> None:
        body = json.dumps(payload).encode()
        self.send_response(200)
        if sticky:
            self.send_header("Set-Cookie", "acw_tc=NODE7;path=/;HttpOnly;Max-Age=1800")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _cookies(self) -> dict[str, str]:
        out = {}
        for part in (self.headers.get("Cookie") or "").split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.seen.append(("POST", self.path, body["password"]))
        ok = body == {"username": "me@example.com", "password": hashlib.md5(b"s3cret").hexdigest()}
        # Like the real cloud: the load balancer pins the client to the backend that holds its session.
        self._send({"status": 0, "data": {"token": "TOKEN"}} if ok else {"status": 1, "message": "bad login"},
                   sticky=True)

    def do_GET(self) -> None:
        cookies = self._cookies()
        self.seen.append(("GET", self.path, cookies.get("x-auth-token", "")))
        if cookies.get("x-auth-token") != "TOKEN" or cookies.get("acw_tc") != "NODE7":
            self._send({"code": "010000", "msg": "登录超时"})
        elif self.path.startswith("/apis/account/user"):
            self._send({"status": 0, "data": {"name": "me"}})
        elif "/plant/page" in self.path:
            self._send({"code": "000200", "data": {"data": [{"plantId": "P1", "plantName": "Test",
                                                             "createTime": "2026-12-17 12:24:39(UTC+03:30)"}]}})
        elif "/device/page" in self.path:
            self._send({"code": "000200", "data": {"data": [
                {"deviceId": "STICK1", "deviceType": "STICK"},
                {"deviceId": "INV1", "deviceType": "INVERTER", "deviceSn": "SN1",
                 "createTime": "2026-12-17 12:24:27(UTC+03:30)"}]}})
        elif "/history/day/" in self.path:
            day = self.path.rsplit("/", 1)[1]
            self._send({"code": "000200", "data": series(day, {"电网电压": ["230.0", "231.0"],
                                                                "电网功率": ["-500", "-510"]})})
        else:
            self._send({"code": "404"})


@pytest.fixture
def cloud():
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeCloud)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    FakeCloud.seen = []
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


def run(cfg_path, host, *extra) -> int:
    return main(["import-cloud", "-c", str(cfg_path), "--host", host, "--user", "me@example.com",
                 "--until", "2026-12-18", "--tz", "Asia/Tehran", *extra])


def test_import_from_the_cloud(tmp_path, cloud, monkeypatch, capsys):
    monkeypatch.setenv("WATTSEEK_PASSWORD", "s3cret")
    monkeypatch.setattr(ch, "PAUSE", 0.0)
    cfg = tmp_path / "w.toml"
    cfg.write_text(f'data_dir = "{tmp_path}"\n[[devices]]\nstick_id = "*"\nname = "inverter"\n', encoding="utf-8")

    assert run(cfg, cloud, "--dry-run") == 0
    assert "4 new" in capsys.readouterr().out  # two days (from the inverter's creation date), two readings each
    assert not (tmp_path / "wattwatch.db").exists() or sqlite3.connect(tmp_path / "wattwatch.db").execute(
        "SELECT count(*) FROM samples").fetchone()[0] == 0

    assert run(cfg, cloud) == 0
    out = capsys.readouterr().out
    assert "imported 4 reading(s)" in out
    db = sqlite3.connect(tmp_path / "wattwatch.db")
    rows = db.execute("SELECT device_id, source, grid_voltage, grid_power FROM samples ORDER BY ts").fetchall()
    assert rows[0] == ("inverter", "cloud", 230.0, 500.0)
    assert db.execute("SELECT count(*) FROM rollup_hourly").fetchone()[0] >= 2
    assert {s[1].split("?")[0].rsplit("/", 1)[-1] for s in FakeCloud.seen if "history" in s[1]} == {
        "2026-12-17", "2026-12-18"}
    assert all(s[2] == "TOKEN" for s in FakeCloud.seen if s[0] == "GET")

    assert run(cfg, cloud) == 0  # again: everything is already there
    assert "4 already covered, 0 new" in capsys.readouterr().out


def test_bad_login_and_saved_json(tmp_path, cloud, monkeypatch, capsys):
    monkeypatch.setenv("WATTSEEK_PASSWORD", "wrong")
    cfg = tmp_path / "w.toml"
    cfg.write_text(f'data_dir = "{tmp_path}"\n', encoding="utf-8")
    assert run(cfg, cloud) == 1
    assert "login failed" in capsys.readouterr().err

    saved = tmp_path / "day.json"
    saved.write_text(json.dumps({"code": "000200", "data": DAY}), encoding="utf-8")
    assert main(["import-cloud", "-c", str(cfg), "--json", str(saved), "--tz", "Asia/Tehran"]) == 0
    assert "imported 2 reading(s)" in capsys.readouterr().out


def test_parse_day_skips_the_inverter_switching_off():
    def series(name, a, b):
        return {"name": name, "timeValues": [{"2026-12-18 19:45:00": a}, {"2026-12-18 19:50:02": b}]}

    rows = ch.parse_day([series("Grid voltage", "0", "0"), series("Battery voltage", "51.2", "0"),
                         series("Battery capacity(Percentage)", "78", "0")], ZoneInfo("UTC"))
    assert [(r["battery_voltage"], r["battery_soc"]) for r in rows] == [(51.2, 78)]
