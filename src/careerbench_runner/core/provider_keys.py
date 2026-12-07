"""LLM provider API keys and tool-server bindings, saved on the Explorer's Settings page or set in ``.env``.

A key saved on the Settings page takes precedence over ``.env``. Saved keys are copied
into ``django.conf.settings`` at the start of every web request and every Celery task,
so the code that calls the providers keeps reading ``settings.ANTHROPIC_API_KEY`` and
friends, and a key changed in the browser reaches the workers on their next task
without a restart. The copy happens there, and not where the clients are built,
because clients are also built inside async code, where Django forbids queries.

Tool-server bindings work the same way: a saved binding replaces that server's entry in
``settings.JUDGE_TOOL_SERVERS``, and servers bound only in ``.env`` stay as they are.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.conf import settings

from careerbench_runner.conf import PUBLISHABLE_TOOL_SERVERS
from careerbench_runner.core.models import ProviderKey, ToolServerBinding

SETTING_NAMES = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "openai": "OPENAI_API_KEY",
}

# What this process last copied into settings, per provider. A removed key is only put
# back to the .env value when the setting still holds what was copied, so anything else
# that changed the setting since (a test's override_settings) is left alone.
applied_keys: dict[str, str] = {}

# The same, for JUDGE_TOOL_SERVERS as a whole; empty when no saved binding was copied.
applied_tool_servers: dict[str, dict[str, Any]] = {}


def env_key(provider: str) -> str:
    setting_name = SETTING_NAMES[provider]
    return getattr(settings.CAREERBENCH.providers, setting_name.lower())


def env_tool_servers() -> dict[str, dict[str, Any]]:
    return settings.CAREERBENCH.judge.tool_servers


def apply_saved_keys() -> None:
    saved = dict(ProviderKey.objects.values_list("provider", "value"))
    for provider, setting_name in SETTING_NAMES.items():
        if provider in saved:
            setattr(settings, setting_name, saved[provider])
            applied_keys[provider] = saved[provider]
            continue
        if provider not in applied_keys:
            continue
        if getattr(settings, setting_name) == applied_keys[provider]:
            setattr(settings, setting_name, env_key(provider))
        del applied_keys[provider]
    apply_saved_tool_servers()


def apply_saved_tool_servers() -> None:
    saved = dict(ToolServerBinding.objects.values_list("server", "binding"))
    if saved:
        merged = {**env_tool_servers(), **saved}
        settings.JUDGE_TOOL_SERVERS = merged
        applied_tool_servers.clear()
        applied_tool_servers.update(merged)
        return
    if not applied_tool_servers:
        return
    if settings.JUDGE_TOOL_SERVERS == applied_tool_servers:
        settings.JUDGE_TOOL_SERVERS = env_tool_servers()
    applied_tool_servers.clear()


def apply_saved_keys_before_task(**signal_kwargs: object) -> None:
    """Celery ``task_prerun`` receiver; the signal's arguments are not needed."""
    apply_saved_keys()


class ProviderKeysMiddleware:
    def __init__(self, get_response) -> None:
        self.get_response = get_response

    def __call__(self, request):
        apply_saved_keys()
        return self.get_response(request)


@dataclass
class KeyStatus:
    provider: str
    label: str
    source: str
    last_four: str


def key_statuses() -> list[KeyStatus]:
    """Where each provider's key comes from ("settings page", ".env" or "") and its last four characters."""
    saved = dict(ProviderKey.objects.values_list("provider", "value"))
    statuses = []
    for provider, label in ProviderKey.PROVIDERS:
        if provider in saved:
            source = "settings page"
            value = saved[provider]
        elif env_key(provider):
            source = ".env"
            value = env_key(provider)
        else:
            source = ""
            value = ""
        statuses.append(KeyStatus(provider, label, source, value[-4:]))
    return statuses


@dataclass
class ToolServerStatus:
    server: str
    description: str
    source: str
    url: str
    last_four: str
    uses_oauth: bool
    required_by: int = 0
    credentials_ready: bool = False


def tool_server_binding(server: str) -> dict[str, Any]:
    """The server's current binding, saved or from ``.env``; {} when it has none."""
    saved = ToolServerBinding.objects.filter(server=server).first()
    if saved is not None:
        return saved.binding
    return env_tool_servers().get(server) or {}


def tool_server_statuses(catalog: dict[str, Any]) -> list[ToolServerStatus]:
    """One row per server the content names (``catalog``) or a binding has; keys show only their last four."""
    from careerbench_runner.evals.tool_servers import binding_needs_auth, published_eval_counts_by_server

    saved = dict(ToolServerBinding.objects.values_list("server", "binding"))
    from_env = env_tool_servers()
    required_by = published_eval_counts_by_server()
    names = list(catalog)
    for name in [*from_env, *saved]:
        if name not in names:
            names.append(name)

    statuses = []
    for name in names:
        if name in saved:
            source = "settings page"
            binding = saved[name]
        elif name in from_env:
            binding = from_env[name]
            source = "built-in default" if binding == PUBLISHABLE_TOOL_SERVERS.get(name) else ".env"
        else:
            source = ""
            binding = {}
        entry = catalog.get(name) or {}
        token = binding.get("authorization_token") or ""
        # Until it's bound, offer the bench's default_url so people only paste their key.
        url = binding.get("url") or str(entry.get("default_url") or "")
        credentials_ready = bool(binding.get("url")) and not binding_needs_auth(binding)
        statuses.append(
            ToolServerStatus(
                server=name,
                description=str(entry.get("description") or "").strip(),
                source=source,
                url=url,
                last_four=token[-4:],
                uses_oauth="oauth" in binding,
                required_by=required_by.get(name, 0),
                credentials_ready=credentials_ready,
            )
        )
    return statuses
