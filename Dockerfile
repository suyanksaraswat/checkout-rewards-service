FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv
ENV UV_PROJECT_ENVIRONMENT=/venv PATH="/venv/bin:$PATH" PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml uv.lock ./
# Includes the dev group so `docker compose run --rm api pytest` works inside the image.
RUN uv sync --frozen --no-install-project
COPY . .
EXPOSE 8000
# Web process. Migrations and seeding run once in the compose `migrate` service, never here,
# so any number of api replicas can start at the same time.
CMD ["sh", "-c", "exec gunicorn config.wsgi -b 0.0.0.0:8000 --workers ${WEB_CONCURRENCY:-3} --threads 4"]
