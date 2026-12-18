"""wattwatch command line.

  wattwatch run [-c FILE]          run the daemon from a config file
  wattwatch listen [options]       quick check: accept the stick, print every reading, no config needed
  wattwatch cert DIR               make a self-signed certificate for the stick-facing TLS listener
  wattwatch config                 print an example config
  wattwatch decode [FILE]          decode a stick message (JSON) from a file or stdin
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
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

    args = p.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
