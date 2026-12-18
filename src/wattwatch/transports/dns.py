"""From SamadiPour/packwatch (MIT, https://github.com/SamadiPour/packwatch), unchanged unless noted.

A tiny DNS A-record lookup against a chosen server.

The usual way to point a Wi-Fi stick at wattwatch is a local DNS override of the vendor's MQTT
host name. The cloud relay must then resolve the real address while the local DNS keeps lying:
it asks a server of the user's choice directly (e.g. 1.1.1.1).
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import socket


def build_query(name: str, qid: int) -> bytes:
    header = qid.to_bytes(2, "big") + b"\x01\x00" + b"\x00\x01\x00\x00\x00\x00\x00\x00"
    qname = b"".join(bytes([len(p)]) + p.encode("idna") for p in name.rstrip(".").split(".")) + b"\x00"
    return header + qname + b"\x00\x01\x00\x01"


def _skip_name(msg: bytes, k: int) -> int:
    while True:
        n = msg[k]
        if n == 0:
            return k + 1
        if n & 0xC0 == 0xC0:
            return k + 2
        k += 1 + n


def parse_answer(msg: bytes, qid: int) -> list[str]:
    if len(msg) < 12 or int.from_bytes(msg[0:2], "big") != qid or msg[3] & 0x0F:
        return []
    qd, an = int.from_bytes(msg[4:6], "big"), int.from_bytes(msg[6:8], "big")
    k = 12
    for _ in range(qd):
        k = _skip_name(msg, k) + 4
    out = []
    for _ in range(an):
        k = _skip_name(msg, k)
        rtype, rdlen = int.from_bytes(msg[k:k + 2], "big"), int.from_bytes(msg[k + 8:k + 10], "big")
        k += 10
        if rtype == 1 and rdlen == 4:
            out.append(socket.inet_ntoa(msg[k:k + 4]))
        k += rdlen
    return out


class _Proto(asyncio.DatagramProtocol):
    def __init__(self, fut: asyncio.Future[bytes]) -> None:
        self.fut = fut

    def datagram_received(self, data: bytes, addr) -> None:
        if not self.fut.done():
            self.fut.set_result(data)


async def resolve(name: str, server: str | None = None, timeout: float = 3.0) -> list[str]:
    """IPv4 addresses of name. With server: ask that DNS server directly; else the system resolver."""
    try:
        ipaddress.ip_address(name)
        return [name]
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    if not server:
        infos = await loop.getaddrinfo(name, None, family=socket.AF_INET, type=socket.SOCK_STREAM)
        return sorted({str(i[4][0]) for i in infos})
    qid = int.from_bytes(os.urandom(2), "big")
    fut: asyncio.Future[bytes] = loop.create_future()
    transport, _ = await loop.create_datagram_endpoint(lambda: _Proto(fut), remote_addr=(server, 53))
    try:
        for _ in range(2):
            transport.sendto(build_query(name, qid))
            try:
                return parse_answer(await asyncio.wait_for(asyncio.shield(fut), timeout), qid)
            except TimeoutError:
                continue
        return []
    finally:
        transport.close()
