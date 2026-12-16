#!/usr/bin/env python3
"""Build the receiver's credential file from a bearer token read on stdin. Never prints it.

    <token source> | python3 tools/hear_rx_credentials.py --site dama-hear-fleet > credentials.json

The file holds sha256(token) only: the receiver (BatchCredentialStore) compares hashes, so the
file cannot be turned back into the token. stderr reports the token's length and the key id,
nothing else. The token is one line; surrounding whitespace is stripped exactly as the receiver
strips the Authorization header.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys


def credentials_doc(token: str, *, site_id: str, principal_id: str, key_id: str,
                    permissions: list[str]) -> dict:
    token = token.strip()
    if not token:
        raise ValueError("empty token on stdin")
    if any(c.isspace() for c in token):
        raise ValueError("token contains whitespace; refusing to guess which part is the token")
    return {"credentials": [{
        "principal_id": principal_id,
        "site_id": site_id,
        "scope": "site",
        "permissions": permissions,
        "key_id": key_id,
        "token_sha256": hashlib.sha256(token.encode("utf-8")).hexdigest(),
    }]}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--site", required=True)
    ap.add_argument("--principal", default="fleet:hear-node")
    ap.add_argument("--key-id", default="ingest-api-key")
    ap.add_argument("--permissions", default="ingest:write,clip:write")
    a = ap.parse_args(argv)
    token = sys.stdin.read()
    doc = credentials_doc(token, site_id=a.site, principal_id=a.principal, key_id=a.key_id,
                          permissions=[p for p in a.permissions.split(",") if p])
    sys.stdout.write(json.dumps(doc, sort_keys=True, indent=2) + "\n")
    print("hear_rx_credentials: token length %d, key_id %s, site %s"
          % (len(token.strip()), a.key_id, a.site), file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
