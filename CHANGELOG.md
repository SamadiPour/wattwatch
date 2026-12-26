# Changelog

## 0.8.0

- **Bluetooth.** wattwatch can read an inverter over the stick's own Bluetooth, with nothing redirected and the
  stick's cloud connection left as it is: `[[devices]]` with `transport = "ble"` and `address`. Every value comes that
  way, also those a stick's uploads leave out, for sticks that freeze when read over Wi-Fi. `wattwatch scan` finds the
  address, `wattwatch listen --ble ADDRESS` tries it without a config. Needs `bleak` (the new `ble` extra; the Docker
  image has it). See [docs/bluetooth.md](docs/bluetooth.md).
- Reads only, as over Wi-Fi: every Bluetooth frame passes a guard of its own, which opens the finished frame and lets
  through register reads and the one fixed frame that starts a session.
- `[[devices]] interval`: an inverter's own `poll.interval`, so a stick can stay at `0` next to a Bluetooth inverter.
- When every inverter listed is read over Bluetooth, no port is opened for sticks and no certificate is needed.
- Status (`/api/v1/devices`, MQTT) has `transport` and `link_error`. Not yet in the Home Assistant integration: use
  the daemon with MQTT discovery there.
- **Bluetooth relay** (`[relay]`, off by default): an ESP32 near the inverter reads it over Bluetooth and posts the raw
  registers to wattwatch over Wi-Fi, every live value every 30 s and the settings every 5 minutes, without a single
  request to the Wi-Fi stick. It keeps every reading in flash until wattwatch has it in the database, so nothing is
  missing after a restart, an update or a network outage; late readings are stored at the time they were taken. The
  stick and a relay can feed the same inverter, and a relay alone is enough. See [relay.md](docs/relay.md).
- Values only a relay reads: the energy the inverter stage delivered on battery or PV (today, month, total), its voltage,
  frequency, current and DC component, and what the charger aims for after the BMS's wishes.
- The dashboard shows the relay's state (links, signals, readings waiting or lost) on the Inverter page; new `link`
  events, a `relay` alert (`relay_offline_minutes`), `relay` in the status and `wattwatch_relay_*` metrics.
- Status has `connected`: the stick or a relay is. `/healthz`, MQTT availability and the dashboard's Online go by it.
- A reading's time is the time it was taken, no longer the time it was processed.
- **History charts move through time.** Drag a chart sideways (or scroll sideways on a trackpad, or swipe on a phone) and
  all of them go back and forward together; the arrow buttons step by the chosen range, *Now* returns to the latest
  readings. So 1 h, in 10 s steps, can look at any hour, not only the last one. The window's dates stand above the
  charts, another range zooms around the middle of an earlier window, and *Custom* starts from the window on screen. On
  a phone a tap reads a value; hold a finger on a chart to read along it.
- **The Temperatures chart shows the fan speed** as a dotted line with its own scale (0 to 100 %) on the right, for
  inverters that report it; the table has it too. The hourly summaries keep its average, minimum and maximum, so it is there on the long
  ranges as well: the first start adds the columns and fills them from the readings still stored.
- **Charts no longer zoom in on sensor flicker.** A battery voltage going back and forth between 53.8 and 53.9 V filled
  the whole chart; the axis now covers at least 2 V (20 V for the grid, 10 °C, 100 W).
- Charts that hold both the stick's 5-minute uploads and a relay's readings every 30 seconds no longer break the first
  into loose dots, nor a grid outage among them into stripes.
- The dashboard shows and takes every time on the 24-hour clock, whatever the browser's language.
- The edge is unchanged.

## 0.7.2

- **The battery's time to empty or full is right again with the BMS protocol on Pylon.** The inverter then has no
  capacity from the BMS and answers 0xFFF6 for the remaining and the full one, which was taken as 655.26 Ah: a 102 Ah
  battery at 70 % and 14.5 A read `empty in 31 h 38 min` instead of about 5 h. Those answers now count as no value
  (the two sensors and exports leave them out), and the estimate uses the last capacity the inverter did report,
  however old; until now it looked back 30 days. `/api/v1/devices/{id}/config` returns it as `bms_full_capacity`.
  Readings already stored keep the wrong number, and the estimate skips it.
- The edge is unchanged.

## 0.7.1

- **History charts: a grid outage is one shaded band again**, from the first reading without grid to the first with it,
  the same span as the *Grid back after …* event. With readings further apart than the chart's steps (the stick's
  5-minute uploads on the 1 h and 6 h ranges, polling off) it showed as a row of thin stripes.
- The edge is unchanged.

## 0.7.0

- **Removed the wide read list** (`cloud.collection`, 0.6.0-0.6.3), and its API (`/api/v1/devices/{id}/collection`),
  alert kind and status fields. A config that still sets `collection` no longer loads: delete the line. wattwatch
  again passes the cloud's read list to the stick unchanged and forwards uploads as they come, as up to 0.5.2.
  Why: the stick reads its list every 6 s, and 0.6.3's 26-read list (about 236 registers, the settings block
  included) made the inverter answer Modbus exception 04 within 40 s and then reset, cutting its output, twice in
  ten minutes; the guard did not catch it, as it armed only once an upload showed the new list
  ([stick.md](docs/stick.md#never-change-the-sticks-read-list)). Values in `state.json` from 0.6.x
  (`cloud_collection`, `collection`, `collection_tripped`) are ignored.
- The protocol notes keep what was learned about the read list ([protocol.md](docs/protocol.md#messages)).
- The edge is unchanged.

## 0.6.3

- The wide read list is now wattwatch's whole read plan, every block its polls read (and the inverter answered on
  hardware): live values, energy, the BMS block, PV totals, the output block, the settings block, serial and
  versions, plus the cloud's reads it does not cover; 26 reads on a MARSRIVA stick, about 2.4 KB an upload. It is
  no longer capped at the cloud's number of reads (at most 32, none over 16 registers). With polling off the
  dashboard then has everything the polls gave, from the stick's own uploads. Supersedes 0.6.2's list (0.6.2's
  merged 0x008F+15 read is gone: every read is one the polls made). The edge is unchanged.

## 0.6.2

- The wide read list also covers the output block (0x0218+15: output voltage, frequency, current, power and
  load), still in as many reads as the cloud's list: the BMS words and PV reads (0x008F+4, 0x0096+8) are one read,
  0x008F+15, part of the 0x0042+92 span wattwatch read before 0.5.0. A stick on the 0.6.0 list gets the new one
  once, unasked, after its next upload. The edge is unchanged.

## 0.6.1

- The cloud's read list is taken from the stored raw messages when `state.json` does not have it yet (it is
  kept there since 0.6.0), so a stick that connected before the upgrade gets the wide list without waiting for
  its next connect: the stick asks for its list only when it connects. The edge is unchanged.

## 0.6.0

- The stick's own read list (`cloud.collection`, default `cloud`, unchanged behaviour). With `wide`, in
  `mirror` mode, wattwatch hands the stick a wider list than the cloud's when the stick asks for it at connect:
  as many reads, none over 16 registers, covering the cloud's reads and also the inverter state, charge stage,
  temperatures, fan, DC bus and BMS block that the cloud's list leaves out. The stick reads those itself, so
  `poll.interval = 0` (for sticks that freeze under polling) no longer leaves them stale. Uploads go to the
  cloud as the answers to its own list, rebuilt from the same register values. A stick already connected gets
  the list once, unasked. A guard goes back to the cloud's list, with an alert (`collection`), when the inverter
  rejects wide reads in two uploads in a row or the stick drops within 2 hours of taking the list; setting the
  mode again re-arms it. `GET`/`PUT /api/v1/devices/{id}/collection`; status carries `collection` and a
  `narrowed` counter.
- The read-only guard lets through such read lists only: 0x03 reads of slave 1, at most 16 registers, inside
  the register map or one of the cloud's own frames.
- The edge is unchanged.

## 0.5.2

- One request at a time, as the vendor's broker sends them: a request to the stick (wattwatch's own reads and
  the cloud's) now waits until the stick has acknowledged the one before, then 2 s more (`REQUEST_GAP`), before
  it goes out. The stick answers, waits for the broker's acknowledgement of the answer, and acknowledges the
  request only then; a poll of several messages sent its next request as soon as the answer arrived, inside
  that wait, which the vendor never does and which upsets the stick's bookkeeping. A poll of 3 messages now
  takes about 7 s longer; no read is dropped. The stick server resolves each QoS 1 message's PUBACK for this.
  The edge is unchanged.

## 0.5.1

- Fix: with reads capped at 16 registers (0.5.0) the BMS communication status, fault and alarm words of the main
  block (0x008F, 0x0091, 0x0092) were no longer read every poll: they sat in a gap of the 0x0042 span that no
  member block covered. The block 0x008F+4 is read again (8 reads a poll). A test now checks that member blocks
  cover everything their span decodes. The edge is unchanged.

## 0.5.0

- wattwatch now talks to the stick the way the vendor cloud does (found by comparing the stored raw messages):
  - no Modbus read longer than 16 registers: the cloud and the stick's own uploads never read more in one
    frame, while wattwatch's merged spans were up to 92 (0x0042+92, 0x4100+68, 0x0000+28, 0x0190+19,
    0x0218+17). Spans over 16 are read as their member blocks, still at most 10 frames per message. With the
    long reads the stick froze after 20-57 of them, as an answer overflowing a buffer sized for 16 would;
  - every message to the stick is published with QoS 1, as the vendor's broker does (wattwatch used QoS 0, for
    the cloud's messages it passes on too). The stick's acknowledgements need no handling.
- The MQTT client and the stick server write acknowledgements from inside their read loops without waiting for
  the send buffer to drain, so a read loop never stops reading because of its own reply (with QoS 1 both peers
  acknowledge each other, and on Python 3.11's TLS two loops waiting on each other could stall).
- The stick's own publishes are acknowledged after ~100 ms (`STICK_ACK_DELAY`), as the vendor's broker answers
  from the EU, by the edge and by the stick server. The stick handles a request start to finish inside its MQTT
  loop and acknowledges the request only after its answer is acknowledged; the 1-3 ms LAN acknowledgement went
  with that loop getting stuck in the handler.
- **The edge changed** (the acknowledgement delay): move its pin; restarting it drops the stick once.

## 0.4.9

- wattwatch's own reads all go to one fixed request topic per stick (`rpc/request/<id>`, the id derived from the
  stick id), instead of a fresh topic per read as the cloud's requests use. With a fresh topic per read the stick
  froze after about 50 reads, whatever the poll interval; with no reads it ran for 15 h+. Each read keeps its own
  `executeId`. The cloud's requests are unchanged. The edge is unchanged.

## 0.4.8

- Dashboard: the CV and float setpoints moved from the power flow to the Battery card, on its voltage line
  (`53.8 V · 12.9 A · CV 58.4 V · float 54.0 V`); the power flow's battery keeps the time to full or empty as its
  third line. The edge is unchanged.

## 0.4.7

- Fix: the power flow's `CV · float` line was missing when the current reading carried no settings (they are in a
  reading only when they were read in it, and with `poll.interval = 0` they never are). It now falls back to the
  last stored settings.
- Dashboard: the power flow's battery shows how long until full or empty at the present rate
  (`full in 2 h 16 min at this rate`), worked out as packwatch does from its BMS but from the inverter's own
  values: remaining Ah = SOC × the BMS's full capacity the inverter reports (0x0199, last known value), divided
  by the battery current; nothing below 0.05 A or without a reported capacity. The edge is unchanged.

## 0.4.6

- Dashboard: the power flow's battery shows the current while it charges or discharges
  (`53.4 V · 20.1 A · charging 1.05 kW`) and, on a line of its own, the charge setpoints
  (`CV 58.4 V · float 54.0 V`). The edge is unchanged.

## 0.4.5

- Fix: the cloud relay did not notice a connection that had silently stopped carrying packets, and kept it
  until the kernel's TCP retries ran out, 15-30 minutes in which the vendor app showed the inverter offline.
  The relay now pings the cloud every 30 s and reconnects when nothing has come back for 75 s. The log and
  the relay's `error` say why a cloud connection ended (closed by the server, reset, no answer). The edge is
  unchanged.

## 0.4.4

- Fix: a reading of the inverter switching off was kept when its battery side still read a draining voltage
  (42.3 V as the battery was switched off with it): grid and output at 0 V, SOC 0, SOH 0. Such readings are
  dropped now too (`powered_down`: no grid, no output and the BMS's SOC and SOH both 0; SOH is never 0 on a
  working battery). The edge is unchanged.

## 0.4.3

- The DC bus voltage and the BMS block are read every 5 minutes again (the medium tier), not every poll, so the
  stick gets the same three reads every 30 s it got up to 0.3.3. With them in every poll (0.4.0-0.4.2) the stick
  froze and rebooted itself about 25 minutes after each power-on, twice in a row, and stayed off the network
  until the inverter was switched off and on; with the lighter poll it had run for hours. The edge is unchanged.

## 0.4.2

- **The edge changed** (move its pin; restarting it drops the stick once): when the stick's connection ends,
  the edge logs why and which side ended it: the stick sent DISCONNECT, closed the connection, reset it, went
  quiet past its keepalive, a TLS or MQTT error, wattwatch dropping it on purpose, or a newer connection from
  the stick. With it, how long the stick was connected and when its last packet came. A stick firmware hang
  starts with its connection ending; this tells whether the stick ended it.

## 0.4.1

- Fix: the vendor cloud listed the inverter offline (the datalogger online) after the cloud relay reconnected,
  and after every wattwatch restart behind the edge. The cloud counts the inverter online only after a
  registration in the current session, and the stick registers only when it connects itself. When a cloud
  session starts and the stick does not register in it within 20 s, wattwatch now repeats the stick's last
  registration (kept in `state.json`: the inverter's serial and model codes, nothing secret) and keeps the
  cloud's answer to itself. `registrations_repeated` in the status counts them. The edge is unchanged.

## 0.4.0

- `wattwatch edge`: keeps the stick's connection open while wattwatch restarts. Some stick firmware gets stuck
  when its connection drops (it then only opens and closes HTTPS connections to the vendor until the inverter
  is switched off and on), and every update dropped it. The edge sits in front of wattwatch, runs the stick's
  MQTT session itself, passes every message on unchanged and holds the stick's uploads while wattwatch is away;
  wattwatch gets the stick's CONNECT and SUBSCRIBEs again when it is back. It never sends anything of its own.
  New `[server] behind_edge`: wattwatch then tells the edge when it drops the stick on purpose.
  See docs/stick.md, section 4.
- Fix: a reading of the inverter switching off (grid, battery and PV all at 0 V, SOC 0, "BMS lost") became
  the current state and a history row, and pulled the day's lowest SOC and the charts to 0. Such readings are
  dropped now, live, replayed and imported from the cloud (`readings_dropped` in the status).

- Fix: the stick answers only the first 10 frames of one passthrough and drops the rest silently. The first poll
  after a start reads every tier at once (12-13 frames), so the end of it was lost: spans with smaller blocks to
  fall back to were read again, one-block spans (0x414B) never. Reads now go out at most 10 frames per message.
- Fix: the inverter's clock (0x4134-0x4139) and the stick's Wi-Fi state (0x4143) were stored as settings, so every
  settings read wrote a new settings-history row and a "settings changed" event. The clock is now the reading's
  `inverter_clock` ("YYYY-MM-DD HH:MM:SS"), the Wi-Fi state `wifi_status`.
- Fix: a settings register read for the first time no longer makes an empty "settings changed" event or a
  "– → value" line in the settings history.
- New values, read every poll: the DC bus voltage (`bus_voltage`, the value behind fault 3 "Bus undervoltage")
  and the BMS block: charge voltage request, link state, remaining and full capacity, the BMS's own alarm and
  fault words, and its current limits every 30 s instead of every 5 minutes. Also the BMS communication status,
  fault and alarm words of the main block (0x008F, 0x0091, 0x0092) and the fan status (0x0321).
- Every setting the vendor app shows now has a name (33 more: output voltage and frequency, maximum charging and
  discharging current, battery type, low and shutdown voltage, equalization, dual output, BMS protocol and ID,
  the SOC levels, the on/off switches, feed-in); the dashboard lists them all, in register order.

## 0.3.3

- Fix: `import-cloud` imported nothing when the cloud answered in English (it does for an English session; the
  series names follow the session's language). Both the English and the Chinese names are mapped now, and a
  day whose series are all unknown is an error that names them, instead of a silent "nothing to import".

## 0.3.2

- Fix: `import-cloud` was refused right after a successful login ("the cloud refused the session"). The
  vendor's load balancer pins a client to one backend with a cookie (`acw_tc`), and a session only exists on the
  backend that made it; the import now keeps cookies like a browser and sends its token as the `x-auth-token`
  cookie, as the web app does.
- A live demo of the dashboard on GitHub Pages (https://ahbanavi.github.io/wattwatch/), built by
  `scripts/build_pages.py` from the simulated inverter: no server, everything computed in the browser
  (from packwatch). The simulator's power cuts now fall in the local morning, its history carries a settings
  change, and its stored settings match what wattwatch reads from it.

## 0.3.1

- `wattwatch import-cloud`: imports the vendor cloud's history (the WattSeek / MAXHUB Solar web app's
  *History data*, one reading about every 5 minutes since the inverter was added) into the database, so charts
  and daily energy start from day one instead of the day wattwatch was set up. It logs in like the web app
  (password asked for, never stored) or takes a session token, skips every time wattwatch already has a
  reading for, and rolls the hours up again. Only reads.
- Dashboard nits from packwatch: table headings take their column's alignment, so numbers sit under their
  headings; a fault that is also an alarm (overtemperature) shows once in the status banner; the label/value
  tiles go two a row on tablets; the event list has a divider under its filters and its titles wrap as whole
  words on phones.

## 0.3.0

- Fix: after a disconnect the stick replays the uploads it buffered, each with its original time. wattwatch
  took them as current, so live values flipped between old and new and history got old values at the wrong
  time. Now the stick's clock is learned from its live answers; replayed uploads are stored at the time they
  were taken (filling the gap) and never become the current reading. The cloud still gets them.
- New values, checked against the vendor app on hardware: firmware and protocol version, serial number, the
  BMS's charge and discharge current limits, its real-time SOC, highest cell temperature and SOH, and the
  app's PV statistics block.
- The settings history and the settings-changed event cover every register of the settings block, named or
  not, so no change made from the vendor app goes unnoticed.
- Raw messages between the stick, wattwatch and the cloud are stored for 3 days, and
  `GET /api/v1/devices/<id>/raw` shows every register word seen and those messages.
- From packwatch: alert rules (`[[alerts.rules]]`, a small safe expression language, built-in rules for low
  battery, overload and heat), an InfluxDB output, outputs switched on and off at runtime, "Read now" on the
  Inverter page, `wattwatch demo` with a simulated inverter, `wattwatch last`, `events`, `import`,
  `config check|show`, Parquet export, Home Assistant diagnostics, CONTRIBUTING, issue templates, dependabot
  and a systemd unit. The dashboard is on by default (on 127.0.0.1).
- The stick-offline alert also fires when a known inverter's stick has not connected since wattwatch started.

## 0.2.0

History and a dashboard, ported from packwatch's.

- Storage: every reading in SQLite (`[storage]`, `data_dir/wattwatch.db`, WAL), one column per register (a
  register added later gets its column on the next start), the inverter's settings stored only when they
  change, hourly summaries that outlive reading retention. Hours follow the local clock, so days split at
  local midnight also in half-hour time zones.
- Energy per hour and day from the inverter's own lifetime counters (grid import, feed-in, output, PV), so the
  totals match the vendor app; battery charge and discharge integrated from battery power; time without grid.
- Events in plain words with the inverter's state at that moment: grid lost and back (with the outage length),
  inverter state, charge stage, faults and alarms, settings changes, stick and cloud relay up and down.
  Fault and alarm alerts now come from these events (same wording).
- Web dashboard (`[web]`): live power flow, tiles, charts from 1 hour to a year with grid outages shaded, a
  table view, daily and monthly energy, events, the inverter's settings and their history, the cloud relay
  switch, exports, light and dark themes. Plain JavaScript, no external requests.
- REST API: overview, history, samples, daily energy, events, settings history, registers, exports (CSV, JSON,
  JSON Lines, InfluxDB line protocol) and a Server-Sent Events stream. `/api/v1/devices` keeps its shape.
  `web.auth` (`changes`, `all`, `none`) and `web.cors`; with no token only a loopback listener accepts changes.
- Command line: `wattwatch export` and `wattwatch db info|backup|prune|vacuum|rollup`.
- `scripts/dev_dashboard.py` runs the dashboard against a simulated inverter with made-up history.
- The Home Assistant integration keeps storage off (Home Assistant's recorder has the history).

## 0.1.0

First release.

- Built-in TLS MQTT server for the WattSeek Wi-Fi stick; the stick's login is learned from its connection and
  kept in memory only.
- Cloud relay modes `off`, `readonly` and `mirror`, switchable at runtime; wattwatch's own reads never reach the
  cloud; periodic uploads are held while the cloud is unreachable; startup requests are answered locally when
  the cloud does not answer.
- Reads every 30 s (energy counters every 5 min, settings every 15 min, all read-only); decoding of grid, load,
  output, battery, BMS, PV, energy counters, temperatures, state, charge stage, faults, alarms and settings.
- Read-only guard on every message wattwatch sends; no write code anywhere.
- MQTT with Home Assistant device discovery, Prometheus `/metrics`, REST API, alerts (Telegram, ntfy, webhook).
- Home Assistant custom integration (HACS) that runs wattwatch inside Home Assistant.
- Docker image (amd64, arm64).
- Checked on hardware against the vendor cloud's own values; BMS temperature is in 0.1 °C.
