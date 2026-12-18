# Development

```bash
uv venv && uv pip install -e '.[dev]'
ruff check src tests scripts custom_components --exclude custom_components/wattwatch/wattwatch
pytest -q
```

The tests need `openssl` (they make throwaway certificates). `tests/test_e2e.py` runs the whole daemon over TLS
against a fake stick (`tests/fakes.py`: answers Modbus reads from a register bank, sends housekeeping and
uploads) and a fake cloud broker.

## The dashboard

The dashboard is plain JavaScript and CSS in `src/wattwatch/web/static/` (no build step); the server reads the
files on every request, so a browser reload shows a change. To see it with data, run it against the simulated
inverter (`wattwatch/simulator.py`) with made-up history (power cuts about every other day):

```bash
wattwatch demo                             # http://127.0.0.1:8090/; --days, --port, --listen, --data
```

The same simulated inverter makes the static demo on GitHub Pages (https://ahbanavi.github.io/wattwatch/):
`scripts/build_pages.py` runs wattwatch in-process for a moment, stores the API answers and 30 days of readings
in `site/data/`, and copies the dashboard next to them with a `<meta name="wattwatch-static">` marker. With the
marker, `app.js` answers its API calls from those files (history, daily energy and exports computed in the
browser), replays half an hour of recorded readings as the live stream and refuses changes. The `Demo` workflow
publishes it on every change to `src/wattwatch/`. To try a build locally:

```bash
python scripts/build_pages.py && python -m http.server -d site 8000   # http://127.0.0.1:8000/
```

Chart colours come from the categorical palette in `app.css` and are checked for colour-vision deficiency and
contrast in light and dark mode; keep that in mind before adding a series to a chart.

## The Home Assistant integration

The integration carries a copy of the library in `custom_components/wattwatch/wattwatch/`. After changing
anything under `src/wattwatch`, refresh it (a test fails otherwise):

```bash
python scripts/vendor_into_integration.py
```

Its tests need Home Assistant, so they run in their own virtualenv (Python 3.13+):

```bash
uv venv --python 3.13 .venv-ha
uv pip install --python .venv-ha/bin/python -e . -r tests/ha/requirements.txt
.venv-ha/bin/python -m pytest -o addopts="" tests/ha -q
```

## Release

1. Bump `__version__` in `src/wattwatch/__init__.py` and `version` in `custom_components/wattwatch/manifest.json`,
   refresh the vendored copy, update `CHANGELOG.md`.
2. Tag `vX.Y.Z` and push the tag; the release workflow builds the Docker image for amd64 and arm64 and
   publishes it to `ghcr.io/ahbanavi/wattwatch`.
