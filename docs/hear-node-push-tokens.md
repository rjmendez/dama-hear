# Per-node push tokens (gap S1)

Until now every node pushed with one fleet token, and the receiver took `device_id` from the
body, so any node, or anyone holding that token, could write as any node. This change gives each
node its own token, bound to its `device_id`, without cutting off a deployed node at any step.

## Where the token is checked

A node has one push token (`prov.push_token`, NVS key `ptoken`) and sends it as
`Authorization: Bearer` on every push:

| route | goes to | checks |
|---|---|---|
| `POST /ingest/batch` (heartbeats, events) | API Gateway -> dama-gotchi `batch_ingest` Lambda | `INGEST_API_KEY` (shared); per-node map once the dama-gotchi change is applied |
| `POST /v1/ingest/batches` (spool) | API Gateway `HTTP_PROXY` -> tunnel -> box2 `hear_rx` | `credentials.json` |
| `/v1/ingest/clips*` | API Gateway `HTTP_PROXY` -> tunnel -> box2 `hear_rx` | `credentials.json` |

Both ends must accept a node's own token before that node gets it.

## hear_rx (this repo)

`credentials.json` rows:

- `scope: device`, `device_id: <node>`: that node's own token. Writes as that node only: a frame,
  a clip init or a legacy item naming another device is refused (`device_identity_mismatch`,
  `item_identity_mismatch`). `"supersedes_shared": true` (default false) also refuses the shared
  token for that node; set it only once the node holds its own token.
- `scope: site`, `legacy_shared: true`: the old fleet token. With `--shared-credential accept`
  (default) it writes as one device per request, and not as a device whose row supersedes it
  (`403 credential_superseded`). With
  `--shared-credential refuse` it gets `403 credential_retired` from the headers, before any body
  byte is read.

A shared-token request that names no device (frame or clip `device_id` missing, empty or not a
string) is refused `422 device_id_required`: the shared token is always bound to one device.

`/healthz` `credentials` shows `enrolled_devices`, `shared_retired_for`, `still_on_shared`,
`shared_devices_on_record` and each device's last
credential kind (in memory; restarts clear it). No token or hash is shown.

## The provisioning tool

`tools/hear_node_token.py` (see its docstring). Tokens live in `~/.hear_push.d/<node>`
(0600) and are never printed; what leaves the store is `sha256(token)`.

- `issue <node>`: new token.
- `set <node> --usb <port>`: today's firmware path. Sends the existing `PROV v=1` line, which
  replaces the whole NVS record, so it also writes the node's networks (`~/.wifi`), push host
  (`~/.hear_push`), and an admin token and fallback-AP password kept in the store. This
  re-enrolls the lost admin tokens (gap S6) at the same time. The node reboots.
- `set <node> --net <host>`: needs the firmware route below; refused until the node advertises it.
- `credentials [--supersede <node>]...`, `lambda-map`: build the receiver file and the Lambda map
  from the store. Only nodes named with `--supersede` get `supersedes_shared: true`.
- `check <node>...`: reads `/healthz` on stdin, exits 0 only when every listed node writes with
  its own token, nobody is still on the shared one since the restart, and no device outside the
  list is in the ledger as a shared-token writer (`shared_devices_on_record`, durable, so a node
  silent since the restart still counts; it ages out with the ledger retention).

## Firmware changes needed (for the firmware agent; not made here)

The firmware has no way to change only the push token: USB `PROV` rewrites the whole record and
reboots, and there is no HTTP route. Requested:

1. `POST /prov/push-token`
   - Auth: `X-Hear-Auth` header only (not `?token=`), the node's admin token, via
     `hear_auth_ok()`; 401 otherwise. Refuse 409 when the push token comes from a compiled-in
     `HEAR_PUSH_TOKEN` (it wins at every boot, so an NVS write would be a lie).
   - Body, `text/plain`: `ptoken=<hex of token> crc=<8 hex>`, CRC-32 (zlib) of everything before
     ` crc=`, the framing `hear_prov_line.h` already uses. Reuse `hear_prov_unhex` and
     `hear_prov_signed_end`; token 1..128 bytes, no NUL, no whitespace.
   - Effect: write NVS `hear_prov/ptoken` only (`Preferences.putString`, no `clear()`), update
     `prov.push_token` in RAM so the next push uses it, no reboot.
   - Reply 200 `{"push":{"src":"nvs","sha256":"<64 hex of sha256(token)>"}}`. Never echo the
     token.
2. `/status`: add `"caps":["prov_push_token_v1"]` and `auth.push.sha256_8` (first 8 hex of
   sha256 of the token in use), so fleet tooling can see which credential a node holds.
3. USB: `PROV SET ptoken=<hex> crc=<8 hex>`: the same single-field update over serial, without
   resending networks, admin token or AP password, and without a reboot. Answer
   `PROV OK ptoken sha256=<64 hex>`.
4. Tests: a host-compiled test of the body parser (as `tests/test_prov_line.py` does) with a
   positive case and the refusals (bad CRC, odd hex, NUL, over 128 bytes); the route refused
   without `X-Hear-Auth` and with `?token=`.

## Rollout

No step cuts a node off: a node's own token is accepted on both ends before the node holds it,
and the shared token is refused for a node only after the node has written with its own.

1. Merge this PR and the dama-gotchi Lambda PR. Deploy `hear_rx` (default
   `hear_rx_shared_credential=accept`). The live credential file has one site row; until it is
   rebuilt nothing changes.
2. On the operator machine: `hear_node_token.py issue <node>` for each node.
3. Build `credentials.json` with `credentials --site <site> --keep <live file> --shared-key-id
   <fleet key_id> <nodes...>`: every live row is kept, and only the fleet push token's row becomes
   `legacy_shared` (a gateway's own site credential stays as it is)
   (no `--supersede` yet); install on box2 (0600, owner root, group hearrx readable),
   `service hear_rx restart`. Build `lambda-map <nodes...>` and set it as `hear_node_token_sha256`
   (owner applies). Both ends now accept each node's own token and still the shared one.
4. Per node: `set <node> --usb <port>` (or `--net <host>` once the firmware route exists).
5. When `/healthz` shows `credentials.last_use.<node>.credential == "device"` (and the Lambda logs
   `auth=node device=<node>`): rebuild with `--supersede <node>` for each such node, reinstall and
   restart, and add the node to `hear_shared_retired_devices` (owner applies). From then on the
   shared token cannot write as that node on either end.
6. When `fetch -qo - http://127.0.0.1:5051/healthz | hear_node_token.py check <all nodes>` exits 0:
   `sysrc hear_rx_shared_credential=refuse && service hear_rx restart`. The Lambda needs no
   global switch: the shared `INGEST_API_KEY` stays valid for the Android app, and step 5 already
   refuses it for every node.

Rollback at any step: restore the previous `credentials.json` (or `sysrc
hear_rx_shared_credential=accept`) and restart; a node re-provisioned with its own token keeps
working as long as its row is in the file.
