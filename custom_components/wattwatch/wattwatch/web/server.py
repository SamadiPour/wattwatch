"""A small read-mostly HTTP API (standard library, asyncio).

  GET /api/v1/devices                 every device: status and latest reading
  GET /api/v1/devices/<id>            one device
  GET /healthz                        200 while every device's stick is connected and readings are fresh, else 503
  GET /metrics                        Prometheus
  PUT /api/v1/devices/<id>/cloud      {"mode": "off" | "readonly" | "mirror"}; needs web.token as a Bearer token

Nothing here can change the inverter; the only write changes wattwatch's own cloud relay mode.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
from typing import TYPE_CHECKING, Any

from ..sinks import prometheus

if TYPE_CHECKING:
    from ..core.app import App

log = logging.getLogger(__name__)

MAX_BODY = 4096
REASONS = {200: "OK", 204: "No Content", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
           404: "Not Found", 405: "Method Not Allowed", 413: "Payload Too Large", 503: "Service Unavailable"}


class WebServer:
    def __init__(self, app: App, host: str, port: int, token: str = "") -> None:
        self.app, self.host, self.port, self.token = app, host, port, token
        self._server: asyncio.base_events.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, self.host, self.port)
        if self.port == 0:
            self.port = self._server.sockets[0].getsockname()[1]
        log.info("HTTP API on http://%s:%s", self.host, self.port)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            with contextlib.suppress(Exception):
                await self._server.wait_closed()

    def _device(self, device_id: str) -> dict[str, Any] | None:
        runner = self.app.runners.get(device_id)
        if runner is None:
            return None
        return {"id": runner.id, "status": self.app.status(runner), "reading": runner.reading}

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:] if ln)}
            length = int(headers.get("content-length") or 0)
            if length > MAX_BODY:
                await self._send(writer, 413, {"error": "body too large"})
                return
            body = await reader.readexactly(length) if length else b""
            status, payload, ctype = await self._route(method, target.split("?", 1)[0], headers, body)
            await self._send(writer, status, payload, ctype)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ValueError, OSError):
            pass
        finally:
            writer.close()

    async def _route(self, method: str, path: str, headers: dict[str, str], body: bytes
                     ) -> tuple[int, Any, str]:
        parts = [p for p in path.split("/") if p]
        if method == "GET" and path == "/metrics":
            return 200, prometheus.render(self.app), "text/plain; version=0.0.4"
        if method == "GET" and path == "/healthz":
            devices = [self._device(d) for d in self.app.runners]
            ok = bool(devices) and all(
                d and d["status"]["stick_connected"] and d["status"]["reading_age"] is not None
                and d["status"]["reading_age"] <= max(3 * self.app.cfg.poll.interval, 900) for d in devices)
            return (200 if ok else 503), {"ok": ok, "devices": [d["status"] for d in devices if d]}, "application/json"
        if parts[:3] == ["api", "v1", "devices"]:
            if len(parts) == 3 and method == "GET":
                return 200, [self._device(d) for d in self.app.runners], "application/json"
            if len(parts) == 4 and method == "GET":
                dev = self._device(parts[3])
                return (200, dev, "application/json") if dev else (404, {"error": "no such device"},
                                                                    "application/json")
            if len(parts) == 5 and parts[4] == "cloud" and method == "PUT":
                return self._set_cloud(parts[3], headers, body)
            return 405, {"error": "method not allowed"}, "application/json"
        return 404, {"error": "not found"}, "application/json"

    def _set_cloud(self, device_id: str, headers: dict[str, str], body: bytes) -> tuple[int, Any, str]:
        if not self.token:
            return 403, {"error": "set web.token to allow changing the cloud mode"}, "application/json"
        given = headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not hmac.compare_digest(given.encode(), self.token.encode()):
            return 401, {"error": "bad token"}, "application/json"
        if device_id not in self.app.runners:
            return 404, {"error": "no such device"}, "application/json"
        try:
            mode = json.loads(body or b"{}")["mode"]
            self.app.set_cloud_mode(device_id, mode)
        except (ValueError, KeyError, TypeError):
            return 400, {"error": 'expected {"mode": "off" | "readonly" | "mirror"}'}, "application/json"
        return 200, self._device(device_id), "application/json"

    @staticmethod
    async def _send(writer: asyncio.StreamWriter, status: int, payload: Any,
                    ctype: str = "application/json") -> None:
        data = payload.encode() if isinstance(payload, str) else json.dumps(payload, default=str).encode()
        head = (f"HTTP/1.1 {status} {REASONS.get(status, 'OK')}\r\nContent-Type: {ctype}\r\n"
                f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n")
        writer.write(head.encode() + data)
        with contextlib.suppress(Exception):
            await writer.drain()
