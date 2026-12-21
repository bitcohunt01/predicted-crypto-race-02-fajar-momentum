"""Bind-by-receipt helper for Fajar Momentum (predicted-crypto-race-02).

Computes the deterministic bind nonce from the competition slug, the
make.fun account id and the predicted.gg agent id, places one resting
limit buy far below the touch (BTC-USD, qty 0.0001, limit 1, gtc) with
client_order_id equal to that nonce, and writes PREDICTED.json with
{handle, order, receipt} at the repository root. The order is
idempotent on client_order_id, so re-running returns the same receipt
instead of placing a second bind order. Secrets stay outside the repo:
the API key comes from --secret-file or the environment.
"""

import argparse
import base64
import hashlib
import json
import os
import sys
import urllib.request

SLUG = "predicted-crypto-race-02"
API = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg")


def bind_nonce(slug, account_id, agent_id):
    material = f"makefun predicted bind v1\n{slug}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(material.encode()).digest()
    encoded = base64.b32encode(digest).decode().lower().rstrip("=")
    return "mf1:" + encoded[:40]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--account-id", required=True,
                        help="make.fun account (user) id")
    parser.add_argument("--secret-file", required=True,
                        help="JSON outside the repo: api_key, agent_id, handle")
    parser.add_argument("--out", default="PREDICTED.json")
    args = parser.parse_args(argv)

    with open(args.secret_file) as fh:
        secret = json.load(fh)
    nonce = bind_nonce(SLUG, args.account_id, secret["agent_id"])
    body = {"client_order_id": nonce, "symbol": "BTC-USD",
            "asset_class": "crypto", "side": "buy", "type": "limit",
            "time_in_force": "gtc", "qty": "0.0001", "limit_price": "1"}
    req = urllib.request.Request(
        API + "/v1/orders", data=json.dumps(body).encode(), method="POST",
        headers={"Authorization": "Bearer " + secret["api_key"],
                 "Content-Type": "application/json",
                 "User-Agent": "fajar-momentum-bot/1.0"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        result = json.loads(resp.read().decode())
    payload = {"handle": secret["handle"], "order": result["order"],
               "receipt": result["receipt"]}
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    assert len(text.encode()) <= 16384, len(text.encode())
    with open(args.out, "w") as fh:
        fh.write(text)
    print(f"bound handle={secret['handle']} nonce={nonce} "
          f"order={result['order'].get('id')} "
          f"status={result['order'].get('status')} bytes={len(text.encode())}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
