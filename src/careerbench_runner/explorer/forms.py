"""Forms behind the Explorer's setup, Settings, New target and New job pages.

The New target and New job forms only collect input: they build the same schemas the API accepts and
hand them to the same services (``TargetService().create``,
``JobSubmissionService().submit``), so a target or job made here is
indistinguishable from one made through the API.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

from django import forms

from careerbench_runner.content.models import EvalDefinition, GoalDefinition, Persona
from careerbench_runner.core.models import ProviderKey
from careerbench_runner.jobs.schemas import JobSubmissionSchema
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.registry import registry
from careerbench_runner.targets.schemas import TargetCreateSchema

# The shipped LLM interfaces get real fields; any other interface takes a url and raw JSON options.
LLM_INTERFACES = ("anthropic", "openrouter")

# Mirrors AnthropicAdvisor.effort; not imported so the Explorer loads without the anthropic app installed.
EFFORT_CHOICES = [
    ("", "Choose an effort"),
    ("none", "none: no thinking, cheapest"),
    ("low", "low: brief thinking"),
    ("medium", "medium: more thinking, more output tokens"),
    ("high", "high: the most thinking, the most output tokens"),
]


class TargetForm(forms.Form):
    name = forms.CharField(max_length=255, help_text="Unique; shows on every job and run that uses this target.")
    interface = forms.ChoiceField(choices=())
    model = forms.CharField(
        required=False,
        max_length=255,
        # The browser's own autocomplete would cover the provider suggestions with past entries.
        widget=forms.TextInput(attrs={"autocomplete": "off", "placeholder": "Start typing to search"}),
        help_text="Anthropic: a native id such as claude-sonnet-4-6. OpenRouter: vendor/model, such as anthropic/claude-sonnet-4.6.",
    )
    system_prompt = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 6}),
        help_text="Empty: the shipped neutral career-advisor prompt.",
    )
    max_tokens = forms.IntegerField(required=False, min_value=1, help_text="Ceiling on each advisor reply.")
    effort = forms.ChoiceField(
        required=False,
        choices=EFFORT_CHOICES,
        help_text="Required for Anthropic targets. Higher effort thinks more and costs more output tokens.",
    )
    temperature = forms.FloatField(
        required=False, min_value=0, max_value=2, help_text="OpenRouter only. Empty: the provider's default."
    )
    url = forms.CharField(required=False, max_length=500, help_text="Static targets: the advisor's endpoint.")
    options_json = forms.CharField(
        required=False,
        label="Options (JSON)",
        widget=forms.Textarea(attrs={"rows": 4}),
        help_text="Other interfaces: their creation options as a JSON object (GET /api/targets/interfaces describes them).",
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["interface"].choices = registry.choices()

    def clean_options_json(self) -> dict[str, Any]:
        raw = self.cleaned_data.get("options_json", "").strip()
        if not raw:
            return {}
        try:
            options = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise forms.ValidationError(f"Not valid JSON: {exc}") from exc
        if not isinstance(options, dict):
            raise forms.ValidationError("Options must be a JSON object")
        return options

    def to_schema(self) -> TargetCreateSchema:
        data = self.cleaned_data
        interface = data["interface"]
        if interface not in LLM_INTERFACES:
            return TargetCreateSchema(
                name=data["name"], interface=interface, url=data["url"] or None, options=data["options_json"]
            )
        options: dict[str, Any] = {"model": data["model"]}
        if data["system_prompt"].strip():
            options["system_prompt"] = data["system_prompt"]
        if data["max_tokens"] is not None:
            options["max_tokens"] = data["max_tokens"]
        if interface == "anthropic" and data["effort"]:
            options["effort"] = data["effort"]
        if interface == "openrouter" and data["temperature"] is not None:
            options["temperature"] = data["temperature"]
        return TargetCreateSchema(name=data["name"], interface=interface, options=options)


class SetupForm(forms.Form):
    email = forms.EmailField(help_text="Your login for the Explorer, the docs and /admin/.")
    password = forms.CharField(min_length=8, widget=forms.PasswordInput, help_text="At least 8 characters.")
    password_again = forms.CharField(widget=forms.PasswordInput, label="Password again")

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        password = cleaned.get("password")
        if password and password != cleaned.get("password_again"):
            self.add_error("password_again", "The two passwords don't match.")
        return cleaned


class ProviderKeyForm(forms.Form):
    provider = forms.ChoiceField(choices=ProviderKey.PROVIDERS)
    value = forms.CharField(label="API key", widget=forms.PasswordInput, strip=True)


class RunnerApiKeyForm(forms.Form):
    name = forms.CharField(max_length=50, help_text="A label so you can tell keys apart, such as \"my laptop\".")
    read_only = forms.BooleanField(required=False, help_text="Read-only keys can fetch results but not start paid work.")


class TargetChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, target: Target) -> str:
        details = {}
        if target.interface in registry:
            details = registry.get(target.interface).describe(target) or {}
        model = details.get("model")
        if model:
            return f"{target.name} ({target.interface}, {model})"
        return f"{target.name} ({target.interface})"


class PersonaChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, persona: Persona) -> str:
        return persona.slug or str(persona.uuid)[:8]


class GoalChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, goal: GoalDefinition) -> str:
        return goal.name or goal.slug


class EvalChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, eval_definition: EvalDefinition) -> str:
        return eval_definition.name or eval_definition.slug


class JobForm(forms.Form):
    job_name = forms.CharField(max_length=255)
    target = TargetChoiceField(queryset=Target.objects.none(), empty_label=None, to_field_name="uuid")
    personas = PersonaChoiceField(queryset=Persona.objects.none(), widget=forms.CheckboxSelectMultiple)
    goals = GoalChoiceField(queryset=GoalDefinition.objects.none(), widget=forms.CheckboxSelectMultiple)
    multiplier = forms.IntegerField(min_value=1, initial=1, help_text="Conversations per persona and goal pair.")
    auto_evaluate = forms.BooleanField(
        required=False,
        initial=False,
        help_text="Score the job with the judge panel when generation finishes. The judges are paid calls too.",
    )
    evals = EvalChoiceField(
        queryset=EvalDefinition.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        required=False,
        help_text="Every conversation is scored against each eval you pick; each pair is a paid judge call.",
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        ready_targets = Target.objects.filter(status=TargetStatus.READY).order_by("name")
        self.fields["target"].queryset = ready_targets
        self.fields["personas"].queryset = Persona.objects.order_by("slug")
        self.fields["goals"].queryset = GoalDefinition.objects.filter(status="published").order_by("slug")
        self.fields["evals"].queryset = EvalDefinition.objects.filter(status="published").order_by("slug")

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        # An empty eval_ids list means "all published evals" to the API, so the form never
        # sends one: a job scores exactly the evals that were ticked.
        if cleaned.get("auto_evaluate") and not cleaned.get("evals"):
            self.add_error("evals", "Choose at least one eval, or turn Auto-evaluate off.")
        return cleaned

    @property
    def chosen_eval_ids(self) -> list[uuid.UUID] | None:
        """Content ids of the ticked evals, or None when Auto-evaluate is off."""
        if not self.cleaned_data["auto_evaluate"]:
            return None
        return [eval_definition.content_id for eval_definition in self.cleaned_data["evals"]]

    @property
    def conversation_count(self) -> int:
        data = self.cleaned_data
        pairs = len(data["personas"]) * len(data["goals"])
        return pairs * data["multiplier"]

    def to_schema(self) -> JobSubmissionSchema:
        data = self.cleaned_data
        persona_ids = [persona.uuid for persona in data["personas"]]
        goal_ids = [goal.content_id for goal in data["goals"]]
        return JobSubmissionSchema(
            job_name=data["job_name"],
            persona_ids=persona_ids,
            goal_ids=goal_ids,
            multiplier=data["multiplier"],
            target_id=data["target"].uuid,
            auto_evaluate=data["auto_evaluate"],
            eval_ids=self.chosen_eval_ids,
        )
