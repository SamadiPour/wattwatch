import tomllib
from importlib import resources

import pytest

from wattwatch import config
from wattwatch.transports.server import peer_allowed


def test_example_config_parses():
    raw = tomllib.loads(resources.files("wattwatch.cli").joinpath("example.toml").read_text(encoding="utf-8"))
    cfg = config.from_dict(raw)
    assert cfg.cloud.mode == "off" and cfg.server.listen == "0.0.0.0:8883"


def test_env_expansion_and_validation(monkeypatch):
    monkeypatch.setenv("MQTT_PW", "hunter2")
    cfg = config.from_dict({"mqtt": {"enabled": True, "password": "${MQTT_PW}"}, "cloud": {"mode": "mirror"}})
    assert cfg.mqtt.password == "hunter2"
    with pytest.raises(ValueError):
        config.from_dict({"cloud": {"mode": "sometimes"}})
    with pytest.raises(ValueError):
        config.from_dict({"mqtt": {"hostname": "x"}})
    with pytest.raises(ValueError):
        config.from_dict({"bogus": 1})
    assert config.from_dict({}).cloud.collection == "cloud"
    assert config.from_dict({"cloud": {"collection": "wide"}}).cloud.collection == "wide"
    with pytest.raises(ValueError):
        config.from_dict({"cloud": {"collection": "everything"}})


def test_device_for():
    cfg = config.Config()
    assert cfg.device_for("123").stick_id == "123"
    cfg.devices = [config.Device("123", "house")]
    assert cfg.device_for("123").name == "house"
    assert cfg.device_for("999") is None
    cfg.devices.append(config.Device("*", "any"))
    assert cfg.device_for("999").name == "any"


def test_split_listen():
    assert config.split_listen("0.0.0.0:8883", 1) == ("0.0.0.0", 8883)
    assert config.split_listen("[::]:8080", 1) == ("::", 8080)
    assert config.split_listen("", 8883) == ("0.0.0.0", 8883)


def test_peer_allowed():
    assert peer_allowed("10.0.0.5", [])
    assert peer_allowed("192.168.1.50", ["192.168.1.50"])
    assert peer_allowed("::ffff:192.168.1.50", ["192.168.1.0/24"])
    assert not peer_allowed("192.168.1.60", ["192.168.1.50"])
    assert not peer_allowed("not-an-ip", ["192.168.1.50"])
