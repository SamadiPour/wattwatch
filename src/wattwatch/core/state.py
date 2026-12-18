"""Small persistent state (data_dir/state.json): per stick, the inverter id handed out at registration, the
stick's last registration (serial and model codes, repeated in a new cloud session) and any cloud mode set at
runtime. Never holds credentials."""

from __future__ import annotations

import contextlib
import json
import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


class StateStore:
    def __init__(self, data_dir: str) -> None:
        self.path = Path(data_dir) / "state.json"
        self.data: dict[str, Any] = {"sticks": {}}
        with contextlib.suppress(FileNotFoundError):
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
                self.data.setdefault("sticks", {})
            except ValueError:
                log.warning("%s is not valid JSON; starting fresh", self.path)

    def stick(self, stick_id: str) -> dict[str, Any]:
        return dict(self.data["sticks"].get(stick_id, {}))

    def update(self, stick_id: str, **values: Any) -> None:
        entry = self.data["sticks"].setdefault(stick_id, {})
        for k, v in values.items():
            if v is None:
                entry.pop(k, None)
            else:
                entry[k] = v
        self.save()

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("cannot save %s: %s", self.path, e)
