# The Wi-Fi stick

WattSeek inverters carry a Wi-Fi stick (often built in) that reports to the vendor cloud over MQTT. wattwatch
takes the cloud's place, so the stick reports to your own machine, with or without passing data on to the
cloud.

## What the stick does on its own

| Item | Behaviour |
|---|---|
| Connection | MQTT 3.1.1 over TLS to `iot-broker-eur.ifpserver.com:8883` (EU region). It does **not** check the server's certificate |
| Identity | Client id = username = the stick id (19 digits); a per-device password set by the vendor |
| Topics | Publishes `/sys/<product_key>/<stick_id>/thing/post`; subscribes to `/sys/<product_key>/<stick_id>/rpc/request/+` |
| Startup | Asks for sub-device registration, time sync, a firmware check and its read list, and repeats each request until answered |
| Uploads | The read list the cloud handed it at connect (17 reads), every 5 minutes, unasked; buffered and replayed after a disconnect |
| Without wattwatch | The vendor cloud can read the inverter, send it any Modbus command (writes included) and push firmware |

## 1. Send the stick to wattwatch

Give the stick a fixed DHCP lease first, then pick one:

**A. DNS override scoped to the stick** (simplest). The rewrite must apply to the stick only: wattwatch itself
must still resolve the real cloud (or set `cloud.resolver`).

| DNS server | Setting |
|---|---|
| AdGuard Home | Filters > Custom filtering rules: `\|\|iot-broker-eur.ifpserver.com^$dnsrewrite=192.168.1.10,client=192.168.1.50` (wattwatch's and the stick's addresses) |
| Pi-hole / dnsmasq | Per-client overrides are not built in: use a global override and set `cloud.resolver = "1.1.1.1"` in wattwatch |

**B. Router redirect**: DNAT TCP 8883 from the stick's address to wattwatch. Works even if the stick uses a
hard-coded DNS server. On OpenWrt (nftables):

```
nft add rule inet fw4 dstnat ip saddr 192.168.1.50 tcp dport 8883 dnat ip to 192.168.1.10:8883
```

Then make the stick reconnect: cut its connection on the router (`conntrack -D -s <stick-ip> -p tcp --dport 8883`),
or restart it. A stick holds its MQTT session for a long time (keepalive 420 s), so without that it may take
a while to notice.

## 2. Run wattwatch

Quick check, no config:

```bash
wattwatch listen                 # cloud off
wattwatch listen --cloud mirror  # vendor app keeps working
wattwatch listen --traffic       # also print every MQTT message
```

You should see `stick <id> connected` within a minute, then a reading every 30 s.

## 3. Cloud relay: off, read-only or mirror

| Mode | Vendor app | What the cloud can do | Use when |
|---|---|---|---|
| `off` | Shows the inverter offline | Nothing: the stick never reaches it. wattwatch answers the stick's startup requests itself | Privacy; you don't use the app |
| `readonly` | Works: live data, history, Refresh | Read the inverter only. Its writes, other commands and firmware offers are dropped and reported | You want the app, safely |
| `mirror` | Works fully, settings included | Everything, as without wattwatch | You trust the vendor with full control |

Switch at runtime with the Home Assistant select, the MQTT select (`mqtt.cloud_mode_control = true`) or the
API:

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" -d '{"mode":"off"}' http://localhost:8080/api/v1/devices/inverter/cloud
```

A runtime change is remembered across restarts (in `data_dir/state.json`) until you set the mode back to the
configured one. Switching between `off` and the other two makes the stick reconnect, so its next registration
goes through the path that now applies.

How the relay works: for each connected stick, wattwatch opens its own MQTT connection to the vendor broker
with the stick's client id and credentials (in memory only, never logged or stored) and checks the broker's
certificate, which the stick never does. It forwards the stick's messages up, holding periodic uploads while
the cloud is unreachable (up to `cloud.buffer_uploads`), and passes the cloud's messages down through the
mode's filter. wattwatch's own reads carry execute ids it generated; their answers stay local.

The stick's startup requests (registration, time sync, firmware check) go to the cloud. The stick usually
connects a moment before the relay has logged in, so wattwatch holds them until the relay is up (up to 15 s):
the cloud must see the registration, or it lists the inverter as offline even while uploads arrive. If the
cloud does not answer within 5 s, wattwatch answers itself: time sync and "no firmware" always, the
registration only with the inverter id the cloud handed out before (cached in `state.json`). It never invents
an id in `readonly` or `mirror` mode; without a cached one the stick simply asks again.

### The stick's own read list

At every connect the stick asks the cloud which Modbus reads to make (`stick.data.collection.request`); the
cloud answers with a list of RTU read frames (`stick.data.collection.response`), which the stick runs against
the inverter every few seconds and uploads every few minutes. It asks only when it connects. The cloud's list
(17 reads of at most 16 registers each, as seen in 2026-12) covers serial and versions, faults, grid, load,
battery, PV, the BMS's SOC, SOH and limits, and the energy counters; it leaves out the inverter state, the
charge stage, the temperatures, the fan, the DC bus and most of the BMS block. wattwatch's own polls read
those, but on some sticks frequent requests freeze the stick (it stops answering after about an hour of
60-second polling), so `poll.interval = 0` leaves them stale.

With `cloud.collection = "wide"` (in `mirror` mode) wattwatch hands the stick a wide list instead of the
cloud's: every read of wattwatch's own read plan (what its polls read: live values, energy, BMS, PV totals,
output, settings, serial and versions), plus the cloud's reads it does not cover, none longer than 16
registers (`protocol/collection.py`; 26 reads, about 2.4 KB an upload, on a MARSRIVA stick). The stick then
reads everything itself, with no extra requests, and `poll.interval = 0` loses nothing. Every upload goes to
the cloud as the answers to the cloud's own list, rebuilt from the same register values, so the cloud and the
app see what they asked for. If the cloud's list changes so that the wide one would be odd (a read that is
not a short plain read, or more than 32 reads), the stick gets the cloud's list unchanged.

The stick gets the wide list at its next connect. If it is connected when the mode changes (or wattwatch
starts), wattwatch sends the list once, unasked, after the stick's next upload; whether the stick takes it then
shows in its following upload (`GET /api/v1/devices/{id}/collection`, `in_use`). A guard goes back to the
cloud's list, with an alert (`collection`), when the inverter rejects some of the wide reads in two uploads in
a row, or when the stick goes away within 2 hours of starting to read the wide list. It stays on the cloud's
list until the mode is set again:

```bash
curl -X PUT -H "Authorization: Bearer $TOKEN" -d '{"mode":"wide"}' http://localhost:8080/api/v1/devices/inverter/collection
```

## 4. Updates without dropping the stick: the edge

Every time wattwatch restarts (an update, a config change), the stick's connection drops and the stick
connects again. Usually that is harmless, but the stick's firmware can get stuck on it: it then only opens and
closes HTTPS connections to the vendor every few seconds, sends nothing, and only switching the inverter off
and on (with its battery) brings it back. Changes on the network side (a DNS block, dropping its HTTPS) do not.

`wattwatch edge` avoids the drop. It is a small process in front of wattwatch that takes the stick's TLS
connection and keeps the MQTT session (answers the stick's pings, acknowledges its messages) while wattwatch
restarts. It passes everything between the stick and wattwatch unchanged and never sends anything of its own;
uploads the stick makes while wattwatch is away are held and handed over when it is back. Readings simply
pause for the seconds the restart takes. The edge itself rarely changes, so keep it on its own version and
update it only when its notes in the changelog say so: restarting the edge drops the stick like before.

```yaml
services:
  wattwatch-edge:
    image: wattwatch:local
    restart: always
    command: ["edge", "--listen", "0.0.0.0:8883", "--core", "wattwatch:1883",
              "--cert", "/data/tls/stick.crt", "--key", "/data/tls/stick.key", "--allow-from", "192.168.1.50"]
    ports: ["8883:8883"]
    volumes: ["./data/tls:/data/tls:ro"]
  wattwatch:
    image: wattwatch:local
    # no 8883 here: only the edge reaches wattwatch's stick listener, on the compose network
```

and in wattwatch.toml:

```toml
[server]
listen = "0.0.0.0:1883"
tls = false
behind_edge = true
```

The vendor cloud lists the inverter online only after a registration in the current cloud session, and the
stick registers only when it connects. So when wattwatch starts a cloud session the stick does not register in
(after a restart behind the edge, or when the relay reconnects), it repeats the stick's last registration after
20 s and keeps the cloud's answer to itself.

wattwatch closing the stick's session on purpose (switching the cloud relay between `off` and a cloud mode
makes the stick register again) still drops the stick: with `behind_edge` it tells the edge so.

## Troubleshooting

| Symptom | Check |
|---|---|
| Nothing connects | Is the override reaching the stick (fixed lease, scoped rule, its DNS server)? Did the stick reconnect (cut its connection or restart it)? Firewall on 8883? `server.allow_from`? |
| `cloud relay: ... resolves only to this machine` | Your DNS override also applies to wattwatch: scope it to the stick or set `cloud.resolver` |
| Connected, no readings | The stick sends nothing until its startup requests are answered; check the log for `answered ... locally` or the cloud state |
| Readings, but the app shows offline | Cloud mode is `off`, or the cloud relay is down (`cloud_state` entity, `/api/v1/devices`) |
| The stick goes quiet for hours, then works after a restart | Known stick firmware behaviour (its cloud client hangs); restart the stick |
| After a wattwatch restart the stick never comes back; it opens and closes HTTPS connections every few seconds | The firmware hang above, set off by the dropped connection: switch the inverter (and its battery) off and on. Run wattwatch behind the edge (section 4) so updates no longer drop the stick |
