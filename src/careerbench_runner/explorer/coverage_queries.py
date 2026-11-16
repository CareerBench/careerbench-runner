"""The coverage matrix: which evals apply to which goals, and the same counts by topic.

Rows are goals and columns are evals. A cell is marked when ``eval_applies_to_goal`` says the
eval applies, the same rule as the goal page's "Evals that apply" and the eval page's goal
list. Topics are the ``content_category`` labels loaded with the bench content.
"""
from __future__ import annotations

import csv
import io
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urlencode

from django.http import QueryDict
from django.urls import reverse

from careerbench_runner.content import labels as content_labels
from careerbench_runner.explorer import bench_queries
from careerbench_runner.explorer.bench_queries import BenchCard

FILTER_KEYS = ("goal_category", "eval_category", "goal", "eval")


@dataclass
class CoverageOption:
    """One goal or eval in the flat sidebar list. Checked only when its slug is selected."""

    value: str
    label: str
    checked: bool


@dataclass
class CoverageFilter:
    """The full goal list or the full eval list. Topics are chosen from the summary table."""

    title: str
    item_param: str
    options: list[CoverageOption]


@dataclass
class CoverageChip:
    label: str
    url: str


@dataclass
class CoverageColumn:
    card: BenchCard
    general: bool


@dataclass
class CoverageRow:
    """``marks`` is ``topic`` when the eval shares a topic, ``general`` when it applies to every goal, or empty."""

    card: BenchCard
    marks: list[str]


@dataclass
class SummaryCell:
    """One intersection. ``url`` selects that pair of topics, or clears it when it is already active."""

    count: int
    url: str
    active: bool


@dataclass
class SummaryColumn:
    label: str
    url: str
    active: bool


@dataclass
class SummaryRow:
    value: str
    label: str
    url: str
    active: bool
    cells: list[SummaryCell]


@dataclass
class CoveragePage:
    rows: list[CoverageRow]
    columns: list[CoverageColumn]
    summary_columns: list[SummaryColumn]
    summary_rows: list[SummaryRow]
    filters: list[CoverageFilter]
    goal_categories: list[str]
    eval_categories: list[str]
    goal_total: int
    chips: list[CoverageChip]
    related_pairs: int
    loaded: bool
    csv_url: str
    clear_url: str


def is_general(card: BenchCard) -> bool:
    return "general" in bench_queries.topics_of(card)


def category_order(kind: str) -> list[str]:
    """Vocabulary order for content_category, when a content load recorded one."""
    spec = (content_labels.vocabulary(kind).get("content_category") or {})
    return [str(value) for value in (spec.get("order") or [])]


def ordered_categories(present: Iterable[str], kind: str, *, general_last: bool) -> list[str]:
    present_values = set(present)
    ordered = [value for value in category_order(kind) if value in present_values]
    for value in sorted(present_values):
        if value not in ordered:
            ordered.append(value)
    if general_last and "general" in ordered:
        ordered = [value for value in ordered if value != "general"] + ["general"]
    return ordered


def category_label(value: str) -> str:
    return content_labels.humanize_value("content_category", value)


def kept(card: BenchCard, categories: list[str], slugs: list[str]) -> bool:
    """Topics and individual picks both narrow. With neither set, everything stays."""
    if categories and bench_queries.topics_of(card).isdisjoint(categories):
        return False
    if slugs and card.slug not in slugs:
        return False
    return True


def page_url(params: QueryDict, **changes: list[str] | None) -> str:
    """The coverage page with ``params``, after replacing the named keys.

    ``None`` drops a key. ``format`` never carries over: it only belongs on the CSV link.
    """
    data: dict[str, list[str]] = {}
    for key in FILTER_KEYS:
        values = [value for value in params.getlist(key) if value]
        if values:
            data[key] = values
    for key, value in changes.items():
        if not value:
            data.pop(key, None)
        else:
            data[key] = list(value)
    query = urlencode(data, doseq=True)
    base = reverse("explorer:bench_coverage")
    return f"{base}?{query}" if query else base


def chips_for(params: QueryDict, picked: dict[str, list[str]], names: dict[str, str]) -> list[CoverageChip]:
    chips = []
    for key in FILTER_KEYS:
        for value in picked.get(key, []):
            if key.endswith("category"):
                label = category_label(value)
            else:
                label = names.get(value, value)
            remaining = [item for item in picked.get(key, []) if item != value]
            chips.append(CoverageChip(label=label, url=page_url(params, **{key: remaining})))
    return chips


def item_filter(cards: list[BenchCard], item_param: str, selected_slugs: list[str], *, title: str) -> CoverageFilter:
    """Each goal or eval once, in name order. A goal with several topics is not repeated."""
    chosen = set(selected_slugs)
    options = [
        CoverageOption(value=card.slug, label=card.name, checked=card.slug in chosen)
        for card in bench_queries.sort_cards(cards, "name")
    ]
    return CoverageFilter(title=title, item_param=item_param, options=options)


def topic_url(params: QueryDict, *, goal_topic: str | None, eval_topic: str | None, active: bool) -> str:
    """Select one topic on each side, and drop individual picks so the matrix matches the number.

    ``active`` sends the reader back to the same spot with that side cleared.
    """
    if active:
        changes: dict[str, list[str] | None] = {"goal": None, "eval": None}
        if goal_topic is not None:
            changes["goal_category"] = None
        if eval_topic is not None:
            changes["eval_category"] = None
        return page_url(params, **changes)
    return page_url(
        params,
        goal_category=[goal_topic] if goal_topic else None,
        eval_category=[eval_topic] if eval_topic else None,
        goal=None,
        eval=None,
    )


def summary_for(
    rows: list[CoverageRow], columns: list[CoverageColumn], params: QueryDict
) -> tuple[list[SummaryColumn], list[SummaryRow]]:
    """The whole bench, counted by topic. The table is the navigator, so it does not shrink with the matrix."""
    goal_topics = ordered_categories(
        (topic for row in rows for topic in bench_queries.topics_of(row.card)),
        bench_queries.KIND_GOALS,
        general_last=False,
    )
    eval_topics = ordered_categories(
        (topic for column in columns for topic in bench_queries.topics_of(column.card)),
        bench_queries.KIND_EVALS,
        general_last=True,
    )
    goal_selected = params.getlist("goal_category")
    eval_selected = params.getlist("eval_category")
    summary_columns = []
    for topic in eval_topics:
        active = eval_selected == [topic] and not goal_selected
        summary_columns.append(SummaryColumn(
            label=category_label(topic),
            url=topic_url(params, goal_topic=None, eval_topic=topic, active=active),
            active=active,
        ))
    summary_rows = []
    for goal_topic in goal_topics:
        row_active = goal_selected == [goal_topic] and not eval_selected
        cells = []
        for eval_topic in eval_topics:
            count = 0
            for row in rows:
                if goal_topic not in bench_queries.topics_of(row.card):
                    continue
                for column, mark in zip(columns, row.marks, strict=True):
                    if mark and eval_topic in bench_queries.topics_of(column.card):
                        count += 1
            active = goal_selected == [goal_topic] and eval_selected == [eval_topic]
            cells.append(SummaryCell(
                count=count,
                url=topic_url(params, goal_topic=goal_topic, eval_topic=eval_topic, active=active),
                active=active,
            ))
        summary_rows.append(SummaryRow(
            value=goal_topic,
            label=category_label(goal_topic),
            url=topic_url(params, goal_topic=goal_topic, eval_topic=None, active=row_active),
            active=row_active,
            cells=cells,
        ))
    return summary_columns, summary_rows


def matrix_for(goals: list[BenchCard], evals: list[BenchCard]) -> tuple[list[CoverageColumn], list[CoverageRow]]:
    """Goals down, evals across. Topical evals come first and general evals are the last columns."""
    topical = bench_queries.sort_cards([card for card in evals if not is_general(card)], "name")
    general = bench_queries.sort_cards([card for card in evals if is_general(card)], "name")
    columns = [CoverageColumn(card=card, general=False) for card in topical]
    columns += [CoverageColumn(card=card, general=True) for card in general]
    rows = []
    for goal in bench_queries.sort_cards(goals, "name"):
        goal_topics = bench_queries.topics_of(goal)
        marks = []
        for column in columns:
            applies = bench_queries.eval_applies_to_goal(bench_queries.topics_of(column.card), goal_topics)
            if not applies:
                marks.append("")
            elif column.general:
                marks.append("general")
            else:
                marks.append("topic")
        rows.append(CoverageRow(card=goal, marks=marks))
    return columns, rows


def coverage_page(params: QueryDict) -> CoveragePage:
    """Published goals and evals only. General evals stay, since they apply to every goal."""
    picked = bench_queries.selection_from_params(list(FILTER_KEYS), params)

    every_goal = bench_queries.all_cards(bench_queries.KIND_GOALS)
    every_eval = bench_queries.all_cards(bench_queries.KIND_EVALS)
    goals = [card for card in every_goal if not card.is_draft]
    evals = [card for card in every_eval if not card.is_draft]

    visible_goals = [card for card in goals if kept(card, picked.get("goal_category", []), picked.get("goal", []))]
    visible_evals = [card for card in evals if kept(card, picked.get("eval_category", []), picked.get("eval", []))]
    columns, rows = matrix_for(visible_goals, visible_evals)
    whole_columns, whole_rows = matrix_for(goals, evals)
    summary_columns, summary_rows = summary_for(whole_rows, whole_columns, params)
    query = page_url(params)
    separator = "&" if "?" in query else "?"
    return CoveragePage(
        rows=rows,
        columns=columns,
        summary_columns=summary_columns,
        summary_rows=summary_rows,
        filters=[
            item_filter(goals, "goal", picked.get("goal", []), title="Goals"),
            item_filter(evals, "eval", picked.get("eval", []), title="Criteria"),
        ],
        goal_categories=picked.get("goal_category", []),
        eval_categories=picked.get("eval_category", []),
        goal_total=len(goals),
        chips=chips_for(params, picked, {card.slug: card.name for card in goals + evals}),
        related_pairs=sum(bool(mark) for row in rows for mark in row.marks),
        loaded=bool(every_goal or every_eval),
        csv_url=f"{query}{separator}format=csv",
        clear_url=reverse("explorer:bench_coverage"),
    )


def coverage_csv(page: CoveragePage) -> str:
    """The matrix on the page: goal slugs down, eval slugs across, ``x`` where the eval applies."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["goal \\ criterion"] + [column.card.slug for column in page.columns])
    for row in page.rows:
        writer.writerow([row.card.slug] + ["x" if mark else "" for mark in row.marks])
    return buffer.getvalue()
