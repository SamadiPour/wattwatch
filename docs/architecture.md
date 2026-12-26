# Architecture

Small independent layers, each knowing only the one below it, so the same code runs in the daemon, the CLI,
the tests and Home Assistant. The layout follows [packwatch](https://github.com/SamadiPour/packwatch).

```
 outputs     web (dashboard, REST, SSE, exports) · sinks/mqtt (HA discovery) · sinks/prometheus · core/alerts
                                  ▲ bus: reading, status, event          ▲ SQLite (WAL)
 runtime     core/app (config → server, runners, storage, sinks) · core/events (what changed, in words)
             core/device (DeviceRunner: read plan, decode) · storage (readings, settings, events, hourly rollups)
                                  ▲ words {address: value}, source
 transports  ble (BleLink: reads over Bluetooth, bleak; stands in for StickLink)
             relay (RelayReceiver: readings a Bluetooth relay posts to the web server)
             server (StickServer/StickSession: TLS MQTT server for sticks)
             link (StickLink: forwarding rules, execute ids, housekeeping, guard)
             cloud (CloudRelay: the stick's own login to the vendor broker)
             mqtt (MQTT 3.1.1 both sides, from packwatch) · dns
                                  ▲ JSON messages, Modbus frames
 protocol    modbus (CRC, build_read, parse) · registers (map, read plan, decode)
 (sans-I/O)  stick (topics, methods, message builders) · ble, aes (Bluetooth frames) · safety (read-only guard)
```

| Decision | Why |
|---|---|
| Read-only by construction | A monitor must never change an inverter. One frame builder (`build_read`); `safety.check_local_message` on every message wattwatch sends; a test fails if a write builder appears |
| Built-in server, not a general broker | A broker would let any client send commands to the inverter through the stick. The built-in server only talks to sticks |
| Credentials from the stick's own CONNECT | No capture step, nothing stored: the relay logs in as the stick for as long as the stick is connected |
| Execute ids decide what reaches the cloud | The cloud sees exactly its usual traffic; wattwatch's reads stay local |
| One lock for passthrough | The stick runs frames one at a time; wattwatch's and the cloud's requests take turns |
| Local answers to startup requests | The stick sends nothing until registration, time sync and the firmware check are answered; local monitoring must not depend on the cloud |
| A Bluetooth relay posts raw registers, over HTTP | The relay's firmware knows no register map: wattwatch hands it the read plan and decodes. HTTP through the existing web server needs no new port and passes a reverse proxy |
| A relay's post is answered only once it is in the database | The relay deletes a reading from its flash on that answer, so no crash on either side loses one; a sequence number keeps a repeated post from being stored twice |
| Standard library only | Runs anywhere Python 3.11+ runs; the Home Assistant integration carries a copy of the library. Bluetooth has no standard library support, so `bleak` is an extra, imported only when a Bluetooth inverter is configured; the few lines of AES its frames need are in `protocol/aes.py` |
| A Bluetooth loss is reported after 3 min | Some sticks stop answering every few minutes, and a weak signal breaks connections all the time; both are back within a minute or so, and an event for each would bury the real ones |
| SQLite, not CSV | One crash-safe file with indexed range queries, bucketed history for any zoom, hourly summaries that outlive reading retention; CSV, JSON and line protocol are exports ([storage.md](storage.md)) |
| Energy from the inverter's counters | Daily figures match the vendor app; only the battery, which has no counter, is integrated from power |
| Settings stored on change | They change rarely; a change is an event (someone used the vendor app), not noise in every row |
| Dashboard without a build step | Plain JavaScript and CSS served by the daemon, no CDN, no external request; the layout and look follow packwatch's |

## A reading

1. `DeviceRunner.run` decides which tiers are due (fast every `poll.interval`, medium, slow).
2. `StickLink.read_spans` builds 0x03 frames, wraps them in a `thing.service.down` with a fresh execute id,
   passes the guard and publishes through the session.
3. The stick answers with `thing.event.up.post` carrying that execute id; `on_uplink` resolves the request and
   does not forward it.
4. The runner merges the words, decodes them with `registers.decode` and publishes a reading on the bus.
5. The change detector turns what changed (grid gone, state, faults, settings) into events; storage writes the
   reading (batched every 2 s) and the events; MQTT, the live stream, Prometheus and the alerts pick them up.
6. Every two minutes the last two hours are rolled up per local hour; the dashboard's long charts and the
   daily energy read those.
