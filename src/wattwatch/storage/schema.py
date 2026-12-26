"""SQLite schema and migrations. PRAGMA user_version holds the schema version.

`samples` has one REAL column per measurement register (protocol/registers.py). Those columns are added by
`Database.open_sync` rather than by a migration, so a register added to the map later gets its column on the
next start without a schema change. The same goes for a value added to ROLLUP_FIELDS.
"""

from __future__ import annotations

from ..protocol import registers

# Rolled up per hour: average, minimum and maximum.
ROLLUP_FIELDS: tuple[str, ...] = (
    "grid_power", "load_power", "output_power", "battery_power", "pv_total_power", "battery_soc",
    "battery_voltage", "grid_voltage", "grid_frequency", "load_percentage", "inverter_temperature",
    "ambient_temperature", "bms_temperature", "fan_speed",
)
# Energy per hour from the inverter's own lifetime counters (kWh): column -> counter.
COUNTERS: dict[str, str] = {
    "grid_import_kwh": "grid_import_total",
    "grid_export_kwh": "grid_feed_in_total",
    "output_kwh": "output_energy_total",
    "pv_kwh": "pv_energy_total_all",
}
# Energy per hour integrated from power readings (Wh), for values the inverter has no counter for.
INTEGRATED = ("grid_in_wh", "grid_out_wh", "load_wh", "battery_charge_wh", "battery_discharge_wh", "pv_wh")

_rollup_cols = ",\n        ".join(f"{f}_avg REAL, {f}_min REAL, {f}_max REAL" for f in ROLLUP_FIELDS)
_energy_cols = ", ".join(f"{c} REAL" for c in (*COUNTERS, *INTEGRATED))

MIGRATIONS: list[str] = [
    # 1: initial schema
    f"""
    CREATE TABLE devices (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        stick_id TEXT,
        inverter_sn TEXT,
        info TEXT,                -- JSON
        first_seen REAL,
        last_seen REAL
    );

    CREATE TABLE samples (
        id INTEGER PRIMARY KEY,
        device_id TEXT NOT NULL,
        ts REAL NOT NULL,
        source TEXT,              -- poll | upload | cloud
        inverter_state TEXT,
        charge_stage TEXT,
        faults TEXT,              -- JSON array of names
        alarms TEXT,              -- JSON array of names
        fault_code INTEGER,
        alarm_code INTEGER,
        problem INTEGER
        -- plus one REAL column per measurement register (Database.open_sync)
    );
    CREATE INDEX samples_device_ts ON samples (device_id, ts);

    CREATE TABLE events (
        id INTEGER PRIMARY KEY,
        device_id TEXT NOT NULL,
        ts REAL NOT NULL,
        kind TEXT NOT NULL,
        severity TEXT NOT NULL,   -- info | warning | critical
        message TEXT NOT NULL,
        data TEXT                 -- JSON
    );
    CREATE INDEX events_device_ts ON events (device_id, ts);
    CREATE INDEX events_ts ON events (ts);

    CREATE TABLE config_history (
        id INTEGER PRIMARY KEY,
        device_id TEXT NOT NULL,
        ts REAL NOT NULL,
        kind TEXT NOT NULL,       -- settings
        data TEXT NOT NULL,       -- JSON
        hash TEXT NOT NULL
    );
    CREATE INDEX config_device_kind_ts ON config_history (device_id, kind, ts);

    CREATE TABLE rollup_hourly (
        device_id TEXT NOT NULL,
        hour REAL NOT NULL,       -- epoch of the hour's start
        n INTEGER NOT NULL,
        {_rollup_cols},
        {_energy_cols},
        grid_off_s REAL,          -- seconds without grid voltage
        PRIMARY KEY (device_id, hour)
    );

    CREATE TABLE kv (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        ts REAL NOT NULL
    );
    """,
    # 2: raw messages between the stick, wattwatch and the cloud (debugging; short retention)
    """
    CREATE TABLE raw_frames (
        id INTEGER PRIMARY KEY,
        device_id TEXT NOT NULL,
        ts REAL NOT NULL,
        direction TEXT NOT NULL,  -- stick (from the stick) | cloud (from the cloud) | local (wattwatch to the stick)
                                  -- | relay (a Bluetooth relay's posts, with raw_own)
        kind TEXT,                -- upload, replay, answer, own, stick:<funcKey>, reply:<funcKey>, <cloud method>
        topic TEXT,               -- the topic after the stick's prefix
        data BLOB NOT NULL
    );
    CREATE INDEX raw_device_ts ON raw_frames (device_id, ts);
    """,
]

BASE_COLUMNS = ("device_id", "ts", "source", "inverter_state", "charge_stage", "faults", "alarms", "fault_code",
                "alarm_code", "problem")
MEASUREMENTS: tuple[str, ...] = registers.MEASUREMENT_KEYS
SAMPLE_COLUMNS: tuple[str, ...] = (*BASE_COLUMNS, *MEASUREMENTS)

# Numeric columns the history API may aggregate.
HISTORY_FIELDS: frozenset[str] = frozenset(MEASUREMENTS)
