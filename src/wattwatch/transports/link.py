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
- After a disconnect the stick replays the periodic uploads it buffered, each with its original
  `localDateTime`. They go to the cloud as before, but locally they are history (`on_history`, at the time
  they were taken), never the current reading. The stick's clock is learned from its live messages.
- The stick's own read list (protocol/collection.py): in `wide` collection mode the cloud's list is handed on
  as the wide one, and every upload goes to the cloud as the answers to the cloud's own list. A guard goes
  back to the cloud's list when the inverter rejects a wide read or the stick drops soon after taking it.

One request at a time: wattwatch's reads and the cloud's passthrough requests share one lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime
from enum import StrEnum
from typing import Any

from ..protocol import collection, modbus, safety, stick

log = logging.getLogger(__name__)

# (topic suffix after the stick's prefix, payload) -> a future that resolves when the stick acknowledges it
Publish = Callable[[str, bytes], Awaitable[asyncio.Future[None] | None]]


class CloudMode(StrEnum):
    OFF = "off"  # local only: nothing reaches the vendor cloud
    READONLY = "readonly"  # the cloud gets the data and may read; its other commands are dropped
    MIRROR = "mirror"  # the cloud gets everything and may send anything, as without wattwatch


class CollectionMode(StrEnum):
    CLOUD = "cloud"  # the stick reads the list the cloud hands it, unchanged
    WIDE = "wide"  # the stick gets the wide list (collection.widen); the cloud still sees its own


class LinkError(Exception):
    pass


HOUSEKEEPING_FALLBACK = 5.0  # seconds the cloud gets to answer the stick's housekeeping
CLOUD_WAIT = 15.0  # a stick that connects before the cloud relay is up waits this long for it
# A new cloud session without the stick registering in it (the relay reconnected, or wattwatch restarted
# behind the edge) gets the stick's last registration again after this long: the cloud lists the inverter
# offline until a registration arrives in the session, and the stick only registers when it connects.
REGISTER_AGAIN_AFTER = CLOUD_WAIT + 5.0
REQUEST_TIMEOUT = 15.0
# The vendor's broker never sends the stick a request before the stick is done with the last one: the stick
# answers, waits for the broker's acknowledgement of the answer, and only then acknowledges the request. A
# request that arrives inside that wait upsets the stick's bookkeeping until it stops talking. So each request
# (wattwatch's own and the cloud's) waits for the stick's acknowledgement of the one before, up to ACK_WAIT,
# and then REQUEST_GAP more.
ACK_WAIT = 5.0
REQUEST_GAP = 2.0
OURS_TTL = 900.0  # remember our execute ids this long, so late answers never leak to the cloud
# The stick answers only the first 10 frames of one passthrough and drops the rest without a word (seen on
# hardware), so longer reads go out as several requests.
MAX_FRAMES = 10
ONLINE_WINDOW = 900.0  # the stick counts as online while it spoke to us this recently
REPLAY_AGE = 120.0  # a periodic upload taken longer ago than this is a replay, not the current state
# The wide read list's guard: a stick that goes away within WIDE_TRIAL of starting to read it, or WIDE_STRIKES
# uploads in a row in which the inverter answered some reads but not all, send wattwatch back to the cloud's
# list until the collection mode is set again.
WIDE_TRIAL = 7200.0
WIDE_STRIKES = 2


class StickLink:
    def __init__(self, stick_id: str, name: str = "", cloud_mode: CloudMode | str = CloudMode.OFF, *,
                 inverter_id: str | None = None, upload_buffer: int = 288,
                 collection_mode: CollectionMode | str = CollectionMode.CLOUD,
                 cloud_collection: list[str] | None = None, collection_tripped: str | None = None,
                 now: Callable[[], datetime] = lambda: datetime.now().astimezone()) -> None:
        self.stick_id = stick_id
        self.own_request_id = stick.own_request_id(stick_id)  # one topic for all of wattwatch's own reads
        self.name = name or stick_id
        self.cloud_mode = CloudMode(cloud_mode)
        self.inverter_id = inverter_id  # the id handed to the stick at sub-device registration
        self.inverter_sn: str | None = None
        self.stick_status: dict[str, Any] = {}
        self.publish: Publish | None = None
        self.upstream: Publish | None = None
        self.upstream_ready: Callable[[], bool] = lambda: False
        self.on_words: Callable[[dict[int, int], str], None] | None = None  # (words, source)
        self.on_history: Callable[[dict[int, int], float], None] | None = None  # (words, epoch taken at)
        # (direction "stick" | "cloud" | "local", topic suffix, payload, kind): every message, for raw storage
        self.on_traffic: Callable[[str, str, bytes, str], None] | None = None
        self.clock_offset: float | None = None  # wattwatch's clock minus the stick's, from its live messages
        self.on_event: Callable[[str, str, dict[str, Any]], None] | None = None  # (kind, message, data)
        self.on_cloud_mode: Callable[[CloudMode], None] | None = None
        self.on_inverter_id: Callable[[str], None] | None = None
        self.on_attach: Callable[[bool], None] | None = None
        self.attached_at: float | None = None
        self.last_seen: float | None = None
        self.stats = {"to_cloud": 0, "from_cloud": 0, "dropped": 0, "kept_local": 0, "buffered": 0,
                      "local_replies": 0, "requests": 0, "request_errors": 0, "replayed": 0,
                      "registrations_repeated": 0, "narrowed": 0}
        self.collection_mode = CollectionMode(collection_mode)
        self.cloud_collection = list(cloud_collection) if cloud_collection else None  # the cloud's last list
        self.collection_tripped = collection_tripped  # why the guard went back to the cloud's list
        self.collection_in_use: list[str] | None = None  # the reads of the stick's last live upload
        self.on_collection: Callable[[dict[str, Any]], None] | None = None  # values to keep across restarts
        self.shutting_down = False  # wattwatch is stopping: a detach then is not the stick going away
        self._collection_sent = False  # a read list went to the stick in this session
        self._wide_since: float | None = None  # monotonic time the stick's uploads began to show the wide list
        self._strikes = 0
        self.saved_register: dict[str, Any] | None = None  # the stick's last registration, without traceId
        self.on_register: Callable[[dict[str, Any]], None] | None = None
        self._cloud_session = 0
        self._session_registered = False
        self._repeated: set[str] = set()  # traceIds of registrations wattwatch repeated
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
        if was and not self.shutting_down and self._wide_since is not None \
                and time.monotonic() - self._wide_since < WIDE_TRIAL:
            minutes = round((time.monotonic() - self._wide_since) / 60)
            self._trip(f"the stick went away {minutes} min after it began reading the wide list")
        self._wide_since = None
        self._strikes = 0
        self._collection_sent = False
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

    def set_collection_mode(self, mode: CollectionMode | str) -> None:
        """Set the read list mode; also clears a guard's return to the cloud's list. The stick gets the list
        after its next live upload (or at its next connect, if it does not take one sent unasked)."""
        self.collection_mode = CollectionMode(mode)
        self.collection_tripped = None
        self._collection_sent = False
        self._strikes = 0
        log.info("%s: collection mode %s", self.name, self.collection_mode)

    def wanted_collection(self) -> list[str] | None:
        """The read list the stick should have: the wide one in `wide` mode (unless the guard went back), else
        the cloud's own; None while the cloud's list is unknown."""
        cloud = self.cloud_collection
        if not cloud:
            return None
        if self.collection_mode == CollectionMode.WIDE and not self.collection_tripped:
            return collection.widen(cloud) or cloud
        return cloud

    def collection_view(self) -> dict[str, Any]:
        in_use, cloud = self.collection_in_use, self.cloud_collection
        state = (None if not in_use else "wide" if collection.is_wide(in_use, cloud)
                 else "cloud" if in_use == cloud else "other")
        return {"mode": str(self.collection_mode), "in_use": state, "frames": len(in_use or []),
                "tripped": self.collection_tripped}

    def _trip(self, why: str) -> None:
        if self.collection_tripped:
            return
        self.collection_tripped = why
        self._wide_since = None
        self._strikes = 0
        self._collection_sent = False
        if self.on_collection:
            with contextlib.suppress(Exception):
                self.on_collection({"collection_tripped": why})
        self._event("collection", f"back to the cloud's read list: {why}", reason=why)

    def describe(self) -> dict[str, Any]:
        return {"stick_id": self.stick_id, "attached": self.attached, "online": self.online,
                "inverter_sn": self.inverter_sn, "cloud_mode": str(self.cloud_mode),
                "buffered_uploads": len(self._buffer), "stick_status": dict(self.stick_status),
                "collection": self.collection_view(), **self.stats}

    def _event(self, kind: str, message: str, **data: Any) -> None:
        log.info("%s: %s", self.name, message)
        if self.on_event:
            with contextlib.suppress(Exception):
                self.on_event(kind, message, data)

    def _traffic(self, direction: str, suffix: str, payload: bytes, kind: str) -> None:
        if self.on_traffic:
            with contextlib.suppress(Exception):
                self.on_traffic(direction, suffix, payload, kind)

    @staticmethod
    def stick_time(text: Any) -> float | None:
        """The stick's `localDateTime` (local time, no zone) as epoch seconds on wattwatch's clock zone."""
        if not text:
            return None
        try:
            return datetime.fromisoformat(str(text)).replace(tzinfo=None).timestamp()
        except (ValueError, OverflowError, OSError):
            return None

    def _learn_clock(self, text: Any) -> None:
        t = self.stick_time(text)
        if t is not None:
            self.clock_offset = time.time() - t

    def _background(self, coro: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coro)
        self._jobs.add(task)
        task.add_done_callback(self._jobs.discard)

    # ----- to the stick -----

    async def _send_local(self, suffix: str, message: dict[str, Any]) -> asyncio.Future[None] | None:
        """Everything wattwatch itself sends to the stick goes through the read-only guard here."""
        try:
            safety.check_local_message(message, frozenset(self.cloud_collection or ()))
        except safety.ReadOnlyViolation as e:
            self._event("guard", f"blocked a message to the stick: {e}", method=message.get("method"))
            raise
        if not self.publish:
            raise LinkError("stick not connected")
        payload = stick.dumps(message)
        params = message.get("params") or {}
        self._traffic("local", suffix, payload,
                      "own" if str(params.get("executeId")) in self._ours else f"reply:{params.get('funcKey')}")
        return await self.publish(suffix, payload)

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
            suffix, message = stick.passthrough(frames, execute_id, self.own_request_id)
            fut: asyncio.Future[list[dict[str, Any]]] = asyncio.get_running_loop().create_future()
            self._pending[execute_id] = fut
            self.stats["requests"] += 1
            ack = None
            try:
                ack = await self._send_local(suffix, message)
                content = await asyncio.wait_for(fut, timeout)
                await self._settle(ack)
            except TimeoutError as e:
                self.stats["request_errors"] += 1
                await self._settle(ack)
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

    async def _settle(self, ack: asyncio.Future[None] | None) -> None:
        """Called with the lock held after a request: let the stick finish it before the next one goes out
        (see REQUEST_GAP)."""
        if ack is not None and not ack.done():
            await asyncio.wait({ack}, timeout=ACK_WAIT)  # not raising when it times out or the stick goes
        if self.publish:
            await asyncio.sleep(REQUEST_GAP)

    async def read_spans(self, spans: list[tuple[int, int]]) -> dict[tuple[int, int], list[int] | None]:
        """Read several register spans, up to MAX_FRAMES per passthrough exchange. Raises LinkError only if
        the first exchange fails; spans of a later one that fails come back as None."""
        out: dict[tuple[int, int], list[int] | None] = {}
        for i in range(0, len(spans), MAX_FRAMES):
            chunk = spans[i:i + MAX_FRAMES]
            try:
                raw = await self.request([modbus.build_read(start, count) for start, count in chunk])
            except LinkError:
                if not i:
                    raise
                out.update(dict.fromkeys(chunk))
                continue
            out.update(self._decode_spans(chunk, raw))
        return out

    def _decode_spans(self, spans: list[tuple[int, int]],
                      raw: list[bytes | None]) -> dict[tuple[int, int], list[int] | None]:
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

    @staticmethod
    def _words(content: list[dict[str, Any]]) -> dict[int, int]:
        words: dict[int, int] = {}
        for item in content if isinstance(content, list) else []:
            if isinstance(item, dict):
                words.update(modbus.words_from_exchange(str(item.get("cmd", "")), item.get("data")))
        return words

    def _emit_words(self, content: list[dict[str, Any]], source: str) -> None:
        words = self._words(content)
        if words and self.on_words:
            self.on_words(words, source)

    def upload_age(self, params: dict[str, Any]) -> float | None:
        """How long ago a periodic upload was taken, by the stick's clock corrected with what its live
        messages showed (None: the upload carries no time)."""
        t = self.stick_time(params.get("localDateTime"))
        if t is None:
            return None
        return time.time() - (t + (self.clock_offset or 0.0))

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
            self._traffic("stick", suffix, payload, f"stick:{params.get('funcKey')}")
            await self._on_stick_up(suffix, payload, message, params)
            return
        if method == stick.METHOD_UP:
            content = params.get("content") or []
            execute_id = params.get("executeId")
            if execute_id is not None and str(execute_id) in self._ours:
                self._learn_clock(params.get("localDateTime"))  # answered just now: the stick's clock
                self._traffic("stick", suffix, payload, "own")
                fut = self._pending.get(str(execute_id))
                if fut and not fut.done():
                    fut.set_result(content)
                self.stats["kept_local"] += 1
                return  # our own read: never forwarded
            if execute_id is not None:
                self._learn_clock(params.get("localDateTime"))
                self._traffic("stick", suffix, payload, "answer")
                fut = self._cloud_pending.get(str(execute_id))
                if fut and not fut.done():
                    fut.set_result(content)
                await self._forward_up(suffix, payload)
                self._emit_words(content, "cloud")
                return
            age = self.upload_age(params)
            replay = age is not None and age > REPLAY_AGE
            self._traffic("stick", suffix, payload, "replay" if replay else "upload")
            await self._forward_up(suffix, self._for_cloud(message, params, content, payload), bufferable=True)
            if not replay:
                self._observe_collection(content)
            if replay:
                self.stats["replayed"] += 1
                words = self._words(content)
                if words and self.on_history:
                    self.on_history(words, time.time() - (age or 0.0))
            else:
                self._emit_words(content, "upload")
            return
        self._traffic("stick", suffix, payload, f"other:{method}")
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
            saved = {k: v for k, v in message.items() if k not in ("traceId", "localDateTime")}
            if saved != self.saved_register:
                self.saved_register = saved
                if self.on_register:
                    with contextlib.suppress(Exception):
                        self.on_register(saved)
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
            if func == stick.FUNC_REGISTER:
                self._session_registered = True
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

    # ----- the stick's own read list -----

    def _for_cloud(self, message: dict[str, Any], params: dict[str, Any], content: list[dict[str, Any]],
                   payload: bytes) -> bytes:
        """An upload as the cloud gets it: the answers to the cloud's own read list."""
        if not self.cloud_collection:
            return payload
        narrowed = collection.narrow(content, self.cloud_collection)
        if narrowed is None:
            return payload
        self.stats["narrowed"] += 1
        return stick.dumps({**message, "params": {**params, "content": narrowed}})

    def _observe_collection(self, content: list[dict[str, Any]]) -> None:
        """A live upload shows which list the stick reads: check the wide one, and send the wanted list once
        per session when the stick has another."""
        if not isinstance(content, list):
            return
        in_use = [str(i.get("cmd", "")).upper() for i in content if isinstance(i, dict)]
        self.collection_in_use = in_use
        cloud = self.cloud_collection
        if not cloud:
            return
        if collection.is_wide(in_use, cloud):
            if self._wide_since is None:
                self._wide_since = time.monotonic()
                self._event("collection", f"the stick reads the wide list ({len(in_use)} reads)")
            missing = collection.unanswered(content)
            if missing and len(missing) < len(in_use):  # some answered: the inverter is up and rejects these
                self._strikes += 1
                if self._strikes >= WIDE_STRIKES:
                    self._trip(f"the inverter did not answer {', '.join(missing)}")
            else:
                self._strikes = 0
        else:
            self._wide_since = None
            self._strikes = 0
        wanted = self.wanted_collection()
        if wanted and in_use != wanted and not self._collection_sent and self.publish \
                and self.cloud_mode == CloudMode.MIRROR:
            self._collection_sent = True
            self._background(self._send_collection(wanted))

    async def _send_collection(self, wanted: list[str]) -> None:
        """Send the stick a read list it did not ask for (it asks only when it connects). Whether it takes it
        shows in its next upload; if not, it gets the list at its next connect."""
        suffix, message = stick.stick_down(str(uuid.uuid4()), collection.REPLY_DATA, {"data": {"collection": wanted}})
        kind = "wide" if collection.is_wide(wanted, self.cloud_collection) else "cloud's"
        try:
            await self._send_local(suffix, message)
        except (LinkError, ConnectionError, safety.ReadOnlyViolation) as e:
            log.info("%s: could not send the %s read list: %s", self.name, kind, e)
            return
        self._event("collection", f"sent the stick the {kind} read list ({len(wanted)} reads) unasked")

    async def _hand_collection(self, suffix: str, payload: bytes, message: dict[str, Any],
                               cloud_list: list[str]) -> None:
        """The cloud's answer to the stick's request for its read list: remember the list, and hand the stick
        the wanted one (the wide one in `wide` mode)."""
        if not self.publish:
            return
        if cloud_list != self.cloud_collection:
            self.cloud_collection = cloud_list
            if self.on_collection:
                with contextlib.suppress(Exception):
                    self.on_collection({"cloud_collection": cloud_list})
        wanted = self.wanted_collection()
        if not wanted or wanted == cloud_list:
            if self.collection_mode == CollectionMode.WIDE and not self.collection_tripped:
                self._event("collection", "no wide stand-in for the cloud's read list; the stick keeps the cloud's")
            await self.publish(suffix, payload)
            return
        try:
            await self._send_local(suffix, collection.with_frames(message, wanted))
        except safety.ReadOnlyViolation:
            await self.publish(suffix, payload)  # the cloud's own list, unchanged
            return
        self._collection_sent = True
        log.info("%s: handed the stick the wide read list (%d reads)", self.name, len(wanted))

    # ----- from the vendor cloud -----

    def cloud_session_started(self) -> None:
        """The relay is opening a new cloud session. Unless the stick registers in it by itself, send its last
        registration again once the session is up, so the cloud lists the inverter online
        (see REGISTER_AGAIN_AFTER)."""
        self._cloud_session += 1
        self._session_registered = False
        self._background(self._register_again(self._cloud_session))

    async def _register_again(self, session: int) -> None:
        await asyncio.sleep(REGISTER_AGAIN_AFTER)
        if (session != self._cloud_session or self._session_registered or not self.saved_register
                or self.cloud_mode == CloudMode.OFF or not self.publish
                or not (self.upstream and self.upstream_ready())):
            return
        trace = str(uuid.uuid4())
        clock = datetime.now().timestamp() - (self.clock_offset or 0.0)
        message = {**self.saved_register, "traceId": trace,
                   "localDateTime": datetime.fromtimestamp(clock).isoformat(timespec="seconds")}
        self._repeated.add(trace)
        self._session_registered = True
        await self._forward_up(stick.UP_SUFFIX, stick.dumps(message))
        self.stats["registrations_repeated"] += 1
        self._event("cloud", "registered the inverter with the cloud again: a new cloud session while the stick "
                    "stayed connected")

    async def on_cloud_downlink(self, suffix: str, payload: bytes) -> None:
        if self.cloud_mode == CloudMode.OFF or not self.publish:
            return
        self.stats["from_cloud"] += 1
        message = stick.parse(payload)
        method = message.get("method") if message else None
        params = (message or {}).get("params") or {}
        self._traffic("cloud", suffix, payload, str(params.get("funcKey") or method))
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
            trace_id = str((message or {}).get("traceId"))
            if trace_id in self._repeated:
                self._repeated.discard(trace_id)
                return  # the answer to wattwatch's repeat of the registration: the stick did not ask
            cloud_list = collection.frames(message)
            if cloud_list is not None and message is not None:
                await self._hand_collection(suffix, payload, message, cloud_list)
                return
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
                    ack = await self.publish(suffix, payload)
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(fut, REQUEST_TIMEOUT)
                    await self._settle(ack)
                except ConnectionError:
                    pass
                finally:
                    self._cloud_pending.pop(execute_id, None)
            return
        await self.publish(suffix, payload)
