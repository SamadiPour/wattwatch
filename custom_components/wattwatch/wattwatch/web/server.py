"""HTTP server: REST API, live stream (Server-Sent Events), exports, Prometheus metrics and the dashboard.
Standard library only (asyncio); HTTP/1.1, one request per connection.

Nothing here can change the inverter: the only change the API offers is wattwatch's own cloud relay mode, and
the only data it takes in are a Bluetooth relay's readings (transports/relay.py).
Adapted from packwatch's web server (SamadiPour/packwatch, MIT).
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import hashlib
import hmac
import json
import logging
import mimetypes
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlsplit

if TYPE_CHECKING:
    from ..core.app import App

log = logging.getLogger(__name__)

STATIC = Path(__file__).parent / "static"
MAX_BODY = 64 * 1024
REASONS = {200: "OK", 204: "No Content", 304: "Not Modified", 400: "Bad Request", 401: "Unauthorized",
           403: "Forbidden", 404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large",
           500: "Internal Server Error", 503: "Service Unavailable"}


class HttpError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Request:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: bytes = b""
    params: dict[str, str] = field(default_factory=dict)

    def json(self) -> Any:
        try:
            data = json.loads(self.body or b"{}")
        except ValueError as e:
            raise HttpError(400, f"invalid JSON: {e}") from e
        if not isinstance(data, dict):
            raise HttpError(400, "expected a JSON object")
        return data

    def arg(self, name: str, default: Any = None, cast: Callable[[str], Any] = str) -> Any:
        if name not in self.query:
            return default
        try:
            return cast(self.query[name])
        except ValueError as e:
            raise HttpError(400, f"bad value for {name}") from e

    @property
    def token(self) -> str:
        auth = self.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return self.query.get("token", "")


@dataclass
class Response:
    status: int = 200
    body: bytes | Iterator[str] | AsyncIterator[bytes] = b""
    content_type: str = "application/json"
    headers: dict[str, str] = field(default_factory=dict)


def json_response(data: Any, status: int = 200) -> Response:
    return Response(status, json.dumps(data, separators=(",", ":"), default=str).encode())


Handler = Callable[[Request], Awaitable[Response]]


class Router:
    def __init__(self) -> None:
        self.routes: list[tuple[str, re.Pattern[str], Handler, str]] = []

    def add(self, method: str, pattern: str, handler: Handler, access: str = "read") -> None:
        """access: read | change (both by web.auth and web.token) | relay (the relay's token, always)."""
        rx = re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern) + "$")
        self.routes.append((method, rx, handler, access))

    def match(self, method: str, path: str) -> tuple[Handler, dict[str, str], str]:
        allowed = False
        for m, rx, h, access in self.routes:
            if (mt := rx.match(path)) is not None:
                if m == method or (m == "GET" and method == "HEAD"):
                    return h, {k: unquote(v) for k, v in mt.groupdict().items()}, access
                allowed = True
        raise HttpError(405 if allowed else 404, "method not allowed" if allowed else "not found")


class WebServer:
    def __init__(self, app: App, host: str, port: int) -> None:
        self.app, self.host, self.port = app, host, port
        self.router = Router()
        self._server: asyncio.base_events.Server | None = None
        self._streams: set[asyncio.Task] = set()
        from . import api
        api.register(self.router, app)

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, self.host, self.port)
        if self.port == 0:
            self.port = self._server.sockets[0].getsockname()[1]
        log.info("web server on http://%s:%s", self.host, self.port)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
        for t in list(self._streams):
            t.cancel()
        if self._server:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._server.wait_closed(), 2)

    def authorized(self, req: Request, change: bool) -> bool:
        cfg = self.app.cfg.web
        if cfg.auth == "none" or (cfg.auth == "changes" and not change):
            return True
        if not cfg.token:
            # No token set: reads are open; changes only when the server listens on loopback and the request did
            # not come through a reverse proxy (which would make every client look local).
            proxied = any(h in req.headers for h in ("x-forwarded-for", "forwarded", "x-real-ip"))
            return not change or (self.host in ("127.0.0.1", "::1", "localhost") and not proxied)
        return hmac.compare_digest(req.token.encode(), cfg.token.encode())

    async def _read_request(self, reader: asyncio.StreamReader) -> Request:
        line = (await asyncio.wait_for(reader.readline(), 30)).decode("latin-1").strip()
        if not line:
            raise ConnectionError("empty request")
        try:
            method, target, _ = line.split(" ", 2)
        except ValueError as e:
            raise HttpError(400, "bad request line") from e
        headers: dict[str, str] = {}
        while True:
            h = (await asyncio.wait_for(reader.readline(), 30)).decode("latin-1")
            if h in ("\r\n", "\n", ""):
                break
            k, _, v = h.partition(":")
            headers[k.strip().lower()] = v.strip()
            if len(headers) > 100:
                raise HttpError(400, "too many headers")
        try:
            length = int(headers.get("content-length", "0") or 0)
        except ValueError as e:
            raise HttpError(400, "bad content-length") from e
        if length > MAX_BODY:
            raise HttpError(413, "body too large")
        body = await asyncio.wait_for(reader.readexactly(length), 30) if length else b""
        url = urlsplit(target)
        return Request(method.upper(), url.path, {k: v[-1] for k, v in parse_qs(url.query).items()}, headers, body)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        req: Request | None = None
        try:
            req = await self._read_request(reader)
            resp = await self._dispatch(req)
        except HttpError as e:
            resp = json_response({"error": str(e)}, e.status)
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            writer.close()
            return
        except Exception:
            log.exception("request failed")
            resp = json_response({"error": "internal error"}, 500)
        try:
            await self._write(writer, req, resp)
        except (ConnectionError, OSError):
            pass
        finally:
            writer.close()

    async def _dispatch(self, req: Request) -> Response:
        if req.method == "OPTIONS":
            return Response(204, headers=self._cors())
        if req.path.startswith("/api/") or req.path in ("/metrics", "/healthz"):
            handler, params, access = self.router.match(req.method, req.path)
            if access == "relay":
                if self.app.relay is None:
                    raise HttpError(404, "no relay set up ([relay] enabled = false)")
                if not self.app.relay.authorized(req.token):
                    raise HttpError(401, "relay token required")
            elif not self.authorized(req, access == "change"):
                raise HttpError(401, "token required" if self.app.cfg.web.token else
                                "set web.token to allow changes")
            req.params = params
            return await handler(req)
        return self._static(req)

    def _static(self, req: Request) -> Response:
        if req.method not in ("GET", "HEAD"):
            raise HttpError(405, "method not allowed")
        rel = req.path.lstrip("/") or "index.html"
        path = (STATIC / rel).resolve()
        if not path.is_relative_to(STATIC.resolve()) or not path.is_file():
            path = STATIC / "index.html"  # single-page app: unknown paths load the dashboard
            if not path.is_file():
                raise HttpError(404, "dashboard files missing")
        data = path.read_bytes()
        etag = '"' + hashlib.sha1(data, usedforsecurity=False).hexdigest()[:16] + '"'
        if req.headers.get("if-none-match") == etag:
            return Response(304, b"", headers={"ETag": etag, "Cache-Control": "no-cache"})
        ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        if path.suffix == ".js":
            ctype = "text/javascript"
        if ctype.startswith("text/") or ctype == "image/svg+xml":
            ctype += "; charset=utf-8"
        headers = {"Cache-Control": "no-cache", "ETag": etag,  # revalidate each load: never a stale dashboard
                   "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer"}
        if path.name == "index.html":
            headers["Content-Security-Policy"] = ("default-src 'self'; img-src 'self' data:; style-src 'self' "
                                                  "'unsafe-inline'; connect-src 'self'")
        return Response(200, data, ctype, headers)

    def _cors(self) -> dict[str, str]:
        if not self.app.cfg.web.cors:
            return {}
        return {"Access-Control-Allow-Origin": "*", "Access-Control-Allow-Headers": "Authorization, Content-Type",
                "Access-Control-Allow-Methods": "GET, PUT, OPTIONS"}

    async def _write(self, writer: asyncio.StreamWriter, req: Request | None, resp: Response) -> None:
        headers = {"Content-Type": resp.content_type, "Connection": "close", **self._cors(), **resp.headers}
        head_only = req is not None and req.method == "HEAD"
        if isinstance(resp.body, bytes):
            body = resp.body
            if (req and "gzip" in req.headers.get("accept-encoding", "") and len(body) > 1024
                    and not resp.content_type.startswith(("image/", "application/octet-stream"))):
                # Not firmware: a reverse proxy would unpack it for the relay and drop its Content-Length on the way.
                body = gzip.compress(body, 5)
                headers["Content-Encoding"] = "gzip"
                headers["Vary"] = "Accept-Encoding"
            headers["Content-Length"] = str(len(body))
            if resp.status == 304:
                headers.pop("Content-Type", None)
            writer.write(self._head(resp.status, headers) + (b"" if head_only else body))
            await writer.drain()
            return
        headers["Transfer-Encoding"] = "chunked"
        writer.write(self._head(resp.status, headers))
        await writer.drain()
        if head_only:
            return
        task = asyncio.current_task()
        if task:
            self._streams.add(task)
        try:
            if hasattr(resp.body, "__aiter__"):
                async for chunk in resp.body:
                    await self._chunk(writer, chunk)
            else:
                batch: list[str] = []
                size = 0
                for part in resp.body:
                    batch.append(part)
                    size += len(part)
                    if size >= 64 * 1024:
                        await self._chunk(writer, "".join(batch).encode())
                        batch, size = [], 0
                        await asyncio.sleep(0)
                if batch:
                    await self._chunk(writer, "".join(batch).encode())
            writer.write(b"0\r\n\r\n")
            await writer.drain()
        finally:
            if task:
                self._streams.discard(task)
            if hasattr(resp.body, "aclose"):  # a stream whose client left: run its cleanup now, not at GC
                with contextlib.suppress(Exception):
                    await resp.body.aclose()

    @staticmethod
    async def _chunk(writer: asyncio.StreamWriter, data: bytes) -> None:
        if data:
            writer.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            await writer.drain()

    @staticmethod
    def _head(status: int, headers: dict[str, str]) -> bytes:
        lines = [f"HTTP/1.1 {status} {REASONS.get(status, 'OK')}"] + [f"{k}: {v}" for k, v in headers.items()]
        lines.append(f"Date: {time.strftime('%a, %d %b %Y %H:%M:%S GMT', time.gmtime())}")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
