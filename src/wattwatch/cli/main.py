"""wattwatch command line.

  wattwatch run [-c FILE]          run the daemon from a config file
  wattwatch listen [options]       quick check: accept the stick, print every reading, no config needed
                                   (with --ble ADDRESS: read it over Bluetooth instead)
  wattwatch scan [--all]           inverters in Bluetooth range (needs bleak)
  wattwatch cert DIR               make a self-signed certificate for the stick-facing TLS listener
  wattwatch config                 print an example config
  wattwatch decode [FILE]          decode a stick message (JSON) from a file or stdin
  wattwatch config check|show      validate a config (rules included); print it with secrets hidden
  wattwatch demo [--port 8090]     the dashboard with a simulated inverter and made-up history
  wattwatch last [--device ID]     the latest stored reading
  wattwatch events [--since 1d]    stored events
  wattwatch export [options]       readings, events, daily energy or settings as CSV, JSON, JSON Lines, InfluxDB,
                                   Parquet (with wattwatch[parquet]) or a SQLite copy
  wattwatch import FILE            readings from a wattwatch CSV or JSON (Lines) export
  wattwatch import-cloud [options] history from the vendor cloud (WattSeek / MAXHUB Solar), e.g. from before
                                   wattwatch was set up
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
    if cfg.server.tls and cfg.uses_sticks:
        ensure_cert(cfg.server.certfile, cfg.server.keyfile)
    from ..core.app import App
    asyncio.run(_serve(App(cfg)))
    return 0


def cmd_listen(args: argparse.Namespace) -> int:
    _logging(args.log_level or "info")
    cfg = config.Config(data_dir=args.data_dir)
    cfg.web = config.Web(enabled=False)
    cfg.storage = config.Storage(enabled=False)
    cfg.server = config.Server(listen=args.listen, tls=not args.plain, certfile=args.cert or "",
                               keyfile=args.key or "")
    cfg.cloud.mode = args.cloud
    cfg.poll.interval = args.interval
    if args.ble:
        cfg.devices = [config.Device(transport="ble", address=args.ble, name="inverter")]
    elif cfg.server.tls:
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


def cmd_scan(args: argparse.Namespace) -> int:
    from ..transports import ble
    from ..transports.link import LinkError
    _logging(args.log_level or "warning")
    try:
        found = asyncio.run(ble.scan(args.timeout, args.all))
    except LinkError as e:
        print(e, file=sys.stderr)
        return 2
    for f in found:
        print(f"{f.address:38} {f.rssi if f.rssi is not None else '?':>4} dBm  {f.name or '(no name)'}"
              f"{'' if f.stick else '  (not an inverter)'}")
    if not any(f.stick for f in found):
        print("no inverter seen: out of range, or another Bluetooth client (the vendor's app?) is connected to it",
              file=sys.stderr)
        return 1
    return 0


def cmd_edge(args: argparse.Namespace) -> int:
    from ..transports.edge import Edge, EdgeSettings
    _logging(args.log_level or "info")
    host, port = config.split_listen(args.listen, 8883)
    core_host, core_port = config.split_listen(args.core, 1883)
    if not args.plain:
        if not (args.cert and args.key):
            print("the edge needs --cert and --key (the stick speaks TLS; make them with `wattwatch cert`)",
                  file=sys.stderr)
            return 1
        ensure_cert(args.cert, args.key)
    edge = Edge(EdgeSettings(host, port, core_host, core_port, args.cert, args.key, not args.plain,
                             list(args.allow_from or [])))

    async def serve() -> None:
        loop = asyncio.get_running_loop()
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)
        await edge.start()
        try:
            await stop.wait()
        finally:
            await edge.close()

    asyncio.run(serve())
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


SECRET = ("token", "password", "secret")


def _masked(value):
    if isinstance(value, dict):
        return {k: ("***" if v and any(s in k for s in SECRET) else _masked(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked(v) for v in value]
    return value


def cmd_config(args: argparse.Namespace) -> int:
    action = args.action or "example"
    if action == "example":
        print(resources.files("wattwatch.cli").joinpath("example.toml").read_text(encoding="utf-8"), end="")
        return 0
    path = args.config or os.environ.get("WATTWATCH_CONFIG") or "wattwatch.toml"
    try:
        cfg = config.load(path)
        from ..core.alerts import BUILTIN
        from ..core.expr import Expression
        rules = [*(BUILTIN if cfg.alerts.builtin_rules else ()), *cfg.alerts.rules]
        for r in rules:
            Expression(r.when)
    except (OSError, ValueError, TypeError) as e:
        print(f"{path}: {e}", file=sys.stderr)
        return 2
    if action == "show":
        import dataclasses
        print(json.dumps(_masked(dataclasses.asdict(cfg)), indent=2))
        return 0
    print(f"{path}: OK. {len(cfg.devices) or 'any'} inverter(s), cloud mode {cfg.cloud.mode}, {len(rules)} alert "
          f"rule(s), storage {'at ' + cfg.db_path if cfg.storage.enabled else 'off'}, "
          f"web {'on ' + cfg.web.listen if cfg.web.enabled else 'off'}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    import tempfile

    from ..simulator import run_demo
    _logging(args.log_level or "warning")
    data = Path(args.data or tempfile.mkdtemp(prefix="wattwatch-demo-"))
    data.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run_demo(data, args.port, args.days, args.listen))
    return 0


def cmd_last(args: argparse.Namespace) -> int:
    cfg = _config(args)

    async def work(db) -> int:
        devices = [args.device] if args.device else [d["id"] for d in await db.devices()]
        for dev in devices:
            r = await db.latest(dev)
            if not r:
                print(f"{dev}: no reading")
                continue
            print(f"{dev} at {dt.datetime.fromtimestamp(r['ts']).isoformat(timespec='seconds')} ({r['source']})")
            for k, v in r.items():
                if k in ("ts", "source", "device_id"):
                    continue
                reg = registers.BY_KEY.get(k)
                print(f"  {k:32} {v}{' ' + reg.unit if reg and reg.unit else ''}")
        return 0

    return asyncio.run(_with_db(cfg, work))


def cmd_events(args: argparse.Namespace) -> int:
    cfg = _config(args)

    async def work(db) -> int:
        rows = await db.events(args.device, _when(args.since, 0.0), None, args.limit, (), args.severity)
        for e in reversed(rows):
            when = dt.datetime.fromtimestamp(e["ts"]).isoformat(timespec="seconds")
            print(f"{when} {e['severity']:8} {e['device_id']} {e['kind']}: {e['message']}")
        return 0

    return asyncio.run(_with_db(cfg, work))


def cmd_import(args: argparse.Namespace) -> int:
    from ..storage import Database
    from ..storage.export import read_file
    cfg = _config(args)

    async def work() -> int:
        db = Database(cfg.db_path)
        await db.open()
        try:
            n = 0
            for device, reading in read_file(args.file):
                db.add_sample(args.device or device or "inverter", reading)
                n += 1
            await db.flush()
            from ..storage.rollup import rollup_all
            await rollup_all(db)
        finally:
            await db.close()
        print(f"imported {n} reading(s) into {cfg.db_path}")
        return 0

    return asyncio.run(work())


def cmd_import_cloud(args: argparse.Namespace) -> int:
    import getpass

    from .. import cloud_history as ch
    from ..storage import Database
    from ..storage.rollup import rollup
    cfg = _config(args)
    tz = ch.local_tz(args.tz)
    device = args.device or next((d.name for d in cfg.devices if d.name), "inverter")
    batches: list[tuple[str, list]] = []
    if args.json:
        for f in args.json:
            data = json.loads(Path(f).read_text(encoding="utf-8"))
            batches.append((f, data.get("data", []) if isinstance(data, dict) else data))
    else:
        client = ch.CloudClient(args.host, token=args.token or os.environ.get("WATTSEEK_TOKEN", ""))
        try:
            if not client.token:
                user = args.user or input("WattSeek account (e-mail or phone): ")
                password = os.environ.get("WATTSEEK_PASSWORD") or getpass.getpass("WattSeek password (not stored): ")
                client.login(user, password)
            inverters = client.inverters()
            if args.cloud_device_id:
                inv = next((i for i in inverters if str(i.get("deviceId")) == args.cloud_device_id),
                           {"deviceId": args.cloud_device_id})
            elif len(inverters) == 1:
                inv = inverters[0]
            else:
                print("pick one with --cloud-device-id:" if inverters else "no inverter in this account",
                      file=sys.stderr)
                for i in inverters:
                    print(f"  {i.get('deviceId')}  SN {i.get('deviceSn')}  plant {i.get('plantName')}", file=sys.stderr)
                return 2
            today = dt.datetime.now(tz).date()
            start = (dt.date.fromisoformat(args.since) if args.since else
                     ch.first_day(inv.get("createTime") or inv.get("plantCreateTime"), today - dt.timedelta(days=30)))
            end = dt.date.fromisoformat(args.until) if args.until else today
            print(f"inverter {inv.get('deviceSn') or inv.get('deviceId')}: {start} .. {end}", flush=True)
            for day in ch.days(start, end):
                series = client.day(str(inv["deviceId"]), day)
                batches.append((day.isoformat(), series))
                print(f"  {day}: {len(ch.parse_day(series, tz))} readings", flush=True)
        except ch.CloudError as e:
            print(f"cloud: {e}", file=sys.stderr)
            return 1
    readings = {r["ts"]: r for _, series in batches for r in ch.parse_day(series, tz)}
    found = [readings[t] for t in sorted(readings)]
    if not found:
        names = sorted({n for _, series in batches for n in ch.unknown_names(series)})
        if names:
            print("the cloud's series names are not known to this wattwatch, nothing imported: "
                  + ", ".join(names[:12]), file=sys.stderr)
            return 1
        print("nothing to import (the cloud has no readings for those days)")
        return 0

    async def work() -> int:
        db = Database(cfg.db_path)
        await db.open()
        try:
            lo, hi = found[0]["ts"], found[-1]["ts"]
            stored = sorted(r["ts"] for r in await asyncio.to_thread(
                lambda: list(db.iter_samples_sync(device, lo - ch.SKIP_NEAR, hi + ch.SKIP_NEAR))))
            new = list(ch.not_covered(found, stored))
            first, last = dt.datetime.fromtimestamp(lo, tz), dt.datetime.fromtimestamp(hi, tz)
            span = f"{first:%Y-%m-%d %H:%M} .. {last:%Y-%m-%d %H:%M}"
            print(f"{len(found)} cloud readings ({span}); {len(found) - len(new)} already covered, {len(new)} new")
            if args.dry_run or not new:
                return 0
            if device not in {d["id"] for d in await db.devices()}:
                await db.upsert_device(device, device)
            for r in new:
                db.add_sample(device, r)
            await db.flush()
            hours = await rollup(db, device, since=new[0]["ts"] - 3600, until=new[-1]["ts"] + 3600)
            print(f"imported {len(new)} reading(s) into {cfg.db_path} as device {device!r}; {hours} hour(s) rolled up")
            return 0
        finally:
            await db.close()

    return asyncio.run(work())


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
    li.add_argument("--ble", metavar="ADDRESS", help="read this inverter over Bluetooth instead (see wattwatch scan)")
    li.add_argument("--traffic", action="store_true", help="print every MQTT message")
    li.add_argument("--log-level")
    li.set_defaults(func=cmd_listen)

    sc = sub.add_parser("scan", help="inverters in Bluetooth range")
    sc.add_argument("--timeout", type=float, default=15.0, help="seconds to listen (default %(default)s)")
    sc.add_argument("--all", action="store_true", help="every Bluetooth device, not only inverters")
    sc.add_argument("--log-level")
    sc.set_defaults(func=cmd_scan)

    ed = sub.add_parser("edge", help="hold the stick's connection in front of wattwatch, across its restarts")
    ed.add_argument("--listen", default="0.0.0.0:8883", help="where the stick connects (default %(default)s)")
    ed.add_argument("--core", default="127.0.0.1:1883",
                    help="wattwatch's plain [server] listener, behind_edge = true (default %(default)s)")
    ed.add_argument("--cert")
    ed.add_argument("--key")
    ed.add_argument("--plain", action="store_true", help="no TLS (testing only; the real stick uses TLS)")
    ed.add_argument("--allow-from", action="append", metavar="IP_OR_CIDR",
                    help="only these addresses may connect (repeatable; default anyone)")
    ed.add_argument("--log-level")
    ed.set_defaults(func=cmd_edge)

    c = sub.add_parser("cert", help="make a self-signed certificate for the stick listener")
    c.add_argument("dir")
    c.add_argument("--cn", default="wattwatch")
    c.add_argument("--force", action="store_true")
    c.set_defaults(func=cmd_cert)

    cf = sub.add_parser("config", help="print an example config; check or show one")
    cf.add_argument("action", nargs="?", choices=["example", "check", "show"])
    cf.add_argument("-c", "--config")
    cf.set_defaults(func=cmd_config)

    de = sub.add_parser("demo", help="the dashboard with a simulated inverter (made-up data)")
    de.add_argument("--port", type=int, default=8090)
    de.add_argument("--listen", default="127.0.0.1")
    de.add_argument("--days", type=float, default=14)
    de.add_argument("--data", help="directory for the demo database (default: a new temporary one)")
    de.add_argument("--log-level")
    de.set_defaults(func=cmd_demo)

    la = sub.add_parser("last", help="the latest stored reading")
    la.add_argument("-c", "--config")
    la.add_argument("--device")
    la.set_defaults(func=cmd_last)

    ev = sub.add_parser("events", help="stored events")
    ev.add_argument("-c", "--config")
    ev.add_argument("--device")
    ev.add_argument("--since", help="7d, 12h, an ISO date/time or epoch seconds (default: everything)")
    ev.add_argument("--severity", default="info", choices=["info", "warning", "critical"])
    ev.add_argument("--limit", type=int, default=100)
    ev.set_defaults(func=cmd_events)

    im = sub.add_parser("import", help="readings from a wattwatch CSV, JSON or JSON Lines export")
    im.add_argument("file")
    im.add_argument("-c", "--config")
    im.add_argument("--device", help="store them under this inverter (default: the file's device_id)")
    im.set_defaults(func=cmd_import)

    ic = sub.add_parser("import-cloud", help="history from the vendor cloud (WattSeek / MAXHUB Solar web app)")
    ic.add_argument("-c", "--config")
    ic.add_argument("--host", default="https://solar-eur.maxhub.com",
                    help="the web app you log in to (default: the EU one)")
    ic.add_argument("--user", help="account; asked for if missing")
    ic.add_argument("--token", help="session token (the x-auth-token cookie of a logged-in browser) instead of a login;"
                    " or $WATTSEEK_TOKEN. The password can also come from $WATTSEEK_PASSWORD")
    ic.add_argument("--since", help="first day, YYYY-MM-DD (default: the day the inverter was added)")
    ic.add_argument("--until", help="last day, YYYY-MM-DD (default: today)")
    ic.add_argument("--cloud-device-id", help="the cloud's inverter id, when the account has several")
    ic.add_argument("--device", help="store under this wattwatch device (default: the config's device name)")
    ic.add_argument("--tz", help="the time zone the cloud's times are in (default: this machine's)")
    ic.add_argument("--json", nargs="+", metavar="FILE", help="read saved history answers instead of the cloud")
    ic.add_argument("--dry-run", action="store_true", help="fetch and count, store nothing")
    ic.set_defaults(func=cmd_import_cloud)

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
