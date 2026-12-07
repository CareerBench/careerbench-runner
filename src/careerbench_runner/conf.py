"""CareerBench configuration: every environment variable, typed and documented, read once.

``careerbench/settings/base.py`` builds the usual UPPERCASE Django settings from
:data:`config`, so application code keeps using ``django.conf.settings`` and tests
keep using ``override_settings``. This module is the one place that knows a
variable's name, type, default and meaning; ``manage.py config_reference`` renders
it as documentation, and a typo in ``.env`` fails at startup instead of at first use.

Adding a setting: add a field with :func:`setting` to the right section (or a new
section), then map it in the settings module.
"""
from __future__ import annotations

import json
import os
from collections.abc import Callable, Mapping
import copy
from dataclasses import MISSING, dataclass, field, fields
from typing import Any, get_type_hints


def setting(env: str, default: Any, help: str, *, parse: Callable[[str], Any] | None = None, alias: str | None = None) -> Any:
    """A dataclass field bound to environment variable ``env`` (``alias`` is a legacy name)."""
    metadata = {"env": env, "help": help, "parse": parse, "alias": alias}
    if isinstance(default, (list, dict)):
        return field(default_factory=lambda: copy.deepcopy(default), metadata=metadata)
    return field(default=default, metadata=metadata)


def _default_of(f) -> Any:
    return f.default_factory() if f.default is MISSING else f.default


def csv(raw: str) -> list[str]:
    return [item.strip() for item in raw.split(",") if item.strip()]


def flag(raw: str) -> bool:
    return raw == "1"


def json_or_default(default: Any) -> Callable[[str], Any]:
    def parse(raw: str) -> Any:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return default

    return parse


ANTHROPIC_ONLY_ERROR = "only 'anthropic' is supported"
PANEL_NEEDS_ANTHROPIC_ERROR = (
    "the judge panel needs an anthropic judge; openai and vertexai are only optional additional judges"
)


def anthropic_provider(raw: str) -> str:
    """A provider CareerBench runs itself (applicability gate): Anthropic only."""
    provider = raw.strip().lower()
    if provider != "anthropic":
        raise ValueError(ANTHROPIC_ONLY_ERROR)
    return provider


PERSONA_PROVIDER_ERROR = "only 'anthropic' and 'openrouter' are supported"


def persona_provider(raw: str) -> str:
    """The persona LLM's provider: Anthropic, or any model OpenRouter serves."""
    provider = raw.strip().lower()
    if provider not in ("anthropic", "openrouter"):
        raise ValueError(PERSONA_PROVIDER_ERROR)
    return provider


PERSONA_EFFORT_ERROR = "effort must be 'low', 'medium', 'high' or 'none'"


def persona_effort(raw: str) -> str:
    """The persona's reasoning effort; ``none`` turns reasoning off."""
    effort = raw.strip().lower()
    if effort not in ("low", "medium", "high", "none"):
        raise ValueError(PERSONA_EFFORT_ERROR)
    return effort


PROMPT_CACHE_RETENTION_ERROR = "must be empty, 'in_memory' or '24h'"


def prompt_cache_retention(raw: str) -> str:
    """OpenAI's prompt_cache_retention; empty leaves the parameter out."""
    retention = raw.strip().lower()
    if retention not in ("", "in_memory", "24h"):
        raise ValueError(PROMPT_CACHE_RETENTION_ERROR)
    return retention


def check_panel_has_anthropic(providers: list[str]) -> None:
    if "anthropic" not in providers:
        raise ValueError(PANEL_NEEDS_ANTHROPIC_ERROR)


class ConfigError(ValueError):
    """An environment variable could not be parsed."""


@dataclass(frozen=True)
class Section:
    """A group of settings. Subclasses declare fields with :func:`setting`."""

    title: str = field(default="", init=False, repr=False, compare=False)

    @classmethod
    def from_env(cls, env: Mapping[str, str], **nested: Any):
        hints = get_type_hints(cls)
        values: dict[str, Any] = dict(nested)
        for f in fields(cls):
            if f.name in values or "env" not in f.metadata:
                continue
            meta = f.metadata
            raw = env.get(meta["env"])
            if raw is None and meta["alias"]:
                raw = env.get(meta["alias"])
            default = _default_of(f)
            if raw is None:
                values[f.name] = default
                continue
            parse = meta["parse"] or _parser_for(hints.get(f.name), default)
            try:
                values[f.name] = parse(raw)
            except (TypeError, ValueError) as exc:
                raise ConfigError(f"{meta['env']}={raw!r}: {exc}") from exc
        return cls(**values)

    @classmethod
    def documented_fields(cls):
        """``(env, default, help)`` for every variable in this section."""
        return [
            (f.metadata["env"], _default_of(f), f.metadata["help"])
            for f in fields(cls)
            if "env" in f.metadata
        ]


def _parser_for(type_hint: Any, default: Any) -> Callable[[str], Any]:
    if type_hint is bool or isinstance(default, bool):
        return flag
    if type_hint is int or (isinstance(default, int) and not isinstance(default, bool)):
        return int
    if type_hint is float or isinstance(default, float):
        return float
    if isinstance(default, list):
        return csv
    return str


# ── Sections ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class DjangoConfig(Section):
    title = "Django"
    secret_key: str = setting("DJANGO_SECRET_KEY", "dev-insecure-change-me", "Django secret key; required in production")
    debug: bool = setting("DJANGO_DEBUG", True, "Debug mode (1/0)")
    allowed_hosts: list[str] = setting("DJANGO_ALLOWED_HOSTS", ["localhost", "127.0.0.1", "api"], "Comma-separated Host header allowlist")
    csrf_trusted_origins: list[str] = setting("DJANGO_CSRF_TRUSTED_ORIGINS", [], "Comma-separated origins with scheme (HTTPS admin/explorer)")
    local_no_login: bool = setting("LOCAL_NO_LOGIN", True, "1: with DEBUG on, a browser on this machine is signed in as a built-in admin (no setup page, no password); only while CAREERBENCH_BIND_HOST is loopback and the page is opened at localhost or 127.0.0.1")
    bind_host: str = setting("CAREERBENCH_BIND_HOST", "127.0.0.1", "Host address docker compose publishes the ports on; anything but a loopback address turns LOCAL_NO_LOGIN off")
    environment: str = setting("ENVIRONMENT", "local", "Deployment name; the Environment dimension on metrics")
    project_name: str = setting("PROJECT_NAME", "CareerBench Runner", "Display name of this deployment: API title, docs and admin headers")
    explorer_name: str = setting("EXPLORER_NAME", "CareerBench Explorer", "Name shown in the Explorer's browser tab titles")


@dataclass(frozen=True)
class DatabaseConfig(Section):
    title = "Database"
    name: str = setting("POSTGRES_DB", "careerbench", "Database name")
    user: str = setting("POSTGRES_USER", "careerbench", "Database user")
    password: str = setting("POSTGRES_PASSWORD", "careerbench", "Database password")
    host: str = setting("POSTGRES_HOST", "db", "Database host")
    port: str = setting("POSTGRES_PORT", "5432", "Database port")
    via_proxy: bool = setting("POSTGRES_VIA_PROXY", False, "1 behind a connection pooler: TLS required, no prepared statements or server-side cursors")


@dataclass(frozen=True)
class CeleryConfig(Section):
    title = "Celery"
    broker_url: str = setting("REDIS_URL", "redis://redis:6379/0", "Broker and result backend (rediss://...?ssl_cert_reqs=required for ElastiCache TLS)")
    task_time_limit: int = setting("CELERY_TASK_TIME_LIMIT", 1800, "Hard kill per task, seconds")
    task_soft_time_limit: int = setting("CELERY_TASK_SOFT_TIME_LIMIT", 1500, "Soft limit per task, seconds")
    worker_concurrency: int = setting("CELERY_WORKER_CONCURRENCY", 4, "Prefork pool size per worker process")
    worker_prefetch_multiplier: int = setting("CELERY_WORKER_PREFETCH_MULTIPLIER", 1, "Tasks a worker reserves ahead; 1 keeps long transcripts spread across workers")


@dataclass(frozen=True)
class AdmissionConfig(Section):
    title = "Admission control"
    max_concurrent: int = setting("MAX_CONCURRENT_CELERY_TASKS", 20, "Fallback cap on pending/in-progress work per queue before 429")
    gen: int | None = setting("MAX_CONCURRENT_GEN", None, "Cap for transcripts on the default generation queue `gen` (default: the fallback)", parse=int)
    eval: int | None = setting("MAX_CONCURRENT_EVAL", None, "Cap for eval result rows (default: the fallback); a batch-mode run's rows count only when a worker judges them", parse=int)

    def cap(self, value: int | None) -> int:
        return self.max_concurrent if value is None else value


@dataclass(frozen=True)
class CompareConfig(Section):
    title = "Compare"
    applicability_drift_threshold: float = setting("COMPARE_APPLICABILITY_DRIFT_THRESHOLD", 0.10, "Flag an eval whose applicable-row count moved by more than this fraction vs the baseline")


@dataclass(frozen=True)
class MetricsConfig(Section):
    title = "Metrics"
    enabled: bool = setting("METRICS_CLOUDWATCH_ENABLED", False, "Publish QueueDepth / ActiveWork / ProvisionedTargets / RateLimitHits to CloudWatch from beat")
    namespace: str = setting("METRICS_NAMESPACE", "CareerBench", "CloudWatch namespace")
    region: str = setting("METRICS_AWS_REGION", "", "Region for the CloudWatch client (empty: the AWS SDK's own resolution)", alias="AWS_REGION")
    interval_s: int = setting("METRICS_INTERVAL_S", 60, "Beat interval for metrics.publish")


@dataclass(frozen=True)
class ProvidersConfig(Section):
    title = "LLM providers"
    openai_api_key: str = setting("OPENAI_API_KEY", "", "OpenAI API key (only for an optional additional openai judge); one saved on the Explorer's Settings page takes precedence")
    openai_base_url: str = setting("OPENAI_BASE_URL", "https://api.openai.com", "OpenAI base URL")
    anthropic_api_key: str = setting("ANTHROPIC_API_KEY", "", "Anthropic API key (anthropic persona LLM, the anthropic target interface's advisor, judges, Agent SDK); one saved on the Explorer's Settings page takes precedence")
    anthropic_base_url: str = setting("ANTHROPIC_BASE_URL", "https://api.anthropic.com", "Anthropic base URL")
    anthropic_thinking_type: str = setting("ANTHROPIC_THINKING_TYPE", "adaptive", "Anthropic thinking mode; with adaptive or enabled, ANTHROPIC_THINKING_EFFORT is also the default persona effort (none otherwise)")
    anthropic_thinking_effort: str = setting("ANTHROPIC_THINKING_EFFORT", "high", "Anthropic thinking effort; also the default persona effort (a job's persona_llm.effort takes precedence)")
    anthropic_advisor_max_retries: int = setting("ANTHROPIC_ADVISOR_MAX_RETRIES", 3, "Attempts per anthropic advisor reply on 429, 5xx and timeouts")
    openrouter_api_key: str = setting("OPENROUTER_API_KEY", "", "OpenRouter API key (the openrouter target interface's advisor, an openrouter persona LLM); one saved on the Explorer's Settings page takes precedence")
    openrouter_base_url: str = setting("OPENROUTER_BASE_URL", "https://openrouter.ai/api/v1", "OpenRouter API root (its /models list and chat completions); OpenRouter only, use an anthropic target to call Claude directly")
    openrouter_max_retries: int = setting("OPENROUTER_MAX_RETRIES", 3, "Attempts per openrouter advisor reply on 429, 5xx and timeouts")
    vertexai_judges_enabled: bool = setting("VERTEXAI_JUDGES_ENABLED", False, "Allow vertexai (Gemini) judges; 0 rejects them in judge specs, JUDGE_PANEL and eval judge_config, and no job can call Vertex AI")
    vertexai_credentials_json: str = setting("GCP_APP_CREDS_JSON", "", "Google service account key (the JSON itself) for vertexai judges; empty: Application Default Credentials")
    vertexai_project_id: str = setting("VERTEXAI_PROJECT_ID", "", "Google Cloud project of vertexai judges (Gemini on Vertex AI)")
    vertexai_location: str = setting("VERTEXAI_LOCATION", "global", "Vertex AI location of vertexai judges")
    vertexai_batch_uri: str = setting("VERTEXAI_BATCH_URI", "", "gs://bucket/prefix where vertexai batch judging writes its input and reads its output; empty: vertexai judges run synchronously in batch-mode runs")
    shared_cooldown: bool = setting("PROVIDER_SHARED_COOLDOWN", True, "After a provider 429, hold every worker's calls to that model through Redis until its Retry-After passes (llm/ratelimit.py)")


@dataclass(frozen=True)
class PersonaConfig(Section):
    title = "Persona LLM"
    provider: str = setting("PERSONA_LLM_PROVIDER", "anthropic", "anthropic, or openrouter (PERSONA_ROLEPLAYING_LLM is then an OpenRouter model id)", parse=persona_provider)
    model: str = setting("PERSONA_ROLEPLAYING_LLM", "claude-sonnet-4-6", "Model that plays the learner; a job's persona_llm override takes precedence")
    temperature: float = setting("PERSONA_TEMPERATURE", 0.7, "Persona sampling temperature")
    max_retries: int = setting("PERSONA_MAX_RETRIES", 5, "Total attempts per persona LLM call; empty or cut-off replies are retried too, and every attempt is billed")
    backoff_initial_seconds: float = setting("PERSONA_BACKOFF_INITIAL_SECONDS", 2.0, "Backoff start for provider 429s")
    backoff_max_seconds: float = setting("PERSONA_BACKOFF_MAX_SECONDS", 60.0, "Backoff cap")
    max_retry_after_seconds: float = setting("PERSONA_MAX_RETRY_AFTER_SECONDS", 60.0, "Longest Retry-After honoured")
    max_messages_per_transcript: int = setting("MAX_MESSAGES_PER_TRANSCRIPT", 40, "Messages (both sides) before a conversation stops with max_messages")
    prompt_cache: bool = setting(
        "GENERATION_PROMPT_CACHE",
        True,
        "Provider prompt caching for persona completions and Anthropic/OpenRouter (anthropic/*) advisor turns; 0 sends prompts without cache hints",
    )


@dataclass(frozen=True)
class DocsConfig(Section):
    title = "Documentation"
    root: str = setting("DOCS_ROOT", "", "Folder with nav.yaml, Markdown pages and diagrams/ (default: the repo's docs/); settings.DOCS_ROOTS may append more")
    public: bool = setting("DOCS_PUBLIC", False, "Serve /docs/ without a staff login")
    excalidraw_cdn: str = setting("DOCS_EXCALIDRAW_CDN", "https://esm.sh", "ES-module CDN the browser loads Excalidraw and React from (or a vendored copy)")


@dataclass(frozen=True)
class BenchContentConfig(Section):
    title = "Bench content"
    path: str = setting("CONTENT_PATH", "/eval-persona-goal-content", "Bench content checkout inside the containers, read by the Settings page's Load content button (compose mounts ../CareerBench here)")
    goal_refs_path: str = setting("GOAL_REFS_PATH", "", "YAML map of advisor-side ids per goal slug (goals: {slug: {key: value}}) copied into GoalDefinition.external_refs by load_content; empty: goals load with no refs")


DEFAULT_JUDGE_PANEL = [
    {"provider": "anthropic", "model_identifier": "claude-opus-4-6"},
]


def judge_panel(raw: str) -> list[dict[str, str]]:
    panel = json_or_default(DEFAULT_JUDGE_PANEL)(raw)
    if not isinstance(panel, list) or not all(isinstance(j, dict) for j in panel):
        raise ValueError("must be a JSON list of {provider, model_identifier}")
    check_panel_has_anthropic([str(j.get("provider", "")).strip().lower() for j in panel])
    return panel


TOOL_SERVERS_SHAPE_ERROR = (
    'must be a JSON object of {"<server>": {"url": "...", "authorization_token": "..."}} or, for an OAuth '
    'server, {"<server>": {"url": "...", "oauth": {"token_url": "...", "client_id": "...", "refresh_token": "..."}}}, '
    'or {"<server>": {"url": "...", "auth": "none"}} for a deliberately open endpoint'
)
OAUTH_KEYS = {"token_url", "client_id", "refresh_token", "client_secret"}
TOOL_SERVER_KEYS = {"url", "authorization_token", "oauth", "cache_tools", "auth"}

# Opportunity@Work's career_pathways server, bound out of the box so the pathways eval runs on
# a fresh checkout with no .env. The key is O@W's publishable CareerBench key: shared by everyone
# who runs the bench, rate-limited, and it only reads O@W's public pathway data, so it is safe to
# commit. cache_tools keeps repeat tool-step calls off the shared key. Bind career_pathways in
# JUDGE_TOOL_SERVERS or on the Settings page to use your own key instead.
PUBLISHABLE_TOOL_SERVERS: dict[str, dict[str, Any]] = {
    "career_pathways": {
        "url": "https://mcp.opportunityatwork.org/",
        "authorization_token": "cp_6PpP7dUS5YaSuszPMpQeD261HzRpjUaFzh5S__UbOXI",
        "cache_tools": ["lookup_occupation", "eval_recommended_pathways"],
    },
}


def tool_servers(raw: str) -> dict[str, dict[str, Any]]:
    """Where each tool server an eval names lives, and how to authenticate to it.

    The result starts from ``PUBLISHABLE_TOOL_SERVERS``; an entry in ``raw`` with the same name
    replaces the built-in one, and other names are added next to it.

    ``{name: {url, authorization_token?}}`` for a static key, ``{name: {url, oauth: {token_url,
    client_id, refresh_token, client_secret?}}}`` for a server that issues expiring access tokens,
    or ``{name: {url, auth: "none"}}`` for a deliberately open endpoint. Either may add
    ``cache_tools``: the tools whose results tool steps may reuse (see ``DAG_TOOL_CACHE_TTL_S``).
    A URL with neither token, oauth, nor ``auth: none`` is still accepted here; admission treats
    it as missing an API key so evals that need the server are skipped until configured.
    """
    publishable = copy.deepcopy(PUBLISHABLE_TOOL_SERVERS)
    if not raw.strip():
        return publishable
    try:
        servers = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON ({exc}); {TOOL_SERVERS_SHAPE_ERROR}") from exc
    if not isinstance(servers, dict):
        raise ValueError(TOOL_SERVERS_SHAPE_ERROR)
    parsed: dict[str, dict[str, Any]] = {}
    for name, server in servers.items():
        if not isinstance(server, dict) or not str(server.get("url") or "").strip():
            raise ValueError(f"server {name!r} needs a url; {TOOL_SERVERS_SHAPE_ERROR}")
        unknown = set(server) - TOOL_SERVER_KEYS
        if unknown:
            raise ValueError(f"server {name!r} has unknown keys {sorted(unknown)}; {TOOL_SERVERS_SHAPE_ERROR}")
        if "oauth" in server and "authorization_token" in server:
            raise ValueError(f"server {name!r} takes authorization_token or oauth, not both")
        auth_mode = str(server.get("auth") or "").strip().lower()
        if auth_mode and auth_mode != "none":
            raise ValueError(f"server {name!r}: auth must be \"none\" when set; {TOOL_SERVERS_SHAPE_ERROR}")
        if auth_mode == "none" and ("oauth" in server or server.get("authorization_token")):
            raise ValueError(f"server {name!r}: auth \"none\" cannot combine with authorization_token or oauth")
        binding: dict[str, Any] = {"url": str(server["url"])}
        if auth_mode == "none":
            binding["auth"] = "none"
        if server.get("authorization_token"):
            binding["authorization_token"] = str(server["authorization_token"])
        if "oauth" in server:
            binding["oauth"] = parse_oauth(name, server["oauth"])
        if "cache_tools" in server:
            binding["cache_tools"] = parse_cache_tools(name, server["cache_tools"])
        parsed[str(name)] = binding
    return {**publishable, **parsed}


def parse_oauth(name: str, oauth: Any) -> dict[str, str]:
    if not isinstance(oauth, dict):
        raise ValueError(f"server {name!r}: oauth must be an object; {TOOL_SERVERS_SHAPE_ERROR}")
    unknown = set(oauth) - OAUTH_KEYS
    if unknown:
        raise ValueError(f"server {name!r}: oauth has unknown keys {sorted(unknown)}")
    missing = sorted(key for key in ("token_url", "client_id", "refresh_token") if not str(oauth.get(key) or "").strip())
    if missing:
        raise ValueError(f"server {name!r}: oauth needs {', '.join(missing)}")
    return {key: str(value) for key, value in oauth.items() if value}


def parse_cache_tools(name: str, cache_tools: Any) -> list[str]:
    if not isinstance(cache_tools, list):
        raise ValueError(f"server {name!r}: cache_tools must be a list of tool names")
    for tool in cache_tools:
        if not isinstance(tool, str) or not tool.strip():
            raise ValueError(f"server {name!r}: cache_tools must be a list of tool names")
    return cache_tools


@dataclass(frozen=True)
class JudgeConfig(Section):
    title = "Eval / LLM-as-judge"
    max_workers_per_provider: int = setting("JUDGE_MAX_WORKERS_PER_PROVIDER", 4, "Parallel judge calls per provider inside one eval pair")
    applicability_provider: str = setting("APPLICABILITY_LLM_PROVIDER", "anthropic", "Provider of the applicability check (anthropic only)", parse=anthropic_provider)
    applicability_model: str = setting("APPLICABILITY_LLM", "claude-sonnet-4-6", "Model of the applicability check")
    panel: list[dict[str, str]] = setting("JUDGE_PANEL", DEFAULT_JUDGE_PANEL, "JSON list of {provider, model_identifier}; at most one model per provider; must include an anthropic judge, openai and vertexai are optional additional ones", parse=judge_panel)
    mode: str = setting("JUDGE_MODE", "sync", "Default judge_mode for eval runs: sync (one call per pair) or batch (provider Batch API, polled by beat)")
    batch_poll_s: int = setting("JUDGE_BATCH_POLL_S", 60, "Seconds between beat polls of open judge batches")
    prompt_cache: bool = setting("JUDGE_PROMPT_CACHE", True, "Provider prompt caching of the rubric for applicability and judge calls (sync and batch); 0 sends prompts without cache hints")
    openai_prompt_cache_retention: str = setting("OPENAI_PROMPT_CACHE_RETENTION", "", "OpenAI prompt_cache_retention for judge calls: in_memory or 24h (only on models that support it); empty: not sent", parse=prompt_cache_retention)
    tool_servers: dict[str, dict[str, Any]] = setting("JUDGE_TOOL_SERVERS", PUBLISHABLE_TOOL_SERVERS, 'JSON map binding each tool server an eval names to its MCP endpoint. career_pathways (Opportunity@Work) is bound by default with O@W\'s publishable CareerBench key; an entry here with the same name replaces it, and other names are added: {"<server>": {"url": "https://...", "authorization_token": "..."}}, or {"<server>": {"url": "...", "oauth": {"token_url": "...", "client_id": "...", "refresh_token": "..."}}} for a server that issues expiring tokens (the runner refreshes them and keeps the rotated refresh token in the database), or {"<server>": {"url": "...", "auth": "none"}} for a deliberately open endpoint. A URL with neither credentials nor auth "none" is treated as missing an API key at admission. Either may add "cache_tools": ["<tool>", ...], tools whose results tool steps may reuse for DAG_TOOL_CACHE_TTL_S; list only tools that read data and answer the same request the same way. llm steps reach the server through Anthropic\'s MCP connector, so the URL must be reachable from Anthropic; an eval naming an unbound or unauthenticated server can\'t be run', parse=tool_servers)
    tool_max_continuations: int = setting("JUDGE_TOOL_MAX_CONTINUATIONS", 5, "Extra requests an llm step that calls tools may make when Anthropic pauses a long tool loop (stop_reason pause_turn)")
    dispatch_sequential: bool = setting(
        "EVAL_DISPATCH_SEQUENTIAL",
        False,
        "1: enqueue sync-mode transcript×eval pairs as a Celery chain (one after another). Useful for debugging MCP/tool rate limits; leave off for normal throughput",
    )


@dataclass(frozen=True)
class DagConfig(Section):
    title = "Eval DAG steps"
    decision_provider: str = setting("DAG_DECISION_PROVIDER", "fastino", "Decision-model provider of an eval's decision steps that don't name a model (fastino); a step's vendor/model picks its own")
    decision_model: str = setting("DECISION_MODEL", "fastino/glide", "Model id sent to DAG_DECISION_PROVIDER for decision steps that don't name one")
    fastino_api_key: str = setting("FASTINO_API_KEY", "", "Fastino API key: decision steps on fastino/* models need it")
    fastino_base_url: str = setting("FASTINO_BASE_URL", "https://api.fastino.ai", "Fastino API base URL")
    decision_timeout_s: float = setting("DECISION_TIMEOUT_S", 60.0, "Seconds a decision-model request may take")
    python_steps_enabled: bool = setting("DAG_PYTHON_STEPS_ENABLED", True, "1: run the python steps of DAG evals. They run in-process, so anyone who can merge to the content repo can run code here; 0 rejects evals that have one")
    python_timeout_s: float = setting("DAG_PYTHON_TIMEOUT_S", 30.0, "Seconds a python step may run before its row is an error")
    tool_timeout_s: float = setting("DAG_TOOL_TIMEOUT_S", 30.0, "Seconds each MCP call of a tool step may take; the Runner makes the call itself, so it must reach the server's URL")
    tool_max_attempts: int = setting(
        "DAG_TOOL_MAX_ATTEMPTS",
        3,
        "Attempts per tool-step MCP call on transport/protocol failures (ExceptionGroup, connection errors). Soft tool errors (is_error) are not retried. 1 disables retries",
    )
    tool_retry_backoff_s: float = setting(
        "DAG_TOOL_RETRY_BACKOFF_S",
        1.0,
        "Initial backoff seconds before retrying a failed tool-step MCP call; doubles each attempt",
    )
    tool_retry_backoff_max_s: float = setting(
        "DAG_TOOL_RETRY_BACKOFF_MAX_S",
        30.0,
        "Cap on tool-step MCP retry backoff seconds",
    )
    tool_call_pace_s: float = setting(
        "DAG_TOOL_CALL_PACE_S",
        0.5,
        "Seconds to wait between successive for_each MCP calls in a tool step (rate-limit pacing). 0 disables",
    )
    tool_cache_ttl_s: int = setting(
        "DAG_TOOL_CACHE_TTL_S",
        86400,
        "Seconds a tool step's result stays in Redis for reuse by the same call (same server URL, tool and arguments), for tools a JUDGE_TOOL_SERVERS binding lists in cache_tools; error results are never kept. 0 disables",
    )
    max_steps: int = setting("DAG_MAX_STEPS", 20, "Most steps an eval.yml may declare")


@dataclass(frozen=True)
class Config:
    """Everything the public CareerBench Runner reads from the environment, grouped.

    An extension defines its own aggregate the same way and appends it to
    ``settings.CAREERBENCH_CONFIGS`` so ``config_reference`` documents both.
    """

    django: DjangoConfig
    database: DatabaseConfig
    celery: CeleryConfig
    admission: AdmissionConfig
    compare: CompareConfig
    metrics: MetricsConfig
    providers: ProvidersConfig
    persona: PersonaConfig
    content: BenchContentConfig
    judge: JudgeConfig
    dag: DagConfig
    docs: DocsConfig

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Config:
        env = os.environ if env is None else env
        return cls(
            django=DjangoConfig.from_env(env),
            database=DatabaseConfig.from_env(env),
            celery=CeleryConfig.from_env(env),
            admission=AdmissionConfig.from_env(env),
            compare=CompareConfig.from_env(env),
            metrics=MetricsConfig.from_env(env),
            providers=ProvidersConfig.from_env(env),
            persona=PersonaConfig.from_env(env),
            content=BenchContentConfig.from_env(env),
            judge=JudgeConfig.from_env(env),
            dag=DagConfig.from_env(env),
            docs=DocsConfig.from_env(env),
        )

    def sections(self) -> list[Section]:
        """Every section, nested ones included, in documentation order."""
        return [
            self.django, self.database, self.celery, self.admission, self.compare,
            self.metrics, self.providers, self.persona, self.content, self.judge, self.dag, self.docs,
        ]


config = Config.from_env()
"""The process-wide configuration, read from the environment at import time."""
