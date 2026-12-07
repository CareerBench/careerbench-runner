"""Sign-in, first-run setup and the Settings page: the steps that used to need a terminal or ``.env``."""
from __future__ import annotations

import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.auth import get_user_model, login
from django.contrib.auth.decorators import user_passes_test
from django.contrib.auth.hashers import UNUSABLE_PASSWORD_PREFIX
from django.http import HttpRequest, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods
from rest_framework_api_key.models import APIKey

from careerbench_runner.content.labels import latest_snapshot
from careerbench_runner.content.loader import ContentLoader
from careerbench_runner.content.models import ContentStatus, EvalDefinition, GoalDefinition, Persona
from careerbench_runner.core.local_login import no_login_applies
from careerbench_runner.core.models import ProviderKey, ReadOnlyAPIKey, ToolServerBinding
from careerbench_runner.core.provider_keys import key_statuses, tool_server_binding, tool_server_statuses
from careerbench_runner.explorer.bench_queries import load_tool_servers_catalog
from careerbench_runner.explorer.forms import ProviderKeyForm, RunnerApiKeyForm, SetupForm, ToolServerForm


def is_admin(user) -> bool:
    return user.is_active and user.is_superuser


admin_required = user_passes_test(is_admin, login_url="admin:login")


def admin_exists() -> bool:
    """Whether an admin can log in with a password; no-login mode's built-in admin can't."""
    admins = get_user_model().objects.filter(is_superuser=True, is_active=True)
    return admins.exclude(password__startswith=UNUSABLE_PASSWORD_PREFIX).exists()


def admin_login(request: HttpRequest) -> HttpResponse:
    """The admin's login page, except before the first admin exists: then the setup page."""
    if not admin_exists() and not no_login_applies(request):
        return redirect("explorer:setup")
    return admin.site.login(request)


@require_http_methods(["GET", "POST"])
def setup(request: HttpRequest) -> HttpResponse:
    """Create the first admin account. Gone for good once one exists, and not needed in no-login mode."""
    if admin_exists() or no_login_applies(request):
        return redirect("explorer:settings")
    form = SetupForm(request.POST or None)
    if request.method == "POST" and form.is_valid():
        user = get_user_model().objects.create_superuser(
            email=form.cleaned_data["email"], password=form.cleaned_data["password"]
        )
        login(request, user)
        messages.success(request, "Admin account created. Next: add a provider key and load the bench content.")
        return redirect("explorer:settings")
    return render(request, "explorer/setup.html", {"form": form})


@dataclass
class RunnerKeyRow:
    pk: str
    name: str
    prefix: str
    created: datetime
    revoked: bool
    read_only: bool


def runner_key_rows() -> list[RunnerKeyRow]:
    rows = []
    for model, read_only in ((APIKey, False), (ReadOnlyAPIKey, True)):
        for key in model.objects.all():
            rows.append(RunnerKeyRow(key.pk, key.name, key.prefix, key.created, key.revoked, read_only))
    rows.sort(key=lambda row: row.created, reverse=True)
    return rows


def save_provider_key(request: HttpRequest) -> HttpResponse:
    form = ProviderKeyForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Paste the key before saving.")
        return redirect("explorer:settings")
    provider = form.cleaned_data["provider"]
    ProviderKey.objects.update_or_create(provider=provider, defaults={"value": form.cleaned_data["value"]})
    label = dict(ProviderKey.PROVIDERS)[provider]
    messages.success(request, f"{label} key saved. The runner uses it from the next request or task.")
    return redirect("explorer:settings")


def remove_provider_key(request: HttpRequest) -> HttpResponse:
    provider = request.POST.get("provider", "")
    ProviderKey.objects.filter(provider=provider).delete()
    label = dict(ProviderKey.PROVIDERS).get(provider, provider)
    messages.success(request, f"{label} key removed. The runner falls back to .env, if it has one.")
    return redirect("explorer:settings")


def save_tool_server(request: HttpRequest) -> HttpResponse:
    form = ToolServerForm(request.POST)
    if not form.is_valid():
        messages.error(request, "Enter the server's MCP URL and paste its API key before saving.")
        return redirect("explorer:settings")
    server = form.cleaned_data["server"]
    binding = {"url": form.cleaned_data["url"], "authorization_token": form.cleaned_data["api_key"]}
    # Keep the tools .env lets tool steps reuse; the Settings page has no field for them.
    cache_tools = tool_server_binding(server).get("cache_tools")
    if cache_tools:
        binding["cache_tools"] = cache_tools
    ToolServerBinding.objects.update_or_create(server=server, defaults={"binding": binding})
    messages.success(request, f"{server} saved. The runner uses it from the next request or task.")
    return redirect("explorer:settings")


def remove_tool_server(request: HttpRequest) -> HttpResponse:
    server = request.POST.get("server", "")
    ToolServerBinding.objects.filter(server=server).delete()
    messages.success(request, f"{server} removed. The runner falls back to .env or the built-in default, if either binds it.")
    return redirect("explorer:settings")


def create_runner_api_key(request: HttpRequest) -> dict:
    form = RunnerApiKeyForm(request.POST)
    if not form.is_valid():
        return {"api_key_form": form}
    model = ReadOnlyAPIKey if form.cleaned_data["read_only"] else APIKey
    api_key, key = model.objects.create_key(name=form.cleaned_data["name"])
    # Rendered straight into this response and never stored in the session, so it is shown exactly once.
    return {"new_key": key, "new_key_name": api_key.name}


def revoke_runner_api_key(request: HttpRequest) -> HttpResponse:
    model = ReadOnlyAPIKey if request.POST.get("read_only") == "1" else APIKey
    api_key = get_object_or_404(model, pk=request.POST.get("key_id", ""))
    api_key.revoked = True
    api_key.save(update_fields=["revoked"])
    messages.success(request, f"API key {api_key.name} revoked.")
    return redirect("explorer:settings")


@dataclass
class ContentCount:
    label: str
    published: int
    drafts: int


def loaded_content_counts() -> list[ContentCount]:
    counts = []
    for label, model in (("Personas", Persona), ("Goals", GoalDefinition), ("Criteria", EvalDefinition)):
        published = model.objects.filter(status=ContentStatus.PUBLISHED).count()
        drafts = model.objects.filter(status=ContentStatus.PROPOSED).count()
        counts.append(ContentCount(label, published, drafts))
    return counts


def load_bench_content(request: HttpRequest) -> dict:
    content_path = Path(settings.CONTENT_PATH)
    if not content_path.is_dir():
        messages.error(
            request,
            f"No bench content at {content_path}. Clone it next to the runner as ../CareerBench "
            "(or set CAREERBENCH_CONTENT_DIR in .env to its folder), then run just up -d so the containers see it.",
        )
        return {}
    try:
        result = ContentLoader(content_path).load()
    except subprocess.CalledProcessError as exc:
        messages.error(request, f"git could not read {content_path}: {exc.stderr.strip() or exc}")
        return {}
    except FileNotFoundError as exc:
        messages.error(request, str(exc))
        return {}
    return {"load_result": result, "load_rows": result.rows()}


@admin_required
@require_http_methods(["GET", "POST"])
def settings_page(request: HttpRequest) -> HttpResponse:
    extra_context: dict = {}
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "save_provider_key":
            return save_provider_key(request)
        if action == "remove_provider_key":
            return remove_provider_key(request)
        if action == "save_tool_server":
            return save_tool_server(request)
        if action == "remove_tool_server":
            return remove_tool_server(request)
        if action == "revoke_api_key":
            return revoke_runner_api_key(request)
        if action == "create_api_key":
            extra_context = create_runner_api_key(request)
        if action == "load_content":
            extra_context = load_bench_content(request)
    context = {
        "key_statuses": key_statuses(),
        "tool_servers": tool_server_statuses(load_tool_servers_catalog()),
        "api_key_form": RunnerApiKeyForm(),
        "runner_keys": runner_key_rows(),
        "content_path": settings.CONTENT_PATH,
        "content_snapshot": latest_snapshot(),
        "content_counts": loaded_content_counts(),
        "no_login": no_login_applies(request),
    }
    context.update(extra_context)
    return render(request, "explorer/settings.html", context)
