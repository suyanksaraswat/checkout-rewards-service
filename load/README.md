# Load tests

[Locust](https://locust.io) drives many concurrent users through the real stack (nginx → N API containers →
Postgres, with Redis, RabbitMQ, Celery worker/beat and event consumers). Two separate questions are answered:

1. **Does it stay correct under load?** After every run, `verify.py` waits for the system to settle (no order left
   `pending_payment`, outbox drained, consumers caught up), then checks the invariants against the snapshot taken
   before the run. It exits non-zero on any violation.
2. **Does it scale out?** The same load is run against 1 and against 3 API replicas, and throughput and latency
   are compared.

## What the simulated users do

| User | Share | Behaviour |
| --- | --- | --- |
| `Shopper` | ~95% | Browses products; creates a cart, adds 1–3 random products (qty 1–2), reads the cart, checks out with `expected_subtotal_cents` from that read. Payment: ~95% `tok_ok`, 3% `tok_decline` (402), 2% `tok_timeout` (202, resolved later by the beat reconciler). Retries ~5% of successful checkouts immediately and requires the **same order id** back (idempotent replay). Also probes a missing cart (expects 404). |
| `Admin` | ~5% | Reads `/api/admin/report`; sometimes requests a milestone coupon (201 or 409 are both fine). |
| `FlashSaleBuyer` | only with `FLASH_SALE=1` | Every user tries once to buy one `lamp-limited`: a contention test on a single hot row. |

Business outcomes are not errors. A `409 INSUFFICIENT_STOCK` or a `402` decline is counted as a success under its
own name (for example `/api/carts/[id]/checkout -> 409 out of stock`), so the stats table shows how many
occurred. `429`, `5xx` and a replay that returns a different order are failures.

## Invariants checked by `verify.py`

- For every product, **stock taken == quantity sold** (no oversell, no lost or doubled decrement), and stock ≥ 0.
- `lamp-limited` sold ≤ its starting stock.
- No order is left `pending_payment` and no coupon is left `reserved` (the reconciler resolved every lost
  payment response).
- `net == gross − discounts`; `coupons generated == available + reserved + redeemed`.
- Outbox fully published, with no publish failures.
- **Every placed order was processed exactly once by each RabbitMQ consumer** (`rewards`, `notifications`): the
  inbox count delta equals the placed-orders delta.

## Running

The stack must run with the checkout rate limit **off** for capacity runs. The limit is per client IP, and
Locust sends everything from one IP, so with it on you would be measuring the limiter.

```bash
# 1 API replica
CHECKOUT_RATE_LIMIT=off PAYMENT_PENDING_TIMEOUT_SECONDS=5 RECONCILE_INTERVAL_SECONDS=2 \
  docker compose up -d --scale api=1 --scale worker=1 --scale consumer=1
./load/run.sh 100 20 45s api1

# 3 API replicas (plus 3 workers and 3 consumers)
CHECKOUT_RATE_LIMIT=off PAYMENT_PENDING_TIMEOUT_SECONDS=5 RECONCILE_INTERVAL_SECONDS=2 \
  docker compose up -d --scale api=3 --scale worker=3 --scale consumer=3
./load/run.sh 100 20 45s api3

# Flash sale: 200 users race for 50 lamps
FLASH_SALE=1 LAMP=50 ./load/run.sh 200 100 20s flash
```

`run.sh <users> <spawn_rate> <duration> [label]` runs `prepare.py` (resets stock, saves
`results/<label>.start.json`), then Locust headless (CSVs in `results/<label>_*.csv`, plus the per-replica request
counts in `results/<label>.instances.txt`), then `verify.py`. `HOST` defaults to `http://localhost:8000`.
Nothing is added to the project's dependencies: Locust and httpx run via `uv run --with`.

Optional, to see load shedding: start the stack with the default `CHECKOUT_RATE_LIMIT=120/min` and run the
same command. Checkouts beyond the limit get `429 RATE_LIMITED` with `Retry-After`, and are counted as failures.

Interactive UI: `uv run --with locust locust -f load/locustfile.py --host http://localhost:8000`, then open
http://localhost:8089.

## Reading the numbers honestly

Every container, Postgres, RabbitMQ and Locust itself share one laptop's CPUs. Absolute requests per second
therefore measure the laptop, not the design. The claims these runs support are:

1. **The invariants hold under concurrent load**, across several API containers, with lost payment responses
   and retries mixed in.
2. **The relative change** in throughput and latency when going from 1 to 3 API replicas.

In production, the API tier scales horizontally until Postgres becomes the bottleneck. Hot products serialize
on their row lock, which is visible in the flash-sale run's checkout latency. That is where the DECISIONS.md §7
items (conditional decrement, stock buckets, PgBouncer) come in.

Latest measured results: [results/SUMMARY.md](results/SUMMARY.md).
