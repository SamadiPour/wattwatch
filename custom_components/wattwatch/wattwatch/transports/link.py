"""One WattSeek Wi-Fi stick: its protocol, independent of how its MQTT messages travel.

A server session calls `on_uplink()` with every message the stick publishes and gives the link a
`publish` coroutine for messages to the stick. A cloud relay (cloud.py), when the cloud mode is not
`off`, calls `on_cloud_downlink()` with everything the vendor cloud sends and gives the link an
`upstream` coroutine for messages to the cloud.

What goes where:

- wattwatch's own reads are tagged with execute ids it generated; their answers are kept local and
  never reach the cloud, so the cloud sees exactly the traffic it would see without wattwatch.
- The stick's periodic uploads, its housekeeping and the answers to the cloud's own requests go to the
  cloud (buffered while the cloud link is down) and are decoded locally too.
- In `readonly` mode only the cloud's read requests and housekeeping answers reach the stick; anything
  else is dropped and reported. In `mirror` mode everything from the cloud passes unchanged.
- Housekeeping (register, time sync, firmware check) the cloud does not answer within a few seconds, or
  at all in `off` mode, is answered locally, so local readings never depend on the cloud.

One request at a time: wattwatch's reads and the cloud's passthrough requests share one lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime
from enum import StrEnum
from typing import Any

from ..protocol import modbus, safety, stick

log = logging.getLogger(__name__)

Publish = Callable[[str, bytes], Awaitable[None]]  # (topic suffix after the stick's prefix, payload)


class CloudMode(StrEnum):
    OFF = "off"  # local only: nothing reaches the vendor cloud
    READONLY = "readonly"  # the cloud gets the data and may read; its other commands are dropped
    MIRROR = "mirror"  # the cloud gets everything and may send anything, as without wattwatch


class LinkError(Exception):
    pass


HOUSEKEEPING_FALLBACK = 5.0  # seconds the cloud gets to answer the stick's housekeeping
CLOUD_WAIT = 15.0  # a stick that connects before the cloud relay is up waits this long for it
REQUEST_TIMEOUT = 15.0
OURS_TTL = 900.0  # remember our execute ids this long, so late answers never leak to the cloud
ONLINE_WINDOW = 900.0  # the stick counts as online while it spoke to us this recently


class StickLink:
    def __init__(self, stick_id: str, name: str = "", cloud_mode: CloudMode | str = CloudMode.OFF, *,
                 inverter_id: str | None = None, upload_buffer: int = 288,
                 now: Callable[[], datetime] = lambda: datetime.now().astimezone()) -> None:
        self.stick_id = stick_id
        self.name = name or stick_id
        self.cloud_mode = CloudMode(cloud_mode)
        self.inverter_id = inverter_id  # the id handed to the stick at sub-device registration
        self.inverter_sn: str | None = None
        self.stick_status: dict[str, Any] = {}
        self.publish: Publish | None = None
        self.upstream: Publish | None = None
        self.upstream_ready: Callable[[], bool] = lambda: False
        self.on_words: Callable[[dict[int, int], str], None] | None = None  # (words, source)
        self.on_event: Callable[[str, str, dict[str, Any]], None] | None = None  # (kind, message, data)
        self.on_cloud_mode: Callable[[CloudMode], None] | None = None
        self.on_inverter_id: Callable[[str], None] | None = None
        self.on_attach: Callable[[bool], None] | None = None
        self.attached_at: float | None = None
        self.last_seen: float | None = None
        self.stats = {"to_cloud": 0, "from_cloud": 0, "dropped": 0, "kept_local": 0, "buffered": 0,
                      "local_replies": 0, "requests": 0, "request_errors": 0}
        self._now = now
        self._lock = asyncio.Lock()
        self._pending: dict[str, asyncio.Future[list[dict[str, Any]]]] = {}
        self._cloud_pending: dict[str, asyncio.Future[list[dict[str, Any]]]] = {}
        self._ours: dict[str, float] = {}  # execute id -> expiry (monotonic)
        self._housekeeping: dict[str, str] = {}  # traceId -> funcKey, forwarded and not yet answered
        self._buffer: deque[tuple[str, bytes]] = deque(maxlen=max(0, upload_buffer))
        self._jobs: set[asyncio.Task] = set()

    # ----- channel side -----

    def attach(self, publish: Publish) -> None:
        self.publish = publish
        self.attached_at = self.last_seen = time.monotonic()
        if self.on_attach:
            self.on_attach(True)

    def detach(self) -> None:
        was = self.publish is not None
        self.publish = None
        self.attached_at = None
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(LinkError("stick disconnected"))
        if was and self.on_attach:
            self.on_attach(False)

    @property
    def attached(self) -> bool:
        return self.publish is not None

    @property
    def online(self) -> bool:
        return self.attached and self.last_seen is not None and time.monotonic() - self.last_seen < ONLINE_WINDOW

    def set_cloud_mode(self, mode: CloudMode | str) -> None:
        mode = CloudMode(mode)
        if mode != self.cloud_mode:
            self.cloud_mode = mode
            log.info("%s: cloud mode %s", self.name, mode)
            if self.on_cloud_mode:
                self.on_cloud_mode(mode)

    def describe(self) -> dict[str, Any]:
        return {"stick_id": self.stick_id, "attached": self.attached, "online": self.online,
                "inverter_sn": self.inverter_sn, "cloud_mode": str(self.cloud_mode),
                "buffered_uploads": len(self._buffer), "stick_status": dict(self.stick_status), **self.stats}

    def _event(self, kind: str, message: str, **data: Any) -> None:
        log.info("%s: %s", self.name, message)
        if self.on_event:
            with contextlib.suppress(Exception):
                self.on_event(kind, message, data)

    def _background(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._jobs.add(task)
        task.add_done_callback(self._jobs.discard)

    # ----- to the stick -----

    async def _send_local(self, suffix: str, message: dict[str, Any]) -> None:
        """Everything wattwatch itself sends to the stick goes through the read-only guard here."""
        try:
            safety.check_local_message(message)
        except safety.ReadOnlyViolation as e:
            self._event("guard", f"blocked a message to the stick: {e}", method=message.get("method"))
            raise
        if not self.publish:
            raise LinkError("stick not connected")
        await self.publish(suffix, stick.dumps(message))

    async def _answer_locally(self, func: str, trace_id: str | None, params: dict[str, Any]) -> None:
        if func == stick.FUNC_REGISTER and not self.inverter_id:  # only reached in off mode
            self.inverter_id = stick.new_execute_id()
            if self.on_inverter_id:
                self.on_inverter_id(self.inverter_id)
        body = stick.local_reply(func, params, self.inverter_id or "", self._now())
        if body is None or not self.publish:
            return
        suffix, message = stick.stick_down(trace_id, stick.HOUSEKEEPING_REQUESTS[func], body)
        await self._send_local(suffix, message)
        self.stats["local_replies"] += 1
        log.debug("%s: answered %s locally", self.name, func)

    async def request(self, frames: list[bytes], timeout: float = REQUEST_TIMEOUT) -> list[bytes | None]:
        """Run RTU frames through the stick; the raw answers in order (None where there was none)."""
        if not self.publish:
            raise LinkError("stick not connected")
        async with self._lock:
            execute_id = stick.new_execute_id()
            now = time.monotonic()
            self._ours = {k: v for k, v in self._ours.items() if v > now}
            self._ours[execute_id] = now + OURS_TTL
            suffix, message = stick.passthrough(frames, execute_id)
            fut: asyncio.Future[list[dict[str, Any]]] = asyncio.get_running_loop().create_future()
            self._pending[execute_id] = fut
            self.stats["requests"] += 1
            try:
                await self._send_local(suffix, message)
                content = await asyncio.wait_for(fut, timeout)
            except TimeoutError as e:
                self.stats["request_errors"] += 1
                raise LinkError(f"no answer within {timeout:.0f} s") from e
            except (LinkError, ConnectionError) as e:
                self.stats["request_errors"] += 1
                raise LinkError(str(e)) from e
            finally:
                self._pending.pop(execute_id, None)
        answers: dict[str, bytes | None] = {}
        for item in content:
            raw = item.get("data")
            try:
                answers[str(item.get("cmd", "")).upper()] = bytes.fromhex(raw) if raw else None
            except ValueError:
                answers[str(item.get("cmd", "")).upper()] = None
        return [answers.get(f.hex().upper()) for f in frames]

    async def read_spans(self, spans: list[tuple[int, int]]) -> dict[tuple[int, int], list[int] | None]:
        """Read several register spans in one passthrough exchange."""
        frames = [modbus.build_read(start, count) for start, count in spans]
        raw = await self.request(frames)
        out: dict[tuple[int, int], list[int] | None] = {}
        for (start, count), resp in zip(spans, raw, strict=True):
            try:
                out[(start, count)] = (modbus.parse_read_response(resp, modbus.SLAVE, modbus.FC_READ_HOLDING, count)
                                       if resp else None)
            except modbus.ModbusError as e:
                log.debug("%s: read %#06x+%d: %s", self.name, start, count, e)
                out[(start, count)] = None
        return out

    # ----- from the stick -----

    def _emit_words(self, content: list[dict[str, Any]], source: str) -> None:
        words: dict[int, int] = {}
        for item in content if isinstance(content, list) else []:
            if isinstance(item, dict):
                words.update(modbus.words_from_exchange(str(item.get("cmd", "")), item.get("data")))
        if words and self.on_words:
            self.on_words(words, source)

    async def _forward_up(self, suffix: str, payload: bytes, *, bufferable: bool = False) -> None:
        if self.cloud_mode == CloudMode.OFF:
            return
        if self.upstream and self.upstream_ready():
            try:
                await self.upstream(suffix, payload)
                self.stats["to_cloud"] += 1
                return
            except Exception as e:  # cloud trouble never stops local monitoring
                log.debug("%s: forward to cloud failed: %s", self.name, e)
        if bufferable and self._buffer.maxlen:
            self._buffer.append((suffix, payload))
            self.stats["buffered"] += 1

    async def flush_buffer(self) -> None:
        """Send uploads held while the cloud was unreachable (the stick would have replayed them itself)."""
        while self._buffer and self.cloud_mode != CloudMode.OFF and self.upstream and self.upstream_ready():
            suffix, payload = self._buffer[0]
            try:
                await self.upstream(suffix, payload)
            except Exception as e:
                log.debug("%s: buffer flush stopped: %s", self.name, e)
                return
            self._buffer.popleft()
            self.stats["to_cloud"] += 1

    async def on_uplink(self, suffix: str, payload: bytes) -> None:
        """Every message the stick publishes."""
        self.last_seen = time.monotonic()
        message = stick.parse(payload)
        if message is None:
            await self._forward_up(suffix, payload)
            return
        method = message.get("method")
        params = message.get("params") or {}
        if method == stick.METHOD_STICK_UP:
            await self._on_stick_up(suffix, payload, message, params)
            return
        if method == stick.METHOD_UP:
            content = params.get("content") or []
            execute_id = params.get("executeId")
            if execute_id is not None and str(execute_id) in self._ours:
                fut = self._pending.get(str(execute_id))
                if fut and not fut.done():
                    fut.set_result(content)
                self.stats["kept_local"] += 1
                return  # our own read: never forwarded
            if execute_id is not None:
                fut = self._cloud_pending.get(str(execute_id))
                if fut and not fut.done():
                    fut.set_result(content)
                await self._forward_up(suffix, payload)
                self._emit_words(content, "cloud")
                return
            await self._forward_up(suffix, payload, bufferable=True)
            self._emit_words(content, "upload")
            return
        await self._forward_up(suffix, payload)

    async def _on_stick_up(self, suffix: str, payload: bytes, message: dict[str, Any],
                           params: dict[str, Any]) -> None:
        func = params.get("funcKey")
        data = params.get("data") or {}
        if func == stick.FUNC_STATUS and isinstance(data, dict):
            self.stick_status = dict(data)
            self.inverter_sn = data.get("deviceIdentifier") or self.inverter_sn
        elif func == stick.FUNC_REGISTER and isinstance(data, dict):
            self.inverter_sn = data.get("identifier") or self.inverter_sn
        if func not in stick.HOUSEKEEPING_REQUESTS:
            await self._forward_up(suffix, payload)
            return
        trace_id = message.get("traceId")
        if self.cloud_mode == CloudMode.OFF:
            await self._answer_locally(func, trace_id, params)
            return
        # The stick connects first and the relay a moment later: give the relay time, so the cloud's own
        # answers (above all the inverter id it hands out at registration) reach the stick.
        self._background(self._forward_housekeeping(suffix, payload, trace_id, func, params))

    async def _forward_housekeeping(self, suffix: str, payload: bytes, trace_id: str | None, func: str,
                                    params: dict[str, Any]) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + CLOUD_WAIT
        while not (self.upstream and self.upstream_ready()) and loop.time() < deadline \
                and self.cloud_mode != CloudMode.OFF and self.publish:
            await asyncio.sleep(0.2)
        if self.cloud_mode != CloudMode.OFF and self.upstream and self.upstream_ready():
            if trace_id:
                self._housekeeping[trace_id] = func
            await self._forward_up(suffix, payload)
            if trace_id:
                loop.call_later(HOUSEKEEPING_FALLBACK,
                                lambda: self._background(self._fallback(trace_id, func, params)))
            return
        await self._fallback_answer(func, trace_id, params)

    async def _fallback_answer(self, func: str, trace_id: str | None, params: dict[str, Any]) -> None:
        """Answer locally because the cloud did not. In a cloud mode, never invent an inverter id: the
        stick would then report under an id the cloud does not know. Without a cached cloud id, leave the
        registration unanswered; the stick asks again about every 16 s."""
        if func == stick.FUNC_REGISTER and not self.inverter_id and self.cloud_mode != CloudMode.OFF:
            self._event("cloud", "the cloud has not answered the stick's registration yet; waiting for it",
                        func=func)
            return
        with contextlib.suppress(LinkError, safety.ReadOnlyViolation):
            await self._answer_locally(func, trace_id, params)

    async def _fallback(self, trace_id: str, func: str, params: dict[str, Any]) -> None:
        if self._housekeeping.pop(trace_id, None) is not None:
            self._event("cloud", f"the cloud did not answer {func} in time", func=func)
            await self._fallback_answer(func, trace_id, params)

    # ----- from the vendor cloud -----

    async def on_cloud_downlink(self, suffix: str, payload: bytes) -> None:
        if self.cloud_mode == CloudMode.OFF or not self.publish:
            return
        self.stats["from_cloud"] += 1
        message = stick.parse(payload)
        method = message.get("method") if message else None
        params = (message or {}).get("params") or {}
        if self.cloud_mode == CloudMode.READONLY:
            allowed, why = safety.cloud_readonly_verdict(message)
            if not allowed:
                self.stats["dropped"] += 1
                self._event("cloud", f"dropped a cloud message ({why})", reason=why, method=method)
                trace_id = (message or {}).get("traceId")
                func = next((f for f, r in stick.HOUSEKEEPING_REQUESTS.items() if r == params.get("funcKey")), None)
                if method == stick.METHOD_STICK_DOWN and func == stick.FUNC_OTA:
                    self._housekeeping.pop(trace_id, None)
                    await self._answer_locally(func, trace_id, {})  # "no update", so the stick stops asking
                return
        if method == stick.METHOD_STICK_DOWN:
            self._housekeeping.pop((message or {}).get("traceId"), None)
            if params.get("funcKey") == stick.REPLY_REGISTER:
                device_id = (((params.get("body") or {}).get("data")) or {}).get("deviceId")
                if device_id and str(device_id) != self.inverter_id:
                    self.inverter_id = str(device_id)
                    if self.on_inverter_id:
                        self.on_inverter_id(self.inverter_id)
            await self.publish(suffix, payload)
            return
        if method == stick.METHOD_DOWN:
            execute_id = str(params.get("executeId"))
            async with self._lock:  # one request at a time, shared with wattwatch's own reads
                fut: asyncio.Future[list[dict[str, Any]]] = asyncio.get_running_loop().create_future()
                self._cloud_pending[execute_id] = fut
                try:
                    if not self.publish:
                        return
                    await self.publish(suffix, payload)
                    await asyncio.wait_for(fut, REQUEST_TIMEOUT)
                except (TimeoutError, ConnectionError):
                    pass
                finally:
                    self._cloud_pending.pop(execute_id, None)
            return
        await self.publish(suffix, payload)
