"""One inverter: schedules wattwatch's own reads and turns every answer into a reading.

Readings come from four sources, all decoded the same way: `poll` (wattwatch's own reads, every
`poll.interval` seconds), `upload` (the stick's periodic upload to the cloud), `cloud` (answers to
the cloud's own requests, e.g. the app's Refresh) and `relay` (a Bluetooth relay's readings). Uploads the
stick replays after a disconnect (`replay`) and readings a relay had to hold become history readings, at the
time they were taken, and never touch the current state.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
from typing import TYPE_CHECKING, Any

from ..protocol import registers
from ..transports.link import LinkError, StickLink

if TYPE_CHECKING:
    from ..config import Poll
    from .app import App

log = logging.getLogger(__name__)

SPAN_GIVE_UP = 3  # a merged span the inverter rejected this often is read block by block from then on
# Registers per Modbus read, at most. The vendor cloud and the stick's own uploads never read more than 16 in one
# frame; wattwatch's merged spans (up to 92) went with the stick freezing after 20-57 reads (2026-12-18/19), as an
# answer that overflows a buffer sized for 16 would. Longer spans are read as their member blocks (all <= 16).
MAX_REGS_PER_READ = 16


class DeviceRunner:
    def __init__(self, app: App, link: StickLink, device_id: str, poll: Poll) -> None:
        self.app, self.link, self.id, self.poll = app, link, device_id, poll
        self.words: dict[int, int] = {}
        self.word_meta: dict[int, tuple[float, str]] = {}  # address -> (when, source) of its latest value
        self.reading: dict[str, Any] | None = None
        self.last_reading: float | None = None  # wall clock
        self.polls_ok = 0
        self.polls_failed = 0
        self.readings_dropped = 0  # readings of the inverter switching off, see registers.powered_down
        self.span_failures: dict[tuple[int, int], int] = {}
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        link.on_words = self.on_words
        link.on_history = self.on_history
        link.on_attach = self._on_attach

    def start(self) -> None:
        self._task = asyncio.create_task(self.run(), name=f"device-{self.id}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task

    def _on_attach(self, attached: bool) -> None:
        self._wake.set()
        self.app.status_changed(self)

    def take_over(self, other: DeviceRunner) -> None:
        """Continue from a runner of the same inverter (a relay's, when the stick connects for the first time)."""
        self.words, self.word_meta = other.words, other.word_meta
        self.reading, self.last_reading = other.reading, other.last_reading

    @property
    def reading_age(self) -> float | None:
        return None if self.last_reading is None else max(0.0, time.time() - self.last_reading)

    def on_words(self, words: dict[int, int], source: str, taken: float | None = None) -> None:
        now = time.time() if taken is None else taken
        if registers.powered_down(registers.decode(words)):
            self._dropped(source, now)
            return
        self.words.update(words)
        self.word_meta.update(dict.fromkeys(words, (now, source)))
        self._emit(source, now)

    def on_relay(self, words: dict[int, int], taken: float) -> None:
        self.on_words(words, "relay", taken)

    def on_relay_history(self, words: dict[int, int], taken: float) -> None:
        self.on_history(words, taken, "relay")

    def on_history(self, words: dict[int, int], taken: float, source: str = "replay") -> None:
        """A replayed upload, or a reading a relay had to hold: a reading of its own, at the time it was taken;
        the current state stays."""
        decoded = registers.decode(words)
        if registers.powered_down(decoded):
            self._dropped(source, taken)
            return
        reading: dict[str, Any] = {"ts": round(taken, 1), "source": source, **decoded}
        self.app.bus.publish("backfill", (self.id, reading))

    def _dropped(self, source: str, taken: float) -> None:
        """A reading of an inverter switching off (grid, battery and PV all at 0 V): never stored or shown."""
        self.readings_dropped += 1
        log.info("%s: dropped a %s reading from %s with grid, battery and PV at 0 V (the inverter switching off)",
                 self.id, source, time.strftime("%H:%M:%S", time.localtime(taken)))

    def _emit(self, source: str, taken: float) -> None:
        reading: dict[str, Any] = {"ts": round(taken, 1), "source": source, **registers.decode(self.words)}
        self.reading = reading
        self.last_reading = taken
        self.app.bus.publish("reading", (self.id, reading))

    async def run(self) -> None:
        last = {"medium": -math.inf, "slow": -math.inf}
        while True:
            if not self.link.attached:
                self._wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), 30)
                continue
            since = time.monotonic() - (self.link.attached_at or 0)
            if since < self.poll.settle_seconds:
                await asyncio.sleep(self.poll.settle_seconds - since)
                continue
            if self.poll.interval <= 0:
                await asyncio.sleep(30)
                continue
            now = time.monotonic()
            tiers = ["fast"]
            if now - last["medium"] >= self.poll.medium_every:
                tiers.append("medium")
            if now - last["slow"] >= self.poll.slow_every:
                tiers.append("slow")
            if await self.read_tiers(tiers):
                for t in tiers[1:]:
                    last[t] = now
            await asyncio.sleep(self.poll.interval)

    async def read_tiers(self, tiers: list[str]) -> bool:
        plan = [item for t in tiers for item in registers.TIERS[t]]
        request: list[tuple[int, int]] = []
        for span, members in plan:
            if span[1] > MAX_REGS_PER_READ or (len(members) > 1 and self.span_failures.get(span, 0) >= SPAN_GIVE_UP):
                request.extend(members)
            else:
                request.append(span)
        try:
            results = await self.link.read_spans(request)
        except LinkError as e:
            self.polls_failed += 1
            log.debug("%s: poll failed: %s", self.id, e)
            return False
        words: dict[int, int] = {}
        retry: list[tuple[tuple[int, int], tuple[tuple[int, int], ...]]] = []
        for span, members in plan:
            if span in results:
                regs = results[span]
                if regs is not None:
                    self.span_failures[span] = 0
                    words.update({span[0] + i: v for i, v in enumerate(regs)})
                elif len(members) > 1:
                    retry.append((span, members))
                continue
            for block in members:
                if (regs := results.get(block)) is not None:
                    words.update({block[0] + i: v for i, v in enumerate(regs)})
        if retry:
            try:
                pieces = await self.link.read_spans([b for _, members in retry for b in members])
            except LinkError:
                pieces = {}
            for span, members in retry:
                ok = 0
                for block in members:
                    if (regs := pieces.get(block)) is not None:
                        ok += 1
                        words.update({block[0] + i: v for i, v in enumerate(regs)})
                if ok == len(members):
                    self.span_failures[span] = self.span_failures.get(span, 0) + 1
                    if self.span_failures[span] == SPAN_GIVE_UP:
                        log.info("%s: span %#06x+%d keeps failing; reading its blocks separately",
                                 self.id, span[0], span[1])
        if not words:
            self.polls_failed += 1
            return False
        self.polls_ok += 1
        self.words.update(words)
        now = time.time()
        self.word_meta.update(dict.fromkeys(words, (now, "poll")))
        self._emit("poll", now)
        return True
