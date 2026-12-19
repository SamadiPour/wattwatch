"""The WattSeek Wi-Fi stick's cloud MQTT protocol (sans-I/O).

Captured between a stick and the real cloud broker by dimagord/wattseek-wifi (PROTOCOL.md, MIT):

  stick -> cloud   /sys/<product_key>/<stick_id>/thing/post
  cloud -> stick   /sys/<product_key>/<stick_id>/rpc/request/<request_id>

All payloads are compact JSON. Methods:

  thing.event.stickUp.post    stick housekeeping (sub-device register, time sync, OTA check, status)
  thing.service.stickDownCmd  the cloud's answers to those (the stick repeats a request until answered)
  thing.service.down          Modbus passthrough: params.cmds = RTU frames as hex, params.executeId
  thing.event.up.post         the stick's answers (params.content = [{cmd, data}], same executeId), and
                              its own periodic upload every few minutes (no executeId)
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from typing import Any

UP_SUFFIX = "thing/post"
REQUEST_SUFFIX = "rpc/request/"
MARKERS = ("/thing/", "/rpc/")

METHOD_STICK_UP = "thing.event.stickUp.post"
METHOD_UP = "thing.event.up.post"
METHOD_STICK_DOWN = "thing.service.stickDownCmd"
METHOD_DOWN = "thing.service.down"

FUNC_REGISTER = "sub.device.register"
FUNC_TIME_SYNC = "stick.time.sync.request"
FUNC_OTA = "ota.upgrade.request"
FUNC_STATUS = "stick.status"

REPLY_REGISTER = "sub.device.register.response"
REPLY_TIME_SYNC = "stick.time.sync.response"
REPLY_OTA = "ota.upgrade.response"
HOUSEKEEPING_REQUESTS = {FUNC_REGISTER: REPLY_REGISTER, FUNC_TIME_SYNC: REPLY_TIME_SYNC, FUNC_OTA: REPLY_OTA}
HOUSEKEEPING_REPLIES = frozenset(HOUSEKEEPING_REQUESTS.values())


def split_topic(topic: str) -> tuple[str, str] | None:
    """'/sys/pk/id/thing/post' -> ('/sys/pk/id/', 'thing/post')."""
    for marker in MARKERS:
        i = topic.find(marker)
        if i >= 0:
            return topic[:i + 1], topic[i + 1:]
    return None


def stick_id_from_prefix(prefix: str) -> str | None:
    parts = prefix.strip("/").split("/")
    return parts[2] if len(parts) == 3 and parts[0] == "sys" else None


def parse(payload: bytes) -> dict[str, Any] | None:
    try:
        data = json.loads(payload)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def dumps(message: dict[str, Any]) -> bytes:
    return json.dumps(message, separators=(",", ":")).encode()


def new_execute_id() -> str:
    """19 digits, like the cloud's snowflake ids."""
    return str(10**18 + int.from_bytes(os.urandom(8), "big") % (9 * 10**18))


def passthrough(cmds: list[bytes], execute_id: str, request_id: str | None = None) -> tuple[str, dict[str, Any]]:
    """(request topic suffix, message) asking the stick to run the given RTU frames. Without a request_id each
    message goes to a topic of its own, as the cloud's do."""
    request_id = request_id or uuid.uuid4().hex
    return REQUEST_SUFFIX + request_id, {
        "traceId": uuid.uuid4().hex,
        "requestId": request_id,
        "method": METHOD_DOWN,
        "params": {"cmds": [c.hex().upper() for c in cmds], "executeId": execute_id},
        "needToCache": False,
    }


def own_request_id(stick_id: str) -> str:
    """The one request topic wattwatch uses for its own reads of this stick, the same across restarts. A fresh
    topic per read (as the cloud does it) went with the stick freezing after about 50 of them (2026-12-18/19)."""
    import hashlib
    return hashlib.md5(f"wattwatch-reads-{stick_id}".encode()).hexdigest()


def stick_down(trace_id: str | None, func_key: str, body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """(request topic suffix, message) answering one of the stick's housekeeping requests."""
    request_id = uuid.uuid4().hex
    return REQUEST_SUFFIX + request_id, {
        "traceId": trace_id or uuid.uuid4().hex,
        "requestId": request_id,
        "method": METHOD_STICK_DOWN,
        "params": {"funcKey": func_key, "body": body},
        "needToCache": False,
    }


def local_reply(func: str, request: dict[str, Any], inverter_id: str, now: datetime) -> dict[str, Any] | None:
    """The body wattwatch sends for a housekeeping request when the cloud does not answer it."""
    if func == FUNC_REGISTER:
        data = request.get("data") or {}
        return {"msg": "Success", "code": "000200",
                "data": {"identifier": data.get("identifier"), "deviceSecret": None, "deviceId": inverter_id}}
    if func == FUNC_TIME_SYNC:
        return {"data": {"currentTime": now.replace(tzinfo=None).isoformat(timespec="milliseconds")}}
    if func == FUNC_OTA:
        return {"data": {"hasUpdate": False}}
    return None
