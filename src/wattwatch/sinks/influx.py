"""InfluxDB writer (v1 or v2 HTTP API, line protocol), batched, with a bounded retry buffer.
Adapted from packwatch's (SamadiPour/packwatch, MIT)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any

from ..storage.export import influx_line

if TYPE_CHECKING:
    from ..config import Influx
    from ..core.app import App

log = logging.getLogger(__name__)
MAX_BUFFER = 50_000


def _tag(v: str) -> str:
    return str(v).replace("\\", "\\\\").replace(" ", r"\ ").replace(",", r"\,").replace("=", r"\=")


class InfluxSink:
    def __init__(self, app: App, cfg: Influx) -> None:
        self.app, self.cfg = app, cfg
        self.enabled = True
        self.buffer: list[str] = []
        self.written = 0
        self.dropped = 0
        self.error: str | None = None
        self._task: asyncio.Task | None = None

    def describe(self) -> dict[str, Any]:
        return {"type": "influxdb", "url": self.cfg.url, "written": self.written, "buffered": len(self.buffer),
                "dropped": self.dropped, "error": self.error}

    async def start(self) -> None:
        self.app.bus.subscribe("reading", self._on_reading)
        self.app.bus.subscribe("backfill", self._on_reading)  # replayed readings land at their own time
        self.app.bus.subscribe("event", self._on_event)
        self._task = asyncio.create_task(self._run(), name="influx-sink")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        with contextlib.suppress(Exception):
            await self.flush()

    def _add(self, line: str) -> None:
        if not self.enabled or not line:
            return
        self.buffer.append(line)
        if len(self.buffer) > MAX_BUFFER:
            n = len(self.buffer) - MAX_BUFFER
            del self.buffer[:n]
            self.dropped += n

    def _on_reading(self, item: tuple[str, dict[str, Any]]) -> None:
        device, reading = item
        self._add(influx_line({"device_id": device, **reading}, self.cfg.measurement))

    def _on_event(self, item: tuple[str, str, str, dict[str, Any]]) -> None:
        device, kind, message, data = item
        msg = message.replace("\\", "\\\\").replace('"', '\\"')
        severity = data.get("severity", "info")
        self._add(f'{_tag(self.cfg.measurement)}_events,device={_tag(device)},kind={_tag(kind)},'
                  f'severity={_tag(severity)} message="{msg}" {int(time.time() * 1e9)}\n')

    def _url(self) -> tuple[str, dict[str, str]]:
        base = self.cfg.url.rstrip("/")
        if self.cfg.version == 1:
            q = {"db": self.cfg.database, "precision": "ns"}
            if self.cfg.username:
                q.update(u=self.cfg.username, p=self.cfg.password)
            return f"{base}/write?{urllib.parse.urlencode(q)}", {}
        q = {"org": self.cfg.org, "bucket": self.cfg.bucket, "precision": "ns"}
        return f"{base}/api/v2/write?{urllib.parse.urlencode(q)}", {"Authorization": f"Token {self.cfg.token}"}

    def _post(self, body: bytes) -> None:
        url, headers = self._url()
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers={"Content-Type": "text/plain; charset=utf-8", **headers})
        with urllib.request.urlopen(req, timeout=15) as r:
            if r.status not in (200, 204):
                raise RuntimeError(f"HTTP {r.status}")

    async def flush(self) -> None:
        if not self.buffer:
            return
        batch, self.buffer = self.buffer[:5000], self.buffer[5000:]
        try:
            await asyncio.to_thread(self._post, "".join(batch).encode())
            self.written += len(batch)
            self.error = None
        except (urllib.error.URLError, OSError, RuntimeError) as e:
            self.error = str(e)
            self.buffer = batch + self.buffer  # keep for the next try
            raise

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self.cfg.batch_seconds)
            try:
                while self.buffer:
                    await self.flush()
            except Exception as e:
                log.warning("InfluxDB write failed: %s", e)
