#!/bin/sh
set -e
# Celery beat scheduler: run exactly one instance. Schedule in settings
# (CELERY_BEAT_SCHEDULE): metrics.publish, evals.poll_batches, plus whatever an
# extension appends (a target interface's reaper, for one).
exec celery -A careerbench_runner beat --loglevel=info -s /tmp/celerybeat-schedule
