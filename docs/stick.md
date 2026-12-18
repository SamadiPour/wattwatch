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
| Startup | Asks for sub-device registration, time sync and a firmware check, and repeats each request until answered |
| Uploads | 17 fixed reads every 5 minutes, unasked; buffered and replayed after a disconnect |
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

## Troubleshooting

| Symptom | Check |
|---|---|
| Nothing connects | Is the override reaching the stick (fixed lease, scoped rule, its DNS server)? Did the stick reconnect (cut its connection or restart it)? Firewall on 8883? `server.allow_from`? |
| `cloud relay: ... resolves only to this machine` | Your DNS override also applies to wattwatch: scope it to the stick or set `cloud.resolver` |
| Connected, no readings | The stick sends nothing until its startup requests are answered; check the log for `answered ... locally` or the cloud state |
| Readings, but the app shows offline | Cloud mode is `off`, or the cloud relay is down (`cloud_state` entity, `/api/v1/devices`) |
| The stick goes quiet for hours, then works after a restart | Known stick firmware behaviour (its cloud client hangs); restart the stick |
