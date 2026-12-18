# Contributing

Thanks for helping. Quick start:

```bash
git clone https://github.com/ahbanavi/wattwatch && cd wattwatch
uv venv && uv pip install -e ".[dev]"      # or: python -m venv .venv && pip install -e ".[dev]"
pytest                                    # a few seconds, no hardware needed
ruff check src tests scripts custom_components --exclude custom_components/wattwatch/wattwatch
wattwatch demo                            # the dashboard with a simulated inverter
```

Ground rules:

- **Read-only, always.** No code may build or send a frame that changes an inverter. `tests/test_safety.py`
  enforces this; changes to `protocol/safety.py` need a test for every new frame they allow.
- **No real identifiers in the repository.** Test data comes from the simulator or hand-built frames. Never
  commit captured messages that contain stick ids, serial numbers, passwords, Wi-Fi names or IPs.
- **Standard library in the core.** New dependencies go into an extra (`parquet`, …).
- **Register facts need a source.** Say where an address comes from and whether it was checked against the
  vendor app on hardware (`protocol/registers.py`, `docs/protocol.md`).
- After changing anything under `src/wattwatch`, refresh the Home Assistant integration's copy:
  `python scripts/vendor_into_integration.py`.

New inverter? Open a "New inverter" issue with the dashboard's Inverter page values and
`/api/v1/devices/<id>/raw` (identifiers removed).

Home Assistant integration tests need Home Assistant itself; see [docs/development.md](docs/development.md).
