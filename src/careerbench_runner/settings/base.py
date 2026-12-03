"""Base Django settings for the public CareerBench Runner.

Every value that comes from the environment is read once by
``careerbench_runner.conf`` (typed, documented, validated); this module maps it
onto Django's settings so application code uses ``django.conf.settings`` as
usual. ``manage.py config_reference`` documents the variables.

A deployment that installs more apps (its own extension package)
extends these settings rather than copying them: it star-imports a module from
here and appends to ``INSTALLED_APPS``, ``API_ROUTERS``, ``EXTRA_QUEUES``,
``CELERY_TASK_ROUTES``, ``CELERY_BEAT_SCHEDULE``, ``DOCS_ROOTS`` and
``CAREERBENCH_CONFIGS``. Those lists are the extension points.
"""
from __future__ import annotations

from pathlib import Path

from celery.schedules import crontab
from dotenv import load_dotenv

# The checkout root (src/careerbench_runner/settings/base.py -> three parents up).
BASE_DIR = Path(__file__).resolve().parents[3]
load_dotenv(BASE_DIR / ".env")

from careerbench_runner.conf import Config  # noqa: E402  (after load_dotenv so .env is visible)

CAREERBENCH = Config.from_env()
"""Typed view of the same configuration (``settings.CAREERBENCH.persona.model``)."""
CAREERBENCH_CONFIGS = [CAREERBENCH]
"""Every configuration object ``manage.py config_reference`` documents; extensions append theirs."""

# ── Django ───────────────────────────────────────────────────────────────────
SECRET_KEY = CAREERBENCH.django.secret_key
DEBUG = CAREERBENCH.django.debug
ALLOWED_HOSTS = CAREERBENCH.django.allowed_hosts
CSRF_TRUSTED_ORIGINS = CAREERBENCH.django.csrf_trusted_origins
LOCAL_NO_LOGIN = CAREERBENCH.django.local_no_login
BIND_HOST = CAREERBENCH.django.bind_host
ENVIRONMENT_NAME = CAREERBENCH.django.environment
PROJECT_NAME = CAREERBENCH.django.project_name
EXPLORER_NAME = CAREERBENCH.django.explorer_name

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "whitenoise.runserver_nostatic",
    "django.contrib.staticfiles",
    "rest_framework_api_key",
    "careerbench_runner.core",
    "careerbench_runner.targets",
    "careerbench_runner.content",
    "careerbench_runner.evals",
    "careerbench_runner.jobs",
    "careerbench_runner.explorer",
    "careerbench_runner.docs",
    # The reference advisor (repeats the learner). A deployment with a real default
    # interface removes it from INSTALLED_APPS.
    "careerbench_runner.targets.interfaces.echo",
    # A plain LLM advisor through OpenRouter (needs OPENROUTER_API_KEY to create targets).
    "careerbench_runner.targets.interfaces.openrouter",
    # A plain Claude advisor on the Anthropic API (needs ANTHROPIC_API_KEY to create targets).
    "careerbench_runner.targets.interfaces.anthropic",
]

MIDDLEWARE = [
    "careerbench_runner.core.middleware.HealthCheckMiddleware",  # /healthz before host validation
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "careerbench_runner.core.local_login.LocalNoLoginMiddleware",  # off unless DEBUG and loopback-only
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "careerbench_runner.core.provider_keys.ProviderKeysMiddleware",  # keys saved on the Settings page
]

ROOT_URLCONF = "careerbench_runner.urls"
WSGI_APPLICATION = "careerbench_runner.wsgi.application"
ASGI_APPLICATION = "careerbench_runner.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "careerbench_runner.core.context_processors.project",
                "careerbench_runner.explorer.context_processors.navigation",
            ],
        },
    },
]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": CAREERBENCH.database.name,
        "USER": CAREERBENCH.database.user,
        "PASSWORD": CAREERBENCH.database.password,
        "HOST": CAREERBENCH.database.host,
        "PORT": CAREERBENCH.database.port,
    }
}
# Behind a connection pooler: server-side prepared statements and server-side
# cursors pin a pooled session to one client and defeat multiplexing, so both
# are off; the pooler also requires TLS.
POSTGRES_VIA_PROXY = CAREERBENCH.database.via_proxy
if POSTGRES_VIA_PROXY:
    DATABASES["default"]["OPTIONS"] = {"prepare_threshold": None, "sslmode": "require"}
    DATABASES["default"]["DISABLE_SERVER_SIDE_CURSORS"] = True

AUTH_PASSWORD_VALIDATORS: list[dict] = []
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True
STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    # Hashed, compressed statics are switched on in settings/production.py.
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
API_KEY_CUSTOM_HEADER = "HTTP_AUTHORIZATION"
AUTH_USER_MODEL = "core.User"

# ── Caches ───────────────────────────────────────────────────────────────────
# "default" is the per-process cache Django uses when CACHES is unset. Tool-step results go in
# Redis instead, so a result one worker fetched serves every worker (DAG_TOOL_CACHE_TTL_S).
CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    "tool_results": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": CAREERBENCH.celery.broker_url,
        "KEY_PREFIX": "dag-tool",
    },
}

# ── Celery ───────────────────────────────────────────────────────────────────
CELERY_BROKER_URL = CAREERBENCH.celery.broker_url
CELERY_RESULT_BACKEND = CAREERBENCH.celery.broker_url
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TASK_TIME_LIMIT = CAREERBENCH.celery.task_time_limit
CELERY_TASK_SOFT_TIME_LIMIT = CAREERBENCH.celery.task_soft_time_limit
# Prefork pool size; Celery maps CELERY_WORKER_CONCURRENCY -> worker_concurrency.
CELERY_WORKER_CONCURRENCY = CAREERBENCH.celery.worker_concurrency
# Long-running transcript tasks: fetch one at a time so no worker hoards work.
CELERY_WORKER_PREFETCH_MULTIPLIER = CAREERBENCH.celery.worker_prefetch_multiplier
# One queue per workstream (names in jobs/queues.py). Generation is routed at
# dispatch time from the job's target interface; everything else routes by task name.
CELERY_TASK_DEFAULT_QUEUE = "default"
CELERY_TASK_ROUTES = {
    "evals.*": {"queue": "eval"},
}
CELERY_BEAT_SCHEDULE: dict[str, dict] = {
    # Every other day at 03:00 UTC. A crontab, not a 48 h interval: beat's schedule
    # file does not survive a restart, and an interval restarts its clock with it.
    "jobs-sweep-stuck": {"task": "jobs.sweep_stuck", "schedule": crontab(minute=0, hour=3, day_of_month="*/2")},
}
# Queues beyond the core's three and the interfaces' own (jobs.queues.known_queues).
EXTRA_QUEUES: list[str] = []

# ── API ──────────────────────────────────────────────────────────────────────
# Ninja routers mounted under /api/, as dotted paths so an extension can append.
API_ROUTERS = [
    "careerbench_runner.content.api.router",
    "careerbench_runner.targets.api.router",
    "careerbench_runner.jobs.api.router",
    "careerbench_runner.evals.api.router",
    "careerbench_runner.compare.api.router",
]

# ── Admission control (pending/in-progress rows per queue before 429) ────────
MAX_CONCURRENT_CELERY_TASKS = CAREERBENCH.admission.max_concurrent
MAX_CONCURRENT_GEN = CAREERBENCH.admission.cap(CAREERBENCH.admission.gen)
MAX_CONCURRENT_EVAL = CAREERBENCH.admission.cap(CAREERBENCH.admission.eval)

# ── Compare ──────────────────────────────────────────────────────────────────
COMPARE_APPLICABILITY_DRIFT_THRESHOLD = CAREERBENCH.compare.applicability_drift_threshold

# ── Metrics (core/metrics.py, published from beat) ───────────────────────────
METRICS_CLOUDWATCH_ENABLED = CAREERBENCH.metrics.enabled
METRICS_NAMESPACE = CAREERBENCH.metrics.namespace
METRICS_AWS_REGION = CAREERBENCH.metrics.region

# Bench content
CONTENT_PATH = CAREERBENCH.content.path
GOAL_REFS_PATH = CAREERBENCH.content.goal_refs_path
METRICS_INTERVAL_S = CAREERBENCH.metrics.interval_s
if METRICS_CLOUDWATCH_ENABLED:
    CELERY_BEAT_SCHEDULE["metrics-publish"] = {
        "task": "metrics.publish",
        "schedule": float(METRICS_INTERVAL_S),
    }

# ── LLM providers, persona, judges ───────────────────────────────────────────
OPENAI_API_KEY = CAREERBENCH.providers.openai_api_key
OPENAI_BASE_URL = CAREERBENCH.providers.openai_base_url
ANTHROPIC_API_KEY = CAREERBENCH.providers.anthropic_api_key
ANTHROPIC_BASE_URL = CAREERBENCH.providers.anthropic_base_url
ANTHROPIC_THINKING_TYPE = CAREERBENCH.providers.anthropic_thinking_type
ANTHROPIC_THINKING_EFFORT = CAREERBENCH.providers.anthropic_thinking_effort
ANTHROPIC_ADVISOR_MAX_RETRIES = CAREERBENCH.providers.anthropic_advisor_max_retries
OPENROUTER_API_KEY = CAREERBENCH.providers.openrouter_api_key
OPENROUTER_BASE_URL = CAREERBENCH.providers.openrouter_base_url
OPENROUTER_MAX_RETRIES = CAREERBENCH.providers.openrouter_max_retries
VERTEXAI_JUDGES_ENABLED = CAREERBENCH.providers.vertexai_judges_enabled
VERTEXAI_CREDENTIALS_JSON = CAREERBENCH.providers.vertexai_credentials_json
VERTEXAI_PROJECT_ID = CAREERBENCH.providers.vertexai_project_id
VERTEXAI_LOCATION = CAREERBENCH.providers.vertexai_location
VERTEXAI_BATCH_URI = CAREERBENCH.providers.vertexai_batch_uri
PROVIDER_SHARED_COOLDOWN = CAREERBENCH.providers.shared_cooldown

PERSONA_LLM_PROVIDER = CAREERBENCH.persona.provider
PERSONA_ROLEPLAYING_LLM = CAREERBENCH.persona.model
PERSONA_TEMPERATURE = CAREERBENCH.persona.temperature
PERSONA_MAX_RETRIES = CAREERBENCH.persona.max_retries
PERSONA_BACKOFF_INITIAL_SECONDS = CAREERBENCH.persona.backoff_initial_seconds
PERSONA_BACKOFF_MAX_SECONDS = CAREERBENCH.persona.backoff_max_seconds
PERSONA_MAX_RETRY_AFTER_SECONDS = CAREERBENCH.persona.max_retry_after_seconds
MAX_MESSAGES_PER_TRANSCRIPT = CAREERBENCH.persona.max_messages_per_transcript
GENERATION_PROMPT_CACHE = CAREERBENCH.persona.prompt_cache

JUDGE_MAX_WORKERS_PER_PROVIDER = CAREERBENCH.judge.max_workers_per_provider
APPLICABILITY_LLM_PROVIDER = CAREERBENCH.judge.applicability_provider
APPLICABILITY_LLM = CAREERBENCH.judge.applicability_model
JUDGE_PANEL = CAREERBENCH.judge.panel
JUDGE_MODE = CAREERBENCH.judge.mode
JUDGE_BATCH_POLL_S = CAREERBENCH.judge.batch_poll_s
JUDGE_PROMPT_CACHE = CAREERBENCH.judge.prompt_cache
OPENAI_PROMPT_CACHE_RETENTION = CAREERBENCH.judge.openai_prompt_cache_retention
JUDGE_TOOL_SERVERS = CAREERBENCH.judge.tool_servers
JUDGE_TOOL_MAX_CONTINUATIONS = CAREERBENCH.judge.tool_max_continuations
EVAL_DISPATCH_SEQUENTIAL = CAREERBENCH.judge.dispatch_sequential
DAG_DECISION_PROVIDER = CAREERBENCH.dag.decision_provider
DECISION_MODEL = CAREERBENCH.dag.decision_model
FASTINO_API_KEY = CAREERBENCH.dag.fastino_api_key
FASTINO_BASE_URL = CAREERBENCH.dag.fastino_base_url
DECISION_TIMEOUT_S = CAREERBENCH.dag.decision_timeout_s
DAG_PYTHON_STEPS_ENABLED = CAREERBENCH.dag.python_steps_enabled
DAG_PYTHON_TIMEOUT_S = CAREERBENCH.dag.python_timeout_s
DAG_TOOL_TIMEOUT_S = CAREERBENCH.dag.tool_timeout_s
DAG_TOOL_MAX_ATTEMPTS = CAREERBENCH.dag.tool_max_attempts
DAG_TOOL_RETRY_BACKOFF_S = CAREERBENCH.dag.tool_retry_backoff_s
DAG_TOOL_RETRY_BACKOFF_MAX_S = CAREERBENCH.dag.tool_retry_backoff_max_s
DAG_TOOL_CALL_PACE_S = CAREERBENCH.dag.tool_call_pace_s
DAG_TOOL_CACHE_TTL_S = CAREERBENCH.dag.tool_cache_ttl_s
DAG_MAX_STEPS = CAREERBENCH.dag.max_steps
# Batch-mode eval runs live in provider batches; beat polls them (a no-op when none is open).
CELERY_BEAT_SCHEDULE["evals-poll-batches"] = {"task": "evals.poll_batches", "schedule": float(JUDGE_BATCH_POLL_S)}

# ── Documentation (/docs/, the checkout's docs/ by default) ──────────────────
# A list so a deployment can append the docs of the apps it adds; navs merge in order.
DOCS_ROOTS = [Path(CAREERBENCH.docs.root) if CAREERBENCH.docs.root else BASE_DIR / "docs"]
DOCS_PUBLIC = CAREERBENCH.docs.public
DOCS_EXCALIDRAW_CDN = CAREERBENCH.docs.excalidraw_cdn
