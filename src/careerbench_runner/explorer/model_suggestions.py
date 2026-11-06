"""Model ids offered as type-ahead suggestions on the New target page.

Suggestions only save typing. When a provider's list can't be read the model field
stays a plain text box, and whatever id is entered is still checked with the provider
when the target is created.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import anthropic
import httpx
from django.conf import settings
from django.core.cache import cache

from careerbench_runner.llm.openrouter_client import fetch_model_list
from careerbench_runner.targets.interfaces.anthropic.interface import list_models as list_anthropic_models
from careerbench_runner.targets.registry import registry

logger = logging.getLogger(__name__)

# Provider model lists change a few times a month; ten minutes keeps the page fast without going stale.
CACHE_SECONDS = 600


@dataclass
class ModelSuggestions:
    interface: str
    provider: str
    models: list[tuple[str, str]] = field(default_factory=list)
    problem: str = ""


def anthropic_suggestions() -> ModelSuggestions:
    if not settings.ANTHROPIC_API_KEY:
        return ModelSuggestions("anthropic", "Anthropic", problem="Add an Anthropic key on the Settings page to get model suggestions.")
    try:
        models = list_anthropic_models()
    except anthropic.APIError as exc:
        logger.warning("Could not load Anthropic's model list: %s", exc)
        return ModelSuggestions("anthropic", "Anthropic", problem=f"Couldn't load Anthropic's model list ({exc}).")
    return ModelSuggestions("anthropic", "Anthropic", models)


def openrouter_suggestions() -> ModelSuggestions:
    try:
        catalogue = fetch_model_list()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Could not load OpenRouter's model list: %s", exc)
        return ModelSuggestions("openrouter", "OpenRouter", problem=f"Couldn't load OpenRouter's model list ({exc}).")
    models = []
    for entry in catalogue:
        model_id = entry.get("id")
        if model_id:
            models.append((model_id, entry.get("name") or ""))
    models.sort()
    return ModelSuggestions("openrouter", "OpenRouter", models)


def cached_suggestions(interface: str) -> ModelSuggestions:
    """Only successful lists are cached, so a fixed key or network shows up on the next page load."""
    cache_key = f"explorer:model-suggestions:{interface}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    if interface == "anthropic":
        suggestions = anthropic_suggestions()
    else:
        suggestions = openrouter_suggestions()
    if suggestions.models:
        cache.set(cache_key, suggestions, CACHE_SECONDS)
    elif not suggestions.problem:
        suggestions.problem = f"{suggestions.provider} returned an empty model list."
    return suggestions


def model_suggestions() -> list[ModelSuggestions]:
    installed = [key for key in ("anthropic", "openrouter") if key in registry]
    return [cached_suggestions(interface) for interface in installed]
