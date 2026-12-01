# Design decisions

This document explains what the service guarantees, where each guarantee is enforced, and the trade-offs
behind it. Code references are relative to the repository root.

## 1. System invariants and where they are enforced

The approach throughout is **"lock for a good error, constrain for a guarantee."** Application code takes row
locks so a conflict becomes a clear 409. A database constraint backs each invariant, so a bug in the
application code turns into a failed transaction (500) rather than corrupt data.

| # | Invariant | Enforced by (application) | Backstop (database) |
| --- | --- | --- | --- |
| I1 | Stock never goes below zero, so we never sell more than we have | `checkout()` locks the cart's product rows `FOR UPDATE` (sorted by id), re-checks stock, then decrements | `CHECK (stock >= 0)` on `Product` |
| I2 | A cart produces at most one order | `checkout()` locks the cart row first; a checked-out cart goes to the replay path | `UNIQUE (order.cart_id)` |
| I3 | A coupon is redeemed at most once | coupon row locked `FOR UPDATE` inside checkout; status checked under lock | `UNIQUE (order.coupon_id)` |
| I4 | At most one coupon per milestone | `generate_coupon()` computes the next milestone and re-evaluates on conflict | `UNIQUE (coupon.milestone)` |
| I5 | A failed checkout has no side effects (stock, coupon, cart state) | the whole checkout is one transaction; payment is the last step before commit | atomicity |
| I6 | `total = subtotal − discount`, `0 ≤ total ≤ subtotal` | `money.percent_discount` caps the discount at the subtotal | `CHECK (total = subtotal − discount)` plus unsigned columns |
| I7 | An order explains itself forever | `OrderLine` stores product name, unit price, quantity and line total; `Order` stores subtotal, discount %, discount and total | `PROTECT` foreign keys, so products with orders cannot be deleted |
| I8 | A checked-out cart cannot change | every cart mutation locks the cart row and requires `status = open` | — |
| I9 | Invalid quantities and products never enter a cart | `StrictIntegerField` (JSON integers only, 1–100); product must exist and be active | `CHECK (quantity >= 1)`, `UNIQUE (cart, product)` |
| I10 | The report reconciles and has no side effects | all report queries run in one `REPEATABLE READ READ ONLY` transaction | read-only transaction |

**Verifying the tests can fail.** I removed each lock in turn and re-ran `test_concurrency.py`:

- Without the product lock: both oversell tests fail.
- Without the cart lock: the concurrent-retry and edit-vs-checkout tests fail. The unique cart constraint
  turns the race into 500s instead of replays.
- Without the coupon lock: the coupon race test fails with `{500: 5, 201: 1}`. The unique constraint still
  prevented a double redemption, but losers got 500 instead of `409 COUPON_ALREADY_REDEEMED`.

The first version of the coupon test did **not** fail without the coupon lock. See §9.

## 2. Ambiguities and the semantics I chose

| Question | Choice |
| --- | --- |
| Which orders count toward the "every n-th order" milestone? | Every successfully placed order, including orders that used a coupon. Failed checkouts never count. |
| Is a coupon issued automatically on the n-th order? | No. The brief says an administrator *requests* generation. The n-th order makes a milestone *eligible*; `POST /api/admin/coupons` creates the coupon. |
| If several milestones passed without a request? | Each call rewards the **oldest** unrewarded milestone; nothing is lost and no milestone is rewarded twice. `milestones.unrewarded_milestones` in the response and report shows the backlog. |
| Who may use a coupon? | Anyone with the code: there is no customer identity in scope. One redemption total. |
| Does a coupon expire? | No (deferred). |
| What does x% apply to? | The order subtotal (sum of line totals). No shipping or tax exists. |
| Can a coupon be combined with another? | No: one coupon per checkout. |
| Is the coupon code case-sensitive? | No. It is trimmed and upper-cased before lookup. |
| Price changes after add-to-cart | The cart has **no price of its own**: it always shows, and checkout always charges, the current price. To make sure a customer is never charged an amount they did not see, checkout accepts an optional `expected_subtotal_cents`; a mismatch is `409 PRICE_CHANGED` with both values. |
| Stock changes after add-to-cart | Add-to-cart checks stock as early feedback but **does not reserve** it. `GET /carts/{id}` flags lines with `issue: INSUFFICIENT_STOCK / PRODUCT_UNAVAILABLE`. Checkout re-checks under lock and fails the whole order (no partial orders), listing every short line. |
| Product deactivated after add-to-cart | Checkout fails with `422 PRODUCT_UNAVAILABLE`; the customer removes the line. |
| Retry of a checkout with a *different* body | Not a retry. If the cart is already checked out and the coupon differs, the result is `409 CART_ALREADY_CHECKED_OUT` with the existing `order_id`. |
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
4. `SELECT … FOR UPDATE` row locks in a fixed order.

**Choice:** (4) on PostgreSQL, with constraints as a second line of defence.

**Why:** A process mutex (1) proves nothing about the real failure mode, which is several processes
sharing one database. Optimistic locking (2) needs retry loops and behaves badly on a hot limited-stock
product, where most attempts conflict. (3) is excellent for a single product, but a cart touches several
products *and* a coupon, and all of them must succeed or fail together. Row locks make the whole check-then-act
sequence atomic and are easy to explain. Lock order is fixed (cart → products sorted by id → coupon) so two
checkouts cannot deadlock. All coordination lives in the database, so the design already works with several app
processes; the gunicorn smoke test used 2 workers.

**Consequences:** Checkouts that share a product serialize on its row, which caps throughput on hot items
(see §8). Tests need a real Postgres; SQLite silently ignores `FOR UPDATE`, so it would make the concurrency
tests meaningless.

### Decision: The cart is the idempotency key for checkout

**Context:** Clients retry checkout after timeouts. A retry must not create a second order or decrement stock twice.

**Options considered:**
1. A Stripe-style `Idempotency-Key` header with a keys table storing the request hash and cached response.
2. Use the cart: the client already holds an id that identifies exactly one purchase intent.

**Choice:** (2). `POST /carts/{id}/checkout` on a checked-out cart with the same coupon returns the original
order (`200`, `Idempotent-Replay: true`); a different coupon gets `409 CART_ALREADY_CHECKED_OUT` with
`order_id`. Concurrent duplicates queue on the cart lock, and all but the first see the checked-out cart.

**Why:** "A cart must not be checked out more than once" already makes the cart a natural key. Adding a
separate key would allow two keys for one cart and need its own rules for that case. Failed attempts leave
no record, so retrying after fixing the cart (for example, lowering a quantity) works without a new key.

**Consequences:** The replay comparison only looks at the coupon code, the only input that changes the outcome;
`expected_subtotal_cents` is a first-attempt guard and is ignored on replay. Endpoints without a natural key
(notably admin coupon generation, see §8) are not idempotent across retries.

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

**Choice:** Check on add, enforce under lock at checkout.

**Why:** Reservations would let abandoned carts lock up the limited-stock product and need expiry, release and a
background job, which is out of proportion for the timebox. The invariant that matters (never oversell) is
enforced at the single point where stock is actually consumed.

**Consequences:** A customer can see "in stock" and then get `409 INSUFFICIENT_STOCK` at checkout. The cart
view's `issue` field and the error's per-line `requested`/`available` details make that recoverable.

### Decision: Explicit, race-safe milestone coupon generation

**Context:** Every n-th order makes one coupon available; the admin requests it; it must never be generated twice.

**Options considered:**
1. Issue automatically inside the n-th checkout.
2. An admin endpoint guarded by a lock on a singleton row.
3. An admin endpoint guarded by `UNIQUE (milestone)`.

**Choice:** (3). Milestones are absolute order counts (n, 2n, …); the next milestone is
`max(milestone) + n`, eligible when `orders_placed ≥ next`. On a unique violation the request retries once
and re-evaluates against the newly committed state, so concurrent admins get one 201 and the rest
`409 NO_ELIGIBLE_MILESTONE`.

**Why:** (1) contradicts "an administrator can request coupon generation" and couples checkout latency to
rewards. (3) has no extra lock and no lock-ordering interaction with checkout, and the guarantee lives in the
schema.

**Consequences:** Coupon codes are random (`SAVE10-` + 8 characters from a 32-letter alphabet without
look-alike characters, about 40 bits) rather than derived from the milestone, so they cannot be guessed. If `n` is changed by configuration, the next milestone is
`last + new n`; earlier milestones are not recomputed.

### Decision: A fake payment gateway behind an interface, called last inside the transaction

**Context:** No real payments, but a checkout should be able to fail after validation, and that failure must
not lose the coupon or stock.

**Options considered:** Treat checkout as paid (no abstraction) vs. a small `PaymentGateway` protocol with a
fake.

**Choice:** `PaymentGateway` with `FakePaymentGateway` (always approves) and `DecliningPaymentGateway` (tests).
The charge is the **last step before commit** and receives the order id as the provider's idempotency key.

**Why:** The seam makes the "failure after validation" path testable: `test_failed_payment_leaves_coupon_stock_and_cart_untouched`.
Running it last means any failure in our own writes happens before money moves.

**Consequences:** A real gateway must **not** be called while holding row locks: a slow provider would hold up
every checkout of that product, and a commit failure after a successful charge would need reconciliation. The
production shape is in §7.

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
- **404**: the resource in the URL does not exist (`CART_NOT_FOUND`, `PRODUCT_NOT_FOUND`, `ORDER_NOT_FOUND`, `ITEM_NOT_IN_CART`).
- **409**: the request conflicts with current state and may succeed after that state changes
  (`INSUFFICIENT_STOCK`, `COUPON_ALREADY_REDEEMED`, `PRICE_CHANGED`, `CART_NOT_OPEN`,
  `CART_ALREADY_CHECKED_OUT`, `NO_ELIGIBLE_MILESTONE`).
- **422**: well-formed but semantically unusable (`CART_EMPTY`, `COUPON_INVALID`, `PRODUCT_UNAVAILABLE`).
  An unknown coupon is 422, not 404, because the URL's resource (the cart) exists.
- **402**: `PAYMENT_DECLINED`.
- **500**: `INTERNAL_ERROR`, always JSON.

**Alternatives:** RFC 7807 `problem+json`. It is equivalent in substance; I chose a smaller custom shape
that Swagger documents per endpoint with an example for each code.

### Decision: Report from a single snapshot

**Context:** The report runs several aggregate queries while orders may be committing.

**Choice:** One transaction at `REPEATABLE READ READ ONLY`.

**Why:** Under the default `READ COMMITTED`, each query sees a different snapshot, so an order committed
between "sum of orders" and "coupons redeemed" would make the report fail to reconcile. Repeatable read gives
all queries one snapshot, and `READ ONLY` makes "repeated requests must not mutate state" enforced, not just
intended. Product names come from the current catalogue; quantities and revenue come from order-line snapshots.

## 4. Transactions, concurrency and idempotency

All write paths use PostgreSQL at `READ COMMITTED` with explicit row locks:

```
checkout(cart, coupon?, expected_subtotal?)                 one transaction
  1. SELECT cart FOR UPDATE                                 serializes retries and edits of this cart
     └─ already checked out → same coupon? replay 200 : 409
  2. load items; empty → 422
  3. SELECT products WHERE id IN (...) ORDER BY id FOR UPDATE   fixed lock order → no deadlocks
  4. inactive → 422; any short line → 409 listing every short line
  5. snapshot lines and subtotal; expected_subtotal mismatch → 409 PRICE_CHANGED
  6. SELECT coupon FOR UPDATE; unknown → 422; redeemed → 409
  7. UPDATE stock = stock − q; INSERT order and lines; mark coupon redeemed; mark cart checked_out
  8. payment.charge(total, idempotency_key=order.id)        decline → raise → full rollback
COMMIT
```

- **Cart edits** lock the same cart row, so an edit racing a checkout is either included in the order or
  rejected with `409 CART_NOT_OPEN`; it is never silently dropped (`test_cart_edit_racing_checkout…`).
- **Admin product edits** lock the product row, so they serialize with checkouts consuming that product.
- **Coupon generation** relies on `UNIQUE (milestone)` plus a re-evaluating retry.
- **Idempotency:** checkout is keyed by the cart (§3). Cart edits use absolute quantities. Reads (cart,
  order, report) have no side effects.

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

**Implemented:** everything in the brief's API list. Also an admin product edit endpoint (to exercise price
and stock changes), a coupon list, Swagger/ReDoc and a committed `openapi.yaml`, Docker Compose, an idempotent
seed, and 42 tests. Those tests include six multi-threaded race tests that I mutation-checked (§1).

**Deferred:**
- Authentication and authorization; `/api/admin/*` is the boundary where they would go.
- Customer identity, so coupons are bearer codes not tied to a customer.
- Coupon expiry, minimum order value and per-customer limits.
- Stock reservations and cart expiry.
- Order cancellation and refunds, which would raise new questions: does a refunded order still count toward
  a milestone? I would say yes, since it was successfully placed.
- Payments outside the transaction (§7).
- `lock_timeout` / `statement_timeout`, and retry on serialization or deadlock errors.
- Pagination on list endpoints, rate limiting (coupon codes can be guessed by brute force without it),
  multi-currency, tax and shipping.
- Relative stock adjustments for admins: `PATCH stock` sets an absolute value, so an admin working from a
  stale number can overwrite a concurrent sale's effect.

## 7. Multiple instances and production scale

**Already true:** the app servers hold no state, and every invariant is enforced in PostgreSQL by locks and
constraints, so any number of instances behind a load balancer keep the same guarantees. The gunicorn smoke
test with two worker processes sold exactly 3 of 3 limited lamps out of 20 concurrent checkouts. Locks are
held only within a transaction, so PgBouncer in transaction mode is compatible.

**What I would change:**
1. **Move payment out of the database transaction.**
   - Transaction 1: validate, decrement stock, mark the coupon *held*, create an order `PENDING_PAYMENT`. Commit.
   - Call the payment provider with the order id as its idempotency key.
   - Transaction 2: mark the order `PLACED`, or release stock and coupon and mark it `FAILED`.
   - A sweeper resolves orders stuck in `PENDING` by asking the provider for the payment status.
   - The milestone counts only `PLACED` orders.
2. **Hot items.** Use a conditional atomic decrement (`WHERE stock >= q`) per line in id order instead of
   `SELECT … FOR UPDATE`, which shortens lock hold time. For flash sales, move to a reservation/token model
   (pre-split stock buckets or a Redis counter reconciled to the database).
3. **Generic idempotency.** Add an `Idempotency-Key` table (key, request hash, response, TTL) for endpoints
   without a natural key, starting with admin coupon generation.
4. **Timeouts and retries.** Set `lock_timeout`, retry on deadlock or serialization errors at the
   transaction boundary, and add observability on lock wait time.
5. **Reporting.** Keep reading from a primary snapshot, or maintain aggregates in the same transaction as the
   order (a ledger table). Avoid reading lagging replicas, which break reconciliation.
6. **Rewards as events.** Use an outbox row written in the checkout transaction, and a consumer that makes
   milestones eligible and notifies admins, rather than `COUNT(*)` over orders.

## 8. Known weaknesses I would raise myself

- **Admin coupon generation is not idempotent across retries.** If two milestones are pending and an admin's
  request times out after committing, a retry creates the *second* coupon. That stays correct (each milestone
  once), but it may not be what the admin intended. Fix: an `Idempotency-Key`, or `POST /admin/milestones/{m}/coupon`.
- **The fake payment runs inside a transaction holding row locks** (acceptable only because it is in-process).
- **Hot-row serialization:** every checkout containing `lamp-limited` waits in line on one row.
- **The price guard is opt-in.**

## 9. How I used AI tools

> **Note for the candidate:** rewrite this section in your own words before submitting. It must be your account.

I used Claude Code as a pair programmer: it scaffolded the Django project from the conventions of another
project of mine, drafted the services, tests and this document, and ran the suite. I reviewed every file and
ran the system myself. Places where the AI output was wrong or weak, and was corrected:

1. **A concurrency test that could not fail.** The first coupon race test put all six competing carts on the
   same product. I removed the coupon lock to check the test could fail, and it still passed: the product row
   lock serialized the checkouts and masked the bug. The test now uses a distinct product per cart, so the coupon
   is the only contended row. Without the lock it fails with `{500: 5, 201: 1}`. This is why §1 lists a
   mutation check for every lock.
2. **Payment ordering.** The first draft charged payment *before* the stock, order and coupon writes, so a
   failure in our own writes could happen after money moved. It was moved to the last step before commit.
3. **Snapshot isolation in the report.** The draft issued `SET TRANSACTION ISOLATION LEVEL` unconditionally. It
   failed in tests, where the call runs inside an outer transaction (PostgreSQL only allows it as the first
   statement). It now sets isolation only when it owns the transaction, and the reconciliation test runs
   with real transactions so the production path is covered.
4. **Rejected:** SQLite for tests "for simplicity". SQLite ignores `SELECT … FOR UPDATE`, so the race tests
   would pass whether or not the locks existed.

## 10. With two more hours, I would look first at

1. Moving payment out of the transaction with a `PENDING_PAYMENT` state (§7.1). It is the largest gap between
   this design and production.
2. A randomized stress test: N threads issuing random checkouts, coupon uses, admin stock edits and coupon
   generations, asserting after each round that `report` reconciles with `orders` and that
   `initial stock − Σ sold = current stock` for every product.
3. `lock_timeout` plus a bounded retry on deadlock or serialization errors, with a test that holds a lock to
   prove the timeout surfaces as a clean 503/409 rather than a hang.
4. Idempotency for admin coupon generation.
