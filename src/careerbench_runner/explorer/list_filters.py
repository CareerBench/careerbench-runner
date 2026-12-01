"""Search, filters and sort for the Evaluation runs and Synthetic datasets lists.

The browser re-applies these rules as you type (static/explorer/list_filters.js), so keep the two
in step: picks within one dropdown are OR'd, the dropdowns and the search are AND'd. The server
applies them to the first render so a shared URL opens already filtered. Option counts are totals
over every item and ignore the other filters.
"""
from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass

from django.http import QueryDict

from careerbench_runner.explorer.queries import (
    JobSummary,
    RunSummary,
    describe_target,
    list_run_summaries,
    persona_model_label,
)
from careerbench_runner.jobs.models import SyntheticJob
from careerbench_runner.targets.models import Target
from careerbench_runner.targets.registry import registry

STATUS_LABELS = {"completed": "Completed", "running": "Running", "failed": "Failed"}
SORT_LABELS = {"newest": "Newest first", "pass_desc": "Highest pass rate", "pass_asc": "Lowest pass rate"}
DEFAULT_SORT = "newest"


@dataclass
class FilterOption:
    value: str
    label: str
    count: int
    detail: str = ""
    checked: bool = False


@dataclass
class OptionGroup:
    label: str
    options: list[FilterOption]


@dataclass
class FilterChip:
    kind: str
    label: str


def selection_label(options: list[FilterOption]) -> str:
    """What a dropdown's button says: "Any", the one pick, or the first pick and "+N"."""
    picked = [option.label for option in options if option.checked]
    if not picked:
        return "Any"
    if len(picked) == 1:
        return picked[0]
    return f"{picked[0]} +{len(picked) - 1}"


def flatten(groups: list[OptionGroup]) -> list[FilterOption]:
    options = []
    for group in groups:
        options.extend(group.options)
    return options


def checked_values(options: list[FilterOption]) -> set[str]:
    """The picks that have a checkbox; a value in the URL without one (a deleted target, a typo)
    can't be shown or undone, so it doesn't filter."""
    return {option.value for option in options if option.checked}


def matches(search_text: str, facets: dict[str, str], query: str, picks: dict[str, set[str]]) -> bool:
    if query and query.lower() not in search_text:
        return False
    for name, wanted in picks.items():
        if wanted and facets[name] not in wanted:
            return False
    return True


def active_chips(query: str, filters: list[tuple[str, list[FilterOption]]]) -> list[FilterChip]:
    chips = []
    if query:
        chips.append(FilterChip(kind="Search", label=query))
    for kind, options in filters:
        for option in options:
            if option.checked:
                chips.append(FilterChip(kind=kind, label=option.label))
    return chips


def interface_label(key: str) -> str:
    if key in registry:
        return registry.get(key).display_name
    return key


def target_option_detail(target: Target) -> str:
    """The target's model, or its URL host when it has no model to name."""
    model = describe_target(target).get("model", "")
    if model:
        return model
    base = (target.url or "").rstrip("/")
    return base.split("://", 1)[-1]


def build_target_groups(counts: Counter, picked: set[str]) -> list[OptionGroup]:
    """Every target, grouped by interface; within a group, targets in use first, unused ones last."""
    options_by_interface: dict[str, list[FilterOption]] = {}
    for target in Target.objects.order_by("name"):
        value = str(target.uuid)
        option = FilterOption(
            value=value,
            label=target.name,
            count=counts[value],
            detail=target_option_detail(target),
            checked=value in picked,
        )
        options_by_interface.setdefault(target.interface, []).append(option)

    groups = []
    for key in sorted(options_by_interface, key=interface_label):
        options = options_by_interface[key]
        used = [option for option in options if option.count]
        unused = [option for option in options if not option.count]
        groups.append(OptionGroup(label=interface_label(key), options=used + unused))
    return groups


def build_interface_options(counts: Counter, picked: set[str]) -> list[FilterOption]:
    keys = set(registry.keys())
    keys.update(Target.objects.values_list("interface", flat=True))
    options = []
    for key in sorted(keys, key=interface_label):
        options.append(FilterOption(value=key, label=interface_label(key), count=counts[key], checked=key in picked))
    return options


def build_counted_options(counts: Counter, picked: set[str]) -> list[FilterOption]:
    """One option per value that occurs, labelled with the value itself."""
    options = []
    for value in sorted(counts):
        options.append(FilterOption(value=value, label=value, count=counts[value], checked=value in picked))
    return options


# ── Evaluation runs ─────────────────────────────────────────────────────────


@dataclass
class RunsPage:
    runs: list[RunSummary]
    hidden_uuids: set[uuid.UUID]
    query: str
    sort: str
    target_groups: list[OptionGroup]
    interface_options: list[FilterOption]
    status_options: list[FilterOption]
    chips: list[FilterChip]

    @property
    def total_count(self) -> int:
        return len(self.runs)

    @property
    def shown_count(self) -> int:
        return len(self.runs) - len(self.hidden_uuids)

    @property
    def sort_options(self) -> list[tuple[str, str]]:
        return list(SORT_LABELS.items())

    @property
    def target_label(self) -> str:
        return selection_label(flatten(self.target_groups))

    @property
    def interface_label(self) -> str:
        return selection_label(self.interface_options)

    @property
    def status_label(self) -> str:
        return selection_label(self.status_options)


def run_facets(run: RunSummary) -> dict[str, str]:
    return {"target": str(run.target_uuid), "interface": run.target_interface, "status": run.status_key}


def sort_runs(runs: list[RunSummary], sort: str) -> list[RunSummary]:
    """Runs come in newest first; by pass rate, runs not graded yet go last and ties stay newest first."""
    if sort == DEFAULT_SORT:
        return runs
    rated = [run for run in runs if run.pass_pct is not None]
    unrated = [run for run in runs if run.pass_pct is None]
    rated.sort(key=lambda run: run.pass_pct, reverse=sort == "pass_desc")
    return rated + unrated


def build_status_options(counts: Counter, picked: set[str]) -> list[FilterOption]:
    options = []
    for key, label in STATUS_LABELS.items():
        options.append(FilterOption(value=key, label=label, count=counts[key], checked=key in picked))
    return options


def build_runs_page(params: QueryDict) -> RunsPage:
    runs = list_run_summaries()
    query = params.get("q", "").strip()
    sort = params.get("sort", DEFAULT_SORT)
    if sort not in SORT_LABELS:
        sort = DEFAULT_SORT

    target_groups = build_target_groups(
        Counter(str(run.target_uuid) for run in runs), set(params.getlist("target"))
    )
    interface_options = build_interface_options(
        Counter(run.target_interface for run in runs), set(params.getlist("interface"))
    )
    status_options = build_status_options(Counter(run.status_key for run in runs), set(params.getlist("status")))
    target_options = flatten(target_groups)
    picks = {
        "target": checked_values(target_options),
        "interface": checked_values(interface_options),
        "status": checked_values(status_options),
    }

    hidden_uuids = set()
    for run in runs:
        if not matches(run.search_text, run_facets(run), query, picks):
            hidden_uuids.add(run.uuid)
    chips = active_chips(
        query, [("Target", target_options), ("Interface", interface_options), ("Status", status_options)]
    )
    return RunsPage(
        runs=sort_runs(runs, sort),
        hidden_uuids=hidden_uuids,
        query=query,
        sort=sort,
        target_groups=target_groups,
        interface_options=interface_options,
        status_options=status_options,
        chips=chips,
    )


# ── Synthetic datasets ──────────────────────────────────────────────────────


@dataclass
class DatasetsPage:
    """The filters over the datasets the Status tab shows; the counts are over every dataset."""

    dataset_total: int
    shown_count: int
    hidden_uuids: set[uuid.UUID]
    query: str
    target_groups: list[OptionGroup]
    interface_options: list[FilterOption]
    persona_model_options: list[FilterOption]
    chips: list[FilterChip]

    @property
    def target_label(self) -> str:
        return selection_label(flatten(self.target_groups))

    @property
    def interface_label(self) -> str:
        return selection_label(self.interface_options)

    @property
    def persona_model_label(self) -> str:
        return selection_label(self.persona_model_options)


def dataset_facets(dataset: JobSummary) -> dict[str, str]:
    return {
        "target": str(dataset.target_uuid),
        "interface": dataset.target_interface,
        "persona_model": dataset.persona_model,
    }


def build_datasets_page(params: QueryDict, datasets: list[JobSummary]) -> DatasetsPage:
    target_counts: Counter = Counter()
    interface_counts: Counter = Counter()
    persona_model_counts: Counter = Counter()
    all_jobs = list(SyntheticJob.objects.select_related("target"))
    for job in all_jobs:
        if job.target is not None:
            target_counts[str(job.target.uuid)] += 1
            interface_counts[job.target.interface] += 1
        persona_model_counts[persona_model_label(job)] += 1

    query = params.get("q", "").strip()
    target_groups = build_target_groups(target_counts, set(params.getlist("target")))
    interface_options = build_interface_options(interface_counts, set(params.getlist("interface")))
    persona_model_options = build_counted_options(persona_model_counts, set(params.getlist("persona_model")))
    target_options = flatten(target_groups)
    picks = {
        "target": checked_values(target_options),
        "interface": checked_values(interface_options),
        "persona_model": checked_values(persona_model_options),
    }

    hidden_uuids = set()
    for dataset in datasets:
        if not matches(dataset.search_text, dataset_facets(dataset), query, picks):
            hidden_uuids.add(dataset.uuid)
    chips = active_chips(
        query,
        [("Target", target_options), ("Interface", interface_options), ("Persona model", persona_model_options)],
    )
    return DatasetsPage(
        dataset_total=len(all_jobs),
        shown_count=len(datasets) - len(hidden_uuids),
        hidden_uuids=hidden_uuids,
        query=query,
        target_groups=target_groups,
        interface_options=interface_options,
        persona_model_options=persona_model_options,
        chips=chips,
    )
