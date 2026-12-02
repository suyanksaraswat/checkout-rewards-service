"""Reset stock before a load run and save the starting snapshot that verify.py compares against.

Usage: python load/prepare.py --host http://localhost:8000 --lamp 50 --out load/results/<label>.start.json
"""

import argparse
import json
import sys
import time

import httpx

REGULAR = ["tshirt", "mug", "notebook", "sticker", "headphones"]
LAMP = "lamp-limited"


def snapshot(client: httpx.Client) -> dict:
    products = {p["id"]: p["stock"] for p in client.get("/api/products").raise_for_status().json()}
    report = client.get("/api/admin/report").raise_for_status().json()
    events = client.get("/api/admin/events").raise_for_status().json()
    return {"stock": products, "report": report, "events": events}


def settle(client: httpx.Client, timeout: float = 90) -> dict:
    """Wait until nothing is in flight: no order pending payment, outbox drained, consumer counts stable."""
    deadline = time.monotonic() + timeout
    previous = None
    while True:
        snap = snapshot(client)
        pending = snap["report"]["orders_pending_payment"]
        unpublished = snap["events"]["outbox"]["unpublished"]
        processed = snap["events"]["processed"]
        if pending == 0 and unpublished == 0 and processed == previous:
            return snap
        if time.monotonic() > deadline:
            print(f"Not settled after {timeout:.0f}s: pending={pending} unpublished={unpublished} {processed=}")
            return snap
        previous = processed
        time.sleep(3)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://localhost:8000")
    parser.add_argument("--stock", type=int, default=100_000, help="stock for regular products")
    parser.add_argument("--lamp", type=int, default=50, help="stock for the limited lamp")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    with httpx.Client(base_url=args.host, timeout=30) as client:
        for pid in REGULAR:
            client.patch(f"/api/admin/products/{pid}", json={"stock": args.stock, "is_active": True}).raise_for_status()
        client.patch(f"/api/admin/products/{LAMP}", json={"stock": args.lamp, "is_active": True}).raise_for_status()
        snap = settle(client)

    with open(args.out, "w") as fh:
        json.dump(snap, fh, indent=2)
    r = snap["report"]
    print(
        f"Prepared: stock {snap['stock']}; orders_placed={r['orders_placed']} "
        f"pending={r['orders_pending_payment']} -> {args.out}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
