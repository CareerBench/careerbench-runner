#!/bin/sh
set -e
# Development (compose, bind-mounted code): Django's autoreloading runserver.
# Production (a *.settings.production module, behind a load balancer): uvicorn ASGI
# workers. Ninja views are async, so ASGI is the right server.
case "${DJANGO_SETTINGS_MODULE:-}" in *.settings.production)
    exec uvicorn careerbench_runner.asgi:application \
        --host 0.0.0.0 --port 8090 \
        --workers "${WEB_CONCURRENCY:-2}" \
        --proxy-headers --forwarded-allow-ips='*' \
        --timeout-graceful-shutdown 30
    ;;
esac
# Development applies pending migrations on every start, so a fresh checkout needs no
# separate migrate step. Production leaves migrations to the deploy, where several
# replicas start at once.
python manage.py migrate --noinput
exec python manage.py runserver 0.0.0.0:8090
