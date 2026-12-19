"""The MQTT client notices a connection that silently stopped carrying packets."""

from __future__ import annotations

import asyncio

from fakes import FakeBroker

from wattwatch.transports import mqtt as m


async def _stalling_broker() -> tuple[asyncio.base_events.Server, int]:
    """Accepts the login, then never answers anything again: a path that black-holes packets."""
    async def handle(reader, writer):
        await m.read_packet(reader)
        writer.write(b"\x20\x02\x00\x00")
        await writer.drain()
        try:
            while await reader.read(1024):
                pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def test_a_silent_connection_is_closed():
    server, port = await _stalling_broker()
    client = m.MqttClient("127.0.0.1", port, client_id="c", ping_interval=0.1, dead_after=0.35)
    try:
        await client.connect()
        await asyncio.wait_for(client.closed, 3)
        assert not client.connected
        assert client.close_reason.startswith("no answer")
    finally:
        await client.close()
        server.close()


async def test_an_answering_broker_keeps_the_connection():
    broker = FakeBroker()
    await broker.start()
    client = m.MqttClient("127.0.0.1", broker.port, client_id="c", ping_interval=0.1, dead_after=0.35)
    try:
        await client.connect()
        await asyncio.sleep(1.0)  # ten pings, each answered
        assert client.connected and client.close_reason is None
    finally:
        await client.close()
        await broker.close()


async def test_the_server_closing_is_reported():
    broker = FakeBroker()
    await broker.start()
    client = m.MqttClient("127.0.0.1", broker.port, client_id="c")
    try:
        await client.connect()
        await broker.close()
        await asyncio.wait_for(client.closed, 3)
        assert client.close_reason in ("closed by the server", "reset")
    finally:
        await client.close()
