"""Forms behind the Explorer's setup, Settings, Create a target and Generate a synthetic dataset pages.

The target and dataset forms only collect input: they build the same schemas the API accepts and
hand them to the same services (``TargetService().create``,
``JobSubmissionService().submit``), so a target or job made here is
indistinguishable from one made through the API.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from django import forms
from django.conf import settings
from django.utils import timezone

from careerbench_runner.content.models import ContentStatus, EvalDefinition, GoalDefinition, Persona, without_demo
from careerbench_runner.core.models import ProviderKey
from careerbench_runner.evals.judges import JUDGE_SOURCE_CONFIGURED, JUDGE_SOURCE_OVERRIDE
from careerbench_runner.evals.schemas import EvalRunSubmissionSchema
from careerbench_runner.explorer.evaluate_queries import judge_slot_counts
from careerbench_runner.explorer.pools import (
    MODE_ALL,
    MODE_LABEL,
    MODE_PICK,
    POOL_MODE_CHOICES,
    ContentPool,
    build_pool,
    resolve_pool,
)
from careerbench_runner.jobs.enums import JobStatus, JudgeMode, TranscriptStatus
from careerbench_runner.jobs.models import EvalRun, SyntheticJob
from careerbench_runner.jobs.schemas import JobSubmissionSchema
from careerbench_runner.targets.enums import TargetStatus
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.registry import registry
from careerbench_runner.targets.schemas import TargetCreateSchema

# The shipped LLM interfaces get real fields; an interface with an ``options_form`` gets that form's
# fields; any other interface takes a url and raw JSON options.
LLM_INTERFACES = ("anthropic", "openrouter")

# Mirrors AnthropicAdvisor.effort; not imported so the Explorer loads without the anthropic app installed.
EFFORT_CHOICES = [
    ("", "Choose an effort"),
    ("none", "none: no thinking, cheapest"),
    ("low", "low: brief thinking"),
    ("medium", "medium: more thinking, more output tokens"),
    ("high", "high: the most thinking, the most output tokens"),
]


@dataclass
class InterfaceTile:
    key: str
    title: str
    detail: str
    options_summary: str
    can_test: bool


# The form fields each LLM interface shows; any other interface shows the url and raw JSON options.
LLM_OPTION_FIELDS = {
    "anthropic": ["model", "effort", "max_tokens", "system_prompt"],
    "openrouter": ["model", "temperature", "max_tokens", "system_prompt"],
}


def first_sentence(text: str) -> str:
    plain = text.replace("``", "")
    sentence, separator, _rest = plain.partition(". ")
    if separator:
        return sentence + "."
    return sentence


def interface_tiles() -> list[InterfaceTile]:
    tiles = []
    for interface in registry.all():
        option_fields = LLM_OPTION_FIELDS.get(interface.key)
        if interface.options_form is not None:
            summary = f"{len(interface.options_form.base_fields)} options"
        elif option_fields is None:
            summary = "url and options"
        else:
            summary = f"{len(option_fields)} options"
        tiles.append(
            InterfaceTile(
                key=interface.key,
                title=interface.display_name,
                detail=first_sentence(interface.description),
                options_summary=summary,
                can_test=interface.can_send_test_message,
            )
        )
    return tiles


def default_interface_key() -> str:
    keys = [interface.key for interface in registry.all()]
    if "anthropic" in keys:
        return "anthropic"
    if keys:
        return keys[0]
    return ""


class TargetForm(forms.Form):
    name = forms.CharField(max_length=255, help_text="Shown on datasets and evaluation runs. Must be unique.")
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
        help_text="Empty: the shipped neutral career-coaching prompt.",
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

    def __init__(self, *args: Any, for_test_message: bool = False, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["interface"].choices = registry.choices()
        self.fields["interface"].initial = default_interface_key()
        # A test message checks the advisor's configuration; the name only matters when saving.
        if for_test_message:
            self.fields["name"].required = False
        # Interfaces with their own options form, each bound to the same POST under its key as prefix.
        self.interface_forms = {
            interface.key: interface.options_form(self.data if self.is_bound else None, prefix=interface.key)
            for interface in registry.all()
            if interface.options_form is not None
        }

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        options_form = self.interface_forms.get(cleaned.get("interface", ""))
        if options_form is not None and not options_form.is_valid():
            self.add_error(None, "Check the options of this interface.")
        return cleaned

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

    def creation_options(self) -> dict[str, Any]:
        """The interface's creation options, as ``POST /api/targets`` takes them."""
        data = self.cleaned_data
        interface = data["interface"]
        if interface in self.interface_forms:
            return self.interface_forms[interface].options()
        if interface not in LLM_INTERFACES:
            return data["options_json"]
        options: dict[str, Any] = {"model": data["model"]}
        if data["system_prompt"].strip():
            options["system_prompt"] = data["system_prompt"]
        if data["max_tokens"] is not None:
            options["max_tokens"] = data["max_tokens"]
        if interface == "anthropic" and data["effort"]:
            options["effort"] = data["effort"]
        if interface == "openrouter" and data["temperature"] is not None:
            options["temperature"] = data["temperature"]
        return options

    def to_schema(self) -> TargetCreateSchema:
        data = self.cleaned_data
        interface = data["interface"]
        options = self.creation_options()
        if interface not in LLM_INTERFACES:
            return TargetCreateSchema(name=data["name"], interface=interface, url=data["url"] or None, options=options)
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


class ToolServerForm(forms.Form):
    server = forms.CharField(max_length=128, strip=True)
    url = forms.URLField(label="MCP URL", assume_scheme="https")
    api_key = forms.CharField(label="API key", widget=forms.PasswordInput, strip=True)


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
        return persona.name or persona.slug or str(persona.uuid)[:8]


class GoalChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, goal: GoalDefinition) -> str:
        return goal.name or goal.slug


class EvalChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, eval_definition: EvalDefinition) -> str:
        return eval_definition.name or eval_definition.slug


class LabelTokenField(forms.MultipleChoiceField):
    """Label chips posted as ``dimension:value``. Any well-formed token is accepted; unknown ones match nothing."""

    def valid_value(self, value: Any) -> bool:
        dimension, separator, label_value = str(value).partition(":")
        return separator != "" and dimension != "" and label_value != ""


PAIR_MODE_SAMPLE = "sample"
PAIR_MODE_ALL = "all"
PAIR_MODE_CHOICES = [
    (PAIR_MODE_SAMPLE, "Random sample"),
    (PAIR_MODE_ALL, "Every persona × every goal"),
]

LEARNER_PROVIDER_CHOICES = [("anthropic", "Anthropic"), ("openrouter", "OpenRouter")]


def empty_pool_error(prefix: str, items_field: str, mode: str, noun: str, plural: str = "") -> tuple[str, str]:
    """The field to flag and the message when a pool's mode selects nothing."""
    plural = plural or f"{noun}s"
    if mode == MODE_PICK:
        return items_field, f"Tick at least one {noun}."
    if mode == MODE_LABEL:
        return f"{prefix}_label", f"No published {plural} match these labels."
    return f"{prefix}_mode", f"No published {plural} are loaded. Use Load content on the Settings page first."


def today_seed() -> int:
    """Today as 20261103: a readable default seed that changes daily."""
    today = timezone.localdate()
    return int(today.strftime("%Y%m%d"))


class JobForm(forms.Form):
    """The Generate a synthetic dataset form.

    Each pool (personas, goals) is narrowed by its mode and resolved to ids on the server, so the job
    sent to ``JobSubmissionService`` lists exactly the personas and goals the page showed.
    """

    job_name = forms.CharField(
        required=False,
        max_length=255,
        label="Dataset name",
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
    )
    target = TargetChoiceField(
        queryset=Target.objects.none(), empty_label=None, to_field_name="uuid", widget=forms.RadioSelect
    )
    persona_mode = forms.ChoiceField(choices=POOL_MODE_CHOICES, initial=MODE_ALL, widget=forms.RadioSelect)
    persona_label = LabelTokenField(required=False)
    personas = PersonaChoiceField(
        queryset=Persona.objects.none(), to_field_name="uuid", widget=forms.CheckboxSelectMultiple, required=False
    )
    goal_mode = forms.ChoiceField(choices=POOL_MODE_CHOICES, initial=MODE_ALL, widget=forms.RadioSelect)
    goal_label = LabelTokenField(required=False)
    goals = GoalChoiceField(
        queryset=GoalDefinition.objects.none(), to_field_name="uuid", widget=forms.CheckboxSelectMultiple, required=False
    )
    pair_mode = forms.ChoiceField(choices=PAIR_MODE_CHOICES, initial=PAIR_MODE_SAMPLE, widget=forms.RadioSelect)
    sample_size = forms.IntegerField(required=False, min_value=1, initial=50, label="Persona × goal pairs to sample")
    seed = forms.IntegerField(
        required=False,
        label="Random seed",
        help_text="Random seed: the same seed and pools pick the same pairs; empty picks a random seed and saves it on the dataset.",
    )
    multiplier = forms.IntegerField(min_value=1, initial=1, label="Runs per pair")
    max_turns = forms.IntegerField(
        min_value=1,
        max_value=50,
        label="Max turns",
        help_text="Max turns: learner messages before a conversation stops, each answered by the advisor.",
    )
    learner_provider = forms.ChoiceField(choices=LEARNER_PROVIDER_CHOICES, label="Learner provider")
    learner_model = forms.CharField(
        max_length=255,
        label="Model playing the learner",
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
        help_text="Keep this fixed across datasets you plan to compare.",
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["target"].queryset = Target.objects.filter(status=TargetStatus.READY).order_by("name")
        personas = without_demo(Persona.objects.filter(status=ContentStatus.PUBLISHED))
        goals = without_demo(GoalDefinition.objects.filter(status=ContentStatus.PUBLISHED))
        self.persona_rows = list(personas.order_by("name", "slug"))
        self.goal_rows = list(goals.order_by("name", "slug"))
        self.fields["personas"].queryset = personas
        self.fields["goals"].queryset = goals
        self.fields["seed"].initial = today_seed()
        self.fields["max_turns"].initial = settings.MAX_MESSAGES_PER_TRANSCRIPT // 2
        self.fields["learner_provider"].initial = settings.PERSONA_LLM_PROVIDER
        self.fields["learner_model"].initial = settings.PERSONA_ROLEPLAYING_LLM
        self.chosen_personas: list[Persona] = []
        self.chosen_goals: list[GoalDefinition] = []

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        self.chosen_personas = resolve_pool(
            cleaned.get("persona_mode", MODE_ALL),
            self.persona_rows,
            cleaned.get("persona_label", []),
            cleaned.get("personas", []),
        )
        if not self.chosen_personas:
            field_name, message = empty_pool_error("persona", "personas", cleaned.get("persona_mode", MODE_ALL), "persona")
            self.add_error(field_name, message)

        self.chosen_goals = resolve_pool(
            cleaned.get("goal_mode", MODE_ALL),
            self.goal_rows,
            cleaned.get("goal_label", []),
            cleaned.get("goals", []),
        )
        if not self.chosen_goals:
            field_name, message = empty_pool_error("goal", "goals", cleaned.get("goal_mode", MODE_ALL), "goal")
            self.add_error(field_name, message)

        if cleaned.get("pair_mode") == PAIR_MODE_SAMPLE:
            self.check_sample_size(cleaned.get("sample_size"))
        return cleaned

    def check_sample_size(self, sample_size: int | None) -> None:
        if sample_size is None:
            if "sample_size" not in self.errors:
                self.add_error("sample_size", "Say how many pairs to sample, or run every pair.")
            return
        every_pair = len(self.chosen_personas) * len(self.chosen_goals)
        if every_pair and sample_size > every_pair:
            self.add_error("sample_size", f"Only {every_pair} pairs match the current personas and goals.")

    @property
    def is_sampled(self) -> bool:
        return self.cleaned_data["pair_mode"] == PAIR_MODE_SAMPLE

    @property
    def pair_count(self) -> int:
        if self.is_sampled:
            return self.cleaned_data["sample_size"]
        return len(self.chosen_personas) * len(self.chosen_goals)

    @property
    def conversation_count(self) -> int:
        return self.pair_count * self.cleaned_data["multiplier"]

    @property
    def persona_llm(self) -> dict[str, Any] | None:
        """The learner override in the API's shape, or None when it matches the deployment's PERSONA_* settings."""
        provider = self.cleaned_data["learner_provider"]
        model = self.cleaned_data["learner_model"]
        if provider == settings.PERSONA_LLM_PROVIDER and model == settings.PERSONA_ROLEPLAYING_LLM:
            return None
        return {"provider": provider, "model_identifier": model, "temperature": settings.PERSONA_TEMPERATURE}

    @property
    def chosen_job_name(self) -> str:
        return self.cleaned_data["job_name"].strip() or default_job_name(self.cleaned_data["target"])

    def pools(self) -> list[ContentPool]:
        persona_pool = build_pool(
            "personas",
            "persona",
            "Personas",
            self.persona_rows,
            self["persona_mode"].value() or MODE_ALL,
            self["persona_label"].value() or [],
            pool_values(self["personas"].value()),
        )
        goal_pool = build_pool(
            "goals",
            "goal",
            "Goals",
            self.goal_rows,
            self["goal_mode"].value() or MODE_ALL,
            self["goal_label"].value() or [],
            pool_values(self["goals"].value()),
        )
        persona_pool.errors = field_errors(self, ["persona_mode", "persona_label", "personas"])
        goal_pool.errors = field_errors(self, ["goal_mode", "goal_label", "goals"])
        return [persona_pool, goal_pool]

    def to_schema(self) -> JobSubmissionSchema:
        data = self.cleaned_data
        persona_ids = [persona.uuid for persona in self.chosen_personas]
        goal_ids = [goal.content_id for goal in self.chosen_goals]
        sample_size = None
        seed = None
        if self.is_sampled:
            sample_size = data["sample_size"]
            seed = data["seed"]
        return JobSubmissionSchema(
            job_name=self.chosen_job_name,
            persona_ids=persona_ids,
            goal_ids=goal_ids,
            multiplier=data["multiplier"],
            sample_size=sample_size,
            seed=seed,
            max_turns=data["max_turns"],
            target_id=data["target"].uuid,
            persona_llm=self.persona_llm,
            auto_evaluate=False,
        )


JUDGE_SOURCE_CHOICES = [
    (JUDGE_SOURCE_CONFIGURED, "Use each criterion's configured judge (recommended)"),
    (JUDGE_SOURCE_OVERRIDE, "Override with one model"),
]

# The override panel must include an Anthropic judge, so the one override model is an Anthropic one.
JUDGE_EFFORT_CHOICES = [
    ("", "Deployment default"),
    ("low", "low"),
    ("medium", "medium"),
    ("high", "high"),
]


def default_override_model() -> str:
    for judge in settings.JUDGE_PANEL:
        if judge["provider"] == "anthropic":
            return judge["model_identifier"]
    return ""


def next_available_name(base: str, taken: set[str]) -> str:
    """Return base, or base · v2 / v3 / … when that name is already used."""
    if base not in taken:
        return base
    version = 2
    while True:
        candidate = f"{base} · v{version}"
        if candidate not in taken:
            return candidate
        version += 1


def today_label() -> str:
    today = timezone.localdate()
    return f"{today:%b} {today.day}"


def default_job_name(target: Target) -> str:
    """"echo · Nov 16", or with · v2 when that name is taken."""
    base = f"{target.name} · {today_label()}"
    taken = set(SyntheticJob.objects.exclude(name="").values_list("name", flat=True))
    return next_available_name(base, taken)


def default_run_name(job: SyntheticJob) -> str:
    """"coach-baseline · echo · Nov 16", or with · v2 when that name is taken."""
    dataset = job.name or str(job.uuid)[:8]
    target = job.target.name if job.target_id else "Advisor"
    base = f"{dataset} · {target} · {today_label()}"
    taken = set(EvalRun.objects.exclude(name="").values_list("name", flat=True))
    return next_available_name(base, taken)


class DatasetChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, job: SyntheticJob) -> str:
        return job.name or str(job.uuid)[:8]


class EvaluateForm(forms.Form):
    """The Evaluate a dataset form; ``to_schema`` builds the payload ``POST /api/evaluate-job`` takes."""

    dataset = DatasetChoiceField(
        queryset=SyntheticJob.objects.none(), empty_label=None, to_field_name="uuid", widget=forms.RadioSelect
    )
    eval_mode = forms.ChoiceField(choices=POOL_MODE_CHOICES, initial=MODE_ALL, widget=forms.RadioSelect)
    eval_label = LabelTokenField(required=False)
    evals = EvalChoiceField(
        queryset=EvalDefinition.objects.none(), to_field_name="uuid", widget=forms.CheckboxSelectMultiple, required=False
    )
    include_drafts = forms.BooleanField(required=False, label="Include proposed criteria")
    judge_source = forms.ChoiceField(
        choices=JUDGE_SOURCE_CHOICES, initial=JUDGE_SOURCE_CONFIGURED, widget=forms.RadioSelect
    )
    judge_model = forms.CharField(
        required=False,
        max_length=255,
        label="Judge model for every criterion",
        widget=forms.TextInput(attrs={"autocomplete": "off"}),
        help_text="An Anthropic model id, such as claude-opus-4-6.",
    )
    judge_effort = forms.ChoiceField(required=False, choices=JUDGE_EFFORT_CHOICES, label="Thinking effort")
    judge_mode = forms.ChoiceField(
        choices=[(JudgeMode.BATCH, "Batch API"), (JudgeMode.SYNC, "Sync")],
        initial=JudgeMode.BATCH,
        widget=forms.RadioSelect,
    )
    run_name = forms.CharField(required=False, max_length=255, label="Run name")

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.fields["dataset"].queryset = SyntheticJob.objects.all()
        evals = without_demo(EvalDefinition.objects.exclude(status=ContentStatus.REMOVED))
        self.eval_rows = list(evals.order_by("name", "slug"))
        self.fields["evals"].queryset = evals
        self.fields["judge_model"].initial = default_override_model()
        self.chosen_evals: list[EvalDefinition] = []

    def clean_dataset(self) -> SyntheticJob:
        job = self.cleaned_data["dataset"]
        if job.status in (JobStatus.PENDING, JobStatus.IN_PROGRESS):
            raise forms.ValidationError("This dataset is still generating. Evaluate it once it finishes.")
        if not job.transcripts.filter(status=TranscriptStatus.COMPLETED).exists():
            raise forms.ValidationError("This dataset has no finished conversations to evaluate.")
        return job

    def clean(self) -> dict[str, Any]:
        cleaned = super().clean()
        candidates = []
        for eval_definition in self.eval_rows:
            if cleaned.get("include_drafts") or eval_definition.status == ContentStatus.PUBLISHED:
                candidates.append(eval_definition)
        # A ticked proposed eval stays hidden, and isn't sent, while Include proposed evals is off.
        ticked = set(cleaned.get("evals", []))
        picked = [eval_definition for eval_definition in candidates if eval_definition in ticked]
        mode = cleaned.get("eval_mode", MODE_ALL)
        self.chosen_evals = resolve_pool(mode, candidates, cleaned.get("eval_label", []), picked)
        if not self.chosen_evals:
            field_name, message = empty_pool_error("eval", "evals", mode, "criterion", plural="criteria")
            self.add_error(field_name, message)
        if cleaned.get("judge_source") == JUDGE_SOURCE_OVERRIDE and not cleaned.get("judge_model"):
            self.add_error("judge_model", "Name the model that judges every criterion, or use the configured judges.")
        return cleaned

    @property
    def is_override(self) -> bool:
        return self.cleaned_data["judge_source"] == JUDGE_SOURCE_OVERRIDE

    @property
    def conversation_count(self) -> int:
        return self.cleaned_data["dataset"].transcripts.filter(status=TranscriptStatus.COMPLETED).count()

    @property
    def chosen_run_name(self) -> str:
        return self.cleaned_data["run_name"].strip() or default_run_name(self.cleaned_data["dataset"])

    def override_judges(self) -> list[dict[str, Any]]:
        judge = {"provider": "anthropic", "model_identifier": self.cleaned_data["judge_model"].strip()}
        if self.cleaned_data["judge_effort"]:
            judge["effort"] = self.cleaned_data["judge_effort"]
        return [judge]

    def judge_panel(self) -> list[dict[str, Any]]:
        """The panel that scores evals without their own judge: the override, or JUDGE_PANEL."""
        if self.is_override:
            return self.override_judges()
        return list(settings.JUDGE_PANEL)

    def pool(self) -> ContentPool:
        include_drafts = self["include_drafts"].value() is True
        eval_pool = build_pool(
            "evals",
            "eval",
            "Criteria",
            self.eval_rows,
            self["eval_mode"].value() or MODE_ALL,
            self["eval_label"].value() or [],
            pool_values(self["evals"].value()),
            include_drafts=include_drafts,
            extras=judge_slot_counts(self.eval_rows, list(settings.JUDGE_PANEL)),
        )
        eval_pool.errors = field_errors(self, ["eval_mode", "eval_label", "evals"])
        return eval_pool

    def to_schema(self) -> EvalRunSubmissionSchema:
        data = self.cleaned_data
        eval_ids = [eval_definition.content_id for eval_definition in self.chosen_evals]
        judges = None
        if self.is_override:
            judges = self.override_judges()
        return EvalRunSubmissionSchema(
            eval_run_name=self.chosen_run_name,
            synthetic_job_id=data["dataset"].uuid,
            eval_ids=eval_ids,
            judges=judges,
            judge_source=data["judge_source"],
            include_drafts=data["include_drafts"],
            judge_mode=data["judge_mode"],
        )


def field_errors(form: forms.Form, field_names: list[str]) -> list[str]:
    """Errors on several fields, for a pool that shows them in one place."""
    if not form.is_bound:
        return []
    messages = []
    for field_name in field_names:
        messages.extend(form.errors.get(field_name, []))
    return messages


def pool_values(raw: Any) -> list[str]:
    """A checkbox field's bound or initial value as strings (initial values may be model rows)."""
    if not raw:
        return []
    values = []
    for value in raw:
        values.append(str(getattr(value, "uuid", value)))
    return values
