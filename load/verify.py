"""Check business invariants after a load run, against the snapshot prepare.py saved.

Waits until nothing is pending (the beat reconciler resolves lost-response orders) and the outbox is drained,
then checks that stock, revenue, coupons and event processing all reconcile. Exits 1 on any violation.

Usage: python load/verify.py --host http://localhost:8000 --start load/results/<label>.start.json
"""

import argparse
import json
import sys

import httpx
from prepare import LAMP, settle


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="http://localhost:8000")
    parser.add_argument("--start", required=True)
    parser.add_argument("--timeout", type=float, default=90)
    args = parser.parse_args()

    with open(args.start) as fh:
        start = json.load(fh)
    with httpx.Client(base_url=args.host, timeout=30) as client:
        end = settle(client, args.timeout)

    sold_before = {p["product_id"]: p["quantity_sold"] for p in start["report"]["products"]}
    sold_after = {p["product_id"]: p["quantity_sold"] for p in end["report"]["products"]}
    checks: list[tuple[str, bool, str]] = []

    for pid, stock_before in sorted(start["stock"].items()):
        stock_after = end["stock"][pid]
        sold = sold_after.get(pid, 0) - sold_before.get(pid, 0)
        taken = stock_before - stock_after
        checks.append((f"{pid}: stock taken == quantity sold", taken == sold, f"taken={taken} sold={sold}"))
        checks.append((f"{pid}: stock never negative", stock_after >= 0, f"stock={stock_after}"))
        if pid == LAMP:
            checks.append((f"{pid}: sold <= starting stock", sold <= stock_before, f"sold={sold} start={stock_before}"))

    r = end["report"]
    c = r["coupons"]
    checks += [
        ("no order left pending", r["orders_pending_payment"] == 0, f"pending={r['orders_pending_payment']}"),
        (
            "net == gross - discounts",
            r["net_revenue_cents"] == r["gross_revenue_cents"] - r["discounts_cents"],
            f"net={r['net_revenue_cents']} gross={r['gross_revenue_cents']} disc={r['discounts_cents']}",
        ),
        (
            "coupons generated == available + reserved + redeemed",
            c["generated"] == c["available"] + c["reserved"] + c["redeemed"],
            json.dumps(c),
        ),
        ("no coupon left reserved", c["reserved"] == 0, f"reserved={c['reserved']}"),
    ]

    placed_delta = r["orders_placed"] - start["report"]["orders_placed"]
    outbox = end["events"]["outbox"]
    checks += [
        ("outbox fully published", outbox["unpublished"] == 0, json.dumps(outbox)),
        (
            "no new outbox publish failures",
            outbox["failing"] == start["events"]["outbox"]["failing"],
            f"failing before={start['events']['outbox']['failing']} after={outbox['failing']}",
        ),
    ]
    for consumer, after in sorted(end["events"]["processed"].items()):
        delta = after - start["events"]["processed"].get(consumer, 0)
        checks.append(
            (
                f"consumer {consumer}: each placed order processed exactly once",
                delta == placed_delta,
                f"processed={delta} placed={placed_delta}",
            )
        )

    width = max(len(name) for name, _, _ in checks)
    print(f"\nInvariant checks ({placed_delta} orders placed during the run)")
    for name, ok, detail in checks:
        print(f"  {'PASS' if ok else 'FAIL'}  {name:<{width}}  {detail}")
    failed = [name for name, ok, _ in checks if not ok]
    print(f"\n{'ALL INVARIANTS HOLD' if not failed else f'{len(failed)} INVARIANT(S) VIOLATED'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
