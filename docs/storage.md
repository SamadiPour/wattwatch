# Storage, energy and exports

All history lives in one SQLite file, `<data_dir>/wattwatch.db` (WAL mode, safe against power cuts). Open it
with any SQLite tool: the `sqlite3` shell, DB Browser for SQLite, Datasette, pandas (`pd.read_sql`), DuckDB
(`ATTACH 'wattwatch.db'`). `[storage] enabled = false` turns it off; the dashboard then shows live values only.

## Tables

| Table | One row per | Main columns |
|---|---|---|
| `devices` | inverter | id, name, stick_id, inverter_sn, first/last seen |
| `samples` | reading | ts, source (`poll`, `upload`, `cloud`), inverter_state, charge_stage, faults and alarms (JSON arrays), fault_code, alarm_code, problem, then one REAL column per measured value: grid, load, output, battery, BMS, PV, energy counters, temperatures (names as in [api.md](api.md)) |
| `config_history` | change of the inverter's settings | ts, kind (`settings`), data (JSON), hash |
| `events` | event | ts, kind, severity (`info`, `warning`, `critical`), message, data (JSON, with `at`: the main values at that moment) |
| `raw_frames` | message between the stick, wattwatch and the cloud | ts, direction (`stick`, `cloud`, `local`), kind (`upload`, `replay`, `answer`, `stick:<request>`, `reply:<request>`, the cloud's method; `own` for wattwatch's own reads, stored only with `raw_own`), topic, data. Kept `raw_retention_days` (3) |
| `rollup_hourly` | inverter and local clock hour | n; average, minimum and maximum of grid, load, output, battery and PV power, battery charge and voltage, grid voltage and frequency, load percentage, three temperatures and fan speed; energy (below); `grid_off_s` |
| `kv` | runtime value | reserved |

Times are Unix epoch seconds (UTC). After a disconnect the stick replays the uploads it buffered, each with
the time it took it; wattwatch learns the stick's clock from its live answers and stores those readings at
that time (`source` = `replay`), then rolls their hours up again, so a gap in the stick's connection is
filled. They never become the current reading. The `samples` columns follow the register map: a register added to
wattwatch later gets its column the next time wattwatch starts. Settings are not repeated in every reading;
a new `config_history` row is written only when one of them changes, and the change becomes a `settings` event.

```sql
-- the grid voltage at its lowest each day, last week
SELECT date(ts, 'unixepoch', 'localtime') AS day, MIN(grid_voltage) AS lowest
FROM samples WHERE ts > strftime('%s', 'now', '-7 days') AND grid_voltage > 90 GROUP BY day;

-- every power cut this month and how long it lasted
SELECT datetime(ts, 'unixepoch', 'localtime') AS back, json_extract(data, '$.outage_s') / 60 AS minutes
FROM events WHERE kind = 'grid' AND message LIKE 'Grid back%' AND ts > strftime('%s', 'now', 'start of month');
```

## Energy

Each hour gets energy from two sources:

| Column | From | Notes |
|---|---|---|
| `grid_import_kwh`, `grid_export_kwh`, `output_kwh`, `pv_kwh` | the inverter's lifetime counters (`grid_import_total`, `grid_feed_in_total`, `output_energy_total`, `pv_energy_total_all`) | how far the counter moved since the last reading before the hour, so the sums match the vendor app. After a gap of up to 6 hours the gap's energy lands in the first hour after it; a longer gap is not counted. A counter that goes back (reset) counts only that hour's own movement |
| `grid_in_wh`, `grid_out_wh`, `load_wh`, `battery_charge_wh`, `battery_discharge_wh`, `pv_wh` | power readings, integrated between consecutive readings (trapezoid rule) | used where there is no counter: the inverter keeps none for the battery. Gaps longer than 10 minutes are not integrated |
| `grid_off_s` | grid voltage below 90 V | seconds without grid in that hour |

Hours follow the local clock (an hour starts at a local :00), so a day splits at local midnight also in time
zones offset by half an hour. Run wattwatch in your local time zone (`TZ` in Docker). Daily figures
(`/api/v1/devices/<id>/daily`, the Energy page) add up the hours of each local day and use the counters where
they exist, the integrated values otherwise.

## Size and retention

At one reading every 30 seconds wattwatch stores about 2,900 readings a day, under 1 MB. Hourly summaries
are about 9,000 rows a year.

| Setting | Default | Effect |
|---|---|---|
| `storage.sample_interval` | 0 | Keep at most one reading per N seconds |
| `storage.retention_days` | 0 (forever) | Delete readings older than N days; hourly summaries stay, so long-term charts and daily energy remain |
| `storage.event_retention_days` | 0 (forever) | Delete old events |

Charts with steps of an hour or more (7 days and longer) come from the hourly summaries, so they stay fast
for months and keep working after readings are pruned.

`wattwatch db info|backup FILE|prune [--days N]|vacuum|rollup` looks after the file; all of them are safe while
wattwatch runs (`backup` makes a consistent copy). In Docker: `docker exec wattwatch wattwatch db info`.

## Importing the vendor cloud's history

The vendor cloud keeps every 5-minute upload of the stick from the day the inverter was added. `wattwatch
import-cloud` copies that into the database, so the charts and the daily energy start from day one:

```bash
wattwatch import-cloud --user you@example.com          # asks for the password; it is not stored
docker exec -it wattwatch wattwatch import-cloud --user you@example.com   # in Docker
```

It logs in to the web app (`--host`, default `https://solar-eur.maxhub.com`; use the one you log in to),
finds the inverter, and reads its *History data* one day at a time, from the day the inverter was added
(`--since`, `--until`). Readings are stored with `source` = `cloud`; any time wattwatch already has a reading
for (within 2.5 minutes) is skipped, so running it again, or over a stretch wattwatch also covers, adds nothing
twice. The hours are rolled up again afterwards. `--dry-run` fetches and counts without storing.

| Option | Use |
|---|---|
| `--token` or `$WATTSEEK_TOKEN` | Use a logged-in browser's session (its `x-auth-token` cookie) instead of the password, e.g. when the login wants a captcha |
| `$WATTSEEK_PASSWORD` | The password without the prompt (scripts) |
| `--cloud-device-id` | Pick the inverter when the account has several (they are listed) |
| `--device` | The wattwatch device to store under (default: the config's `[[devices]]` name) |
| `--tz` | The time zone of the cloud's times (default: this machine's; run it in the inverter's) |
| `--json FILE…` | Read saved answers of the history request instead of the cloud |

The cloud's history has no inverter state, faults or alarms, so it adds no events; time without grid is counted
from the grid voltage as usual. Its "output" values are the load values here, and its grid power is shown with
the opposite sign, which the import turns around.

## Exports

| Format | Command | Notes |
|---|---|---|
| CSV | `wattwatch export --since 7d -o week.csv` | One column per value; local time unless `--utc` |
| JSON Lines | `--format jsonl` | One reading per line |
| JSON | `--format json` | One array |
| InfluxDB line protocol | `--format influx` | Readings only; backfill with `influx write -b inverter -f data.lp` |
| SQLite | `--format sqlite -o copy.db` | A consistent copy of everything |

`--table events|daily|settings` exports those instead of readings (`daily` and `settings` need `--device`).
`--since`/`--until` take `7d`, `12h`, `30m`, an ISO date or time, or epoch seconds. The dashboard's Export page
and `GET /api/v1/export` offer CSV, JSON Lines, JSON and line protocol.
