"""The web API and dashboard with storage, without a stick: an inverter known only from the database."""

from __future__ import annotations

import asyncio
import gzip
import json
import time
import urllib.error
import urllib.request

import pytest

from wattwatch import config
from wattwatch.core.app import App
from wattwatch.storage.db import Database
from wattwatch.storage.rollup import catch_up


async def seed(path) -> None:
    db = Database(path)
    await db.open()
    await db.upsert_device("inverter", "inverter", "1234", "80250900000001")
    now = time.time()
    for i in range(180):
        db.add_sample("inverter", {"ts": now - 3 * 3600 + i * 60, "source": "poll", "inverter_state": "grid_mode",
                                   "grid_voltage": 230.0, "grid_power": 500, "load_power": 480, "battery_soc": 100,
                                   "grid_import_total": 10 + i / 100, "faults": [], "alarms": []})
    await db.add_event("inverter", now - 600, "grid", "warning", "Grid lost: running on battery", {"at": {}})
    await db.add_config("inverter", "settings", {"float_charge_voltage": 54.0}, now - 900)
    await db.flush()
    await catch_up(db)
    await db.close()


@pytest.fixture
async def app(tmp_path):
    await seed(tmp_path / "wattwatch.db")
    cfg = config.Config(data_dir=str(tmp_path))
    cfg.server = config.Server(listen="127.0.0.1:0", tls=False)
    cfg.web = config.Web(enabled=True, listen="127.0.0.1:0", token="s3cret")
    a = App(cfg)
    await a.start()
    yield a
    await a.stop()


def call(app, path, method="GET", body=None, token=None, headers=None):
    req = urllib.request.Request(f"http://127.0.0.1:{app.web.port}{path}", method=method,
                                 data=body.encode() if body else None, headers=dict(headers or {}))
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            data = r.read()
            if r.headers.get("Content-Encoding") == "gzip":
                data = gzip.decompress(data)
            return r.status, dict(r.headers), data
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


async def get(app, path, **kw):
    return await asyncio.to_thread(call, app, path, **kw)


async def test_stored_inverter_without_a_stick(app):
    status, _, body = await get(app, "/api/v1/devices")
    devices = json.loads(body)
    assert status == 200 and [d["id"] for d in devices] == ["inverter"]
    assert devices[0]["status"]["stick_connected"] is False
    assert devices[0]["status"]["inverter_sn"] == "80250900000001"
    _, _, body = await get(app, "/api/v1/devices/inverter/now")
    now = json.loads(body)
    assert now["reading"]["grid_power"] == 500 and now["age"] < 120
    status, _, _ = await get(app, "/healthz")
    assert status == 503  # no stick connected


async def test_history_daily_events_config(app):
    _, _, body = await get(app, "/api/v1/devices/inverter/history?hours=2&points=24&fields=grid_power,bogus")
    h = json.loads(body)
    assert h["fields"] == ["grid_power"] and h["source"] == "samples" and h["rows"][0]["grid_power"] == 500
    _, _, body = await get(app, "/api/v1/devices/inverter/history?hours=720&fields=grid_power,battery_soc")
    assert json.loads(body)["source"] == "hourly"
    _, _, body = await get(app, "/api/v1/devices/inverter/daily?days=2")
    assert sum(d["grid_import_kwh"] for d in json.loads(body)) == pytest.approx(1.79, abs=0.02)
    _, _, body = await get(app, "/api/v1/events?severity=warning")
    assert [e["kind"] for e in json.loads(body)] == ["grid"]
    _, _, body = await get(app, "/api/v1/events?device=wattwatch")
    assert json.loads(body)[0]["kind"] == "app"
    _, _, body = await get(app, "/api/v1/devices/inverter/config")
    assert json.loads(body)["latest"]["data"]["float_charge_voltage"] == 54.0
    status, _, _ = await get(app, "/api/v1/devices/nope/history")
    assert status == 404
    _, _, body = await get(app, "/api/v1/registers")
    assert json.loads(body)["battery_voltage"]["decimals"] == 1


async def test_export_and_stats(app):
    status, headers, body = await get(app, "/api/v1/export?format=csv&device=inverter&hours=24")
    assert status == 200 and "attachment" in headers["Content-Disposition"]
    assert body.decode().count("\n") == 181
    status, _, _ = await get(app, "/api/v1/export?format=sqlite")
    assert status == 400
    _, _, body = await get(app, "/api/v1/stats")
    st = json.loads(body)
    assert st["samples"] == 180 and st["path"] == "wattwatch.db"


async def test_changes_need_the_token(app):
    path = "/api/v1/devices/inverter/cloud"
    assert (await get(app, path, method="PUT", body='{"mode":"off"}'))[0] == 401
    assert (await get(app, path, method="PUT", body='{"mode":"off"}', token="nope"))[0] == 401
    assert (await get(app, path, method="PUT", body='{"mode":"bad"}', token="s3cret"))[0] == 400
    # known inverter, but its stick is not connected: nothing to switch
    assert (await get(app, path, method="PUT", body='{"mode":"off"}', token="s3cret"))[0] == 409
    _, _, body = await get(app, "/api/v1/auth", token="s3cret")
    assert json.loads(body)["changes_allowed"] is True


async def test_dashboard_files(app):
    status, headers, body = await get(app, "/", headers={"Accept-Encoding": "gzip"})
    assert status == 200 and b"<title>wattwatch</title>" in body
    assert "default-src 'self'" in headers["Content-Security-Policy"]
    status, headers, _ = await get(app, "/app.js")
    assert status == 200 and headers["Content-Type"].startswith("text/javascript")
    etag = headers["ETag"]
    assert (await get(app, "/app.js", headers={"If-None-Match": etag}))[0] == 304
    status, _, body = await get(app, "/../../etc/passwd")
    assert status == 200 and b"<title>wattwatch</title>" in body  # unknown paths load the dashboard


async def test_stream_starts(app):
    def first_bytes():
        req = urllib.request.Request(f"http://127.0.0.1:{app.web.port}/api/v1/stream")
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.headers["Content-Type"], r.read(5)

    ctype, data = await asyncio.to_thread(first_bytes)
    assert ctype == "text/event-stream" and data.startswith(b"retry")


async def test_unreadable_database_does_not_stop_wattwatch(tmp_path):
    (tmp_path / "wattwatch.db").write_bytes(b"this is not a database" * 100)
    cfg = config.Config(data_dir=str(tmp_path))
    cfg.server = config.Server(listen="127.0.0.1:0", tls=False)
    cfg.web = config.Web(enabled=True, listen="127.0.0.1:0")
    a = App(cfg)
    await a.start()
    try:
        assert a.db is None and a.server.port
        assert (await get(a, "/api/v1/devices"))[0] == 200
        assert json.loads((await get(a, "/api/v1/overview"))[2])["storage"]["enabled"] is False
    finally:
        await a.stop()


async def test_raw_read_now_and_outputs(app):
    status, _, body = await get(app, "/api/v1/devices/inverter/raw")
    assert status == 200 and json.loads(body) == {"device": "inverter", "words": [], "frames": []}
    path = "/api/v1/devices/inverter/read"
    assert (await get(app, path, method="POST", body='{"what":"live"}', token="s3cret"))[0] == 409
    assert (await get(app, path, method="POST", body='{"what":"bogus"}', token="s3cret"))[0] == 400
    assert (await get(app, "/api/v1/sinks/mqtt", method="PUT", body='{"enabled":false}', token="s3cret"))[0] == 404
    o = json.loads((await get(app, "/api/v1/overview"))[2])
    assert any(r["name"] == "Battery low" for r in o["rules"]) and o["sinks"] == {}
