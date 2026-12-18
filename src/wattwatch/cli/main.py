"""wattwatch command line.

  wattwatch run [-c FILE]          run the daemon from a config file
  wattwatch listen [options]       quick check: accept the stick, print every reading, no config needed
  wattwatch cert DIR               make a self-signed certificate for the stick-facing TLS listener
  wattwatch config                 print an example config
  wattwatch decode [FILE]          decode a stick message (JSON) from a file or stdin
  wattwatch export [options]       readings, events, daily energy or settings as CSV, JSON, JSON Lines, InfluxDB
  wattwatch db info|backup|prune|vacuum|rollup   look after the database (safe while wattwatch runs)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime as dt
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import time
from importlib import resources
from pathlib import Path

from .. import __version__, config
from ..protocol import modbus, registers, stick


def _logging(level: str) -> None:
    logging.basicConfig(level=getattr(logging, level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")


async def _serve(app) -> None:
    loop = asyncio.get_running_loop()
    stop = asyncio.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    await app.start()
    try:
        await stop.wait()
    finally:
        await app.stop()


def ensure_cert(certfile: str, keyfile: str) -> None:
    """Create a self-signed certificate at the configured paths if there is none (the stick never checks it)."""
    if not certfile or not keyfile or (Path(certfile).exists() and Path(keyfile).exists()):
        return
    openssl = shutil.which("openssl")
    if not openssl:
        raise SystemExit(f"{certfile} does not exist and openssl is not installed to create it")
    Path(certfile).parent.mkdir(parents=True, exist_ok=True)
    Path(keyfile).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650", "-subj", "/CN=wattwatch",
                    "-keyout", keyfile, "-out", certfile], check=True, capture_output=True)
    Path(keyfile).chmod(0o600)
    logging.getLogger(__name__).info("created a self-signed certificate at %s", certfile)


def cmd_run(args: argparse.Namespace) -> int:
    path = args.config or os.environ.get("WATTWATCH_CONFIG") or "wattwatch.toml"
    cfg = config.load(path)
    _logging(args.log_level or cfg.log_level)
    if cfg.server.tls:
        ensure_cert(cfg.server.certfile, cfg.server.keyfile)
    from ..core.app import App
    asyncio.run(_serve(App(cfg)))
    return 0


def cmd_listen(args: argparse.Namespace) -> int:
    _logging(args.log_level or "info")
    cfg = config.Config(data_dir=args.data_dir)
    cfg.server = config.Server(listen=args.listen, tls=not args.plain, certfile=args.cert or "",
                               keyfile=args.key or "")
    cfg.cloud.mode = args.cloud
    cfg.poll.interval = args.interval
    if cfg.server.tls:
        if not args.cert:
            cfg.server.certfile = str(Path(args.data_dir) / "tls" / "stick.crt")
            cfg.server.keyfile = str(Path(args.data_dir) / "tls" / "stick.key")
        ensure_cert(cfg.server.certfile, cfg.server.keyfile)
    from ..core.app import App
    app = App(cfg)

    def show(item) -> None:
        device, reading = item
        keys = ("grid_voltage", "grid_power", "load_power", "battery_soc", "battery_power", "pv_total_power",
                "inverter_state")
        print(f"{device} [{reading['source']}] " + "  ".join(f"{k}={reading.get(k)}" for k in keys), flush=True)

    app.bus.subscribe("reading", show)
    if args.traffic:
        app.server.on_traffic = lambda d, cid, topic, payload: print(f"{d} {topic} {payload[:300]!r}", flush=True)
    asyncio.run(_serve(app))
    return 0


def cmd_cert(args: argparse.Namespace) -> int:
    openssl = shutil.which("openssl")
    if not openssl:
        print("openssl not found; make a certificate with any tool: the stick does not check it", file=sys.stderr)
        return 1
    out = Path(args.dir)
    out.mkdir(parents=True, exist_ok=True)
    crt, key = out / "stick.crt", out / "stick.key"
    if crt.exists() and not args.force:
        print(f"{crt} exists (use --force to replace)")
        return 0
    subprocess.run([openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "3650",
                    "-subj", f"/CN={args.cn}", "-keyout", str(key), "-out", str(crt)],
                   check=True, capture_output=True)
    key.chmod(0o600)
    print(f"wrote {crt} and {key}")
    return 0


def cmd_config(_args: argparse.Namespace) -> int:
    print(resources.files("wattwatch.cli").joinpath("example.toml").read_text(encoding="utf-8"), end="")
    return 0


def cmd_decode(args: argparse.Namespace) -> int:
    text = Path(args.file).read_text(encoding="utf-8") if args.file else sys.stdin.read()
    message = stick.parse(text.encode())
    if message is None:
        print("not a JSON object", file=sys.stderr)
        return 1
    words: dict[int, int] = {}
    for item in (message.get("params") or {}).get("content") or []:
        words.update(modbus.words_from_exchange(str(item.get("cmd", "")), item.get("data")))
    print(json.dumps(registers.decode(words), indent=2))
    return 0


def _config(args: argparse.Namespace) -> config.Config:
    path = args.config or os.environ.get("WATTWATCH_CONFIG") or "wattwatch.toml"
    return config.load(path) if Path(path).exists() or args.config else config.Config()


def _when(text: str | None, default: float) -> float:
    """'7d', '12h', '30m', '90s' back from now, an ISO date/time, or epoch seconds."""
    if not text:
        return default
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    if text[-1] in units and text[:-1].replace(".", "", 1).isdigit():
        return time.time() - float(text[:-1]) * units[text[-1]]
    try:
        return float(text)
    except ValueError:
        return dt.datetime.fromisoformat(text).timestamp()


async def _with_db(cfg: config.Config, work) -> int:
    from ..storage import Database
    if not Path(cfg.db_path).exists():
        print(f"no database at {cfg.db_path}", file=sys.stderr)
        return 1
    db = Database(cfg.db_path)
    await db.open()
    try:
        return await work(db)
    finally:
        await db.close()


def cmd_export(args: argparse.Namespace) -> int:
    from ..storage import export as ex
    cfg = _config(args)
    start, end = _when(args.since, 0.0), _when(args.until, time.time() + 1)

    async def work(db) -> int:
        out = await ex.export(db, args.format, args.table, args.device, start, end, path=args.output,
                              utc=args.utc)
        if args.output:
            print(f"wrote {args.output}", file=sys.stderr)
        else:
            for chunk in out:
                sys.stdout.write(chunk)
        return 0

    try:
        return asyncio.run(_with_db(cfg, work))
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2
    except BrokenPipeError:  # the reader went away (| head): stop quietly
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 0


def cmd_db(args: argparse.Namespace) -> int:
    cfg = _config(args)

    async def work(db) -> int:
        if args.action == "info":
            st = await db.stats()
            for k, v in st.items():
                if k in ("first_sample", "last_sample", "first_hour", "last_hour") and v:
                    v = dt.datetime.fromtimestamp(v).isoformat(timespec="seconds")
                print(f"{k:14} {v}")
        elif args.action == "backup":
            if not args.target:
                print("db backup needs a target file", file=sys.stderr)
                return 2
            await db.backup(args.target)
            print(f"wrote {args.target}")
        elif args.action == "prune":
            days = args.days if args.days is not None else cfg.storage.retention_days
            print(await db.prune(days, cfg.storage.event_retention_days, cfg.storage.raw_retention_days))
        elif args.action == "vacuum":
            await db.vacuum()
        elif args.action == "rollup":
            from ..storage.rollup import rollup_all
            print(f"rolled up {await rollup_all(db)} hour(s)")
        return 0

    return asyncio.run(_with_db(cfg, work))


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="wattwatch", description="Local, read-only monitoring for WattSeek inverters.")
    p.add_argument("--version", action="version", version=f"wattwatch {__version__}")
    sub = p.add_subparsers(dest="command", required=True)

    r = sub.add_parser("run", help="run the daemon")
    r.add_argument("-c", "--config", help="config file (default $WATTWATCH_CONFIG or ./wattwatch.toml)")
    r.add_argument("--log-level")
    r.set_defaults(func=cmd_run)

    li = sub.add_parser("listen", help="accept the stick and print readings (no config)")
    li.add_argument("--listen", default="0.0.0.0:8883")
    li.add_argument("--cert")
    li.add_argument("--key")
    li.add_argument("--plain", action="store_true", help="no TLS (testing only; the real stick uses TLS)")
    li.add_argument("--cloud", default="off", choices=["off", "readonly", "mirror"])
    li.add_argument("--interval", type=float, default=30.0)
    li.add_argument("--data-dir", default="./data")
    li.add_argument("--traffic", action="store_true", help="print every MQTT message")
    li.add_argument("--log-level")
    li.set_defaults(func=cmd_listen)

    c = sub.add_parser("cert", help="make a self-signed certificate for the stick listener")
    c.add_argument("dir")
    c.add_argument("--cn", default="wattwatch")
    c.add_argument("--force", action="store_true")
    c.set_defaults(func=cmd_cert)

    sub.add_parser("config", help="print an example config").set_defaults(func=cmd_config)

    d = sub.add_parser("decode", help="decode a stick message (JSON)")
    d.add_argument("file", nargs="?")
    d.set_defaults(func=cmd_decode)

    from ..storage.export import FORMATS, TABLES
    e = sub.add_parser("export", help="export readings, events, daily energy or settings")
    e.add_argument("-c", "--config")
    e.add_argument("--format", default="csv", choices=FORMATS)
    e.add_argument("--table", default="samples", choices=TABLES)
    e.add_argument("--device")
    e.add_argument("--since", help="7d, 12h, an ISO date/time or epoch seconds (default: everything)")
    e.add_argument("--until", help="same forms (default: now)")
    e.add_argument("--utc", action="store_true", help="times in UTC instead of local time")
    e.add_argument("-o", "--output", help="file to write (default: stdout; required for sqlite)")
    e.set_defaults(func=cmd_export)

    b = sub.add_parser("db", help="database: info, backup FILE, prune [--days N], vacuum, rollup")
    b.add_argument("action", choices=["info", "backup", "prune", "vacuum", "rollup"])
    b.add_argument("target", nargs="?")
    b.add_argument("-c", "--config")
    b.add_argument("--days", type=float, help="prune: keep this many days of readings (default: the config's)")
    b.set_defaults(func=cmd_db)

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
