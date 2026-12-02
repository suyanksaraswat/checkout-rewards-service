# Checkout & Rewards Service

Backend for a small store: carts, retry-safe checkout, orders with price snapshots, "every n-th order earns
an x% coupon" rewards, and an admin report. Built with Django 5.2, Django REST Framework, PostgreSQL 16,
Redis, RabbitMQ and Celery.

Design reasoning, invariants and trade-offs are in **[DECISIONS.md](DECISIONS.md)**.

## Live demo

**Swagger UI: https://checkout-rewards-service.onrender.com/api/docs/** (health: `/api/health`)

This runs on Render's free tier, which brings three caveats:
- The first request after 15 idle minutes takes about a minute while the container wakes up.
- The data is shared with anyone else trying it.
- The free database expires after 30 days.

Free Render has no background workers and no RabbitMQ. So one container runs everything the compose stack
spreads over many: gunicorn, a Celery worker with embedded beat, and the event consumers
([deploy/render-start.sh](deploy/render-start.sh)). Render Key Value (Redis) is the broker for both Celery and the
domain events. The code path is the same, but there are no dead-letter queues. The full multi-container setup is
`docker-compose.yml` below, and the deploy is declared in [render.yaml](render.yaml).

## Run it

Requires Docker.

```bash
docker compose up --build          # or: make up
```

This starts:

| Service | What it does |
| --- | --- |
| `db` | PostgreSQL 16 (host port 5433), the system of record for every invariant |
| `redis` | Shared cache: per-client rate-limit counters and the fake provider's charge records |
| `rabbitmq` | Celery broker and the `shop.events` topic exchange for domain events. Management UI at http://localhost:15672 (guest/guest) |
| `migrate` | One-shot job: migrations and an idempotent seed. Everything else waits for it to finish, so N replicas never race to migrate |
| `api` | gunicorn (`WEB_CONCURRENCY` processes). Scalable; it has no host port and is reached through `lb` |
| `lb` | nginx on http://localhost:8000, round-robin across every `api` replica |
| `worker` | Celery workers: relay outbox events to RabbitMQ (with publisher confirms), run reconciliation. Scalable |
| `beat` | Celery beat, the scheduler (cron). Runs **exactly one** instance |
| `consumer` | `manage.py consume_events`: the `rewards` (admin milestone alert) and `notifications` (order receipt email) consumers, each on its own durable queue with a dead-letter queue. Scalable: competing consumers |

To run the multi-instance topology, use `make scale` (`docker compose up -d --scale api=3 --scale worker=3 --scale consumer=3`).
Every response carries `X-Instance` (the container that served it) and `X-Request-ID`, which also appears in
that container's log lines. Run a few requests and you will see `X-Instance` change.

Then open:

| What | URL |
| --- | --- |
| Swagger UI (try every endpoint) | http://localhost:8000/api/docs/ |
| ReDoc | http://localhost:8000/api/redoc/ |
| OpenAPI 3 document | http://localhost:8000/api/schema/ (also committed as [`openapi.yaml`](openapi.yaml)) |
| Health check | http://localhost:8000/api/health |

### Local development without the API container

Requires [uv](https://docs.astral.sh/uv/) and Docker (for Postgres).

```bash
make db        # start Postgres on :5433
make run       # migrate, seed, runserver on :8000 (no Redis: in-process cache, no Celery dispatch)
make test      # unit + integration + concurrency tests against Postgres
make e2e       # full stack in Docker + black-box HTTP tests
make openapi   # regenerate openapi.yaml (fails on any schema warning)
make hooks     # install pre-commit hooks (Ruff lint + format, migrations check, hygiene)
make check     # what CI runs: lint, format check, migrations check, OpenAPI drift, tests
```

### Configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `COUPON_EVERY_N_ORDERS` | `5` | n: every n-th placed order makes one coupon available |
| `COUPON_PERCENT_OFF` | `10` | x: the coupon's percent off |
| `PAYMENT_PENDING_TIMEOUT_SECONDS` | `120` (compose: `30`) | how long an order may stay `pending_payment` before the reconciler resolves it |
| `RECONCILE_INTERVAL_SECONDS` | `60` (compose: `10`) | beat schedule for the stuck-payment reconciler |
| `OUTBOX_RELAY_INTERVAL_SECONDS` | `30` | beat schedule for the outbox safety-net relay |
| `CHECKOUT_RATE_LIMIT` | `120/min` | per-client checkout limit, shared across instances via Redis; `off` disables it |
| `WEB_CONCURRENCY` | `3` | gunicorn worker processes per `api` container |
| `REDIS_URL` | unset (compose sets it) | enables the shared Redis cache (and is the Celery broker fallback if `RABBITMQ_URL` is unset) |
| `RABBITMQ_URL` | unset (compose sets it) | Celery broker and the domain-event exchange; without it and `REDIS_URL`, unit tests use kombu's in-memory transport |
| `DATABASE_URL` | `postgres://shop:shop@localhost:5433/shop` | |

## Seed data

| id | name | price | stock |
| --- | --- | --- | --- |
| `tshirt` | Classic T-Shirt | 19.99 | 100 |
| `mug` | Ceramic Mug | 12.50 | 50 |
| `notebook` | Dotted Notebook | 8.99 | 200 |
| `sticker` | Sticker Pack | 3.33 | 500 |
| `headphones` | Wireless Headphones | 79.99 | 25 |
| `lamp-limited` | Limited Edition Desk Lamp | 149.99 | **3** (limited) |

## API

All money values are **integers in cents**. All errors share one shape, and clients should branch on `code`:

```json
{ "error": { "code": "INSUFFICIENT_STOCK", "message": "Not enough stock to place this order.",
             "details": { "items": [{ "product_id": "lamp-limited", "requested": 3, "available": 2 }] } } }
```

| Method & path | Purpose | Success | Notable errors |
| --- | --- | --- | --- |
| `GET /api/products` | List catalogue | 200 | |
| `GET /api/products/{id}` | One product | 200 | 404 `PRODUCT_NOT_FOUND` |
| `POST /api/carts` | Create empty cart | 201 | |
| `GET /api/carts/{id}` | Cart with current prices, line totals, subtotal, `checkout_ready`, per-line `issue` | 200 | 404 `CART_NOT_FOUND` |
| `PUT /api/carts/{id}/items/{product_id}` `{"quantity": n}` | Add item or **set** its quantity (1–100) | 201 created / 200 updated | 400 `VALIDATION_ERROR`, 404 `PRODUCT_NOT_FOUND`, 409 `INSUFFICIENT_STOCK`, 409 `CART_NOT_OPEN`, 422 `PRODUCT_UNAVAILABLE` |
| `DELETE /api/carts/{id}/items/{product_id}` | Remove item | 200 | 404 `ITEM_NOT_IN_CART`, 409 `CART_NOT_OPEN` |
| `POST /api/carts/{id}/checkout` `{"coupon_code"?, "expected_subtotal_cents"?, "payment_token"?}` | Place the order | 201 placed · **202** payment outcome unknown (`status: pending_payment`) · **200** replay of a placed order (header `Idempotent-Replay: true`) | 402 `PAYMENT_DECLINED` (cart reopened, retry allowed); 409 `INSUFFICIENT_STOCK`, `COUPON_ALREADY_REDEEMED`, `PRICE_CHANGED`, `CART_ALREADY_CHECKED_OUT`; 422 `CART_EMPTY`, `COUPON_INVALID`, `PRODUCT_UNAVAILABLE`; 429 `RATE_LIMITED` (with `Retry-After`) |
| `GET /api/orders/{id}` | Order with `status` (`pending_payment` / `placed` / `failed`), line snapshots, discount, totals | 200 | 404 `ORDER_NOT_FOUND` |
| **Admin** `POST /api/admin/coupons` | Generate the coupon for the oldest unrewarded milestone | 201 | 409 `NO_ELIGIBLE_MILESTONE` (details show counts) |
| **Admin** `GET /api/admin/coupons` | List coupons (`available` / `reserved` / `redeemed`) and the `order_id` holding each | 200 | |
| **Admin** `GET /api/admin/events` | Event pipeline state: `outbox` (`unpublished`, `published`, `failing`) and `processed` counts per consumer (`rewards`, `notifications`) | 200 | |
| **Admin** `GET /api/admin/report` | Sales, revenue, discounts and coupon summary over placed orders (read-only) | 200 | |
| **Admin** `PATCH /api/admin/products/{id}` | Change price, stock, name, `is_active` | 200 | 404, 400 |
| **Ops** `GET /api/health` | Database and cache reachability, for load balancers | 200 / 503 | |

Everything under `/api/admin/` is administrative. Authentication is out of scope, as the brief allows.

**`payment_token`** picks the fake provider's behaviour, like a test card:

| Token | Result |
| --- | --- |
| `tok_ok` (default) | charge succeeds; 201 |
| `tok_decline` | 402; the attempt is recorded as a `failed` order, stock and coupon are released and the cart reopens |
| `tok_timeout` | 202 `pending_payment`; the provider never charged, so the reconciler later marks the order `failed` and releases stock and coupon |
| `tok_timeout_after_charge` | 202 `pending_payment`; the provider did charge, so the reconciler later marks the order `placed` |

### Walk-through with curl

```bash
B=http://localhost:8000/api
CART=$(curl -s -X POST $B/carts | jq -r .id)
curl -s -X PUT $B/carts/$CART/items/mug -H 'content-type: application/json' -d '{"quantity":2}' | jq
curl -s $B/carts/$CART | jq '.subtotal_cents'                       # 2500
curl -s -X POST $B/carts/$CART/checkout -H 'content-type: application/json' \
     -d '{"expected_subtotal_cents":2500}' -i | head -1                 # 201 Created
curl -s -X POST $B/carts/$CART/checkout -H 'content-type: application/json' \
     -d '{"expected_subtotal_cents":2500}' -i | grep -i -E '^HTTP|replay'  # 200 + Idempotent-Replay: true

# a payment whose outcome is lost: 202 now, resolved by the beat reconciler within ~40s
C2=$(curl -s -X POST $B/carts | jq -r .id)
curl -s -X PUT $B/carts/$C2/items/tshirt -H 'content-type: application/json' -d '{"quantity":1}' >/dev/null
ORDER=$(curl -s -X POST $B/carts/$C2/checkout -H 'content-type: application/json' \
     -d '{"payment_token":"tok_timeout_after_charge"}' | jq -r .id)
curl -s $B/orders/$ORDER | jq .status                               # "pending_payment" ... later "placed"

curl -s -X POST $B/admin/coupons | jq                                # 201 once 5 orders are placed
curl -s $B/admin/report | jq
```

## Architecture & scaling

```
                 ┌───────────────────┐
   clients ────▶ │ lb (nginx) :8000  │  round-robin · X-Request-ID
                 └─────────┬─────────┘
          ┌────────────────┼────────────────┐
     ┌────▼───┐       ┌────▼───┐       ┌────▼───┐
     │ api #1 │       │ api #2 │   …   │ api #N │   stateless gunicorn · X-Instance · /api/health
     └─┬───┬──┘       └─┬───┬──┘       └─┬───┬──┘
       │   └────────────┴───┴────────────┴───┴──────▶ Redis ── cache · rate limits
       ▼
   ┌──────────────────────────────────────┐  claim (SKIP LOCKED)  ┌────────────┐   ┌─────────┐
   │ PostgreSQL: row locks + constraints, │◀──────────────────────│ worker × M │◀──│ beat ×1 │
   │ outbox, inbox (ProcessedEvent),      │                       │ (relay)    │   └─────────┘
   │ DB clock                             │                       └─────┬──────┘
   └──────▲────────────────────▲──────────┘    publish + confirm         │
          │ migrate (one-shot)  │                          ┌─────────────▼─────────────┐
          │                     │                          │ RabbitMQ  shop.events     │
          │                     │                          │ (topic exchange)          │
          │                     │                          └──────┬─────────────┬──────┘
          │                     │                       rewards queue    notifications queue
          │                     │                               │             │   (each → <name>.dlq
          │                     │                          ┌────▼─────────────▼───┐   via shop.events.dlx)
          │                     └──────────────────────────│ consumer × K         │
          │                       effect + inbox row,      │ manual ack           │
          │                       one transaction          └──────────────────────┘
```

- **Load balancer.** nginx spreads requests across `api` replicas; any replica can serve any request,
  including a retry of a checkout another replica started.
- **API instances** keep no state. Every invariant (no overselling, one live order per cart, single-use
  coupons, one coupon per milestone) is enforced in Postgres, so adding instances never weakens it.
- **Checkout is two-phase.** It reserves stock under row locks, calls the payment provider with no locks
  held, then finalizes. A slow provider never blocks other checkouts.
- **Beat (cron) → reconciler.** Orders stuck in `pending_payment` (crash, timeout) are resolved by asking the
  provider, using the order id as the idempotency key.
- **Outbox → worker → RabbitMQ → consumers.** An `order.placed` event is written in the same transaction as
  the order. Workers claim it (`SKIP LOCKED`, so any number of them in parallel) and publish it to the
  `shop.events` topic exchange, marking it published only after the broker confirms.
- **Independent consumers.** `rewards` and `notifications` each have their own durable queue, manual acks and
  a dead-letter queue. An inbox table (`UNIQUE (consumer, event_id)`) makes redelivery harmless. Adding a side
  effect means adding a queue binding; checkout and the relay stay unchanged.
- **Redis** gives every instance the same rate-limit counters and the fake provider's charge records.
- **One clock.** Order timestamps and the reconciler's cutoff come from the database's `NOW()`, so clock
  skew between containers cannot make an order look stuck.

[DECISIONS.md §7](DECISIONS.md) has the full table of problems that only appear with N containers, and how
each one is solved.

## Tests

| Layer | Tooling | Command |
| --- | --- | --- |
| Unit | pytest on pure functions (`test_money.py`) | `make test` |
| Integration / API | pytest-django + DRF `APIClient` through the full Django stack against real Postgres, in-process | `make test` |
| Concurrency | the same, from N threads released by a barrier, each with its own DB connection (`test_concurrency.py`) | `make test` |
| End-to-end | black-box HTTP (`httpx`) against `docker compose`: separate gunicorn processes, Celery worker and beat, event consumers, Redis and RabbitMQ (`e2e/`) | `make e2e` |

What they cover:

- **Concurrency:**
  - 12 checkouts competing for 3 units;
  - 8 simultaneous retries of one cart;
  - 6 checkouts sharing one coupon;
  - 8 admins generating coupons at once;
  - a cart edit racing its own checkout;
  - the request path racing the reconciler on the same order.
- **Checkout:** snapshots, discounts, decline then retry, unknown payment outcomes, a stock failure that keeps
  the coupon, the price guard, retry vs. conflicting retry, 100% discounts, and rate limiting.
- **Events:** an outbox event is created only with a committed placement, claimed once by competing relays,
  and marked published only after the broker confirms; each consumer processes an event at most once, even
  when it is redelivered (inbox).
- **Carts, coupons, report, money and OpenAPI:** validation, milestone eligibility, report reconciliation,
  the rounding table, and a schema with zero warnings.
- **End-to-end:** requests spread across at least two `api` replicas, a multi-process oversell race, a retry storm, beat reconciling `tok_timeout` → `failed` and
  `tok_timeout_after_charge` → `placed`, decline then retry, and a milestone coupon raced by 5 carts.

Tests need Postgres on purpose: the concurrency tests depend on real row locks, which SQLite does not provide.

## Load testing

[Locust](https://locust.io) scenarios in [`load/`](load/) drive the running stack with many concurrent users:

- a realistic mix: browse, build carts, check out with occasional coupons, declines, lost payment responses and
  immediate retries, view orders, admin reports;
- a flash sale: hundreds of users racing for a limited product.

After every run, `load/verify.py` checks the invariants against the starting snapshot and fails on any violation:
- stock taken equals quantity sold, for every product;
- no oversell;
- nothing left pending or reserved;
- revenue and coupon counts reconcile;
- every placed order was processed exactly once by each RabbitMQ consumer.

```bash
make load            # 100 users against the running stack, then verify
make load-compare    # same load at 1 and at 3 api/worker/consumer replicas
make load-flash      # 200 users race for 50 lamps
```

Results are in [`load/results/SUMMARY.md`](load/results/SUMMARY.md):
- All invariants held in every run, and nginx split traffic ⅓ per replica.
- The first runs exposed a real bottleneck: a new Postgres connection per request. Fixing it raised throughput
  from 217 to 398 RPS on one replica, and from 74 to 323 RPS on three.
- Laptop numbers share one CPU pool across every container, so they show correctness and relative effects, not
  production capacity.

## Code quality: lint, format, CI

| Layer | What runs | How |
| --- | --- | --- |
| Editor / manual | Ruff lint + Ruff format (Black-compatible), rules in `pyproject.toml` | `make format` (autofix), `make lint` (check only) |
| Every commit | pre-commit: Ruff lint (autofix), Ruff format, "no missing migrations", whitespace/EOF/YAML/TOML/merge-marker/large-file/private-key checks | `make hooks` once, then automatic |
| Before pushing | lint + migrations check + OpenAPI validation and drift check + full test suite | `make check` |
| Every push / PR | GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)): lint job, test job against a Postgres service, then the full scaled Docker stack running `make e2e` | automatic |

The hooks and CI run Ruff through `uv run`, so editor, hook and CI always use the version pinned in `uv.lock`.
Ruff rules: pycodestyle, pyflakes, import order, bugbear, pyupgrade, Django, simplify, Ruff-specific, blind
`except` (each must carry a justified `noqa`), pytest style, comprehensions, and no `print` in application code.

## Project layout

```
config/                 settings (n, x, DB, Redis, RabbitMQ, Celery beat schedule), URLs incl. Swagger, Celery app
shop/models.py          tables + DB constraints backing the invariants, outbox and inbox tables
shop/money.py           integer-cents arithmetic and rounding
shop/errors.py          domain errors -> stable codes + HTTP status
shop/services/          business logic (carts, checkout, payments, outbox, event consumers, coupons, reporting, catalog)
shop/tasks.py           Celery tasks (thin, idempotent wrappers over services)
shop/api/               DRF views, serializers (also the OpenAPI schema), throttling, error handler
shop/tests/             unit, integration and concurrency tests
e2e/                    black-box tests against the running Docker stack
load/                   Locust load test + invariant verification after load
deploy/nginx.conf       load balancer in front of the scaled api replicas
.github/workflows/      CI: lint, tests on Postgres, e2e on the full stack
```

## Time spent

About 2 hours, working with an AI coding assistant (see DECISIONS.md §9).
