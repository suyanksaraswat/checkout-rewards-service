.PHONY: up down db migrate seed run test lint openapi

up:            ## build and run API + Postgres in Docker on :8000
	docker compose up --build

down:
	docker compose down -v

db:            ## start only Postgres (host port 5433) for local dev/tests
	docker compose up -d db

migrate:
	uv run python manage.py migrate

seed:
	uv run python manage.py seed

run: db migrate seed
	uv run python manage.py runserver 8000

test: db
	uv run pytest

lint:
	uv run ruff check .

openapi:       ## regenerate the committed OpenAPI document
	uv run python manage.py spectacular --file openapi.yaml --validate --fail-on-warn
