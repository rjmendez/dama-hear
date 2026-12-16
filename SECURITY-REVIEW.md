# Security review: node HTTP surface, ingest and MQTT

Reviewed 2026-12-16 against `main` at `7fe5d3f`. Every status below is from reading the source;
**nothing was probed on a live node or server**, and a node runs whatever was last flashed to it,
which may be older. Finding numbers 1-7 are kept from the first review because other documents cite
them.

## Summary

| # | Severity | Finding | Status |
|---|----------|---------|--------|
| 1 | CRITICAL | Unauthenticated `/update`, `/reboot`, `/format` | **Fixed**, residuals in 8, 9, 10 |
| 2 | HIGH | Unauthenticated audio, detections, SD, status | **Fixed in source** (default-deny middleware; not yet flashed) |
| 3 | HIGH | TLS verification disabled on push | **Fixed** (opt-in only) |
| 4 | HIGH | Plaintext MQTT bridge | **Fixed in the manifest**; plaintext still accepted |
| 5 | HIGH | Shared fallback-AP password | **Fixed in source**: random, NVS, USB serial only |
| 6 | HIGH | Static credentials compiled into firmware | **Fixed for releases**; NVS is plaintext |
| 7 | HIGH | Plaintext heartbeat ingest, shared token | **Partly fixed** |
| 8 | HIGH | OTA image signature is not checked on the node | **Open** |
| 9 | MEDIUM | Tokenless `/update` on a node with no admin token | **Fixed in source**: fallback AP only |
| 10 | LOW | Admin token accepted in the query string | **Fixed in source**: header only |
| 11 | HIGH | One ingest credential for the fleet | **Open** |

Line numbers are `firmware/hear_node/hear_node.ino` unless a file is named.

## Findings

### 1. Administrative endpoints: fixed

`/update`, `/reboot`, `/format`, `/pinsweep`, `/ppsv`, `/tplen`, `/gpspins`, `/gpsbaud` and
`POST /gate` require the per-node admin token (`HEAR_REQUIRE_AUTH()`, `HEAR_REQUIRE_ADMIN_AUTH` 1
at 1795-1800). With no token set they refuse every request, except `/update` (finding 9). The
transport is plain HTTP, so the token is readable by anyone who can capture LAN traffic.

### 2. Read endpoints: open

None of these asks for a token: `/`, `/status`, `/detections`, `/audio`, `/sd`, `/ls`, `/log`,
`/dsp`, `/perf`, `/pins`, `/tp`, `/pps`, `/gpsraw`, `/i2c`, `/ota`, `GET /gate`.

- `/audio` (5961) returns recorded audio from the PSRAM ring. The node has no voice gate, so this
  is the highest privacy exposure in the repo.
- `/sd` is limited by `sd_path_allowed` (5125) to the node's own CSVs, `gate.cfg` and clips; those
  clips are audio.
- `/status` includes the node's measured position (`pos.lat`, `pos.lon`, 4385).

Remediation: require the token on every route that returns audio, files, logs or position, and
keep an unauthenticated `/status` to what fleet tooling needs.

**Fixed in source (fix/node-auth-data-routes):** one WebServer middleware runs
`hear_route_class()` (`firmware/hear_node/hear_auth.h`) on every request. It is default-deny: only
`/`, `GET /status` and `GET /gate` are open; every other route, registered or not, needs
`X-Hear-Auth`. Without the token `/status` carries `"pos":null` and an empty `net.bssid`.
`tests/test_firmware_route_auth.py` compiles and runs the policy.

### 3. Push TLS: fixed

Push clients pin a root CA (`setCACert`, `firmware/hear_node/hear_push_ca.h`). `setInsecure()` is
compiled only with `HEAR_PUSH_TLS_INSECURE`, an explicit opt-in.

### 4. MQTT bridge: fixed in the manifest

`tools/hear_mqtt_bridge.py` supports TLS and mTLS and rejects a payload `device_id` that differs
from the topic's. `deploy/k8s/hear-mqtt-bridge.yaml` uses port 8883 with a client certificate.
Residual: without `--ca-certs` the bridge only logs a warning and connects in plaintext. Broker
ACLs and whether the plaintext listener is retired are outside this repository (not verified).

### 5. Fallback AP password: partly fixed

The shared literal is gone. An enrolled node uses its own password. An unenrolled one derives it
from its factory MAC (`ap_password`, 267-278), and a softAP broadcasts a BSSID next to that MAC,
so anyone in radio range can work it out (inferred from ESP32 MAC allocation, not tested). The AP
password is also written to the log ring that `/log` serves (5229, finding 2).

Remediation: always enroll a random password; do not log it.

**Fixed in source:** an unenrolled node draws a 24-hex-character password from the hardware RNG
once, keeps it in NVS (`hear_ap`/`pw`) and prints it on USB serial only; the log line names the SSID
and says where the password is.

### 6. Credentials in firmware: fixed for releases

Release images carry no Wi-Fi credentials or token; `enroll.py` writes them to NVS over USB. A
local build with a `secrets.h` still compiles them in. NVS and flash are not encrypted, so a node
in hand gives up its Wi-Fi key and tokens.

### 7. Heartbeat and batch ingest: partly fixed

The node pushes over HTTPS. `deploy/box2/hear_rx` binds loopback, keeps only token hashes and
refuses batch audio; TLS ends at its tunnel. `deploy/k8s/hear-heartbeat.yaml` still serves plain
HTTP on a host port 5051, where the legacy routes take a shared `X-Hear-Token`.

### 8. OTA signature: open

`/update` writes whatever an authorized caller sends (5313-5340); there is no secure boot or
anti-rollback configuration. `flash.py` checks release signatures only with `--verify-signature`.

### 9. Recovery OTA: open

A node with no admin token accepts `/update` from anyone who can reach it
(`hear_ota_auth_ok`, 1829-1835), so that a bad image can be replaced. `/status` reports it as
`ota_recovery_open`. Remediation: enroll every node with an admin token, or limit the path to the
fallback AP.

**Fixed in source:** `hear_ota_allowed()` accepts a tokenless image only from a client on the
node's own fallback AP (request's local IP is the softAP IP). A node with a token takes `/update`
with that token on any link; every node stays USB-flashable.

### 10. Token in the query string: open

`hear_auth_ok` also accepts `?token=` (1815), which ends up in shell history and proxy logs.
Remediation: header only. **Fixed in source:** `hear_auth_ok` reads only the header.

### 11. Shared ingest credential: open

`tools/hear_rx_credentials.py` issues a `site`-scoped credential. A site credential is not bound
to a device, so one leaked token can write records under any node's `device_id`. Remediation:
`device`-scoped credentials, one per node (the receiver already supports the scope).
