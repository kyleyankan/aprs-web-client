# Metrics for Prometheus

The app publishes its figures at `/metrics` in the text format
[Prometheus](https://prometheus.io) scrapes, so you can graph them in Grafana and set alerts on
them. Reading the page changes nothing and transmits nothing.

```bash
curl http://localhost:8000/metrics
```

## Scraping it

Add a job to `prometheus.yml`, with the address of the machine the app runs on:

```yaml
scrape_configs:
  - job_name: aprs
    scrape_interval: 30s
    static_configs:
      - targets: ["your-server:8000"]
```

If you have set `API_KEY` (see [API](api.md#who-can-read-it)), this page needs it too. Prometheus
sends it as a bearer token:

```yaml
scrape_configs:
  - job_name: aprs
    scrape_interval: 30s
    authorization:
      credentials: your-key
    static_configs:
      - targets: ["your-server:8000"]
```

Any interval works. The counts of packets are current at every scrape. The figures that come from
the database (stations heard, messages, the heard log) are read at most once every 30 seconds.

## A ready-made Grafana dashboard

[`deploy/grafana/aprs-station.json`](../deploy/grafana/aprs-station.json) is a dashboard built on
these figures: connections, traffic by radio and by type, channel use, what each radio hears by
distance, stations and messages.

- **Import it:** in Grafana choose Dashboards, New, Import, and upload the file.
- **Or provision it:** copy the file into the folder your Grafana loads dashboards from (the `path`
  of a provider under `provisioning/dashboards`). Grafana picks it up by itself.

It uses your default Prometheus data source and finds the app by its job name, whatever you
called it; both can be changed at the top of the dashboard, where **Connection** also limits the
panels to the connections you pick.

The dashboard gives distances in miles, although the figures behind it are in metres and the
distance rings are named in km (`ring_km`). The furthest-heard tiles divide by 1609.344, and each
ring panel renames the rings under its **Transformations** tab (0–3 mi for `00-05`, and so on).
For km, set those tiles' unit to kilometres with a divisor of 1000 and delete the rename rules.

## What is in it

Every per-connection figure has the labels `conn` (the connection's id, such as `tnc1`, which
never changes) and `name` (the name you gave it in Settings).

### The station

| Metric | Type | Meaning |
|---|---|---|
| `aprs_build_info` | gauge | Always 1. Labels: `callsign`, `build` (changes when the app is updated) |
| `aprs_start_time_seconds` | gauge | When the app started |
| `aprs_database_up` | gauge | 1 if the database answered the last time it was read |
| `aprs_transmit_enabled` | gauge | 1 if the station can transmit |
| `aprs_transmit_paused` | gauge | 1 if transmit was turned off with the TX button |
| `aprs_last_beacon_timestamp_seconds` | gauge | When the position beacon was last sent |
| `aprs_web_clients` | gauge | Web pages open on the app right now |
| `aprs_unrepeated` | gauge | 1 while the app warns that nobody is repeating you |

### Connections

| Metric | Type | Meaning |
|---|---|---|
| `aprs_connection_info` | gauge | Always 1. Labels: `kind` (`kiss` for a radio, or `aprsis`), `band` (`packet` or `lora`, radios only) |
| `aprs_connection_enabled` | gauge | 1 if switched on in Settings |
| `aprs_connection_up` | gauge | 1 if the connection to the TNC or APRS-IS server is up |
| `aprs_connection_connects_total` | counter | Times the connection was made; a climbing figure means it keeps dropping |
| `aprs_connection_connected_since_timestamp_seconds` | gauge | When the present connection was made. Absent while down |
| `aprs_connection_frames_received_total`, `aprs_connection_frames_sent_total` | counter | Frames or lines read from and written to the connection |
| `aprs_connection_last_packet_timestamp_seconds` | gauge | When the connection last delivered a packet |
| `aprs_connection_stations_heard` | gauge | Different senders heard on the connection. Label `window`: `1h` or `24h` |
| `aprs_radio_quiet` | gauge | Radios only: 1 while the app warns that the radio has gone quiet |

### Packets

| Metric | Type | Meaning |
|---|---|---|
| `aprs_packets_received_total` | counter | Packets received. Label `type`: `position`, `weather`, `message`, `object`, `item`, `status`, `telemetry`, `telemetry-def`, `bulletin`, `query`, `ack`, `rej`, `other`, `unknown`. A packet heard on two connections counts on both |
| `aprs_packets_duplicate_total` | counter | Packets received that another connection had already delivered |
| `aprs_packets_invalid_total` | counter | Packets received that could not be fully decoded |
| `aprs_packets_sent_total` | counter | Packets sent, with the same `type` label |
| `aprs_airtime_seconds_total` | counter | Radios only: estimated time on the air of the packets received (`direction="rx"`) and sent (`tx`) |

Airtime is the same estimate as on the Stats page, worked out from packet sizes with
`AIRTIME_BAUD` and `AIRTIME_TXDELAY_MS`. The TNC does not report the real figure.

### Stations and messages

| Metric | Type | Meaning |
|---|---|---|
| `aprs_stations_heard` | gauge | Heard on any connection. Labels: `kind` (`station`, `object`, `item`), `window` (`1h`, `24h`) |
| `aprs_stations_known` | gauge | Everything the app remembers, by `kind` |
| `aprs_messages` | gauge | Messages kept. Labels: `direction` (`in`, `out`, or `ovh` for those overheard between others) and `status`. Only the combinations that exist are listed |
| `aprs_messages_unread` | gauge | Messages to you not yet read |

### What each radio hears

These come from the heard log (see
[Where your radio hears from](user-guide.md#where-your-radio-hears-from)), for each radio.

| Metric | Type | Meaning |
|---|---|---|
| `aprs_heard_packets_total` | counter | Packets the radio received. Label `how`: `direct` (straight from the sender) or `relayed` (from a digipeater) |
| `aprs_heard_distance_packets_total` | counter | Packets sent from each distance ring around you. Labels: `ring_km` (`00-05`, `05-10`, `10-20`, `20-40`, `40-80`, then out to the radio's believable range; two digits so that they sort by distance) and `result`: `heard`, or `missed` when only an iGate or a digipeater received it |
| `aprs_heard_stations` | gauge | Transmitters in the radio's heard log |
| `aprs_never_heard_stations` | gauge | Stations in range on the radio's band that it has never received first-hand |
| `aprs_heard_furthest_meters` | gauge | Distance to the furthest transmitter heard, digipeaters included |
| `aprs_heard_furthest_packet_meters` | gauge | Distance to the sender of the furthest packet received. Label `how`: `direct` (straight from the sender) or `relayed` (a digipeater passed it on; the distance is to the station that sent it, not to the digipeater) |
| `aprs_heard_log_timestamp_seconds` | gauge | How far through the packet log the heard log has counted. It normally trails by a few minutes |

All of them leave out stations beyond the radio's **Believable range**, and the rings need your
beacon position to be set. A relayed packet may have come further than that, by up to three
digipeaters: its sender counts out to four times the believable range, and anything beyond is
taken for a wrong position. The relayed figure is absent until such a packet has been heard.

## Things to know

- **Counters start again from zero when the app restarts.** That is normal for Prometheus:
  `rate()` and `increase()` allow for it. Graph the rate, not the raw count.
- **The heard-log counters are sums over everything the heard log keeps.** They keep their value
  across a restart. They jump if you change a radio's believable range, and drop when old months
  are removed (`HEARD_RETENTION_DAYS`).
- **Renaming a connection starts new series**, because the name is a label. Use `conn` in queries
  that should survive a rename.
- Nothing is listed per station, so the number of series stays small: about 150 with two radios
  and APRS-IS.

## Queries to start from

Packets a minute on each connection:

```promql
sum by (name) (rate(aprs_packets_received_total[5m])) * 60
```

Packets a minute by type, for one connection:

```promql
sum by (type) (rate(aprs_packets_received_total{conn="tnc1"}[5m])) * 60
```

Share of the channel in use on each radio, in percent (received and sent together):

```promql
sum by (name) (rate(aprs_airtime_seconds_total[10m])) * 100
```

Your own share of that airtime, in percent:

```promql
sum by (name) (rate(aprs_airtime_seconds_total{direction="tx"}[1h])) * 100
```

Stations heard in the last hour on each connection:

```promql
aprs_connection_stations_heard{window="1h"}
```

Share of packets each radio heard at each distance over the last day, in percent:

```promql
100 * sum by (name, ring_km) (increase(aprs_heard_distance_packets_total{result="heard"}[1d]))
    / sum by (name, ring_km) (increase(aprs_heard_distance_packets_total[1d]))
```

Minutes since each connection last delivered a packet:

```promql
(time() - aprs_connection_last_packet_timestamp_seconds) / 60
```

## Alerts to start from

```yaml
groups:
  - name: aprs
    rules:
      - alert: AprsAppDown
        expr: up{job="aprs"} == 0
        for: 5m
      - alert: AprsConnectionDown
        expr: aprs_connection_enabled == 1 and aprs_connection_up == 0
        for: 10m
      - alert: AprsRadioQuiet
        expr: aprs_radio_quiet == 1
        for: 15m
      - alert: AprsNobodyRepeatsMe
        expr: aprs_unrepeated == 1
        for: 15m
      - alert: AprsRadioSilent
        expr: time() - aprs_connection_last_packet_timestamp_seconds{conn="tnc1"} > 6 * 3600
```
