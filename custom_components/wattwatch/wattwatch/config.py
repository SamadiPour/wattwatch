"""Configuration: one TOML file (see examples/wattwatch.example.toml); `${VAR}` in a string is replaced by
that environment variable, so secrets can stay out of the file."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

from .transports.link import CloudMode

_ENV = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def expand(value: Any) -> Any:
    if isinstance(value, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), ""), value)
    if isinstance(value, list):
        return [expand(v) for v in value]
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    return value


def split_listen(listen: str, default_port: int) -> tuple[str, int]:
    host, _, port = listen.rpartition(":")
    if not host:
        return listen or "0.0.0.0", default_port
    return host.strip("[]"), int(port)


@dataclass(slots=True)
class Server:
    listen: str = "0.0.0.0:8883"
    tls: bool = True
    certfile: str = ""
    keyfile: str = ""
    allow_from: list[str] = field(default_factory=list)
    behind_edge: bool = False  # the stick reaches this server through `wattwatch edge`


@dataclass(slots=True)
class Cloud:
    mode: str = "off"
    host: str = "iot-broker-eur.ifpserver.com"
    port: int = 8883
    resolver: str = ""
    verify_tls: bool = True
    buffer_uploads: int = 288


@dataclass(slots=True)
class Poll:
    interval: float = 30.0  # seconds between reads of the live values; 0 = only the stick's own uploads
    medium_every: float = 300.0  # energy counters, temperatures, charge stage
    slow_every: float = 900.0  # settings (shown read-only)
    settle_seconds: float = 10.0  # wait after the stick connects before the first read


@dataclass(slots=True)
class Relay:
    """A Bluetooth relay (ESP32) that posts the inverter's registers to the web server (docs/relay.md)."""
    enabled: bool = False
    token: str = ""  # the relay's own token, not web.token: it can only post readings
    device: str = ""  # the [[devices]] name its readings belong to; empty = the first one not on "ble", or "inverter"
    interval: float = 30.0  # seconds between readings of every live value
    settings_every: float = 300.0  # the inverter's settings
    firmware: str = ""  # a wattwatch-relay.bin to offer to relays that run another version


@dataclass(slots=True)
class Device:
    stick_id: str = "*"
    name: str = ""
    transport: str = "wifi"  # wifi: the stick connects to [server] | ble: wattwatch connects over Bluetooth
    address: str = ""  # ble: the stick's Bluetooth address or name (`wattwatch scan`)
    interval: float | None = None  # seconds between reads for this inverter; None: poll.interval


@dataclass(slots=True)
class Mqtt:
    enabled: bool = False
    host: str = "localhost"
    port: int = 1883
    username: str = ""
    password: str = ""
    tls: bool = False
    client_id: str = "wattwatch"
    base_topic: str = "wattwatch"
    discovery: bool = True
    discovery_prefix: str = "homeassistant"
    retain: bool = True
    cloud_mode_control: bool = False


@dataclass(slots=True)
class Storage:
    enabled: bool = True
    path: str = "wattwatch.db"  # relative to data_dir
    sample_interval: float = 0.0  # keep at most one reading per N seconds (0 = every reading)
    retention_days: float = 0.0  # delete readings older than this (0 = never); hourly rollups always stay
    event_retention_days: float = 0.0
    raw_retention_days: float = 3.0  # the stick's and the cloud's raw messages, for debugging (0 = not stored)
    raw_own: bool = False  # also store wattwatch's own reads and their answers (about 5 MB a day)


@dataclass(slots=True)
class Web:
    enabled: bool = True  # the dashboard, on this machine only unless listen says otherwise
    listen: str = "127.0.0.1:8080"
    token: str = ""
    auth: str = "changes"  # changes: the token is needed for changes only | all: for everything | none
    cors: bool = False


@dataclass(slots=True)
class Rule:
    """An alert rule: fires when `when` has held for `for` (TOML key), repeats every `repeat` while it holds
    (0 = never), and sends a note when it clears."""
    name: str = ""
    when: str = ""
    for_: str = "0s"
    severity: str = "warning"  # info | warning | critical
    repeat: str = "0"
    devices: list[str] = field(default_factory=list)  # empty = every inverter
    enabled: bool = True


@dataclass(slots=True)
class Influx:
    enabled: bool = False
    url: str = "http://127.0.0.1:8086"
    version: int = 2  # 1 or 2
    org: str = ""
    bucket: str = "wattwatch"
    token: str = ""
    database: str = "wattwatch"  # version 1
    username: str = ""
    password: str = ""
    measurement: str = "inverter"
    batch_seconds: float = 10.0


@dataclass(slots=True)
class Alerts:
    telegram_token: str = ""
    telegram_chat: str = ""
    webhook: str = ""
    ntfy: str = ""
    stick_offline_minutes: float = 15.0
    cloud_down_minutes: float = 30.0
    stale_minutes: float = 15.0
    relay_offline_minutes: float = 15.0
    on: list[str] = field(default_factory=lambda: ["stick", "cloud", "guard", "cloud_dropped", "fault",
                                                   "alarm", "stale", "rules", "relay"])
    builtin_rules: bool = True  # the built-in rules (core/alerts.py BUILTIN): low battery, overload, heat
    rules: list[Rule] = field(default_factory=list)


@dataclass(slots=True)
class Config:
    data_dir: str = "./data"
    log_level: str = "info"
    server: Server = field(default_factory=Server)
    cloud: Cloud = field(default_factory=Cloud)
    poll: Poll = field(default_factory=Poll)
    relay: Relay = field(default_factory=Relay)
    devices: list[Device] = field(default_factory=list)
    storage: Storage = field(default_factory=Storage)
    mqtt: Mqtt = field(default_factory=Mqtt)
    influxdb: Influx = field(default_factory=Influx)
    web: Web = field(default_factory=Web)
    alerts: Alerts = field(default_factory=Alerts)

    @property
    def db_path(self) -> str:
        p = Path(self.storage.path)
        return str(p if p.is_absolute() else Path(self.data_dir) / p)

    @property
    def bluetooth(self) -> list[Device]:
        return [d for d in self.devices if d.transport == "ble"]

    @property
    def uses_sticks(self) -> bool:
        """Whether Wi-Fi sticks may connect: not when every inverter listed is read over Bluetooth."""
        return not self.devices or len(self.bluetooth) < len(self.devices)

    @property
    def relay_device(self) -> str:
        """The device id the relay's readings belong to: by default the first inverter wattwatch does not read over
        Bluetooth itself."""
        return self.relay.device or next((d.name for d in self.devices if d.name and d.transport == "wifi"), "inverter")

    def device_for(self, stick_id: str) -> Device | None:
        """The [[devices]] entry for a stick; None if devices are listed and none matches."""
        if not self.devices:
            return Device(stick_id, "")
        sticks = [d for d in self.devices if d.transport == "wifi"]
        for d in sticks:
            if d.stick_id == stick_id:
                return d
        for d in sticks:
            if d.stick_id in ("*", ""):
                return d
        return None

    def poll_for(self, device: Device) -> Poll:
        """[poll] with the device's own interval. `poll.interval = 0` (only the stick's uploads) means nothing over
        Bluetooth, which has no uploads, so the default applies there; nor does Bluetooth need to settle."""
        interval = self.poll.interval if device.interval is None else device.interval
        if device.transport == "ble":
            return replace(self.poll, interval=interval or Poll().interval, settle_seconds=0.0)
        return replace(self.poll, interval=interval)


def _section(cls: type, raw: dict[str, Any], where: str) -> Any:
    names = {f.name for f in fields(cls)}
    unknown = set(raw) - names
    if unknown:
        raise ValueError(f"unknown setting(s) in [{where}]: {', '.join(sorted(unknown))}")
    return cls(**raw)


def _check_devices(devices: list[Device]) -> None:
    for d in devices:
        if d.transport not in ("wifi", "ble"):
            raise ValueError(f"devices.transport must be wifi or ble, not {d.transport!r}")
        if d.interval is not None and d.interval < 0:
            raise ValueError("devices.interval must not be negative")
        if d.transport == "wifi":
            if d.address:
                raise ValueError('devices.address is for transport = "ble"')
            continue
        if not d.address:
            raise ValueError('a device with transport = "ble" needs an address (see `wattwatch scan`)')
        if d.interval == 0:
            raise ValueError("devices.interval = 0 would read nothing over Bluetooth")
        if sum((x.name or x.address) == (d.name or d.address) for x in devices) > 1:
            raise ValueError(f"two devices are named {d.name or d.address!r}")


def from_dict(raw: dict[str, Any]) -> Config:
    raw = expand(raw)
    sections = {"server": Server, "cloud": Cloud, "poll": Poll, "storage": Storage, "mqtt": Mqtt, "web": Web,
                "influxdb": Influx, "relay": Relay}
    kw: dict[str, Any] = {}
    for key, value in raw.items():
        if key == "alerts":
            value = dict(value)
            rules = [_section(Rule, {("for_" if k == "for" else k): v for k, v in r.items()}, "alerts.rules")
                     for r in value.pop("rules", [])]
            kw[key] = _section(Alerts, value, key)
            kw[key].rules = rules
        elif key in sections:
            kw[key] = _section(sections[key], value, key)
        elif key == "devices":
            kw[key] = [_section(Device, d, "devices") for d in value]
        elif key in ("data_dir", "log_level"):
            kw[key] = value
        else:
            raise ValueError(f"unknown setting {key!r}")
    cfg = Config(**kw)
    CloudMode(cfg.cloud.mode)  # validates
    _check_devices(cfg.devices)
    if cfg.web.auth not in ("changes", "all", "none"):
        raise ValueError("web.auth must be changes, all or none")
    if cfg.relay.enabled:
        if not cfg.relay.token:
            raise ValueError("[relay] needs a token (the same one the relay is set up with)")
        if not cfg.web.enabled:
            raise ValueError("[relay] needs [web] enabled: the relay posts its readings to the web server")
        if cfg.relay.interval < 15:  # the relay refuses more than one read a second
            raise ValueError("relay.interval must be at least 15 seconds")
        if any((d.name or d.address) == cfg.relay_device for d in cfg.bluetooth):
            raise ValueError(f"wattwatch reads {cfg.relay_device!r} over Bluetooth itself, and an inverter takes one "
                             "Bluetooth connection: a relay cannot read it as well")
    return cfg


def load(path: str | os.PathLike[str] | None) -> Config:
    if path is None:
        return Config()
    with Path(path).open("rb") as f:
        return from_dict(tomllib.load(f))
