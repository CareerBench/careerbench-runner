"""LLM provider API keys, saved on the Explorer's Settings page or set in ``.env``.

A key saved on the Settings page takes precedence over ``.env``. Saved keys are copied
into ``django.conf.settings`` at the start of every web request and every Celery task,
so the code that calls the providers keeps reading ``settings.ANTHROPIC_API_KEY`` and
friends, and a key changed in the browser reaches the workers on their next task
without a restart. The copy happens there, and not where the clients are built,
because clients are also built inside async code, where Django forbids queries.
"""
from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings

from careerbench_runner.core.models import ProviderKey

SETTING_NAMES = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "openai": "OPENAI_API_KEY",
}

# What this process last copied into settings, per provider. A removed key is only put
# back to the .env value when the setting still holds what was copied, so anything else
# that changed the setting since (a test's override_settings) is left alone.
applied_keys: dict[str, str] = {}


def env_key(provider: str) -> str:
    setting_name = SETTING_NAMES[provider]
    return getattr(settings.CAREERBENCH.providers, setting_name.lower())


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
