# Design decisions

This document explains what the service guarantees, where each guarantee is enforced, and the trade-offs
behind it. Code references are relative to the repository root.

## 1. System invariants and where they are enforced

The approach throughout is **"lock for a good error, constrain for a guarantee."** Application code takes row
locks so a conflict becomes a clear 409. A database constraint backs each invariant, so a bug in the
application code turns into a failed transaction (500) rather than corrupt data.

| # | Invariant | Enforced by (application) | Backstop (database) |
| --- | --- | --- | --- |
| I1 | Stock never goes below zero, so we never sell more than we have | `_reserve()` locks the cart's product rows `FOR UPDATE` (sorted by id), re-checks stock, then decrements | `CHECK (stock >= 0)` on `Product` |
| I2 | A cart has at most one **live** (pending or placed) order; failed attempts do not count | `_reserve()` locks the cart row first; a checked-out cart goes to the replay path | partial unique index `one_live_order_per_cart` (`cart_id WHERE status <> 'failed'`) |
| I3 | A coupon is held by at most one live order: `reserved` while payment is pending, `redeemed` when placed, back to `available` on failure | coupon row locked `FOR UPDATE` in `_reserve()` and `finalize()`; must be `available` to reserve | partial unique index `coupon_held_by_one_live_order` |
| I4 | At most one coupon per milestone | `generate_coupon()` computes the next milestone and re-evaluates on conflict | `UNIQUE (coupon.milestone)` |
| I5 | A failed checkout leaves no lasting side effects (stock, coupon, cart state) | a failure before reservation rolls back; after reservation, `finalize(paid=False)` puts stock back, releases the coupon and reopens the cart **in one transaction** | atomicity |
| I6 | Stock and a coupon held by a pending order are always eventually consumed or released | `reconcile_stuck_payments` (Celery beat) resolves every order in `pending_payment` older than `PAYMENT_PENDING_TIMEOUT_SECONDS` by asking the provider | `finalize()` acts only on `pending_payment` under the order row lock, so it is idempotent |
| I7 | `total = subtotal − discount`, `0 ≤ total ≤ subtotal` | `money.percent_discount` caps the discount at the subtotal | `CHECK (total = subtotal − discount)` plus unsigned columns |
| I8 | An order explains itself forever | `OrderLine` stores product name, unit price, quantity and line total; `Order` stores subtotal, discount %, discount and total | `PROTECT` foreign keys, so products with orders cannot be deleted |
| I9 | A checked-out cart cannot change | every cart mutation locks the cart row and requires `status = open` | — |
| I10 | Invalid quantities and products never enter a cart | `StrictIntegerField` (JSON integers only, 1–100); product must exist and be active | `CHECK (quantity >= 1)`, `UNIQUE (cart, product)` |
| I11 | An `order.placed` event exists if and only if the placement committed | `outbox.emit()` inserts the event inside `finalize()`'s transaction | atomicity |
| I12 | The report reconciles and has no side effects | all report queries run in one `REPEATABLE READ READ ONLY` transaction, over `placed` orders only | read-only transaction |
| I13 | Every committed `order.placed` is processed at least once and at most once per consumer | at least once: outbox, then publisher confirms, then manual ack after the handler commits. At most once: the handler's effect and its inbox row commit together | `UNIQUE (consumer, event_id)` on `ProcessedEvent` |

**Verifying the tests can fail.** I removed each safeguard one at a time and re-ran the suite; every
removal makes a specific test fail.

- Without the product lock, the oversell tests sell more than the stock.
- Without the cart lock, concurrent retries hit the partial unique index and return 500s instead of replays.
- Without the coupon lock, the unique index still prevents a double hold, but losers get 500 instead of
  `409 COUPON_ALREADY_REDEEMED`.
- Without `finalize`'s "only act on `pending_payment`" guard,
  `test_request_and_reconciler_racing_to_finalize_apply_exactly_one_outcome` fails.
- Without the outbox relay's `FOR UPDATE SKIP LOCKED` row claim,
  `test_parallel_relay_workers_handle_each_event_exactly_once` fails.

The first version of the coupon test did **not** fail without the coupon lock. See §9.

## 2. Ambiguities and the semantics I chose

| Question | Choice |
| --- | --- |
| Which orders count toward the "every n-th order" milestone? | Every **placed** order, including orders that used a coupon. Pending and failed attempts never count. |
| Is a coupon issued automatically on the n-th order? | No. The brief says an administrator *requests* generation. The n-th placed order makes a milestone *eligible*; the `rewards` consumer notifies admins, and `POST /api/admin/coupons` creates the coupon. |
| If several milestones passed without a request? | Each call rewards the **oldest** unrewarded milestone; nothing is lost and no milestone is rewarded twice. `milestones.unrewarded_milestones` in the response and report shows the backlog. |
| Who may use a coupon? | Anyone with the code: there is no customer identity in scope. One redemption total. |
| Does a coupon expire? | No (deferred). |
| What does x% apply to? | The order subtotal (sum of line totals). No shipping or tax exists. |
| Can a coupon be combined with another? | No: one coupon per checkout. |
| Is the coupon code case-sensitive? | No. It is trimmed and upper-cased before lookup. |
| What happens to a coupon while payment is pending? | It is `reserved`: no other checkout can use it, and it returns to `available` if the payment fails or is never confirmed. |
| Price changes after add-to-cart | The cart has **no price of its own**: it always shows, and checkout always charges, the current price. To make sure a customer is never charged an amount they did not see, checkout accepts an optional `expected_subtotal_cents`; a mismatch is `409 PRICE_CHANGED` with both values. |
| Stock changes after add-to-cart | Add-to-cart checks stock as early feedback but **does not reserve** it. `GET /carts/{id}` flags lines with `issue: INSUFFICIENT_STOCK / PRODUCT_UNAVAILABLE`. Checkout re-checks under lock and fails the whole order (no partial orders), listing every short line. |
| Product deactivated after add-to-cart | Checkout fails with `422 PRODUCT_UNAVAILABLE`; the customer removes the line. |
| Retry of a checkout with a *different* body | Not a retry. If the cart has a live order and the coupon differs, the result is `409 CART_ALREADY_CHECKED_OUT` with the existing `order_id`. |
| Retry after a declined payment | Allowed. The declined attempt is kept as a `failed` order for audit, the cart reopens, and the next checkout creates a new order. |
| Payment outcome unknown (provider timeout) | `202` with `status: pending_payment`. Retries return the same pending order (`202`, `Idempotent-Replay: true`); the reconciler settles it, and the client polls `GET /orders/{id}`. |
| "Add an item" when it is already in the cart | `PUT` sets the absolute quantity, so adding and changing are the same retry-safe operation. |
| Zero-total orders (100% coupon) | Allowed. Payment records `no_charge`. |

## 3. Material decisions

### Decision: PostgreSQL with pessimistic row locks, backed by constraints

**Context:** Concurrent checkouts compete for stock and coupons. The brief allows in-memory storage but will
exercise concurrency.

**Options considered:**
1. In-memory store with a process-wide mutex.
2. Optimistic concurrency (version column with compare-and-swap and retry).
3. A conditional atomic decrement: `UPDATE … SET stock = stock - q WHERE stock >= q`.
4. Distributed locks in Redis.
5. `SELECT … FOR UPDATE` row locks in a fixed order.

**Choice:** (5) on PostgreSQL, with constraints as a second line of defence.

**Why:**
- A process mutex (1) proves nothing about the real failure mode, which is several processes sharing one
  database.
- Optimistic locking (2) needs retry loops and behaves badly on a hot limited-stock product, where most
  attempts conflict.
- (3) is excellent for a single product, but a cart touches several products *and* a coupon, and all of them
  must succeed or fail together.
- Redis locks (4) would put the invariant in a second system that can disagree with the database: lock expiry
  during a pause, or failover. The data and its guard would then no longer commit together.
- Row locks make the whole check-then-act sequence atomic in the system of record, and are easy to explain.
  Lock order is fixed (cart → order → products sorted by id → coupon), so no two writers can deadlock. All
  coordination lives in the database, so the design works with any number of app processes.

**Consequences:** Checkouts that share a product serialize on its row, which caps throughput on hot items
(see §7). Tests need a real Postgres; SQLite silently ignores `FOR UPDATE`, so it would make the concurrency
tests meaningless.

### Decision: The cart is the idempotency key for checkout

**Context:** Clients retry checkout after timeouts. A retry must not create a second order or decrement stock twice.

**Options considered:**
1. A Stripe-style `Idempotency-Key` header with a keys table storing the request hash and cached response.
2. Use the cart: the client already holds an id that identifies exactly one purchase intent.

**Choice:** (2). `POST /carts/{id}/checkout` on a cart with a live order and the same coupon returns that
order: `200` if placed, `202` if still pending, always with `Idempotent-Replay: true`. A different coupon gets
`409 CART_ALREADY_CHECKED_OUT` with `order_id`. Concurrent duplicates queue on the cart lock, and all but the
first see the checked-out cart.

**Why:** "A cart must not be checked out more than once" already makes the cart a natural key. Adding a
separate key would allow two keys for one cart and need its own rules for that case. Failed attempts don't
count as live, so retrying after a decline or after fixing the cart (for example, lowering a quantity) works
without a new key.

**Consequences:** The replay comparison only looks at the coupon code, the only input that changes the
outcome; `expected_subtotal_cents` and `payment_token` apply to the first attempt only. Endpoints without a
natural key (notably admin coupon generation, see §8) are not idempotent across retries.

### Decision: Live prices in the cart, plus an opt-in price guard at checkout

**Context:** Prices can change between add-to-cart and checkout.

**Options considered:**
1. Freeze the price when the item is added (honour the old price).
2. Always charge the current price silently.
3. Charge the current price, show it in the cart, and let the client assert the subtotal it displayed.

**Choice:** (3).

**Why:** Freezing prices (1) lets a customer keep an old cart to dodge a price rise, and needs rules for expiry.
Silent repricing (2) can charge an amount the customer never saw. With (3) the server stays the source of
truth, and a client that sends `expected_subtotal_cents` cannot be surprised: the mismatch is a structured
409 showing both numbers. A retry after re-viewing the cart succeeds.

**Consequences:** The guard is opt-in for backward compatibility; a client that omits it accepts current prices.

### Decision: No stock reservation before checkout

**Context:** Should adding to the cart hold inventory?

**Options considered:** Reserve on add (with a TTL and a cleanup job) vs. check on add and enforce at checkout.

**Choice:** Check on add, enforce under lock at checkout. Stock is held only between checkout's reserve and
finalize steps.

**Why:** Reservations would let abandoned carts lock up the limited-stock product. The invariant that matters
(never oversell) is enforced at the single point where stock is actually consumed. The reconciler gives us
the expiry machinery if cart-level holds are ever wanted, but holding stock for browsing customers is a
product decision, not a correctness one.

**Consequences:** A customer can see "in stock" and then get `409 INSUFFICIENT_STOCK` at checkout. The cart
view's `issue` field and the error's per-line `requested`/`available` details make that recoverable.

### Decision: Explicit, race-safe milestone coupon generation

**Context:** Every n-th order makes one coupon available; the admin requests it; it must never be generated twice.

**Options considered:**
1. Issue automatically inside the n-th checkout.
2. An admin endpoint guarded by a lock on a singleton row.
3. An admin endpoint guarded by `UNIQUE (milestone)`.

**Choice:** (3). Milestones are absolute counts of placed orders (n, 2n, …); the next milestone is
`max(milestone) + n`, eligible when `orders_placed ≥ next`. On a unique violation the request retries once
and re-evaluates against the newly committed state, so concurrent admins get one 201 and the rest
`409 NO_ELIGIBLE_MILESTONE`.

**Why:** (1) contradicts "an administrator can request coupon generation" and couples checkout latency to
rewards. (3) has no extra lock and no lock-ordering interaction with checkout, and the guarantee lives in the
schema. Admins learn about a newly eligible milestone through the outbox (see below), not by polling.

**Consequences:** Coupon codes are random (`SAVE10-` + 8 characters from a 32-letter alphabet without
look-alike characters, about 40 bits) rather than derived from the milestone, so they cannot be guessed. If
`n` is changed by configuration, the next milestone is `last + new n`; earlier milestones are not recomputed.

### Decision: Two-phase checkout, with payment outside the database transaction

**Context:** Checkout must take payment. The first version called the (fake) gateway as the last step *inside*
the checkout transaction. That is correct, but a real provider call would hold the cart, product and coupon
row locks for the whole network round trip. A slow provider would then stall every checkout of a hot product,
and a commit failure after a successful charge would leave money taken with no order.

**Options considered:**
1. Charge inside the transaction (previous version).
2. Fully asynchronous checkout that always returns 202 and lets a worker take payment.
3. A saga with a separate inventory-reservation service.
4. Reserve → charge with no locks held → finalize, in one process, with a reconciler for the gap.

**Choice:** (4). Implemented in `shop/services/checkout.py`:
- **Reserve:** under row locks, validate, take stock, mark the coupon `reserved`, and create the order as
  `pending_payment`. Commit.
- **Charge:** call the provider with the order id as its idempotency key, holding no locks.
- **Finalize:** under the cart and order row locks, either `placed` (redeem the coupon, emit an outbox event)
  or `failed` (return stock, release the coupon, reopen the cart).

A provider timeout leaves the order `pending_payment` and returns 202.

**Why:** Locks are held for milliseconds, never across I/O. (2) gives up the synchronous answer that almost
every checkout can have, and forces every client to poll. (3) is the right shape for a large organisation,
but it is a distributed system for a single database's job. With (4), failures are explicit states:
`failed` keeps an audit trail of declined attempts, and `pending_payment` is a visible, recoverable state
instead of a hidden one.

**Consequences:**
- There is a new order state and a gap (between reserve and finalize) that needs a reconciler (next decision).
- Cart and coupon uniqueness became *partial* unique indexes, because failed attempts must not block a retry.
- The report and milestones count only `placed` orders.
- The payment seam is a `PaymentGateway` protocol with `charge` and `retrieve`. The fake chooses its outcome
  from a test token (`tok_ok`, `tok_decline`, `tok_timeout`, `tok_timeout_after_charge`), so every path can be
  driven from Swagger, the tests and the e2e suite.

### Decision: A Celery beat reconciler for stuck payments

**Context:** If the process dies between reserve and finalize, or the provider times out, an order sits in
`pending_payment` holding stock and possibly a coupon. Nothing in the request path will come back for it.

**Options considered:**
1. Expire pending orders blindly after a timeout.
2. Have the client's retry resolve it.
3. A periodic job that asks the provider what happened.

**Choice:** (3). `reconcile_stuck_payments` runs on Celery beat every `RECONCILE_INTERVAL_SECONDS`. For each
order pending longer than `PAYMENT_PENDING_TIMEOUT_SECONDS`, it calls `gateway.retrieve(order_id)`:
`succeeded` → `finalize(paid=True)`; otherwise → `finalize(paid=False)` releasing stock and coupon.

**Why:**
- Blind expiry (1) would release stock for orders the customer was actually charged for.
- Client retries (2) never come if the client is gone.
- The provider is the source of truth for "was money taken", and the order id is its idempotency key, so the
  lookup is exact. `finalize` locks the order row and acts only on `pending_payment`. So the request thread
  and the reconciler can race on the same order and exactly one takes effect; a test runs that race
  deliberately.
- Beat runs as **exactly one** instance so jobs are not scheduled twice. Every task is idempotent anyway, so
  an accidental second beat costs duplicate work, not corruption.

**Consequences:** Limited stock can be held for up to the timeout plus one interval. The reconciler is only
as good as the provider's lookup (see §8).

### Decision: A transactional outbox for post-checkout side effects

**Context:** Placing an order should trigger work that is not part of the purchase: notifying admins that a
coupon milestone is eligible, and emailing the customer a receipt. Doing it inline slows checkout and couples
its success to unrelated systems. Publishing to a broker directly from the request either loses the message,
if the process dies after commit, or sends it for a transaction that later rolls back.

**Options considered:**
1. Call handlers inline in `finalize()`.
2. Publish to the broker directly after commit.
3. A transactional outbox relayed by workers.

**Choice:** (3). `finalize()` inserts an `OutboxEvent` in the same transaction as the placement (I11).

- **Delivery:** `transaction.on_commit` nudges a Celery `relay_outbox` task, and beat re-runs the relay every
  `OUTBOX_RELAY_INTERVAL_SECONDS` as a safety net for a lost nudge or a broker outage.
- **Claiming:** the relay claims rows with `SELECT … FOR UPDATE SKIP LOCKED`, so N workers drain the outbox in
  parallel without two of them claiming the same event at the same time.
- **Handing off:** the relay *publishes* each event to RabbitMQ (next decision). A row is marked published
  only after the broker confirms it; a failure is recorded (`attempts`, `last_error`) and retried without
  blocking the rest of the batch.

**Why:** It is the standard way to make "state change + message" atomic without distributed transactions:
Postgres is the durable record of every event, and the broker is only how the event travels.

**Consequences:** One more table, which needs pruning (§8). Side effects are eventually consistent, typically
within milliseconds after commit, and at worst within one relay interval.

### Decision: RabbitMQ for tasks and domain events; Redis for cache and rate limits

**Context:** The first version of the outbox relay called every side-effect handler itself, in-process and one
after another. That had three problems:
- One slow or failing side effect delayed all the others.
- Adding a side effect meant changing the relay.
- With N containers there was no way to share out the work per side effect: whoever ran the relay ran every
  handler.

Separately, with more than one API instance, anything kept in process memory (rate-limit counters, the fake
provider's record of charges) is per-instance.

**Options considered:**
1. In-process handlers called by the relay (previous version).
2. Redis Streams with consumer groups.
3. A RabbitMQ topic exchange.
4. Kafka.

**Choice:** (3) for messaging, and Redis kept for shared state.

- **Publishing:** the relay (a Celery task) publishes each outbox event to the durable topic exchange
  `shop.events`. Messages are persistent and use the outbox id as `message_id`. **Publisher confirms** are on:
  the outbox row is marked published only after the broker confirms.
- **Consuming:** each consumer has its own durable queue, bound by routing key:
  - `rewards`: alerts admins when a coupon milestone becomes eligible;
  - `notifications`: emails the order receipt.

  Consumers use manual acks and a prefetch limit. Each queue dead-letters to the exchange `shop.events.dlx`,
  into a per-consumer `<name>.dlq`: a poison message is rejected without requeue and parked there instead of
  looping.
- **Scaling:** consumers run as a scalable `consumer` service (`python manage.py consume_events`);
  `--scale consumer=3` gives competing consumers on every queue.
- **Idempotency:** an inbox table, `ProcessedEvent` with `UNIQUE (consumer, event_id)`, is written in the
  same transaction as the handler's effect. A redelivered message hits the constraint and is acked without
  repeating the effect. Delivery is at-least-once; processing is effectively-once (I13).
- **Celery:** its broker moves to RabbitMQ too (`RABBITMQ_URL`; falls back to `REDIS_URL`, then `memory://` in
  unit tests).
- **Redis stays** as Django's cache. It backs the per-client checkout rate limit (`CHECKOUT_RATE_LIMIT`,
  default 120/min, `429 RATE_LIMITED` with `Retry-After`) and the fake provider's charge records, so the web
  process and the workers see the same "provider". It also holds the `rewards` consumer's per-milestone alert
  key (`SET NX`): the inbox de-duplicates per *event*, but several different orders can observe the same
  eligible milestone, so without it admins would get one alert per order until a coupon is generated.

**Why:**
- **Why messaging at all:** each side effect becomes an independent consumer with its own queue, its own
  failure handling and its own scaling. Adding one (analytics, ERP) means adding a queue binding; the relay
  and checkout stay unchanged.
- **Why not Kafka (4):** its strengths (ordering, replay, long retention) are not needed at this scale, and it
  is much heavier to operate.
- **Why not Redis Streams (2):** workable, but dead-lettering, per-queue routing and publisher confirms are
  built into RabbitMQ and would have to be hand-built on Streams.
- **Why a shared rate limit:** a per-process limit multiplies by the number of instances and is easy to get
  around. Rate limiting checkout is also what makes the roughly 40-bit coupon codes impractical to
  brute-force.
- **What neither system guards:** **no invariant depends on RabbitMQ or Redis.** Losing RabbitMQ delays side
  effects, because the outbox keeps them in Postgres until the broker is back. Losing Redis loses rate
  limits. Neither can oversell or double-redeem.

**Consequences:**
- One more stateful service, and two brokers' worth of infrastructure (§8).
- Unit tests use kombu's in-memory transport, which has no dead-letter exchanges, so dead-lettering is
  covered only against real RabbitMQ (e2e and documentation).
- RabbitMQ's management UI is available at http://localhost:15672 (guest/guest).
- `GET /api/admin/events` reports outbox state (`unpublished`, `published`, `failing`) and processed counts per
  consumer, so a stuck pipeline is visible.

### Decision: Set-quantity `PUT` instead of increment `POST`

**Context:** Cart edits are retried too.

**Choice:** `PUT /carts/{id}/items/{product_id} {"quantity": n}` creates or replaces the line (201/200);
`DELETE` removes it. Quantity 0 is a validation error; deletion is explicit.

**Why:** An "add 1" `POST` double-counts on retry. Absolute quantities are naturally idempotent and match what a
cart UI shows.

### Decision: One error shape with stable codes

**Context:** Errors must be distinguishable and useful to an API client.

**Choice:** Always `{"error": {"code", "message", "details"}}`. Clients branch on `code`; `details` carries
what is needed to recover (shortage lines, the existing `order_id`, both subtotals, milestone counts). Status
mapping:

- **400**: malformed or invalid input (`VALIDATION_ERROR` with per-field messages, `MALFORMED_REQUEST`).
- **402**: `PAYMENT_DECLINED`. The cart is reopened and a retry is allowed.
- **404**: the resource in the URL does not exist (`CART_NOT_FOUND`, `PRODUCT_NOT_FOUND`, `ORDER_NOT_FOUND`,
  `ITEM_NOT_IN_CART`).
- **409**: the request conflicts with current state and may succeed after that state changes
  (`INSUFFICIENT_STOCK`, `COUPON_ALREADY_REDEEMED`, `PRICE_CHANGED`, `CART_NOT_OPEN`,
  `CART_ALREADY_CHECKED_OUT`, `NO_ELIGIBLE_MILESTONE`).
- **422**: well-formed but semantically unusable (`CART_EMPTY`, `COUPON_INVALID`, `PRODUCT_UNAVAILABLE`).
  An unknown coupon is 422, not 404, because the URL's resource (the cart) exists.
- **429**: `RATE_LIMITED`, with `Retry-After`.
- **500**: `INTERNAL_ERROR`, always JSON.
- **202** is not an error: it signals that the payment outcome is still pending.

**Alternatives:** RFC 7807 `problem+json`. It is equivalent in substance; I chose a smaller custom shape
that Swagger documents per endpoint with an example for each code.

### Decision: Report from a single snapshot

**Context:** The report runs several aggregate queries while orders may be committing.

**Choice:** One transaction at `REPEATABLE READ READ ONLY`, counting only `placed` orders.

**Why:** Under the default `READ COMMITTED`, each query sees a different snapshot, so an order committed
between "sum of orders" and "coupons redeemed" would make the report fail to reconcile. Repeatable read gives
all queries one snapshot, and `READ ONLY` makes "repeated requests must not mutate state" enforced, not just
intended. Pending orders are reported separately (`orders_pending_payment`, `coupons.reserved`) rather than
counted as revenue.

## 4. Transactions, concurrency and idempotency

All write paths use PostgreSQL at `READ COMMITTED` with explicit row locks, always taken in the order
**cart → order → products (by id) → coupon**.

```
checkout(cart, coupon?, expected_subtotal?, payment_token?)
 ── 1. reserve ─────────────────────────────── transaction ──
  SELECT cart FOR UPDATE                     serializes retries and edits of this cart
   └─ has a live order → same coupon? replay (200 placed / 202 pending) : 409
  load items; empty → 422
  SELECT products … ORDER BY id FOR UPDATE   fixed lock order → no deadlocks
  inactive → 422; any short line → 409 listing every short line
  snapshot lines and subtotal; expected_subtotal mismatch → 409 PRICE_CHANGED
  SELECT coupon FOR UPDATE; unknown → 422; not available → 409
  stock −= q; INSERT order (pending_payment) and lines; coupon → reserved; cart → checked_out
 COMMIT
 ── 2. charge ──────────────────────────────── no transaction, no locks ──
  provider.charge(total, idempotency_key = order.id)
   ├─ declined     → finalize(failed) → 402
   ├─ timeout      → leave pending     → 202   (the reconciler settles it later)
   └─ ok           → finalize(placed)  → 201
 ── 3. finalize ────────────────────────────── transaction ──
  SELECT cart, order FOR UPDATE; order not pending → no-op (already settled)
  placed: coupon → redeemed; INSERT outbox event
  failed: SELECT products FOR UPDATE; stock += q; coupon → available; cart → open
 COMMIT
```

- **Reconciler** (beat): for each order pending longer than the timeout, `provider.retrieve(order.id)`, then
  the same `finalize`. The request and the reconciler can race, and the order row lock plus the status check
  make exactly one of them take effect.
- **Cart edits** lock the same cart row, so an edit racing a checkout is either included in the order or
  rejected with `409 CART_NOT_OPEN`; it is never silently dropped.
- **Admin product edits** lock the product row, so they serialize with checkouts consuming that product.
- **Coupon generation** relies on `UNIQUE (milestone)` plus a re-evaluating retry.
- **Outbox relay** claims events with `FOR UPDATE SKIP LOCKED`, so workers never block each other. It
  publishes to RabbitMQ with publisher confirms, and marks a row published only after the broker confirms.
- **Consumers** ack manually after their transaction commits. The inbox `UNIQUE (consumer, event_id)` turns a
  redelivery into a no-op, and a poison message is dead-lettered instead of redelivered forever.
- **Idempotency:** checkout is keyed by the cart; the provider call is keyed by the order id; cart edits use
  absolute quantities; Celery tasks are idempotent and use `acks_late`, so a task lost with its worker is
  redelivered; reads have no side effects.

## 5. Money and rounding

- Every amount is an integer number of **cents** (`PositiveBigIntegerField`). No floats are parsed or
  produced; the API rejects `2.5` and `"2"` where integers are expected.
- `line_total = unit_price × quantity`; `subtotal = Σ line_total`.
- `discount = round_half_up(subtotal × percent / 100)` computed as `(subtotal × percent + 50) // 100` in exact
  integer arithmetic, then capped at the subtotal. Percent is an integer between 1 and 100, validated at startup.
- `total = subtotal − discount ≥ 0`, enforced by a DB `CHECK`.
- The discount applies once to the subtotal, not per line, so there is exactly one rounding step and the result
  is deterministic. Spreading the discount across lines (needed for partial refunds) is deferred.
- A single implicit currency.

## 6. Implemented vs. intentionally deferred

**Implemented:**
- Everything in the brief's API list.
- Two-phase checkout with payment outside the transaction, and a Celery beat reconciler for stuck payments.
- A transactional outbox, relayed by horizontally scalable Celery workers to a RabbitMQ topic exchange. Each
  consumer (`rewards`, `notifications`) has its own durable queue, a dead-letter queue, and inbox-based
  idempotency, and runs as a scalable `consumer` service. `GET /api/admin/events` shows the pipeline's state.
- A Redis-backed shared cache and per-client checkout rate limiting.
- A `/api/health` endpoint, an nginx load balancer in front of scalable `api` replicas, a one-shot
  `migrate` service, request-id/instance headers for correlating logs, and timestamps taken from the
  database clock (§7).
- An admin product edit endpoint (to exercise price and stock changes) and a coupon list.
- Swagger/ReDoc and a committed `openapi.yaml`, Docker Compose with `api`, `worker`, `beat`, `db` and
  `redis`, and an idempotent seed.
- An integration test suite with mutation-checked race tests (§1), and a black-box e2e suite against the
  running stack.

**Deferred:**
- Authentication and authorization; `/api/admin/*` is the boundary where they would go.
- Customer identity, so coupons are bearer codes not tied to a customer.
- Coupon expiry, minimum order value and per-customer limits.
- Cart-level stock reservations and cart expiry.
- Order cancellation and refunds, which would raise new questions: does a refunded order still count toward
  a milestone? I would say yes, since it was successfully placed.
- `lock_timeout` / `statement_timeout`, and retry on serialization or deadlock errors.
- A generic `Idempotency-Key` table for endpoints without a natural key.
- Outbox pruning, pagination on list endpoints, multi-currency, tax and shipping.
- Relative stock adjustments for admins: `PATCH stock` sets an absolute value, so an admin working from a
  stale number can overwrite a concurrent sale's effect.

## 7. Multiple instances and production scale

The compose stack runs the topology for real: an nginx `lb` in front of `--scale api=3` replicas (with no
host port of their own), `--scale worker=3` Celery workers, one `beat`, Postgres and Redis. The e2e suite
asserts that requests are spread across at least two replicas.

### Problems that only appear with N containers, and how each is solved

| # | Problem with N containers | Solution | Status |
| --- | --- | --- | --- |
| 1 | In-process locks and counters don't coordinate across containers | Every invariant lives in Postgres row locks and constraints (§1); nothing correctness-critical is held in process memory | implemented |
| 2 | A retry lands on a different container than the original request | The cart row lock plus the partial unique index `one_live_order_per_cart`: whichever container gets the retry sees the live order and replays it | implemented |
| 3 | Per-process rate limits are bypassed by spreading requests across containers | Rate-limit counters live in the shared Redis cache | implemented |
| 4 | A container crashes mid-checkout, leaving stock and a coupon held | Beat reconciler, with the payment provider (keyed by order id) as the source of truth | implemented |
| 5 | Scheduled jobs run once per container | Exactly one `beat`; tasks are idempotent; workers share load through `SKIP LOCKED` instead of a schedule | implemented |
| 5b | Side effects can't be shared out across containers, and one slow side effect blocks the rest | Every consumer has its own RabbitMQ queue; `--scale consumer=N` adds competing consumers on every queue; the inbox table makes redelivery after a crash harmless | implemented |
| 6 | Every container runs migrations and seed at boot, and they race | A one-shot `migrate` compose service; `api`, `worker` and `beat` wait on `service_completed_successfully` | implemented |
| 7 | Clock skew between containers makes "pending for more than N minutes" depend on which container wrote the row | `Order.created_at` uses a database-side default (`db_default=Now()`), and the reconciler computes its cutoff with the database's `NOW()`: one clock | implemented |
| 8 | No single entry point | An nginx `lb` service re-resolves Docker DNS and round-robins across the `api` replicas; `/api/health` is there for load-balancer and orchestrator health checks | implemented |
| 9 | Logs from N containers cannot be correlated | Middleware sets `X-Request-ID` (echoes the caller's or nginx's id, otherwise generates one) and `X-Instance` (hostname) on every response, and includes the request id in log lines | implemented |
| 10 | Database connections multiply: containers × gunicorn workers × threads, plus Celery concurrency | Persistent connections (`conn_max_age=60`, `conn_health_checks`). The load test found the original `conn_max_age=0` opened a Postgres backend per request (4,342 sessions for 2,923 requests); the fix took one replica from 217 to 398 RPS and three replicas from 74 to 323 RPS (`load/results/SUMMARY.md`). PgBouncer in transaction mode is the next step and is compatible because every lock is transaction-scoped | implemented (PgBouncer deferred) |
| 11 | Rolling deploys run old and new code side by side | Migrations must be backward-compatible (expand, then contract); gunicorn graceful timeout; Celery `acks_late` redelivers tasks from killed workers | documented |

**Also true:**
- **No lock is held across network I/O,** because payment happens between transactions.
- **Workers and consumers scale horizontally.** Outbox relay throughput grows with the worker count, and side
  effect throughput with the consumer count, each without coordination.

**What I would change at larger scale:**
1. **Hot items.** Use a conditional atomic decrement (`UPDATE … WHERE stock >= q`, per line in id order)
   instead of `SELECT … FOR UPDATE`, which shortens lock hold time. For flash sales, pre-split stock into
   buckets, or put a Redis-counter admission gate in front of the database check. The database stays the
   arbiter.
2. **Timeouts and retries.** `lock_timeout` and `statement_timeout`, a bounded retry on deadlock or
   serialization errors at the transaction boundary, and metrics on lock wait time.
3. **Queues.** Separate Celery queues per task type (payments reconciliation vs. outbox relay), so one backlog
   cannot delay money-related work. Autoscale workers and consumers on queue depth and outbox lag, both of
   which RabbitMQ and `/api/admin/events` expose.
4. **Scheduler high availability.** A lock-backed scheduler (for example RedBeat, or a database lease) so a
   standby beat can take over.
5. **Idempotency keys.** An `Idempotency-Key` table (key, request hash, response, TTL) for endpoints without a
   natural key, starting with admin coupon generation.
6. **Reporting.** Keep reading from a primary snapshot, or maintain aggregates in the same transaction as
   finalize (a ledger table). Lagging read replicas break reconciliation, so I would only use them for
   dashboards that tolerate staleness.
7. **Rewards bookkeeping.** Replace `COUNT(*)` over placed orders with a counter updated in finalize, once
   order volume makes the count expensive.
8. **Broker high availability.** Quorum queues on a 3-node RabbitMQ cluster, and delayed retry with backoff
   (a per-queue TTL plus a retry exchange) before dead-lettering. Kafka only if we need event replay or
   long retention for many downstream systems.

## 8. Known weaknesses I would raise myself

- **The reconciler treats the provider's `not_found` as "never charged".** Real providers can briefly report
  nothing for a charge that is still processing. Production needs a grace period, a `processing` state, and a
  final check before releasing stock.
- **Pending orders hold limited stock** for up to `PAYMENT_PENDING_TIMEOUT_SECONDS` plus one reconcile
  interval. On a 3-unit product, a few lost responses can make it look sold out for a minute.
- **Admin coupon generation is not idempotent across retries.** If two milestones are pending and an admin's
  request times out after committing, a retry creates the *second* coupon. That stays correct (each milestone
  once), but it may not be what the admin intended.
- **The outbox table grows forever.** Published events need a pruning job.
- **A single beat is a single point of failure for scheduling.** If it is down, stuck payments and missed
  nudges wait. Tasks are idempotent, so running a second beat is safe but wasteful; real high availability
  needs a scheduler lock.
- **Hot-row serialization:** every checkout containing `lamp-limited` waits in line on one row.
- **The price guard is opt-in.**
- **The integration tests use the in-memory cache, not Redis, and kombu's in-memory transport, not
  RabbitMQ.** Shared counters, publisher confirms and routing are covered only by the e2e suite, and
  dead-lettering (which the in-memory transport lacks) only against real RabbitMQ.
- **The dead-letter queues have no automated replay tool.** Parked messages need a manual shovel or
  re-publish.
- **No delayed retry with backoff before dead-lettering.** A transient failure goes straight to the DLQ; the
  fix is a per-queue TTL plus a retry exchange.
- **Two brokers' worth of infrastructure** (Redis and RabbitMQ) is more to operate than one. It is a
  deliberate trade (§3), but a real cost for a small team.

## 9. How I used AI tools

I used Claude Code heavily. I chose the stack (Django/DRF/Postgres, the same conventions as another backend of
mine), the scope and the priorities. The AI generated most of the code, tests and documentation, and ran the
test suites, end-to-end tests and load tests. My job was steering: deciding what to build, overriding its
recommendations where I disagreed, and requiring every guarantee to be shown by a test that can fail.

**Where I redirected the AI:**

1. **Scaling infrastructure.** The AI's first recommendation was not to add Celery, Redis or a queue, because
   every operation finished inside the request. I disagreed: I wanted the design to show how it runs across many
   containers. Rather than bolt the tools on, we tied each one to a real gap:
   - payment moved out of the database transaction, with a Celery beat reconciler for lost payment responses;
   - a transactional outbox;
   - Redis-backed rate limits that hold across instances;
   - a migrate job, a database clock, and request IDs for multi-container problems.
2. **RabbitMQ.** The AI pushed back again (Redis was already the broker, and the outbox made broker
   durability less critical). I asked for it anyway. The useful result was a better design, not just another
   service: side effects became independent consumers, each with its own queue, dead-letter queue, horizontal
   scaling and inbox de-duplication.
3. **Load testing.** I asked for proof under many concurrent users. The first run showed 3 API replicas
   running 3× *slower* than 1. The cause was a default the AI had chosen: a new Postgres connection for every
   request. Fixing it took one replica from 217 to 398 RPS and three from 74 to 323 RPS, with every invariant
   holding (`load/results/SUMMARY.md`).

**Defects in AI-generated code, caught by tests and mutation checks during development:**

4. **A concurrency test that could not fail.** The first coupon race test put all competing carts on the same
   product. With the coupon lock removed, it still passed, because the product lock serialized the checkouts.
   It now uses distinct products. Since then, every lock and guard is mutation-checked (§1).
5. **Payment ordering.** The first draft charged payment *before* the stock, order and coupon writes, so a
   failure in our own writes could happen after money moved. The charge moved to the last step before commit,
   then out of the transaction entirely.
6. **Snapshot isolation.** The report issued `SET TRANSACTION ISOLATION LEVEL` unconditionally, which fails
   inside an outer transaction. It now sets isolation only when it owns the transaction.
7. **Outbox batch poisoning.** The first relay ran handlers inside the batch transaction, so one database
   error would abort the whole batch. A savepoint fixed it, and later the relay stopped running handlers at
   all (item 2).
8. **Event publishing.** The first RabbitMQ publisher passed a dict while declaring it pre-serialized JSON.
   The unit tests and the e2e fan-out test both caught it before it shipped.
9. **Rejected:** SQLite for tests. It ignores `SELECT … FOR UPDATE`, so the race tests would pass with or without
   the locks.

## 10. With two more hours, I would look first at

1. `lock_timeout` plus a bounded retry on deadlock or serialization errors, with a test that holds a lock to
   prove the timeout surfaces as a clean 503/409 rather than a hang.
2. A randomized stress test: N threads issuing random checkouts (including declines and timeouts), coupon uses,
   admin stock edits and coupon generations, with the reconciler running. After each round, assert that the
   report reconciles with orders and that `initial stock − Σ sold − Σ held by pending = current stock` for
   every product.
3. A grace period and a `processing` state in the reconciler, before treating `not_found` as never charged.
4. Idempotency for admin coupon generation, and an outbox pruning job on beat.
