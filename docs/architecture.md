# Architecture

Small independent layers, each knowing only the one below it, so the same code runs in the daemon, the CLI,
the tests and Home Assistant. The layout follows [packwatch](https://github.com/SamadiPour/packwatch).

```
 outputs     sinks/mqtt (HA discovery) · sinks/prometheus · web/server (REST) · core/alerts
                                  ▲ bus: reading, status, event
 runtime     core/app (config → server, runners, sinks) · core/device (DeviceRunner: read plan, decode)
                                  ▲ words {address: value}, source
 transports  server (StickServer/StickSession: TLS MQTT server for sticks)
             link (StickLink: forwarding rules, execute ids, housekeeping, guard)
             cloud (CloudRelay: the stick's own login to the vendor broker)
             mqtt (MQTT 3.1.1 both sides, from packwatch) · dns
                                  ▲ JSON messages, Modbus frames
 protocol    modbus (CRC, build_read, parse) · registers (map, read plan, decode)
 (sans-I/O)  stick (topics, methods, message builders) · safety (read-only guard)
```

| Decision | Why |
|---|---|
| Read-only by construction | A monitor must never change an inverter. One frame builder (`build_read`); `safety.check_local_message` on every message wattwatch sends; a test fails if a write builder appears |
| Built-in server, not a general broker | A broker would let any client send commands to the inverter through the stick. The built-in server only talks to sticks |
| Credentials from the stick's own CONNECT | No capture step, nothing stored: the relay logs in as the stick for as long as the stick is connected |
| Execute ids decide what reaches the cloud | The cloud sees exactly its usual traffic; wattwatch's reads stay local |
| One lock for passthrough | The stick runs frames one at a time; wattwatch's and the cloud's requests take turns |
| Local answers to startup requests | The stick sends nothing until registration, time sync and the firmware check are answered; local monitoring must not depend on the cloud |
| Standard library only | Runs anywhere Python 3.11+ runs; the Home Assistant integration carries a copy of the library |

## A reading

1. `DeviceRunner.run` decides which tiers are due (fast every `poll.interval`, medium, slow).
2. `StickLink.read_spans` builds 0x03 frames, wraps them in a `thing.service.down` with a fresh execute id,
   passes the guard and publishes through the session.
3. The stick answers with `thing.event.up.post` carrying that execute id; `on_uplink` resolves the request and
   does not forward it.
4. The runner merges the words, decodes them with `registers.decode` and publishes a reading on the bus.
5. The MQTT sink, the web API and the alerts pick it up.
