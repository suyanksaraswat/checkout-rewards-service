# Checkout & Rewards Service

Backend for a small store: carts, retry-safe checkout, orders with price snapshots, "every n-th order earns
an x% coupon" rewards, and an admin report. Django 5.2 + Django REST Framework + PostgreSQL 16.

Design reasoning, invariants and trade-offs are in **[DECISIONS.md](DECISIONS.md)**.

## Run it

Requires Docker.

```bash
docker compose up --build          # API on http://localhost:8000, Postgres on localhost:5433
```

On start the container runs migrations and seeds six products (idempotent). Then open:

| What | URL |
| --- | --- |
| Swagger UI (try every endpoint) | http://localhost:8000/api/docs/ |
| ReDoc | http://localhost:8000/api/redoc/ |
| OpenAPI 3 document | http://localhost:8000/api/schema/ (also committed as [`openapi.yaml`](openapi.yaml)) |

Configure the reward rule with environment variables (defaults shown):

```bash
COUPON_EVERY_N_ORDERS=5 COUPON_PERCENT_OFF=10 docker compose up --build
```

### Local development without the API container

Requires [uv](https://docs.astral.sh/uv/) and Docker (for Postgres only).

```bash
make db        # start Postgres on :5433
make run       # migrate, seed, runserver on :8000
make test      # full test suite against Postgres
make openapi   # regenerate openapi.yaml (fails on any schema warning)
```

Tests need Postgres on purpose: the concurrency tests depend on real row locks, which SQLite does not provide.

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
| `POST /api/carts/{id}/checkout` `{"coupon_code"?, "expected_subtotal_cents"?}` | Place the order | 201 placed / **200 replay** (header `Idempotent-Replay: true`) | 409 `INSUFFICIENT_STOCK`, `COUPON_ALREADY_REDEEMED`, `PRICE_CHANGED`, `CART_ALREADY_CHECKED_OUT`; 422 `CART_EMPTY`, `COUPON_INVALID`, `PRODUCT_UNAVAILABLE`; 402 `PAYMENT_DECLINED` |
| `GET /api/orders/{id}` | Order with line snapshots, discount, totals | 200 | 404 `ORDER_NOT_FOUND` |
| **Admin** `POST /api/admin/coupons` | Generate the coupon for the oldest unrewarded milestone | 201 | 409 `NO_ELIGIBLE_MILESTONE` (details show counts) |
| **Admin** `GET /api/admin/coupons` | List coupons and who redeemed them | 200 | |
| **Admin** `GET /api/admin/report` | Sales, revenue, discounts and coupon summary (read-only) | 200 | |
| **Admin** `PATCH /api/admin/products/{id}` | Change price, stock, name, `is_active` | 200 | 404, 400 |

Everything under `/api/admin/` is administrative. Authentication is out of scope, as the brief allows.
Full request and response schemas, plus an example for each error code, are in Swagger.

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

# place 4 more orders, then:
curl -s -X POST $B/admin/coupons | jq                                # 201 {code: "SAVE10-…", milestone: 5}
curl -s $B/admin/report | jq
```

## Tests

`make test` (or `docker compose run --rm api pytest` with the stack up) runs:

- `test_concurrency.py`: threads released together by a barrier, against real Postgres:
  - 12 checkouts competing for 3 units: exactly 3 succeed;
  - 8 simultaneous retries of one cart: one order;
  - 6 checkouts sharing one coupon: exactly one redeems it;
  - 8 admins generating coupons: one per milestone;
  - a cart edit racing its own checkout.
- `test_checkout.py`: snapshots, discounts, a declined payment that rolls back stock and coupon, a stock failure that keeps the coupon, the price guard, retry vs. conflicting retry, and 100% discounts.
- `test_carts.py`: quantity and product validation (including `"2"`, `2.5`, `true`) and frozen checked-out carts.
- `test_coupons_and_report.py`: milestone eligibility, missed milestones, and report reconciliation with the orders and coupons the API returns.
- `test_money.py`: rounding table.
- `test_openapi.py`: the schema generates and validates with zero warnings.

## Project layout

```
config/                 settings (n, x, DB), URLs incl. Swagger
shop/models.py          tables + DB constraints backing the invariants
shop/money.py           integer-cents arithmetic and rounding
shop/errors.py          domain errors -> stable codes + HTTP status
shop/services/          business logic (carts, checkout, coupons, reporting, catalog, payments)
shop/api/               DRF views, serializers (also the OpenAPI schema), error handler
shop/tests/             pytest suite
```

## Time spent

_TODO: fill in, approximately._
