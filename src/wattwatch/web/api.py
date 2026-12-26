"""REST API v1. Reads are GET; the one change (wattwatch's own cloud relay mode) is a PUT that needs the web
token. Nothing in this API can change the inverter."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

from ..protocol import registers
from ..sinks import prometheus
from ..storage import export as ex
from ..storage.schema import HISTORY_FIELDS
from ..transports.link import CloudMode
from ..transports.relay import RelayError
from .server import HttpError, Request, Response, Router, json_response

if TYPE_CHECKING:
    from ..core.app import App

DEFAULT_FIELDS = "grid_power,load_power,battery_power,pv_total_power,battery_soc,battery_voltage,grid_voltage"
STREAM_TOPICS = ("reading", "status", "event")


def _range(req: Request, default_hours: float = 24) -> tuple[float, float]:
    now = time.time()
    end = req.arg("to", now, float)
    start = req.arg("from", None, float)
    if start is None:
        start = end - req.arg("hours", default_hours, float) * 3600
    if start >= end:
        raise HttpError(400, "from must be before to")
    return start, end


def _decimals(scale: float) -> int:
    """Digits after the point a register's scale gives (0.1 -> 1, 0.01 -> 2, 1 -> 0)."""
    text = f"{abs(scale):.6f}".rstrip("0")
    return len(text.split(".")[1]) if "." in text else 0


def register_info() -> dict[str, Any]:
    """Names and units of every reading key, so clients need no copy of the register map."""
    regs = {r.key: {"name": r.name, "address": r.address, "unit": r.unit, "kind": r.device_class,
                    "decimals": _decimals(r.scale), "relay": r.relay,
                    "group": "setting" if r.state_class is None
                    else "energy" if r.state_class == "total_increasing" else "measurement"}
            for r in registers.REGISTERS}
    for s in registers.ENUM_SETTINGS:
        regs[s.key] = {"name": s.name, "address": s.address, "unit": None, "kind": "enum", "group": "setting",
                       "options": s.options}
    return regs


def register(r: Router, app: App) -> None:
    def device_id(req: Request) -> str:
        d = req.params["id"]
        if d not in app.device_ids():
            raise HttpError(404, f"no device {d!r}")
        return d

    def db() -> Any:
        if app.db is None:
            raise HttpError(404, "storage is off ([storage] enabled = false)")
        return app.db

    async def healthz(req: Request) -> Response:
        devices = [app.status(x) for x in app.runners.values()]
        ok = bool(devices) and all(d["connected"] and d["reading_age"] is not None
                                   and d["reading_age"] <= max(3 * x.poll.interval, 900)
                                   for d, x in zip(devices, app.runners.values(), strict=True))
        return json_response({"ok": ok, "devices": devices}, 200 if ok else 503)

    async def metrics(req: Request) -> Response:
        return Response(200, prometheus.render(app).encode(), "text/plain; version=0.0.4")

    async def overview(req: Request) -> Response:
        return json_response(app.overview())

    async def auth(req: Request) -> Response:
        w = app.cfg.web
        return json_response({"auth": w.auth, "token_set": bool(w.token),
                              "changes_allowed": app.web.authorized(req, True) if app.web else False})

    async def registers_(req: Request) -> Response:
        return json_response(register_info())

    async def devices(req: Request) -> Response:
        return json_response([app.device_view(d) for d in app.device_ids()])

    async def device(req: Request) -> Response:
        return json_response(app.device_view(device_id(req)))

    async def now(req: Request) -> Response:
        d = device_id(req)
        runner = app.runners.get(d)
        reading = runner.reading if runner else None
        if reading is None and app.db is not None:
            reading = await app.db.latest(d)
        return json_response({"device": d, "reading": reading, "status": app.device_view(d)["status"],
                              "age": round(time.time() - reading["ts"], 1) if reading else None})

    async def history(req: Request) -> Response:
        d = device_id(req)
        start, end = _range(req)
        fields = [f for f in req.arg("fields", DEFAULT_FIELDS).split(",") if f in HISTORY_FIELDS]
        points = max(10, min(req.arg("points", 600, int), 5000))
        data = await db().history(d, start, end, points, fields)
        return json_response({"device": d, "from": start, "to": end, **data})

    async def samples(req: Request) -> Response:
        d = device_id(req)
        start, end = _range(req, 1)
        return json_response(await db().samples(d, start, end, min(req.arg("limit", 2000, int), 20000)))

    async def events(req: Request) -> Response:
        dev = device_id(req) if req.params.get("id") else req.arg("device")
        kinds = [k for k in req.arg("kinds", "").split(",") if k]
        rows = await db().events(dev, req.arg("from", 0, float), req.arg("to", None, float),
                                 max(1, min(req.arg("limit", 300, int), 100000)), kinds, req.arg("severity", "info"))
        return json_response(rows)

    async def event_kinds(req: Request) -> Response:
        return json_response(await db().query("SELECT kind, COUNT(*) AS n FROM events GROUP BY kind ORDER BY kind"))

    async def daily(req: Request) -> Response:
        d = device_id(req)
        return json_response(await db().daily(d, max(1, min(req.arg("days", 30, int), 3660))))

    async def config(req: Request) -> Response:
        d = device_id(req)
        rows = await db().config(d, "settings", max(1, min(req.arg("limit", 50, int), 1000)))
        return json_response({"latest": rows[0] if rows else None, "history": rows,
                              "bms_full_capacity": await db().last_full_capacity(d)})

    async def cloud_get(req: Request) -> Response:
        d = device_id(req)
        view = app.device_view(d)
        return json_response({"mode": view["status"]["cloud_mode"], "config_mode": app.cfg.cloud.mode,
                              **view["status"]["cloud"],
                              **{k: view["status"].get(k) for k in ("to_cloud", "from_cloud", "dropped", "kept_local",
                                                                     "buffered", "local_replies")}})

    async def cloud_put(req: Request) -> Response:
        d = device_id(req)
        mode = req.json().get("mode")
        try:
            CloudMode(mode)
        except ValueError as e:
            raise HttpError(400, 'expected {"mode": "off" | "readonly" | "mirror"}') from e
        if d not in app.runners:
            raise HttpError(409, "the inverter's stick is not connected; the mode can change once it is")
        try:
            app.set_cloud_mode(d, mode)
        except ValueError as e:
            raise HttpError(409, str(e)) from e
        return json_response(app.device_view(d))

    async def raw(req: Request) -> Response:
        """Every register word seen (with where and when it came from, and the reading key it feeds) and the
        stored raw messages. For mapping registers and for debugging the stick."""
        d = device_id(req)
        runner = app.runners.get(d)
        words = []
        if runner:
            keys, now_ = registers.address_keys(), time.time()
            for a in sorted(runner.words):
                v = runner.words[a]
                when, source = runner.word_meta.get(a, (None, None))
                words.append({"address": f"0x{a:04X}", "value": v, "hex": f"{v:04X}",
                              "signed": v - 0x10000 if v >= 0x8000 else v, "key": keys.get(a), "source": source,
                              "age": None if when is None else round(now_ - when, 1)})
        frames: list[dict[str, Any]] = []
        limit = max(0, min(req.arg("frames", 50, int), 5000))
        if app.db is not None and limit:
            kinds = [k for k in req.arg("kinds", "").split(",") if k]
            frames = await app.db.raw(d, req.arg("from", 0, float), req.arg("to", None, float), limit, kinds,
                                      req.arg("direction"))
        return json_response({"device": d, "words": words, "frames": frames})

    async def read_now(req: Request) -> Response:
        """Read now (reads only): {"what": "live" | "counters" | "settings" | "all"}."""
        d = device_id(req)
        tiers = {"live": ["fast"], "counters": ["fast", "medium"], "settings": ["slow"],
                 "all": ["fast", "medium", "slow"]}.get(req.json().get("what", "live"))
        if tiers is None:
            raise HttpError(400, 'what: "live", "counters", "settings" or "all"')
        runner = app.runners.get(d)
        if runner is None or not runner.link.attached:
            raise HttpError(409, "the inverter is not connected")
        try:
            ok = await asyncio.wait_for(runner.read_tiers(tiers), 60)
        except TimeoutError as e:
            raise HttpError(503, "the inverter did not answer in time") from e
        if not ok:
            raise HttpError(503, "the inverter did not answer")
        return json_response({"device": d, "reading": runner.reading})

    async def relay_post(req: Request) -> Response:
        """A Bluetooth relay's readings (docs/relay.md). Answered once they are stored."""
        try:
            return json_response(await app.relay.post(req.json()))
        except RelayError as e:
            raise HttpError(400, str(e)) from e

    async def relay_firmware(req: Request) -> Response:
        image = await asyncio.to_thread(app.relay.firmware_image)
        if image is None:
            raise HttpError(404, "no firmware to offer (relay.firmware)")
        return Response(200, image, "application/octet-stream")

    async def sink_put(req: Request) -> Response:
        enabled = req.json().get("enabled")
        if not isinstance(enabled, bool):
            raise HttpError(400, "enabled: true or false")
        try:
            await app.set_sink_enabled(req.params["name"], enabled)
        except ValueError as e:
            raise HttpError(404, str(e)) from e
        return json_response({"name": req.params["name"], "enabled": enabled})

    async def stats(req: Request) -> Response:
        st = await db().stats()
        st["path"] = st["path"].rsplit("/", 1)[-1]  # file name only
        return json_response(st)

    async def export(req: Request) -> Response:
        fmt = req.arg("format", "csv")
        table = req.arg("table", "samples")
        if fmt == "sqlite":
            raise HttpError(400, "a database copy is available from the command line (wattwatch db backup)")
        dev = req.arg("device")
        if dev and dev not in app.device_ids():
            raise HttpError(404, f"no device {dev!r}")
        start, end = _range(req, 24)
        try:
            chunks = await ex.export(db(), fmt, table, dev, start, end, utc=req.arg("utc", "0") == "1")
        except ValueError as e:
            raise HttpError(400, str(e)) from e
        ext = {"csv": "csv", "jsonl": "jsonl", "json": "json", "influx": "lp"}[fmt]
        ctype = {"csv": "text/csv", "jsonl": "application/x-ndjson", "json": "application/json",
                 "influx": "text/plain"}[fmt]
        who = re.sub(r"[^A-Za-z0-9_-]+", "_", dev or "all")
        name = f"wattwatch-{who}-{table}-{time.strftime('%Y%m%d-%H%M', time.localtime(end))}.{ext}"
        return Response(200, chunks, f"{ctype}; charset=utf-8",  # type: ignore[arg-type]
                        {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    async def stream(req: Request) -> Response:
        only = req.arg("device")
        topics = [t for t in (req.arg("topics") or ",".join(STREAM_TOPICS)).split(",") if t in STREAM_TOPICS]
        q: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=1000)

        def handler(topic: str):
            def put(payload: Any) -> None:
                if only and payload[0] != only:
                    return
                if not q.full():
                    q.put_nowait((topic, payload))
            return put

        unsubscribe = [app.bus.subscribe(t, handler(t)) for t in topics]

        def encode(topic: str, payload: Any) -> dict[str, Any]:
            if topic == "reading":
                return {"device_id": payload[0], **payload[1]}
            if topic == "status":
                return {"device_id": payload[0], "data": payload[1]}
            dev, kind, message, data = payload
            data = dict(data)
            severity = data.pop("severity", "info")
            return {"device_id": dev, "ts": time.time(), "kind": kind, "severity": severity, "message": message,
                    "data": data}

        async def gen() -> AsyncIterator[bytes]:
            try:
                yield b"retry: 3000\n\n"
                if "reading" in topics:
                    for d, runner in list(app.runners.items()):
                        if runner.reading and (not only or d == only):
                            body = json.dumps({"device_id": d, **runner.reading}, default=str)
                            yield f"event: reading\ndata: {body}\n\n".encode()
                while True:
                    try:
                        topic, payload = await asyncio.wait_for(q.get(), 15)
                    except TimeoutError:
                        yield f"event: ping\ndata: {time.time():.0f}\n\n".encode()  # visible to EventSource
                        continue
                    body = json.dumps(encode(topic, payload), default=str)
                    yield f"event: {topic}\ndata: {body}\n\n".encode()
            finally:
                for u in unsubscribe:
                    u()

        return Response(200, gen(), "text/event-stream", {"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    r.add("GET", "/healthz", healthz)
    r.add("GET", "/metrics", metrics)
    r.add("GET", "/api/v1/overview", overview)
    r.add("GET", "/api/v1/auth", auth)
    r.add("GET", "/api/v1/registers", registers_)
    r.add("GET", "/api/v1/stats", stats)
    r.add("GET", "/api/v1/events", events)
    r.add("GET", "/api/v1/events/kinds", event_kinds)
    r.add("GET", "/api/v1/export", export)
    r.add("GET", "/api/v1/stream", stream)
    r.add("GET", "/api/v1/devices", devices)
    r.add("GET", "/api/v1/devices/{id}", device)
    r.add("GET", "/api/v1/devices/{id}/now", now)
    r.add("GET", "/api/v1/devices/{id}/history", history)
    r.add("GET", "/api/v1/devices/{id}/samples", samples)
    r.add("GET", "/api/v1/devices/{id}/events", events)
    r.add("GET", "/api/v1/devices/{id}/daily", daily)
    r.add("GET", "/api/v1/devices/{id}/config", config)
    r.add("GET", "/api/v1/devices/{id}/cloud", cloud_get)
    r.add("GET", "/api/v1/devices/{id}/raw", raw)
    r.add("PUT", "/api/v1/devices/{id}/cloud", cloud_put, "change")
    r.add("POST", "/api/v1/devices/{id}/read", read_now, "change")
    r.add("PUT", "/api/v1/sinks/{name}", sink_put, "change")
    r.add("POST", "/api/v1/relay", relay_post, "relay")
    r.add("GET", "/api/v1/relay/firmware", relay_firmware, "relay")
