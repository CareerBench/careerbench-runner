# syntax=docker/dockerfile:1
# One image for the api, the workers and beat. Build context is the repo root:
#   docker build -t careerbench-runner:local .
# docker compose uses it with the checkout bind-mounted for development; a hosted
# deployment runs it as is with DJANGO_SETTINGS_MODULE=careerbench_runner.settings.production.

FROM python:3.14-slim-bookworm AS builder
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1
RUN apt-get update -y && apt-get install -y --no-install-recommends libpq-dev gcc \
    && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/requirements.txt
RUN python -m venv /opt/venv && /opt/venv/bin/pip install --upgrade pip \
    && /opt/venv/bin/pip install -r /tmp/requirements.txt

FROM python:3.14-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/src/app/src
# git: the content loader records provenance with `git rev-parse` on the bench checkout.
RUN apt-get update -y && apt-get install -y --no-install-recommends libpq5 git ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --create-home --uid 10001 app
COPY --from=builder /opt/venv /opt/venv
WORKDIR /src/app
COPY --chown=app:app manage.py requirements.txt ./
COPY --chown=app:app docker/ ./docker/
COPY --chown=app:app src/ ./src/
COPY --chown=app:app docs/ ./docs/
RUN git config --system --add safe.directory /eval-persona-goal-content

# WhiteNoise's manifest storage needs the collected files under DEBUG=False.
RUN DJANGO_SECRET_KEY=build-only DJANGO_SETTINGS_MODULE=careerbench_runner.settings.production \
    python manage.py collectstatic --no-input && chown -R app:app /src/app/staticfiles

USER app
EXPOSE 8090
ENTRYPOINT ["docker/entrypoint.sh"]
CMD ["docker/run_django.sh"]
