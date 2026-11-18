"""Search, filters and sort for the Evaluation runs list.

The browser re-applies these rules as you type (static/explorer/runs_filters.js), so keep the two
in step: picks within one dropdown are OR'd, the dropdowns and the search are AND'd. The server
applies them to the first render so a shared URL opens already filtered.
"""
from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field

from django.http import QueryDict

from careerbench_runner.explorer.queries import RunSummary, describe_target, list_run_summaries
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
class TargetGroup:
    label: str
    options: list[FilterOption]


@dataclass
class FilterChip:
    kind: str
    label: str


@dataclass
class RunFilters:
    query: str = ""
    targets: set[str] = field(default_factory=set)
    interfaces: set[str] = field(default_factory=set)
    statuses: set[str] = field(default_factory=set)
    sort: str = DEFAULT_SORT


@dataclass
class RunsPage:
    runs: list[RunSummary]
    hidden_uuids: set[uuid.UUID]
    filters: RunFilters
    target_groups: list[TargetGroup]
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
        options = []
        for group in self.target_groups:
            options.extend(group.options)
        return selection_label(options)

    @property
    def interface_label(self) -> str:
        return selection_label(self.interface_options)

    @property
    def status_label(self) -> str:
        return selection_label(self.status_options)


def selection_label(options: list[FilterOption]) -> str:
    """What a dropdown's button says: "Any", the one pick, or the first pick and "+N"."""
    picked = [option.label for option in options if option.checked]
    if not picked:
        return "Any"
    if len(picked) == 1:
        return picked[0]
    return f"{picked[0]} +{len(picked) - 1}"


def parse_run_filters(params: QueryDict) -> RunFilters:
    sort = params.get("sort", DEFAULT_SORT)
    if sort not in SORT_LABELS:
        sort = DEFAULT_SORT
    statuses = set()
    for status in params.getlist("status"):
        if status in STATUS_LABELS:
            statuses.add(status)
    return RunFilters(
        query=params.get("q", "").strip(),
        targets=set(params.getlist("target")),
        interfaces=set(params.getlist("interface")),
        statuses=statuses,
        sort=sort,
    )


def run_matches(run: RunSummary, filters: RunFilters) -> bool:
    if filters.query and filters.query.lower() not in run.search_text:
        return False
    if filters.targets and str(run.target_uuid) not in filters.targets:
        return False
    if filters.interfaces and run.target_interface not in filters.interfaces:
        return False
    if filters.statuses and run.status_key not in filters.statuses:
        return False
    return True


def sort_runs(runs: list[RunSummary], sort: str) -> list[RunSummary]:
    """Runs come in newest first; by pass rate, runs not graded yet go last and ties stay newest first."""
    if sort == DEFAULT_SORT:
        return runs
    rated = [run for run in runs if run.pass_pct is not None]
    unrated = [run for run in runs if run.pass_pct is None]
    rated.sort(key=lambda run: run.pass_pct, reverse=sort == "pass_desc")
    return rated + unrated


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


def build_target_groups(runs: list[RunSummary], picked: set[str]) -> list[TargetGroup]:
    """Every target, grouped by interface; within a group, targets with runs first, unused ones last."""
    run_counts = Counter(str(run.target_uuid) for run in runs)
    options_by_interface: dict[str, list[FilterOption]] = {}
    for target in Target.objects.order_by("name"):
        value = str(target.uuid)
        option = FilterOption(
            value=value,
            label=target.name,
            count=run_counts[value],
            detail=target_option_detail(target),
            checked=value in picked,
        )
        options_by_interface.setdefault(target.interface, []).append(option)

    groups = []
    for key in sorted(options_by_interface, key=interface_label):
        options = options_by_interface[key]
        used = [option for option in options if option.count]
        unused = [option for option in options if not option.count]
        groups.append(TargetGroup(label=interface_label(key), options=used + unused))
    return groups


def build_interface_options(runs: list[RunSummary], picked: set[str]) -> list[FilterOption]:
    run_counts = Counter(run.target_interface for run in runs)
    keys = set(registry.keys())
    keys.update(Target.objects.values_list("interface", flat=True))
    options = []
    for key in sorted(keys, key=interface_label):
        options.append(FilterOption(value=key, label=interface_label(key), count=run_counts[key], checked=key in picked))
    return options


def build_status_options(runs: list[RunSummary], picked: set[str]) -> list[FilterOption]:
    run_counts = Counter(run.status_key for run in runs)
    options = []
    for key, label in STATUS_LABELS.items():
        options.append(FilterOption(value=key, label=label, count=run_counts[key], checked=key in picked))
    return options


def active_chips(filters: RunFilters, page_options: list[tuple[str, list[FilterOption]]]) -> list[FilterChip]:
    chips = []
    if filters.query:
        chips.append(FilterChip(kind="Search", label=filters.query))
    for kind, options in page_options:
        for option in options:
            if option.checked:
                chips.append(FilterChip(kind=kind, label=option.label))
    return chips


def build_runs_page(params: QueryDict) -> RunsPage:
    filters = parse_run_filters(params)
    runs = list_run_summaries()
    target_groups = build_target_groups(runs, filters.targets)
    interface_options = build_interface_options(runs, filters.interfaces)
    status_options = build_status_options(runs, filters.statuses)

    # A pick with no checkbox (a deleted target, a typo) can't be shown or undone, so it doesn't filter.
    target_options = []
    for group in target_groups:
        target_options.extend(group.options)
    filters.targets = {option.value for option in target_options if option.checked}
    filters.interfaces = {option.value for option in interface_options if option.checked}

    hidden_uuids = {run.uuid for run in runs if not run_matches(run, filters)}
    chips = active_chips(
        filters,
        [("Target", target_options), ("Interface", interface_options), ("Status", status_options)],
    )
    return RunsPage(
        runs=sort_runs(runs, filters.sort),
        hidden_uuids=hidden_uuids,
        filters=filters,
        target_groups=target_groups,
        interface_options=interface_options,
        status_options=status_options,
        chips=chips,
    )
