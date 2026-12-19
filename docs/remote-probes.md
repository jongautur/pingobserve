# Remote probes

A probe is the same image as the server, run with the command `probe`. Every install has a built-in
probe next to the server. Add more in other networks (another PoP, a customer site, a cloud region) to
see a problem from several sides, the way PingPlotter or a looking glass would.

## Adding a probe

1. In **Settings → Probes**, add a probe with a short name (`akureyri`, `aws-eu-west-1`).
2. Copy the settings shown. They are shown only once, but you can make a new token later.
3. On the probe host (Docker needed, nothing else):

   ```bash
   cat > probe.env <<'ENV'
   PROBE_SERVER_URL=https://pingobserve.example.com
   PROBE_TOKEN=po_…
   PROBE_BUFFER_FILE=/data/buffer.jsonl
   ENV
   docker run -d --name pingobserve-probe --restart unless-stopped \
     --cap-add NET_RAW --env-file probe.env -v pingobserve-probe:/data \
     ghcr.io/jongautur/pingobserve:latest python -m app probe
   ```

4. Within a few seconds the probe shows as **online**. On each monitor, pick under **Measured from**
   where it should be measured from.

The probe calls the server over HTTPS and needs nothing open inbound, so it works from behind NAT
and firewalls. It needs no database.

## How it behaves

- It fetches its monitors every 2 seconds. The server answers `304 Not Modified` unless something
  changed, so this costs almost nothing.
- It schedules rounds itself, so it keeps measuring when the server is unreachable. Results are
  buffered in memory (`PROBE_BUFFER`, default 250,000 rounds) and also on disk with
  `PROBE_BUFFER_FILE`, so a restart of the probe loses nothing either. When the server is back the
  backlog is sent in batches. Rounds that arrive late are stored but don't trigger alerts.
- If an enabled probe stops reporting for 2 minutes, admins (and channels that get all monitors) are
  told once, and again when it is back.

## Alerting from several locations

Each location keeps its own count of bad rounds in a row. The monitor alerts when
**Alert when this many locations see a problem** of them are bad at the same time. With three
locations, setting it to 2 avoids alerts when only one probe's own uplink has trouble. The alert says
which locations see the problem. A location that stops reporting stops counting after 5 intervals,
so a dead probe can't hold an alert open.

The graph shows one location at a time; switch with the buttons above the graph. The **Locations**
table on the monitor shows each location's current state.

## Pull mode

When the probe can reach nothing outside its network but the server can reach the probe, turn it
around: give the probe a **pull URL** in Settings → Probes. The server's core process then calls
the probe every couple of seconds, brings it config when that changed and takes its results.

```bash
PROBE_LISTEN=0.0.0.0:8100
PROBE_PULL_SECRET=…          # shown when the pull URL was set
PROBE_BUFFER_FILE=/data/buffer.jsonl
```

Publish the port (`-p 8100:8100`) and put TLS in front of it (a reverse proxy), or keep it on a
private network or VPN. Every call is checked against the secret. The probe drops rounds only after
the server confirms it stored them.

## Monitor types and what a probe needs

| Type | Needs |
|---|---|
| ICMP ping, MTR | `CAP_NET_RAW` (`--cap-add NET_RAW`); fping and mtr are in the image |
| TCP, HTTP(S), TLS | outbound connections to the target |
| DNS | UDP/TCP 53 to the DNS server (or the probe's own resolver) |
| Push (heartbeat) | nothing: push monitors are not run by probes |
