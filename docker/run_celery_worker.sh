#!/bin/sh
set -e
# Pool size comes from Django setting CELERY_WORKER_CONCURRENCY
# (mapped to Celery worker_concurrency via namespace="CELERY").
# CELERY_QUEUES picks the workstreams this process serves (jobs/queues.py):
#   gen, eval, default. An extension can add queues of its own.
# The beat scheduler is a separate service (run_celery_beat.sh).
exec celery -A careerbench_runner worker \
    -Q "${CELERY_QUEUES:-gen,eval,default}" \
    --loglevel=info
