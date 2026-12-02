.PHONY: up down logs scale wait db migrate seed run test e2e lint format hooks check openapi

E2E_ENV = CHECKOUT_RATE_LIMIT=off PAYMENT_PENDING_TIMEOUT_SECONDS=5 RECONCILE_INTERVAL_SECONDS=2 OUTBOX_RELAY_INTERVAL_SECONDS=2
E2E_API_REPLICAS = 3

up:            ## build and run the full stack (nginx :8000 -> api, Postgres :5433, Redis, RabbitMQ, workers, beat)
	docker compose up --build -d
	@$(MAKE) --no-print-directory wait

down:          ## stop the stack, keeping data (`docker compose down -v` also wipes the database)
	docker compose down

logs:
	docker compose logs -f lb api worker consumer beat

scale:         ## 3 API replicas behind nginx, 3 outbox workers (SKIP LOCKED), 3 event consumers per queue
	docker compose up -d --build --scale api=3 --scale worker=3 --scale consumer=3
	@$(MAKE) --no-print-directory wait

wait:
	@uv run python e2e/wait_healthy.py

db:            ## start only Postgres (host port 5433) for local dev/tests
	docker compose up -d db

migrate:
	uv run python manage.py migrate

seed:
	uv run python manage.py seed

run: db migrate seed  ## API only: no Redis or Celery (in-process cache, no background jobs)
	uv run python manage.py runserver 8000

test: db       ## unit + integration tests (in-process API client, real Postgres)
	uv run pytest

e2e:           ## end-to-end tests over HTTP against a scaled stack (3 api, 2 workers, 2 consumers, beat)
	$(E2E_ENV) docker compose up --build -d --scale api=$(E2E_API_REPLICAS) --scale worker=2 --scale consumer=2
	@$(MAKE) --no-print-directory wait
	E2E_EXPECT_REPLICAS=$(E2E_API_REPLICAS) uv run pytest -c e2e/pytest.ini e2e

lint:          ## lint + format check (what CI runs)
	uv run ruff check .
	uv run ruff format --check .

format:        ## autofix lint issues and format
	uv run ruff check --fix .
	uv run ruff format .

hooks:         ## install the git pre-commit hooks
	uv run pre-commit install

check: lint db ## everything CI's lint and test jobs run
	uv run python manage.py makemigrations --check --dry-run
	uv run python manage.py spectacular --file /tmp/openapi.yaml --validate --fail-on-warn && diff -u openapi.yaml /tmp/openapi.yaml
	uv run pytest

openapi:       ## regenerate the committed OpenAPI document
	uv run python manage.py spectacular --file openapi.yaml --validate --fail-on-warn
