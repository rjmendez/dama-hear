#!/usr/bin/env python3
"""Per-node push tokens: issue one, set it on the node, and build what the receivers check.

    python3 tools/hear_node_token.py issue kasami                    # new token into the store
    python3 tools/hear_node_token.py set kasami --usb /dev/ttyACM0   # PROV record over USB
    python3 tools/hear_node_token.py set kasami --net <node address> # needs prov_push_token_v1
    python3 tools/hear_node_token.py credentials --site dama-hear-fleet \\
        --keep /usr/local/etc/hear_rx/credentials.json --shared-key-id ingest-api-key \\
        kasami ageev > credentials.json
    python3 tools/hear_node_token.py lambda-map kasami ageev > node_tokens.json
    fetch -qo - http://127.0.0.1:5051/healthz | python3 tools/hear_node_token.py check kasami ageev

No token is ever printed, logged or put in an argument. The store is one file per node under
~/.hear_push.d/ (directory 0700, files 0600, KEY=value like ~/.hear_push), holding
HEAR_PUSH_TOKEN, and -- once the node has been set over USB -- the HEAR_ADMIN_TOKEN and
HEAR_AP_PASS written with it. What leaves the store is sha256(token) only: the hear_rx
credentials file and the batch-ingest Lambda's token map both compare hashes.

Setting the token:
  --usb   sends the firmware's existing `PROV v=1` line (firmware/hear_node/enroll.py builds and
          sends it; hear_prov_line.h parses it). That line replaces the node's whole NVS record,
          so it carries the node name, every network in ~/.wifi, the push host from ~/.hear_push,
          this store's push token, and an admin token and fallback-AP password from this store
          (generated and stored here on first use, never shown). The node reboots onto it.
  --net   posts the token to the node's `POST /prov/push-token` route. That route is specified in
          docs/hear-node-push-tokens.md and is not in the firmware yet: this command reads
          /status first and refuses unless the node advertises `prov_push_token_v1`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import urllib.error
import urllib.request
import zlib
from typing import Dict, Iterable, List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FW = os.path.join(ROOT, "firmware", "hear_node")

STORE_DIR = os.path.expanduser("~/.hear_push.d")
NODE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,22}")
STORE_KEYS = ("HEAR_PUSH_TOKEN", "HEAR_PUSH_KEY_ID", "HEAR_ADMIN_TOKEN", "HEAR_AP_PASS")
TOKEN_BYTES = 32          # token_urlsafe(32): 43 characters, within HEAR_PROV_TOKEN_MAX (128)
NET_CAP = "prov_push_token_v1"
NET_ROUTE = "/prov/push-token"
PERMISSIONS = ["ingest:write", "clip:write"]


class TokenError(RuntimeError):
    """A refusal the operator has to act on; the message never contains a secret."""


# ------------------------------------------------------------------------------------ the store

def _check_node(node: str) -> str:
    if not NODE_RE.fullmatch(node or ""):
        raise TokenError("node id must be lowercase letters, digits and dashes: %r" % (node,))
    return node


def store_path(node: str, store: str = STORE_DIR) -> str:
    return os.path.join(store, _check_node(node))


def read_store(node: str, store: str = STORE_DIR) -> Dict[str, str]:
    path = store_path(node, store)
    out: Dict[str, str] = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                if sep and key in STORE_KEYS:
                    out[key] = value
    except FileNotFoundError:
        return {}
    return out


def write_store(node: str, values: Dict[str, str], store: str = STORE_DIR) -> str:
    """Atomically replace the node's store file, created 0600 inside a 0700 directory."""
    os.makedirs(store, mode=0o700, exist_ok=True)
    try:
        os.chmod(store, 0o700)
    except OSError:
        pass
    path = store_path(node, store)
    body = "".join("%s=%s\n" % (k, values[k]) for k in STORE_KEYS if values.get(k))
    fd, tmp = tempfile.mkstemp(prefix=".%s." % node, dir=store)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise
    return path


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.strip().encode("utf-8")).hexdigest()


def issue(node: str, *, store: str = STORE_DIR, rotate: bool = False,
          key_id: Optional[str] = None) -> Dict[str, str]:
    """Generate the node's push token. Refuses to replace one unless rotate is set."""
    values = read_store(node, store)
    if values.get("HEAR_PUSH_TOKEN") and not rotate:
        raise TokenError("%s already has a push token in %s; pass --rotate to replace it"
                         % (node, store_path(node, store)))
    values["HEAR_PUSH_TOKEN"] = secrets.token_urlsafe(TOKEN_BYTES)
    values["HEAR_PUSH_KEY_ID"] = key_id or "node:%s:%s" % (node, secrets.token_hex(4))
    write_store(node, values, store)
    return values


def _require_token(node: str, store: str) -> Dict[str, str]:
    values = read_store(node, store)
    if not values.get("HEAR_PUSH_TOKEN"):
        raise TokenError("%s has no push token in %s; run `issue %s` first"
                         % (node, store_path(node, store), node))
    return values


# --------------------------------------------------------------------- what the receivers check

def credentials_doc(site: str, nodes: Iterable[str], *, store: str = STORE_DIR,
                    keep: Optional[str] = None, shared_key_id: Optional[str] = None,
                    supersede: Iterable[str] = ()) -> dict:
    """hear_rx's credential file: the live file's rows kept, one device row per node.

    Every row of `keep` is carried over unchanged (hashes only, as they already are there),
    except the node rows this call replaces. Only the site row(s) whose key_id is
    `shared_key_id` -- the fleet push token -- are marked legacy_shared; any other site
    credential (a gateway's own) stays a full site credential. The shared token stays valid for
    every node except those in `supersede`: name a node there only once it holds its own token.
    """
    nodes = list(nodes)
    supersede = set(supersede)
    if supersede - set(nodes):
        raise TokenError("--supersede names %s, which this file gives no token"
                         % ", ".join(sorted(supersede - set(nodes))))
    rows: List[dict] = []
    if (keep is None) != (shared_key_id is None):
        raise TokenError("--keep and --shared-key-id go together")
    if keep:
        with open(keep, encoding="utf-8") as f:
            old = json.load(f)
        old_rows = old.get("credentials") if isinstance(old, dict) else old
        marked = 0
        for row in old_rows or []:
            if not isinstance(row, dict):
                raise TokenError("%s holds a credential that is not an object" % keep)
            if row.get("scope") == "device" and row.get("device_id") in nodes:
                continue                       # replaced by the row built below
            if row.get("key_id") == shared_key_id:
                if row.get("scope") != "site":
                    raise TokenError("key_id %s in %s is not a site credential"
                                     % (shared_key_id, keep))
                row = dict(row, legacy_shared=True)
                marked += 1
            rows.append(row)
        if not marked:
            raise TokenError("%s holds no credential with key_id %s" % (keep, shared_key_id))
    for node in nodes:
        values = _require_token(node, store)
        rows.append({
            "principal_id": "node:%s" % node,
            "site_id": site,
            "scope": "device",
            "device_id": node,
            "permissions": list(PERMISSIONS),
            "key_id": values.get("HEAR_PUSH_KEY_ID") or "node:%s" % node,
            "token_sha256": token_sha256(values["HEAR_PUSH_TOKEN"]),
            "supersedes_shared": node in supersede,
        })
    hashes = [r["token_sha256"] for r in rows]
    if len(set(hashes)) != len(hashes):
        raise TokenError("two credentials share one token; issue a new one with --rotate")
    return {"credentials": rows}


def lambda_map(nodes: Iterable[str], *, store: str = STORE_DIR) -> Dict[str, str]:
    """{sha256(token): device_id} for the batch-ingest Lambda (INGEST_DEVICE_TOKENS_SHA256)."""
    out: Dict[str, str] = {}
    for node in nodes:
        digest = token_sha256(_require_token(node, store)["HEAR_PUSH_TOKEN"])
        if digest in out:
            raise TokenError("two nodes share one token; issue a new one with --rotate")
        out[digest] = node
    return out


def check(health: dict, nodes: Iterable[str]) -> List[str]:
    """Why the shared token may NOT be refused yet, from hear_rx's /healthz; [] means it may."""
    creds = health.get("credentials")
    if not isinstance(creds, dict) or "enrolled_devices" not in creds:
        return ["/healthz has no credentials block (receiver older than per-node tokens?)"]
    enrolled = set(creds.get("enrolled_devices") or ())
    last = creds.get("last_use") or {}
    why = []
    for node in nodes:
        if node not in enrolled:
            why.append("%s has no token of its own in the receiver's credential file" % node)
        elif (last.get(node) or {}).get("credential") != "device":
            seen = (last.get(node) or {}).get("credential") or "nothing"
            why.append("%s last wrote with %s, not its own token" % (node, seen))
    for node in creds.get("still_on_shared") or ():
        if node not in nodes:
            why.append("%s still writes with the shared token and is not in this list" % node)
    # last_use only covers the time since the receiver started; a node silent since then is
    # not safe because it is invisible. The ledger's record of shared writers is durable.
    if "shared_devices_on_record" not in creds:
        why.append("/healthz has no shared_devices_on_record (receiver too old to tell)")
    for node in creds.get("shared_devices_on_record") or ():
        if node not in nodes and node not in (creds.get("still_on_shared") or ()):
            why.append("%s has written with the shared token (ledger) and is not in this list"
                       % node)
    return why


# ------------------------------------------------------------------------- setting it on a node

def _fw_module(name: str):
    if FW not in sys.path:
        sys.path.insert(0, FW)
    return __import__(name)


def usb_line(node: str, cls: str, pairs, *, store: str = STORE_DIR,
             push_host: Optional[str] = None) -> str:
    """The signed PROV line for this node, completing its store with an admin token and an AP
    password the first time (both stay in the store; the node's old ones are unrecoverable)."""
    values = _require_token(node, store)
    changed = False
    if not values.get("HEAR_ADMIN_TOKEN"):
        values["HEAR_ADMIN_TOKEN"] = secrets.token_urlsafe(TOKEN_BYTES)
        changed = True
    if not values.get("HEAR_AP_PASS"):
        values["HEAR_AP_PASS"] = secrets.token_urlsafe(18)[:24]
        changed = True
    if changed:
        write_store(node, values, store)
    enroll = _fw_module("enroll")
    return enroll.prov_line(node, cls, pairs, ap_pass=values["HEAR_AP_PASS"],
                            push_host=push_host, push_token=values["HEAR_PUSH_TOKEN"],
                            admin_token=values["HEAR_ADMIN_TOKEN"])


def net_body(token: str) -> bytes:
    """`ptoken=<hex> crc=<8 hex>`: the PROV line's own hex + CRC-32 framing, one field."""
    line = "ptoken=%s" % token.encode("utf-8").hex()
    return ("%s crc=%08x" % (line, zlib.crc32(line.encode()) & 0xFFFFFFFF)).encode()


def _http_json(url: str, *, data: Optional[bytes] = None, headers: Optional[dict] = None,
               timeout: float = 8.0) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=data, headers=headers or {},
                                 method="POST" if data is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8") or "{}")
        except ValueError:
            body = {}
        return e.code, body


def set_over_net(node: str, host: str, *, admin_token: str, store: str = STORE_DIR,
                 timeout: float = 8.0) -> str:
    """POST the token to a node advertising prov_push_token_v1; returns the confirmed sha256."""
    values = _require_token(node, store)
    if not admin_token:
        raise TokenError("no admin token for %s: the route needs X-Hear-Auth" % node)
    base = "http://%s" % host
    code, st = _http_json(base + "/status", timeout=timeout)
    if code != 200:
        raise TokenError("%s /status answered %d" % (host, code))
    if st.get("node") != node:
        raise TokenError("%s reports node %r, not %r; nothing sent" % (host, st.get("node"), node))
    if NET_CAP not in (st.get("caps") or ()):
        raise TokenError("%s firmware %s does not advertise %s: set it over USB (--usb), or "
                         "flash firmware with the route in docs/hear-node-push-tokens.md"
                         % (host, st.get("fw"), NET_CAP))
    want = token_sha256(values["HEAR_PUSH_TOKEN"])
    code, got = _http_json(base + NET_ROUTE, data=net_body(values["HEAR_PUSH_TOKEN"]),
                           headers={"X-Hear-Auth": admin_token, "Content-Type": "text/plain"},
                           timeout=timeout)
    if code != 200:
        raise TokenError("%s %s answered %d %s" % (host, NET_ROUTE, code, got.get("error", "")))
    have = ((got.get("push") or {}).get("sha256") or "").lower()
    if have != want:
        raise TokenError("%s stored a token whose sha256 is not this store's" % host)
    return have


def set_over_usb(node: str, port: str, *, cls: str, wifi: str, push_config: str,
                 store: str = STORE_DIR) -> str:
    """Send the PROV record, wait for the node to rejoin Wi-Fi, confirm push src=nvs."""
    enroll = _fw_module("enroll")
    wifi_store = _fw_module("wifi_store")
    gen_secrets = _fw_module("gen_secrets")
    pairs = wifi_store.read_pairs(wifi)
    host = (gen_secrets.read_push_config(push_config) or {}).get("HEAR_PUSH_HOST")
    st = enroll.ask_state(port, 60)
    if st is None:
        raise TokenError("the node on %s never answered PROV?" % port)
    if st.get("node") != node:
        raise TokenError("the node on %s is %r, not %r; nothing sent" % (port, st.get("node"), node))
    line = usb_line(node, cls, pairs, store=store, push_host=host)
    ip = enroll.exchange(port, line)
    status = enroll.fetch_status(ip)
    push = ((status.get("auth") or {}).get("push") or {})
    if status.get("node") != node or push.get("src") != "nvs":
        raise TokenError("%s came back as node %r with push src %r"
                         % (ip, status.get("node"), push.get("src")))
    return ip


# ------------------------------------------------------------------------------------------ CLI

def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--store", default=STORE_DIR)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("issue")
    p.add_argument("node")
    p.add_argument("--rotate", action="store_true")
    p = sub.add_parser("set")
    p.add_argument("node")
    how = p.add_mutually_exclusive_group(required=True)
    how.add_argument("--usb", metavar="PORT")
    how.add_argument("--net", metavar="HOST")
    p.add_argument("--class", dest="cls", default=None)
    p.add_argument("--wifi", default=os.path.expanduser("~/.wifi"))
    p.add_argument("--push-config", default=os.path.expanduser("~/.hear_push"),
                   help="HEAR_PUSH_HOST for --usb; HEAR_ADMIN_TOKEN for --net when the store "
                        "has none for this node")
    p = sub.add_parser("credentials")
    p.add_argument("nodes", nargs="+")
    p.add_argument("--site", required=True)
    p.add_argument("--keep", metavar="CREDENTIALS_JSON",
                   help="the live credential file: every row is kept")
    p.add_argument("--shared-key-id", metavar="KEY_ID",
                   help="key_id of the fleet push token in --keep; only it becomes legacy_shared")
    p.add_argument("--supersede", metavar="NODE", action="append", default=[],
                   help="refuse the shared token for this node (only once it holds its own)")
    p = sub.add_parser("lambda-map")
    p.add_argument("nodes", nargs="+")
    p = sub.add_parser("check")
    p.add_argument("nodes", nargs="+")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "issue":
            values = issue(a.node, store=a.store, rotate=a.rotate)
            print("hear_node_token: %s push token issued, key_id %s, length %d, in %s"
                  % (a.node, values["HEAR_PUSH_KEY_ID"], len(values["HEAR_PUSH_TOKEN"]),
                     store_path(a.node, a.store)), file=sys.stderr)
        elif a.cmd == "set" and a.usb:
            cls = a.cls or _fw_module("board_profiles").DEFAULT_BOARD_CLASS
            ip = set_over_usb(a.node, a.usb, cls=cls, wifi=a.wifi, push_config=a.push_config,
                              store=a.store)
            print("hear_node_token: %s holds its own push token (NVS), back on Wi-Fi at %s"
                  % (a.node, ip), file=sys.stderr)
        elif a.cmd == "set":
            admin = read_store(a.node, a.store).get("HEAR_ADMIN_TOKEN") or \
                (_fw_module("gen_secrets").read_push_config(a.push_config) or {}).get(
                    "HEAR_ADMIN_TOKEN", "")
            set_over_net(a.node, a.net, admin_token=admin, store=a.store)
            print("hear_node_token: %s confirmed its own push token" % a.node, file=sys.stderr)
        elif a.cmd == "credentials":
            doc = credentials_doc(a.site, a.nodes, store=a.store, keep=a.keep,
                                  shared_key_id=a.shared_key_id,
                                  supersede=a.supersede)
            sys.stdout.write(json.dumps(doc, sort_keys=True, indent=2) + "\n")
        elif a.cmd == "lambda-map":
            sys.stdout.write(json.dumps(lambda_map(a.nodes, store=a.store), sort_keys=True,
                                        indent=2) + "\n")
        elif a.cmd == "check":
            why = check(json.load(sys.stdin), a.nodes)
            for line in why:
                print("not yet: " + line)
            if why:
                return 1
            print("ok: every listed node writes with its own token; the shared one may be refused")
    except TokenError as e:
        print("hear_node_token: " + str(e), file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
