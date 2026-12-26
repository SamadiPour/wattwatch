"""Bluetooth link to an inverter: reads through the Wi-Fi stick's local Bluetooth protocol (protocol/ble.py).

Needs bleak (`pip install bleak`, or the `ble` extra) and a Bluetooth adapter in range. `BleLink` offers
DeviceRunner what StickLink offers it, so readings, storage, outputs and alerts are the same over both. There is no
cloud here: only wattwatch's own reads travel over it.

The stick takes one Bluetooth client at a time and stops advertising while it has one, so the vendor's app cannot
use Bluetooth while wattwatch is connected (its cloud view still works), and the other way round.

Connections do not last: some sticks stop answering every few minutes, and with a weak signal one packet that does
not get through ends the connection. A long answer is a long packet, so at -80 dBm a read of 92 registers never came
back, while reads of 16 mostly do (seen 2026-12-26; the runner keeps to 16 anyway). A new connection takes seconds,
or up to a minute with a weak signal. So the link reconnects by itself, reads go on where they were, and it counts as
down only once that has not worked for `GRACE` seconds.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..protocol import ble, modbus, safety
from .link import CloudMode, LinkError

log = logging.getLogger(__name__)

SCAN_TIMEOUT = 45.0  # a far stick's advertisements get through only now and then
CONNECT_TIMEOUT = 45.0
UNLOCK_WAIT = 1.5  # the stick takes the session's opening frame without a dependable answer
ANSWER_TIMEOUT = 8.0
LATE_ANSWER = 2.0  # answers carry no request id: after a miss, let a late one arrive before the next read goes out
MISSES = 2  # unanswered reads in a row before the connection is made again
ATTEMPTS = 3  # times one read may lose the connection before it is left out
GRACE = 180.0
RECONNECT_WAIT = 120.0  # a read waits this long for a connection that is being made again
RETRY_MIN, RETRY_MAX = 2.0, 15.0  # short: with a weak signal it is the number of tries that counts


class NoConnection(LinkError):
    """No connection, and none came within RECONNECT_WAIT."""


@dataclass(slots=True)
class Found:
    """A stick seen while scanning."""
    address: str  # MAC on Linux and Windows; on macOS an id that only this Mac uses
    name: str | None
    rssi: int | None
    stick: bool = True  # advertises the stick's service


# (address or name, called when the connection is lost) -> (connected bleak client, what was found)
OpenClient = Callable[[str, Callable[[Any], None]], Awaitable[tuple[Any, Found]]]


def _bleak() -> Any:
    try:
        import bleak
    except ImportError as e:
        raise LinkError("Bluetooth needs bleak: pip install bleak") from e
    return bleak


def _why(e: Exception) -> str:
    return str(e) or {"TimeoutError": "timed out"}.get(type(e).__name__, type(e).__name__)


def _found(device: Any, adv: Any) -> Found:
    return Found(device.address, adv.local_name or device.name, adv.rssi,
                 ble.SERVICE_UUID in [u.lower() for u in adv.service_uuids or ()])


async def scan(timeout: float = 15.0, show_all: bool = False) -> list[Found]:
    """The sticks in range (or every Bluetooth device), strongest signal first."""
    try:
        seen = await _bleak().BleakScanner.discover(timeout=timeout, return_adv=True)
    except LinkError:
        raise
    except Exception as e:  # no adapter, Bluetooth off, no permission: bleak's own words
        raise LinkError(f"cannot scan: {e}") from e
    found = [_found(device, adv) for device, adv in seen.values()]
    return sorted((f for f in found if show_all or f.stick), key=lambda f: -(f.rssi or -999))


async def open_client(target: str, on_lost: Callable[[Any], None]) -> tuple[Any, Found]:
    """Find a stick by address or name and connect to it."""
    bleak = _bleak()
    match: asyncio.Future[tuple[Any, Found]] = asyncio.get_running_loop().create_future()

    def seen(device: Any, adv: Any) -> None:
        f = _found(device, adv)
        if not match.done() and target.lower() in (f.address.lower(), (f.name or "").lower()):
            match.set_result((device, f))

    async with bleak.BleakScanner(detection_callback=seen):
        try:
            device, found = await asyncio.wait_for(match, SCAN_TIMEOUT)
        except TimeoutError as e:
            raise LinkError(f"{target} not seen in {SCAN_TIMEOUT:.0f} s: out of range, or another Bluetooth client "
                            "(the vendor's app?) is connected to it") from e
    client = bleak.BleakClient(device, disconnected_callback=on_lost, timeout=CONNECT_TIMEOUT)
    await client.connect()
    return client, found


class BleLink:
    transport = "ble"
    cloud_mode = CloudMode.OFF
    clock_offset = None
    inverter_sn = None  # the runner's readings have it

    def __init__(self, address: str, name: str = "", *, opener: OpenClient = open_client) -> None:
        self.address = self.stick_id = address  # what identifies this inverter, as the stick id does over Wi-Fi
        self.name = name or address
        self.found: Found | None = None
        self.error: str | None = None  # why there is no connection
        self.attached_at: float | None = None
        self.stats = {"requests": 0, "request_errors": 0, "connects": 0}
        self.on_words: Callable[[dict[int, int], str], None] | None = None  # nothing arrives unasked
        self.on_history: Callable[[dict[int, int], float], None] | None = None
        self.on_attach: Callable[[bool], None] | None = None
        self.on_event: Callable[[str, str, dict[str, Any]], None] | None = None
        self._opener = opener
        self._client: Any = None
        self._ready = asyncio.Event()
        self._lost = asyncio.Event()
        self._down_since = 0.0
        self._buffer = ble.FrameBuffer()
        # (registers asked for, their values; None when the connection went away instead)
        self._waiting: tuple[int, asyncio.Future[list[int] | None]] | None = None
        self._late = False  # an earlier read was not answered: its answer may still come
        self._misses = 0
        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None

    # ----- state -----

    @property
    def attached(self) -> bool:
        return self.attached_at is not None

    @property
    def online(self) -> bool:
        return self._ready.is_set()

    @property
    def stick_status(self) -> dict[str, Any]:
        return {"signalStrength": self.found.rssi if self.found else None}

    def _attach(self, attached: bool) -> None:
        if attached == self.attached:
            return
        self.attached_at = time.monotonic() if attached else None
        if self.on_attach:
            self.on_attach(attached)

    # ----- connection -----

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name=f"ble-{self.name}")

    async def close(self) -> None:
        """Disconnect: a connection left open would keep the stick from advertising to anyone else."""
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        await self._disconnect()

    async def _run(self) -> None:
        delay = RETRY_MIN
        while True:
            try:
                await self._connect()
            except LinkError as e:
                # Reconnecting is routine: only what keeps wattwatch from connecting at all is worth a line.
                log.log(logging.DEBUG if self.attached or str(e) == self.error else logging.WARNING, "%s: %s",
                        self.name, e)
                self.error = str(e)
                if time.monotonic() - self._down_since > GRACE:
                    self._attach(False)
                await asyncio.sleep(delay)
                delay = min(delay * 2, RETRY_MAX)
                continue
            delay = RETRY_MIN
            self.error = None
            if not self._lost.is_set():
                self._ready.set()
                self._attach(True)
            await self._lost.wait()
            self._down_since = time.monotonic()
            await self._disconnect()

    async def _connect(self) -> None:
        lost = self._lost = asyncio.Event()  # one per connection: bleak reports a loss late at times
        try:
            self._client, self.found = await self._opener(self.address, lambda _client: self._on_lost(lost))
            self._buffer, self._misses, self._late = ble.FrameBuffer(), 0, False
            await self._client.start_notify(ble.CHAR_UUID, self._on_notify)
            await self._send(ble.UNLOCK)
            await asyncio.sleep(UNLOCK_WAIT)
        except LinkError:
            await self._disconnect()
            raise
        except Exception as e:  # bleak's errors differ by platform
            await self._disconnect()
            raise LinkError(f"cannot connect over Bluetooth: {_why(e)}") from e
        except asyncio.CancelledError:
            await self._disconnect()
            raise
        self.stats["connects"] += 1
        log.log(logging.DEBUG if self.attached else logging.INFO, "%s: Bluetooth connected to %s (%s), signal %s dBm",
                self.name, self.found.name or "the stick", self.found.address, self.found.rssi)

    def _on_lost(self, lost: asyncio.Event) -> None:
        if lost is not self._lost:
            return  # a connection given up earlier
        self._drop()
        if self._waiting and not self._waiting[1].done():
            self._waiting[1].set_result(None)

    def _drop(self) -> None:
        """Have `_run` make a new connection; reads wait for it from here on."""
        self._ready.clear()
        self._lost.set()

    async def _disconnect(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            with contextlib.suppress(Exception):
                await client.disconnect()

    # ----- frames -----

    async def _send(self, frame: bytes) -> None:
        """Everything wattwatch sends over Bluetooth goes through the read-only guard here."""
        try:
            safety.check_ble_frame(frame)
        except safety.ReadOnlyViolation as e:
            if self.on_event:
                self.on_event("guard", f"blocked a Bluetooth frame to the stick: {e}", {})
            raise
        await self._client.write_gatt_char(ble.CHAR_UUID, frame, response=True)

    def _on_notify(self, _char: Any, data: bytearray) -> None:
        for frame in self._buffer.feed(bytes(data)):
            registers = ble.parse_answer(frame)
            if registers is None:
                continue
            if self._waiting and len(registers) == self._waiting[0] and not self._waiting[1].done():
                self._waiting[1].set_result(registers)
            else:
                log.debug("%s: %d registers nobody waits for (a late answer)", self.name, len(registers))

    async def _read(self, start: int, count: int) -> list[int] | None:
        """One read; None when it stays unanswered. Raises LinkError when the connection is lost over it,
        NoConnection when there is none to be had."""
        try:
            await asyncio.wait_for(self._ready.wait(), RECONNECT_WAIT)
        except TimeoutError as e:
            raise NoConnection(self.error or "no Bluetooth connection") from e
        if self._late:
            await asyncio.sleep(LATE_ANSWER)
        frame = ble.wrap_read(modbus.build_read(start, count))
        future: asyncio.Future[list[int] | None] = asyncio.get_running_loop().create_future()
        self._waiting, self._late = (count, future), True
        self.stats["requests"] += 1
        try:
            async with asyncio.timeout(ANSWER_TIMEOUT):
                await self._send(frame)
                registers = await future
            if registers is None:
                raise LinkError("Bluetooth connection lost")
        except TimeoutError:
            self.stats["request_errors"] += 1
            self._misses += 1
            log.debug("%s: read %#06x+%d: no answer", self.name, start, count)
            if self._misses >= MISSES:
                self._drop()
                raise LinkError("the stick stopped answering over Bluetooth") from None
            return None
        except (LinkError, safety.ReadOnlyViolation):
            self.stats["request_errors"] += 1
            raise
        except Exception as e:  # a failed write: the connection is gone or going
            self.stats["request_errors"] += 1
            self._drop()
            raise LinkError(f"Bluetooth write failed: {_why(e)}") from e
        finally:
            self._waiting = None
        self._misses, self._late = 0, False
        return registers

    async def read_spans(self, spans: list[tuple[int, int]]) -> dict[tuple[int, int], list[int] | None]:
        """Read several register spans, one at a time, going on after a lost connection. As StickLink.read_spans:
        LinkError only when nothing could be read; what is missing otherwise comes back as None."""
        out: dict[tuple[int, int], list[int] | None] = dict.fromkeys(spans)
        error: LinkError | None = None
        async with self._lock:
            for start, count in spans:
                for _ in range(ATTEMPTS):
                    try:
                        out[(start, count)] = await self._read(start, count)
                        break
                    except NoConnection as e:
                        error = e
                        break
                    except LinkError as e:
                        error = e
                if isinstance(error, NoConnection):
                    break
        if error and not any(out.values()):
            raise error
        return out
