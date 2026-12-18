"""Command line: config check/show, last, events, import."""

from __future__ import annotations

import json

from wattwatch.cli.main import main


def test_config_check_and_show(tmp_path, capsys):
    cfg = tmp_path / "w.toml"
    cfg.write_text(f'data_dir = "{tmp_path}"\n[web]\ntoken = "abc"\n[alerts]\ntelegram_token = "t"\n'
                   '[[alerts.rules]]\nname = "Low"\nwhen = "battery_soc < 30"\nfor = "2m"\n', encoding="utf-8")
    assert main(["config", "check", "-c", str(cfg)]) == 0
    assert "OK" in capsys.readouterr().out
    assert main(["config", "show", "-c", str(cfg)]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["web"]["token"] == "***" and shown["alerts"]["telegram_token"] == "***"
    assert shown["alerts"]["rules"][0]["for_"] == "2m"
    bad = tmp_path / "bad.toml"
    bad.write_text('[[alerts.rules]]\nname = "x"\nwhen = "battery_soc <"\n', encoding="utf-8")
    assert main(["config", "check", "-c", str(bad)]) == 2


def test_import_then_last_and_events(tmp_path, capsys):
    cfg = tmp_path / "w.toml"
    cfg.write_text(f'data_dir = "{tmp_path}"\n', encoding="utf-8")
    data = tmp_path / "in.jsonl"
    data.write_text(json.dumps({"device_id": "inv", "ts": 1767225600.0, "source": "poll", "grid_power": 640,
                                "battery_soc": 95}) + "\n", encoding="utf-8")
    assert main(["import", str(data), "-c", str(cfg)]) == 0
    assert "imported 1" in capsys.readouterr().out
    assert main(["last", "-c", str(cfg), "--device", "inv"]) == 0
    out = capsys.readouterr().out
    assert "grid_power" in out and "640 W" in out
    assert main(["events", "-c", str(cfg)]) == 0
