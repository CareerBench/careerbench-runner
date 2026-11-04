"""Content pools for the Generate and Evaluate forms: All published, Filter by label, or Choose.

A pool is one kind of content (personas, goals or evals) and the way the form narrows it. The form
posts the mode, the label chips and the ticked items; ``resolve_pool`` turns them into the rows to
send, using the matching rule in ``content/labels.py``. ``label_pools.js`` mirrors the rule so the
counts on the page update while the user clicks.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from django.urls import reverse

from careerbench_runner.content import labels as content_labels

MODE_ALL = "all"
MODE_LABEL = "label"
MODE_PICK = "pick"
POOL_MODE_CHOICES = [
    (MODE_ALL, "All published"),
    (MODE_LABEL, "Filter by label"),
    (MODE_PICK, "Choose"),
]

# Bench detail page for each kind, so the Choose list can link to what each item is.
DETAIL_URL_NAMES = {
    "personas": "explorer:bench_persona",
    "goals": "explorer:bench_goal",
    "evals": "explorer:bench_eval",
}


@dataclass
class PoolItem:
    value: str
    name: str
    href: str
    checked: bool
    is_draft: bool


@dataclass
class PoolMode:
    value: str
    label: str
    detail: str
    checked: bool


@dataclass
class ContentPool:
    kind: str
    prefix: str
    title: str
    mode: str
    total: int
    count: int
    modes: list[PoolMode]
    groups: list[content_labels.FacetGroup]
    selected_values: list[str] = field(default_factory=list)
    items: list[PoolItem] = field(default_factory=list)
    # One {"labels": ..., "draft": ...} entry per item, in item order, for label_pools.js (via json_script).
    script_entries: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def heading(self) -> str:
        return f"{self.title} · {self.count} of {self.total}"


def normalized_labels(labels: dict[str, Any]) -> dict[str, list[str]]:
    """Every dimension as a list, the shape ``label_pools.js`` matches against."""
    normalized = {}
    for dimension in labels:
        normalized[dimension] = content_labels.label_values(labels, dimension)
    return normalized


def resolve_pool(mode: str, rows: Sequence[Any], label_tokens: list[str], picked: Sequence[Any]) -> list[Any]:
    """The rows a pool's mode selects. ``picked`` only matters in Choose mode; drop drafts from ``rows`` first."""
    if mode == MODE_PICK:
        return list(picked)
    if mode != MODE_LABEL:
        return list(rows)
    selection = content_labels.parse_selection(label_tokens)
    selected = []
    for row in rows:
        if content_labels.matches(row.labels or {}, selection):
            selected.append(row)
    return selected


def mode_choices(kind: str, title: str, total: int, groups: list[content_labels.FacetGroup], chosen: str) -> list[PoolMode]:
    group_titles = []
    for group in groups:
        group_titles.append(group.title.lower())
    if group_titles:
        label_detail = "Narrow by " + ", ".join(group_titles)
    else:
        label_detail = f"No labels are loaded for {kind} yet"
    noun = title.lower()
    details = {
        MODE_ALL: f"All {total} published {noun}",
        MODE_LABEL: label_detail,
        MODE_PICK: f"Pick specific {noun}",
    }
    modes = []
    for value, label in POOL_MODE_CHOICES:
        modes.append(PoolMode(value=value, label=label, detail=details[value], checked=value == chosen))
    return modes


def is_draft(row: Any) -> bool:
    return row.status != "published"


def build_pool(
    kind: str,
    prefix: str,
    title: str,
    rows: Sequence[Any],
    mode: str,
    label_tokens: list[str],
    picked_values: list[str],
    include_drafts: bool = False,
    extras: dict[str, dict[str, Any]] | None = None,
) -> ContentPool:
    """The view model for one pool, from the form's current (bound or initial) values.

    ``rows`` may include drafts; they only count, ticked or not, while ``include_drafts`` is on (the
    page script toggles them live). ``extras`` adds fields to an item's script entry, keyed by uuid.
    """
    if extras is None:
        extras = {}

    visible_labels = []
    visible_values = []
    script_entries = []
    for row in rows:
        labels = normalized_labels(row.labels or {})
        if include_drafts or not is_draft(row):
            visible_labels.append(labels)
            visible_values.append(str(row.uuid))
        entry = {"labels": labels, "draft": is_draft(row)}
        entry.update(extras.get(str(row.uuid), {}))
        script_entries.append(entry)
    selection = content_labels.parse_selection(label_tokens)
    groups = content_labels.facet_groups(kind, visible_labels, selection)

    detail_url_name = DETAIL_URL_NAMES[kind]
    picked = set(picked_values)
    items = []
    for row in rows:
        value = str(row.uuid)
        items.append(
            PoolItem(
                value=value,
                name=row.name or row.slug,
                href=reverse(detail_url_name, args=[row.slug]),
                checked=value in picked,
                is_draft=is_draft(row),
            )
        )

    if mode == MODE_PICK:
        selected_values = []
        for item in items:
            if item.is_draft and not include_drafts:
                continue
            if item.value in picked:
                selected_values.append(item.value)
    elif mode == MODE_LABEL:
        selected_values = []
        for value, labels in zip(visible_values, visible_labels):
            if content_labels.matches(labels, selection):
                selected_values.append(value)
    else:
        selected_values = visible_values

    return ContentPool(
        kind=kind,
        prefix=prefix,
        title=title,
        mode=mode,
        total=len(visible_labels),
        count=len(selected_values),
        selected_values=selected_values,
        modes=mode_choices(kind, title, len(visible_labels), groups, mode),
        groups=groups,
        items=items,
        script_entries=script_entries,
    )
