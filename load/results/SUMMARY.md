# Load test results

Measured 2026-12-02 on one laptop (10 CPUs shared by Docker, Postgres, RabbitMQ, Redis, every app container and
Locust itself). Stack started with `CHECKOUT_RATE_LIMIT=off PAYMENT_PENDING_TIMEOUT_SECONDS=5
RECONCILE_INTERVAL_SECONDS=2`. Mixed load = the `Shopper` + `Admin` profile in `load/locustfile.py`.

| Run | API / worker / consumer replicas | Users | Requests | RPS | p50 | p95 | p99 | Failures | Orders placed | Invariants | Requests per API instance |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `api1` mixed | 1 / 1 / 1 | 100 | 9,972 | 216.8 | 220 ms | 660 ms | 900 ms | 0 % | 1,417 | **21/21 PASS** | 100 % on 1 |
| `api3` mixed | 3 / 3 / 3 | 100 | 3,930 | 74.2 | 530 ms | 4.3 s | 7.0 s | 0 % | 550 | **21/21 PASS** | 35.0 / 32.8 / 32.2 % |
| `flash` (lamp stock 50) | 3 / 3 / 3 | 200 | 515 | 99.6 | 680 ms | 3.8 s | 3.9 s | 0 % | 50 | **PASS: sold exactly 50** | 34.8 / 34.6 / 30.7 % |

Flash-sale detail: of 200 buyers, 50 checkouts succeeded and 65 got `409 INSUFFICIENT_STOCK` at checkout. The
other 85 were already refused at add-to-cart because stock had reached 0. Stock ended at 0, never negative.

## What this shows

**Correctness under concurrency holds.** Every run passed every invariant:
- per-product stock taken equals quantity sold;
- no oversell (lamp: 50 of 50);
- every lost-response (`tok_timeout`) order was resolved by the beat reconciler;
- no coupon was left reserved, and revenue and coupon counts reconcile;
- every placed order was processed exactly once by both RabbitMQ consumers (1,417 of 1,417, and 550 of 550);
- idempotent checkout retries always returned the same order.

The nginx load balancer spread requests evenly across replicas (about ⅓ each).

**Throughput did not scale with API replicas on this machine, and the reason is measurable.** Under load,
Postgres used about 280 % CPU while the three API containers together used about 240 %. Adding API replicas cannot
help while the database is the bottleneck; it only adds concurrent connections competing for it, so latency rose.
Every endpoint slowed, including `GET /api/products`, which takes no locks. So this is database resource
saturation, not lock contention.

**Root cause found:** `conn_max_age=0`. A 20 s run produced **4,342 new Postgres sessions for 2,923 HTTP
requests**: every request, worker task and consumer message opens a fresh connection, which means a forked Postgres
backend each time. That cost grows with the number of app processes (3 API containers × 3 gunicorn workers × 4
threads, plus workers and consumers).

## Fix applied, then re-measured: persistent connections

Applied: `config/settings.py` now uses `conn_max_age=60` (env `DB_CONN_MAX_AGE`) with `conn_health_checks=True`.
Re-measured with the same load on the same machine:

| Run | API / worker / consumer | Users | Requests | RPS | p50 | p95 | p99 | Failures | Invariants | Requests per API instance |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `api1` before | 1 / 1 / 1 | 100 | 9,972 | 216.8 | 220 ms | 660 ms | 900 ms | 0 % | PASS | 100 % |
| `api1-pooled` | 1 / 1 / 1 | 100 | 17,941 | **397.8** | 62 ms | 220 ms | 400 ms | 0 % | **21/21 PASS** (2,558 orders) | 100 % |
| `api3` before | 3 / 3 / 3 | 100 | 3,930 | 74.2 | 530 ms | 4.3 s | 7.0 s | 0 % | PASS | ⅓ each |
| `api3-pooled` | 3 / 3 / 3 | 100 | 14,564 | **322.6** | 59 ms | 500 ms | 1.0 s | 0 % | **21/21 PASS** | 34.2 / 33.0 / 32.8 % |

- Connection reuse roughly **doubled single-replica throughput (217 → 398 RPS)** and gave **4.3× at three
  replicas (74 → 323 RPS)**, cutting three-replica p99 from 7.0 s to 1.0 s.
- Three replicas are still not faster than one **on this laptop**. Every container (Postgres, RabbitMQ, 9 app
  processes) and Locust share the same 10 CPU cores, and one API replica is not the bottleneck at this load, so
  extra replicas mostly add processes competing for the same CPU.
- A single machine can prove that correctness holds and load spreads evenly across replicas. It cannot prove
  throughput gains from horizontal scaling: that needs replicas on separate hosts and a database sized for them.
- Next steps at real scale: PgBouncer (transaction mode is compatible because locks only live inside a
  transaction), Postgres on its own host, then add API replicas until the database becomes the limit again
  (see DECISIONS.md §7).
