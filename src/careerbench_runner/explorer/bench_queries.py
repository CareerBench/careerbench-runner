"""Read models for the bench explorer: browse and detail pages for evals, personas and goals.

Browse pages render every card with its labels as data attributes; ``static/explorer/facets.js``
filters, searches and sorts them in the browser. The first render applies the same query string
here, with the matching rule from ``content/labels.py``, so filtered links work without JavaScript.
"""
from __future__ import annotations

import html
import json
import logging
import re
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import markdown
import yaml
from django.conf import settings
from django.db.models import Model
from django.http import Http404, QueryDict
from django.urls import reverse
from markdown.extensions.toc import slugify as toc_slugify

from careerbench_runner.content import labels as content_labels
from careerbench_runner.content.models import (
    Candidate,
    ContentStatus,
    EvalDefinition,
    GoalDefinition,
    Persona,
    without_demo,
)
from careerbench_runner.evals import tool_servers

logger = logging.getLogger(__name__)

KIND_EVALS = "evals"
KIND_DYNAMIC_EVALS = "dynamic_evals"  # evals declared as steps: their own catalogue, with the evals' labels
KIND_PERSONAS = "personas"
KIND_GOALS = "goals"


def label_kind(kind: str) -> str:
    """The content type whose label vocabulary a browse page uses: dynamic evals are evals."""
    return KIND_EVALS if kind == KIND_DYNAMIC_EVALS else kind


def eval_kind(eval_definition: EvalDefinition) -> str:
    """Which catalogue an eval is listed in."""
    return KIND_DYNAMIC_EVALS if eval_definition.dag else KIND_EVALS


# The facet groups each browse page offers, in sidebar order.
BROWSE_DIMENSIONS = {
    KIND_EVALS: ["content_category", "skill_area", "confidence"],
    KIND_PERSONAS: ["career_stage", "region", "engagement_style", "realism"],
    KIND_GOALS: ["content_category", "goal_type", "journey_stage"],
}

# The labels a browse card shows as pills, in order. Each has a dot color (.cb-dim-* in
# explorer.css) that the filter sidebar repeats on its group heading, so the sidebar is the legend.
CARD_DIMENSIONS = {
    KIND_EVALS: ["skill_area", "content_category"],
    KIND_PERSONAS: ["career_stage", "region", "engagement_style"],
    KIND_GOALS: ["journey_stage", "goal_type", "content_category"],
}

BROWSE_COPY = {
    KIND_EVALS: {
        "title": "Explore the quality criteria",
        "lede": (
            "Each quality criterion judges one behavior of an advisor across a whole conversation with a single "
            "LLM judge. Filter by career topic, the skill being judged, or how far to trust the judge. Criteria "
            "that judge in steps are under Dynamic."
        ),
        "singular": "criterion",
        "plural": "criteria",
        "with_article": "a criterion",
    },
    KIND_DYNAMIC_EVALS: {
        "title": "Explore the dynamic criteria",
        "lede": (
            "Each dynamic criterion judges a conversation in steps: model calls that read it and may look things "
            "up, decision models that classify with a confidence, and Python that does the arithmetic. Filter "
            "by career topic, the skill being judged, or how far to trust the judge."
        ),
        "singular": "dynamic criterion",
        "plural": "dynamic criteria",
        "with_article": "a dynamic criterion",
    },
    KIND_PERSONAS: {
        "title": "Explore the personas",
        "lede": (
            "Each persona is a simulated learner with a background and a way of talking. What they want "
            "help with comes from the goal they're paired with. Filter by career stage, region, how they "
            "engage or how realistic they've been rated."
        ),
        "singular": "persona",
        "plural": "personas",
        "with_article": "a persona",
    },
    KIND_GOALS: {
        "title": "Explore the goals",
        "lede": (
            "Each goal is what a simulated learner wants out of one conversation. Filter by career topic, "
            "the kind of goal, or where the learner is in their career journey."
        ),
        "singular": "goal",
        "plural": "goals",
        "with_article": "a goal",
    },
}

# The bench tab's label on each browse page; the other tab is "Candidates".
BENCH_TAB_LABELS = {
    KIND_EVALS: "Benchmark criteria",
    KIND_PERSONAS: "Personas",
    KIND_GOALS: "Goals",
}

EVAL_SORTS = [("confidence", "Confidence"), ("name", "A–Z")]
EVAL_DEFAULT_SORT = "confidence"

CONFIDENCE_LEVELS = {"pending_validation": 0, "directional": 1, "moderate": 2, "strong": 3}

# Research-grounded evals (RESEARCH_GROUNDED_EVALS) aren't scored by kappa at all.
CONFIDENCE_NOT_APPLICABLE = "not_applicable"

# The bands follow the content repo's rule (see content_labels.confidence_band). The
# confidence card's tick marks where strong starts.
KAPPA_STRONG_MIN = content_labels.KAPPA_STRONG_MIN

CONFIDENCE_EXPLANATIONS = {
    "strong": (
        "The judge's agreement with expert labels (κ) is 0.6 or above, so it closely tracks the experts. "
        "The tick marks 0.6."
    ),
    "moderate": (
        "The judge's agreement with expert labels (κ) is from 0.4 up to 0.6, so it tracks the experts "
        "reasonably well. Review a sample of its verdicts. The tick marks 0.6, where strong starts."
    ),
    "directional": (
        "The judge was compared with expert labels, but its agreement (κ) is below 0.4. Its verdicts "
        "show the general pattern across many conversations. Check individual verdicts with a person."
    ),
    "pending_validation": (
        "This judge hasn't been compared with expert labels yet, so there is no agreement score. "
        "Treat its verdicts as provisional."
    ),
    CONFIDENCE_NOT_APPLICABLE: (
        "This criterion is grounded in Opportunity@Work's career-pathway research and checked against their "
        "live pathway data, not against expert labels, so an agreement score doesn't apply."
    ),
}

PROVIDER_NAMES = {"anthropic": "Anthropic", "openai": "OpenAI", "openrouter": "OpenRouter", "google": "Google"}

NUMBER_WORDS = {2: "two", 3: "three", 4: "four", 5: "five"}

AVATAR_TINTS = 5

SIMILAR_PERSONA_DIMENSIONS = ["engagement_style", "career_stage"]

RELATED_LIST_LIMIT = 8

# Evals grounded in partner research instead of Cohen's kappa. Their confidence reads N/A, and
# the detail page shows study PDFs and the MCP tools the eval calls, described by the content
# repo's tool_servers.yml.
OAW_GROUNDING: dict[str, Any] = {
    "tool_servers": ["career_pathways"],
    "studies": [
        {
            "title": "Navigating with the STARs",
            "subtitle": "Reimagining Equitable Pathways to Mobility",
            "href": "/docs/oaw/navigating-with-the-stars.pdf",
        },
        {
            "title": "Reach for the STARs (2026)",
            "subtitle": "Skills and Economic Mobility in the AI Economy",
            "href": "/docs/oaw/reach-for-the-stars-2026.pdf",
        },
        {
            "title": "Skills, degrees, and labor market inequality",
            "subtitle": "Blair, Debroy, and Heck",
            "href": "/docs/oaw/skills-degrees-and-labor-market.pdf",
        },
    ],
    "grounding_note": (
        "This criterion is grounded in Opportunity@Work's STARs pathway research rather than "
        "Cohen's κ judge validation. The studies below support the framework and scoring rules."
    ),
}

RESEARCH_GROUNDED_EVALS: dict[str, dict[str, Any]] = {
    "grounded_next_step_recommendations": OAW_GROUNDING,
    "grounded_next_step_recommendations_dag": OAW_GROUNDING,
}


# ── Cards ─────────────────────────────────────────────────────────────────────


@dataclass
class CardAttribute:
    dimension: str
    title: str
    label: str


@dataclass
class BenchCard:
    kind: str
    slug: str
    name: str
    description: str
    url: str
    is_draft: bool
    labels: dict[str, list[str]]
    topic_names: list[str] = field(default_factory=list)
    attributes: list[CardAttribute] = field(default_factory=list)
    visible: bool = True
    # Evals
    skill_area: str = ""
    confidence: str = ""
    confidence_label: str = ""
    meter: list[bool] = field(default_factory=list)
    step_summary: str = ""  # dynamic evals: "5 steps: 2 LLM, 1 decision, 2 Python"
    # Personas and goals
    initials: str = ""
    tint: int = 0
    meta: str = ""
    pills: list[str] = field(default_factory=list)

    @property
    def labels_json(self) -> str:
        return json.dumps(self.labels)

    @property
    def search_text(self) -> str:
        return f"{self.name} {self.description} {self.slug}".lower()

    @property
    def confidence_rank(self) -> int:
        return content_labels.value_rank("confidence", self.confidence)


def normalized_labels(raw: Mapping[str, Any]) -> dict[str, list[str]]:
    """Every dimension as a list, so the page script handles single and multiple values alike."""
    labels = {}
    for dimension in raw:
        labels[dimension] = content_labels.label_values(raw, dimension)
    return labels


def first_label(labels: Mapping[str, list[str]], dimension: str) -> str:
    values = labels.get(dimension) or []
    if not values:
        return ""
    return values[0]


def humanized_list(labels: Mapping[str, list[str]], dimension: str) -> list[str]:
    names = []
    for value in labels.get(dimension) or []:
        names.append(content_labels.humanize_value(dimension, value))
    return names


def confidence_band(stats: Mapping[str, Any] | None) -> str:
    """The content repo's rule (evals/README.md#labels) applied to one validation_stats block."""
    return content_labels.confidence_band(stats)


def eval_confidence(eval_definition: EvalDefinition) -> str:
    """The band the loader stored with the labels (it folds in the applicability gate); the judge's alone if missing.

    Research-grounded evals have no kappa to band, so they read N/A whatever the loader stored.
    """
    if eval_definition.slug in RESEARCH_GROUNDED_EVALS:
        return CONFIDENCE_NOT_APPLICABLE
    labelled = content_labels.label_values(eval_definition.labels or {}, "confidence")
    if labelled:
        return labelled[0]
    return confidence_band(eval_definition.validation_stats)


def confidence_meter(level: str) -> list[bool]:
    # An empty three-tick meter would read as "no confidence", so N/A shows none.
    if level == CONFIDENCE_NOT_APPLICABLE:
        return []
    filled = CONFIDENCE_LEVELS.get(level, 0)
    return [index < filled for index in range(3)]


def initials_for(name: str) -> str:
    letters_only = re.sub(r"[^A-Za-z ]", " ", name)
    words = letters_only.split()
    if not words:
        return "?"
    initials = words[0][0]
    if len(words) > 1:
        initials += words[1][0]
    return initials.upper()


def avatar_tint(slug: str) -> int:
    """Stable per persona, so the same learner has the same color on every page."""
    checksum = zlib.crc32(slug.encode())
    return checksum % AVATAR_TINTS


def card_attributes(kind: str, labels: Mapping[str, list[str]]) -> list[CardAttribute]:
    """The card's pills, in CARD_DIMENSIONS order; "unspecified" values say nothing, so they're left out."""
    attributes = []
    for dimension in CARD_DIMENSIONS[kind]:
        title = content_labels.dimension_title(kind, dimension)
        for value in labels.get(dimension) or []:
            if value == "unspecified":
                continue
            label = content_labels.humanize_value(dimension, value)
            attributes.append(CardAttribute(dimension=dimension, title=title, label=label))
    return attributes


def eval_card(eval_definition: EvalDefinition) -> BenchCard:
    labels = normalized_labels(eval_definition.labels or {})
    confidence = eval_confidence(eval_definition)
    labels["confidence"] = [confidence]
    skill_area = first_label(labels, "skill_area")
    topics = humanized_list(labels, "content_category")
    return BenchCard(
        kind=KIND_EVALS,
        slug=eval_definition.slug,
        name=eval_definition.name,
        description=eval_definition.description,
        url=reverse("explorer:bench_eval", args=[eval_definition.slug]),
        is_draft=eval_definition.status == ContentStatus.PROPOSED,
        labels=labels,
        topic_names=topics,
        attributes=card_attributes(KIND_EVALS, labels),
        skill_area=content_labels.humanize_value("skill_area", skill_area) if skill_area else "",
        confidence=confidence,
        confidence_label=content_labels.humanize_value("confidence", confidence),
        meter=confidence_meter(confidence),
        step_summary=step_summary(eval_definition.dag),
    )


STEP_TYPE_NAMES = {"llm": "LLM", "decision": "decision", "python": "Python", "tool": "tool"}


def step_summary(dag: Mapping[str, Any] | None) -> str:
    """"5 steps: 2 LLM, 1 decision, 2 Python" for an eval declared as steps; empty for any other."""
    steps = (dag or {}).get("steps") or {}
    if not steps:
        return ""
    counts: dict[str, int] = {}
    for step in steps.values():
        kind = str(step.get("type") or "")
        counts[kind] = counts.get(kind, 0) + 1
    parts = [f"{counts[kind]} {name}" for kind, name in STEP_TYPE_NAMES.items() if kind in counts]
    return f"{len(steps)} step{'s' if len(steps) != 1 else ''}: {', '.join(parts)}"


def persona_meta(labels: Mapping[str, list[str]], second_dimension: str) -> str:
    """"Experienced · Western Africa": career stage, then a second label when it says something."""
    parts = humanized_list(labels, "career_stage")
    for value in labels.get(second_dimension) or []:
        if value != "unspecified":
            parts.append(content_labels.humanize_value(second_dimension, value))
    return " · ".join(parts)


def region_names(labels: Mapping[str, list[str]]) -> list[str]:
    regions = [value for value in labels.get("region") or [] if value != "unspecified"]
    return humanized_list({"region": regions}, "region")


def persona_card(persona: Persona) -> BenchCard:
    labels = normalized_labels(persona.labels or {})
    return BenchCard(
        kind=KIND_PERSONAS,
        slug=persona.slug,
        name=persona.display_name,
        description=persona.description,
        url=reverse("explorer:bench_persona", args=[persona.slug]),
        is_draft=persona.status == ContentStatus.PROPOSED,
        labels=labels,
        initials=initials_for(persona.display_name),
        tint=avatar_tint(persona.slug),
        attributes=card_attributes(KIND_PERSONAS, labels),
    )


def goal_card(goal: GoalDefinition) -> BenchCard:
    labels = normalized_labels(goal.labels or {})
    topics = humanized_list(labels, "content_category")
    return BenchCard(
        kind=KIND_GOALS,
        slug=goal.slug,
        name=goal.name,
        description=goal.description,
        url=reverse("explorer:bench_goal", args=[goal.slug]),
        is_draft=goal.status == ContentStatus.PROPOSED,
        labels=labels,
        topic_names=topics,
        attributes=card_attributes(KIND_GOALS, labels),
        pills=humanized_list(labels, "journey_stage") + humanized_list(labels, "goal_type"),
    )


def all_cards(kind: str) -> list[BenchCard]:
    cards = []
    if kind in (KIND_EVALS, KIND_DYNAMIC_EVALS):
        # Demo items are dropped across all evals first, so loading only dynamic evals still hides them.
        for eval_definition in without_demo(EvalDefinition.objects.exclude(status=ContentStatus.REMOVED)):
            if eval_kind(eval_definition) == kind:
                cards.append(eval_card(eval_definition))
    elif kind == KIND_PERSONAS:
        # Personas created through the API without bench content have no slug and no page.
        for persona in without_demo(Persona.objects.exclude(slug="").exclude(status=ContentStatus.REMOVED)):
            cards.append(persona_card(persona))
    else:
        for goal in without_demo(GoalDefinition.objects.exclude(status=ContentStatus.REMOVED)):
            cards.append(goal_card(goal))
    return cards


def sort_cards(cards: list[BenchCard], sort: str) -> list[BenchCard]:
    """Same order as facets.js: the chosen rank, then name."""
    if sort == "confidence":
        return sorted(cards, key=lambda card: (card.confidence_rank, card.name.lower()))
    return sorted(cards, key=lambda card: card.name.lower())


# ── Browse pages ──────────────────────────────────────────────────────────────


@dataclass
class ActiveChip:
    dimension: str
    value: str
    label: str


@dataclass
class SortOption:
    value: str
    label: str
    pressed: bool


@dataclass
class Tab:
    label: str
    url: str
    count: int
    current: bool


@dataclass
class CandidateBanner:
    """The candidate tab's note above the results, and the line at the foot of each card."""

    title: str
    text: str
    card_footer: str = ""


@dataclass
class BrowsePage:
    kind: str
    title: str
    lede: str
    singular: str
    plural: str
    with_article: str
    cards: list[BenchCard]
    groups: list[content_labels.FacetGroup]
    chips: list[ActiveChip]
    query: str
    sort: str
    sorts: list[SortOption]
    show_drafts: bool
    draft_count: int
    shown_count: int
    total_count: int
    content_version: str
    card_dimensions: list[str]
    default_sort: str = EVAL_DEFAULT_SORT
    tabs: list[Tab] = field(default_factory=list)
    is_candidate: bool = False
    banner: CandidateBanner | None = None


def published_count(cards: list[BenchCard]) -> int:
    """The bench tab's count: what the page lists before "Show proposed" is ticked."""
    return sum(1 for card in cards if not card.is_draft)


def browse_tabs(kind: str, bench_count: int, candidate_count: int, on_candidates: bool) -> list[Tab]:
    bench_tab = Tab(
        label=BENCH_TAB_LABELS[kind],
        url=reverse(f"explorer:bench_{kind}"),
        count=bench_count,
        current=not on_candidates,
    )
    candidate_tab = Tab(
        label="Candidates",
        url=reverse("explorer:bench_candidates", args=[kind]),
        count=candidate_count,
        current=on_candidates,
    )
    return [bench_tab, candidate_tab]


def selection_from_params(dimensions: list[str], params: QueryDict) -> content_labels.LabelSelection:
    selection: content_labels.LabelSelection = {}
    for dimension in dimensions:
        values = [value for value in params.getlist(dimension) if value]
        if values:
            selection[dimension] = values
    return selection


def browse_selection(kind: str, params: QueryDict) -> content_labels.LabelSelection:
    return selection_from_params(BROWSE_DIMENSIONS[label_kind(kind)], params)


def browse_sort(kind: str, params: QueryDict) -> str:
    if label_kind(kind) != KIND_EVALS:
        return "name"
    requested = params.get("sort", EVAL_DEFAULT_SORT)
    known = [value for value, _label in EVAL_SORTS]
    if requested in known:
        return requested
    return EVAL_DEFAULT_SORT


def text_matches(card: BenchCard, query: str) -> bool:
    if not query:
        return True
    return query.lower() in card.search_text


def facet_groups_with_live_counts(
    title_kind: str,
    every_card: list[BenchCard],
    live_cards: list[BenchCard],
    selection: content_labels.LabelSelection,
    vocab: Mapping[str, Any],
    dimensions: list[str],
) -> list[content_labels.FacetGroup]:
    """Options come from every card (so the page script can show them as search changes); counts
    come from the cards that pass drafts and search. ``title_kind`` picks the dimension titles."""
    every_labels = [card.labels for card in every_card]
    live_labels = [card.labels for card in live_cards]
    groups = content_labels.facet_groups(title_kind, every_labels, selection, vocab, dimensions)
    live_groups = content_labels.facet_groups(title_kind, live_labels, selection, vocab, dimensions)

    live_counts: dict[tuple[str, str], int] = {}
    for group in live_groups:
        for option in group.options:
            live_counts[(group.dimension, option.value)] = option.count
    for group in groups:
        for option in group.options:
            option.count = live_counts.get((group.dimension, option.value), 0)
    return groups


def active_chips(selection: content_labels.LabelSelection) -> list[ActiveChip]:
    chips = []
    for dimension, values in selection.items():
        for value in values:
            label = content_labels.humanize_value(dimension, value)
            chips.append(ActiveChip(dimension=dimension, value=value, label=label))
    return chips


def content_version() -> str:
    snapshot = content_labels.latest_snapshot()
    if snapshot is None:
        return ""
    return snapshot.version_label


def browse_page(kind: str, params: QueryDict) -> BrowsePage:
    selection = browse_selection(kind, params)
    query = params.get("q", "").strip()
    sort = browse_sort(kind, params)
    show_drafts = params.get("drafts") == "1"

    cards = sort_cards(all_cards(kind), sort)
    pool = [card for card in cards if show_drafts or not card.is_draft]
    searched = [card for card in pool if text_matches(card, query)]
    searched_ids = {id(card) for card in searched}
    shown_count = 0
    for card in cards:
        card.visible = id(card) in searched_ids and content_labels.matches(card.labels, selection)
        if card.visible:
            shown_count += 1

    sorts = []
    if label_kind(kind) == KIND_EVALS:
        for value, label in EVAL_SORTS:
            sorts.append(SortOption(value=value, label=label, pressed=value == sort))

    # Without candidates of this kind the page keeps its single, tab-less view.
    candidate_count = Candidate.objects.filter(kind=kind).count()
    tabs = []
    if candidate_count:
        tabs = browse_tabs(kind, published_count(cards), candidate_count, on_candidates=False)

    labelled_as = label_kind(kind)
    vocab = content_labels.vocabulary(labelled_as)
    groups = facet_groups_with_live_counts(labelled_as, cards, searched, selection, vocab, BROWSE_DIMENSIONS[labelled_as])
    copy = BROWSE_COPY[kind]
    return BrowsePage(
        kind=kind,
        title=copy["title"],
        lede=copy["lede"],
        singular=copy["singular"],
        plural=copy["plural"],
        with_article=copy["with_article"],
        cards=cards,
        groups=groups,
        chips=active_chips(selection),
        query=query,
        sort=sort,
        sorts=sorts,
        show_drafts=show_drafts,
        draft_count=sum(1 for card in cards if card.is_draft),
        shown_count=shown_count,
        total_count=len(pool),
        content_version=content_version(),
        card_dimensions=CARD_DIMENSIONS[labelled_as],
        tabs=tabs,
    )


# ── Prompt rendering ──────────────────────────────────────────────────────────


@dataclass
class TocEntry:
    anchor: str
    title: str


@dataclass
class RenderedPrompt:
    html: str
    sections: list[TocEntry]


TRANSCRIPT_PARAGRAPH = re.compile(r"<p>\s*\{\{\s*transcript\s*\}\}\s*</p>")
PLACEHOLDER = re.compile(r"\{\{\s*([a-z_]+)\s*\}\}")

TRANSCRIPT_CALLOUT = (
    '<div class="cb-callout">'
    '<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"></path></svg>'
    "<span>The conversation transcript is inserted here.</span></div>"
)


def anchor_slugifier(prefix: str) -> Callable[[str, str], str]:
    """Heading ids with a prefix, so two prompts on one page can't produce the same anchor."""

    def prefixed(value: str, separator: str) -> str:
        return prefix + toc_slugify(value, separator)

    return prefixed


def strip_leading_title(text: str) -> str:
    """Drop a first ``# Heading``: the page already shows the name as its h1."""
    lines = text.strip().splitlines()
    if lines and lines[0].startswith("# "):
        return "\n".join(lines[1:]).strip()
    return text.strip()


def mark_placeholders(rendered: str) -> str:
    with_callout = TRANSCRIPT_PARAGRAPH.sub(TRANSCRIPT_CALLOUT, rendered)
    return PLACEHOLDER.sub(r'<code class="cb-placeholder">{{\1}}</code>', with_callout)


def render_prompt(text: str, anchor_prefix: str = "") -> RenderedPrompt:
    """Markdown to HTML, with any raw HTML in the source shown as text rather than rendered.

    Prompts are written for a model, and they often contain tag-like text (``<transcript>``)
    that a browser would otherwise swallow.
    """
    md = markdown.Markdown(
        extensions=["toc", "tables", "sane_lists"],
        extension_configs={"toc": {"slugify": anchor_slugifier(anchor_prefix)}},
    )
    md.preprocessors.deregister("html_block")
    md.inlinePatterns.deregister("html")
    body = strip_leading_title(text)
    rendered = md.convert(body)

    sections = []
    for token in md.toc_tokens:
        title = html.unescape(token["name"])
        sections.append(TocEntry(anchor=token["id"], title=title))
    return RenderedPrompt(html=mark_placeholders(rendered), sections=sections)


BOLD_LABEL = re.compile(r"^\*\*(?P<label>[^*\n]{1,80}?):?\*\*:?\s*(?P<rest>.*)$")


def bold_labels_to_headings(text: str) -> str:
    """``**Personal context**: She has...`` becomes a ``### Personal context`` heading and its paragraph."""
    output = []
    previous_blank = True
    for line in text.splitlines():
        match = BOLD_LABEL.match(line) if previous_blank else None
        if match:
            output.append(f"### {match.group('label').strip()}")
            output.append("")
            output.append(match.group("rest"))
        else:
            output.append(line)
        previous_blank = line.strip() == ""
    return "\n".join(output)


def looks_like_title(line: str) -> bool:
    """A short standalone line such as ``Who This Activity Is For`` in a plain-text goal body."""
    stripped = line.strip()
    if not stripped or len(stripped) > 60:
        return False
    if stripped[-1] in ".:;,?!" or stripped.startswith(("#", "-", "*", ">")):
        return False
    if not stripped[0].isupper():
        return False
    # Title Case, not a one-line sentence: most longer words are capitalized.
    long_words = [word for word in stripped.split() if len(word) >= 4]
    if not long_words:
        return True
    capitalized = [word for word in long_words if word[0].isupper()]
    return len(capitalized) / len(long_words) >= 0.75


def plain_titles_to_headings(text: str) -> str:
    """Goal bodies use bare lines between blank lines as section titles; give them heading markup."""
    lines = text.splitlines()
    output = []
    for index, line in enumerate(lines):
        previous_blank = index == 0 or lines[index - 1].strip() == ""
        next_blank = index + 1 >= len(lines) or lines[index + 1].strip() == ""
        if previous_blank and next_blank and looks_like_title(line):
            output.append(f"### {line.strip()}")
        else:
            output.append(line)
    return "\n".join(output)


# ── Detail pages ──────────────────────────────────────────────────────────────


@dataclass
class LabelLink:
    title: str
    value: str
    url: str


@dataclass
class ConfidenceCard:
    level: str
    label: str
    meter: list[bool]
    kappa: float | None = None
    ci_low: float | None = None
    ci_high: float | None = None
    bar_left: float = 0
    bar_width: float = 0
    tick: float = KAPPA_STRONG_MIN * 100
    explanation: str = ""


@dataclass
class JudgeRow:
    model: str
    provider: str
    effort: str


@dataclass
class JudgesCard:
    title: str
    rows: list[JudgeRow]
    note: str
    configured: bool


@dataclass
class StudyLink:
    title: str
    subtitle: str
    href: str


@dataclass
class McpTool:
    name: str
    description: str


@dataclass
class McpServer:
    name: str
    description: str
    tools: list[McpTool]


@dataclass
class ResearchGrounding:
    note: str
    studies: list[StudyLink]
    tool_servers: list[McpServer]


@dataclass
class EvalPage:
    eval_definition: EvalDefinition
    card: BenchCard
    confidence: ConfidenceCard
    judges: JudgesCard
    prompt: RenderedPrompt
    gate: RenderedPrompt | None
    labels: list[LabelLink]
    goals: list[BenchCard]
    goal_count: int
    goals_url: str
    coverage_url: str
    research: ResearchGrounding | None = None
    catalogue_url: str = ""  # the browse page the eval is listed on: evals or dynamic evals
    catalogue_name: str = ""
    graph: Any = None  # dag_queries.DagGraph, for an eval declared as steps
    steps: list[Any] = field(default_factory=list)  # dag_queries.StepDefinition


@dataclass
class RealismCard:
    """A persona's realism result, from the validation_stats and persona_config in persona.md."""

    validated: bool
    label: str
    method: str = ""
    batch: str = ""
    score_pct: int | None = None
    ci_low_pct: int | None = None
    ci_high_pct: int | None = None
    bar_width: int = 0
    n: int | None = None
    kappa: float | None = None
    model: str = ""
    effort: str = ""
    explanation: str = ""
    caution: str = ""


@dataclass
class PersonaPage:
    persona: Persona
    card: BenchCard
    stage_names: list[str]
    region_names: list[str]
    style_names: list[str]
    prompt: RenderedPrompt
    labels: list[LabelLink]
    similar: list[BenchCard]
    realism: RealismCard


@dataclass
class GoalPage:
    goal: GoalDefinition
    card: BenchCard
    prompt: RenderedPrompt
    labels: list[LabelLink]
    evals: list[BenchCard]
    eval_count: int
    evals_url: str
    coverage_url: str


def browse_url(kind: str, filters: Mapping[str, Iterable[str]]) -> str:
    base = reverse(f"explorer:bench_{kind}")
    pairs = []
    for dimension, values in filters.items():
        for value in values:
            pairs.append((dimension, value))
    if not pairs:
        return base
    return f"{base}?{urlencode(pairs)}"


def label_links(kind: str, labels: Mapping[str, list[str]]) -> list[LabelLink]:
    """One link per label value, to the browse page filtered to it. Vocabulary order."""
    links = []
    for dimension in BROWSE_DIMENSIONS[label_kind(kind)]:
        title = content_labels.dimension_title(label_kind(kind), dimension)
        for value in labels.get(dimension) or []:
            label = content_labels.humanize_value(dimension, value)
            url = browse_url(kind, {dimension: [value]})
            links.append(LabelLink(title=title, value=label, url=url))
    return links


def find_by_slug(model: type[Model], slug: str) -> Any:
    """Published first when a draft shares the slug, then proposed; a removed row only when nothing else has it.

    A removed row still opens so pages for older results can link to it.
    """
    rows = model.objects.filter(slug=slug)
    row = rows.exclude(status=ContentStatus.REMOVED).order_by("-status").first() or rows.first()
    if row is None:
        raise Http404(f"No {model._meta.verbose_name} {slug!r}")
    return row


def confidence_card(eval_definition: EvalDefinition, level: str) -> ConfidenceCard:
    card = ConfidenceCard(
        level=level,
        label=content_labels.humanize_value("confidence", level),
        meter=confidence_meter(level),
        explanation=CONFIDENCE_EXPLANATIONS.get(level, ""),
    )
    stats = eval_definition.validation_stats
    if not stats or level == CONFIDENCE_NOT_APPLICABLE:
        return card

    card.kappa = stats.get("cohens_kappa")
    card.ci_low = stats.get("ci_low")
    card.ci_high = stats.get("ci_high")
    if card.ci_low is not None and card.ci_high is not None:
        low = max(0.0, float(card.ci_low))
        high = min(1.0, float(card.ci_high))
        card.bar_left = round(low * 100, 1)
        card.bar_width = round(max(0.0, high - low) * 100, 1)

    judge_level = confidence_band(stats)
    if CONFIDENCE_LEVELS.get(level, 0) < CONFIDENCE_LEVELS[judge_level]:
        card.explanation += " The applicability gate is less validated than the judge, which lowers the overall level."
    return card


def judge_row(model: str, effort: str | None) -> JudgeRow:
    """``anthropic/claude-opus-5-5`` → model ``claude-opus-5-5`` from Anthropic."""
    vendor, separator, name = model.partition("/")
    if not separator:
        return JudgeRow(model=model, provider="", effort=effort or "default")
    provider = PROVIDER_NAMES.get(vendor.lower(), vendor.capitalize())
    return JudgeRow(model=name, provider=provider, effort=effort or "default")


def configured_judges_card(config: Mapping[str, Any]) -> JudgesCard:
    kind = config.get("type")
    if kind == "majority_vote":
        votes = int(config.get("votes") or 1)
        return JudgesCard(
            title=f"Majority vote of {votes}",
            rows=[judge_row(config["model"], config.get("effort"))],
            note=f"The model reads the prompt and transcript {votes} times; the majority verdict counts.",
            configured=True,
        )
    if kind == "panel":
        rows = []
        for member in config.get("judges") or []:
            rows.append(judge_row(member["model"], member.get("effort")))
        size = NUMBER_WORDS.get(len(rows), str(len(rows)))
        return JudgesCard(
            title=f"A panel of {size} models",
            rows=rows,
            note="Each model reads the same prompt and transcript and returns pass or fail; the majority verdict counts.",
            configured=True,
        )
    return JudgesCard(
        title="A single model",
        rows=[judge_row(config.get("model", ""), config.get("effort"))],
        note="The model reads the prompt and transcript once and returns pass or fail.",
        configured=True,
    )


def deployment_judges_card() -> JudgesCard:
    rows = []
    for judge in settings.JUDGE_PANEL:
        provider = PROVIDER_NAMES.get(judge["provider"], judge["provider"])
        rows.append(JudgeRow(model=judge["model_identifier"], provider=provider, effort=judge.get("effort") or "default"))
    return JudgesCard(
        title="This deployment's judge panel",
        rows=rows,
        note="This criterion has no judge_config of its own, so evaluation runs use the JUDGE_PANEL setting.",
        configured=False,
    )


def load_tool_servers_catalog() -> dict[str, Any]:
    """Servers and tools from the content repo's ``evals/_schemas/content/tool_servers.yml``."""
    path = Path(settings.CONTENT_PATH) / "evals" / "_schemas" / "content" / "tool_servers.yml"
    if not path.is_file():
        return {}
    try:
        payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        logger.exception("Failed reading tool servers catalog at %s", path)
        return {}
    servers = payload.get("servers") or {}
    if not isinstance(servers, dict):
        return {}
    return servers


def research_grounding_for(eval_definition: EvalDefinition) -> ResearchGrounding | None:
    spec = RESEARCH_GROUNDED_EVALS.get(eval_definition.slug)
    if not spec:
        return None

    studies = []
    for study in spec.get("studies") or []:
        studies.append(
            StudyLink(
                title=str(study["title"]),
                subtitle=str(study.get("subtitle") or ""),
                href=str(study["href"]),
            )
        )

    catalog = load_tool_servers_catalog()
    called = tool_servers.called_tools(eval_definition)
    servers: list[McpServer] = []
    for server_name in spec.get("tool_servers") or []:
        entry = catalog.get(server_name) or {}
        called_here = called.get(server_name, set())
        tools = []
        for tool_name, description in (entry.get("tools") or {}).items():
            if tool_name not in called_here:
                continue
            tools.append(McpTool(name=str(tool_name), description=str(description).strip()))
        servers.append(
            McpServer(
                name=str(server_name),
                description=str(entry.get("description") or "").strip(),
                tools=tools,
            )
        )

    return ResearchGrounding(
        note=str(spec.get("grounding_note") or ""),
        studies=studies,
        tool_servers=servers,
    )


def eval_page(slug: str) -> EvalPage:
    eval_definition = find_by_slug(EvalDefinition, slug)
    card = eval_card(eval_definition)
    if eval_definition.judge_config:
        judges = configured_judges_card(eval_definition.judge_config)
    else:
        judges = deployment_judges_card()
    gate = None
    if eval_definition.applicability_body:
        gate = render_prompt(eval_definition.applicability_body, anchor_prefix="gate-")
    research = research_grounding_for(eval_definition)
    goals = goals_for_eval(card)
    topics = topics_of(card)
    # A general eval applies to every goal, so its list is the whole Goals page.
    goal_filter = {} if "general" in topics else {"content_category": sorted(topics)}
    graph, steps = None, []
    if eval_definition.dag:
        from careerbench_runner.explorer import dag_queries

        graph = dag_queries.layout(eval_definition.dag, judge_config=eval_definition.judge_config)
        steps = dag_queries.step_definitions(eval_definition.dag, render_prompt,
                                            judge_config=eval_definition.judge_config)
    return EvalPage(
        graph=graph,
        steps=steps,
        eval_definition=eval_definition,
        card=card,
        confidence=confidence_card(eval_definition, card.confidence),
        judges=judges,
        prompt=render_prompt(eval_definition.judge_body),
        gate=gate,
        labels=label_links(eval_kind(eval_definition), card.labels),
        goals=goals[:RELATED_LIST_LIMIT],
        goal_count=len(goals),
        goals_url=browse_url(KIND_GOALS, goal_filter),
        coverage_url=f"{reverse('explorer:bench_coverage')}?eval={card.slug}",
        research=research,
        catalogue_url=reverse(f"explorer:bench_{eval_kind(eval_definition)}"),
        catalogue_name=BROWSE_COPY[eval_kind(eval_definition)]["plural"],
    )


def shared_label_count(first: Mapping[str, list[str]], second: Mapping[str, list[str]], dimensions: list[str]) -> int:
    shared = 0
    for dimension in dimensions:
        first_values = set(first.get(dimension) or [])
        second_values = set(second.get(dimension) or [])
        shared += len(first_values & second_values)
    return shared


def similar_personas(card: BenchCard, limit: int = 3) -> list[BenchCard]:
    """Published personas ranked by shared engagement style and career stage."""
    scored = []
    for other in all_cards(KIND_PERSONAS):
        if other.slug == card.slug or other.is_draft:
            continue
        score = shared_label_count(card.labels, other.labels, SIMILAR_PERSONA_DIMENSIONS)
        if score == 0:
            continue
        other.meta = persona_meta(other.labels, "engagement_style")
        scored.append((score, other))
    scored.sort(key=lambda pair: (-pair[0], pair[1].name.lower()))
    return [other for _score, other in scored[:limit]]


# Below this, graders agree too little for the score to mean much on its own.
REALISM_KAPPA_CAUTION = 0.4


def as_percent(value: Any) -> int | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return round(value * 100)
    return None


def realism_card(persona: Persona, labels: Mapping[str, list[str]]) -> RealismCard:
    level = first_label(labels, "realism") or "pending_validation"
    label = content_labels.humanize_value("realism", level)
    stats = persona.validation_stats if isinstance(persona.validation_stats, dict) else {}
    score = as_percent(stats.get("realism_score"))
    if not stats or score is None:
        return RealismCard(
            validated=False,
            label=label,
            explanation="Realism hasn't been measured for this persona yet.",
        )
    config = persona.persona_config if isinstance(persona.persona_config, dict) else {}
    method = str(stats.get("method") or "")
    batch = str(stats.get("batch") or "")
    kappa = stats.get("grader_kappa")
    n = stats.get("n")
    measured = (
        "Raters saw a real learner conversation next to a synthetic one and picked the one they thought "
        f"was real. They picked the synthetic one {score}% of the time; 50% means they couldn't tell the "
        "two apart."
    )
    if method == "batch":
        scope = (
            f"This persona was graded with the rest of its set{f', “{batch}”' if batch else ''}, so the "
            "numbers describe the whole set, not this persona alone."
        )
    else:
        scope = "This persona was graded on its own."
    caution = ""
    if isinstance(kappa, (int, float)) and kappa < REALISM_KAPPA_CAUTION:
        caution = f"Graders agreed with each other only weakly (κ {kappa:.2f}), so treat the score as rough."
    ci_low_pct = as_percent(stats.get("ci_low"))
    ci_high_pct = as_percent(stats.get("ci_high"))
    return RealismCard(
        validated=True,
        label=label,
        method=method,
        batch=batch,
        score_pct=score,
        ci_low_pct=ci_low_pct,
        ci_high_pct=ci_high_pct,
        bar_width=max(ci_high_pct - ci_low_pct, 1) if ci_low_pct is not None and ci_high_pct is not None else 0,
        n=n if isinstance(n, int) else None,
        kappa=kappa if isinstance(kappa, (int, float)) else None,
        model=str(config.get("model") or ""),
        effort="no reasoning" if config.get("effort") == "none" else f"{config.get('effort')} effort" if config.get("effort") else "",
        explanation=f"{measured} {scope}",
        caution=caution,
    )


def persona_page(slug: str) -> PersonaPage:
    persona = find_by_slug(Persona, slug)
    card = persona_card(persona)
    body = bold_labels_to_headings(persona.user_persona)
    return PersonaPage(
        persona=persona,
        card=card,
        stage_names=humanized_list(card.labels, "career_stage"),
        region_names=region_names(card.labels),
        style_names=humanized_list(card.labels, "engagement_style"),
        prompt=render_prompt(body),
        labels=label_links(KIND_PERSONAS, card.labels),
        similar=similar_personas(card),
        realism=realism_card(persona, card.labels),
    )


def topics_of(card: BenchCard) -> set[str]:
    return set(card.labels.get("content_category") or [])


def eval_applies_to_goal(eval_topics: set[str], goal_topics: set[str]) -> bool:
    """An eval applies when it shares a content category with the goal, or the eval is general.

    A ``general`` eval applies to every goal, including one with no topic of its own. The goal
    page, the eval page and the coverage matrix all use this, so the three can't drift apart.
    """
    if "general" in eval_topics:
        return True
    return bool(eval_topics & goal_topics)


def evals_for_topics(topics: set[str]) -> list[BenchCard]:
    """Evals on any of the topics first, then ``general`` evals, which apply to every conversation."""
    specific = []
    general = []
    for card in all_cards(KIND_EVALS):
        if card.is_draft:
            continue
        eval_topics = topics_of(card)
        if not eval_applies_to_goal(eval_topics, topics):
            continue
        if "general" in eval_topics and topics.isdisjoint(eval_topics):
            general.append(card)
        else:
            specific.append(card)
    return sort_cards(specific, "confidence") + sort_cards(general, "confidence")


def goals_for_eval(card: BenchCard) -> list[BenchCard]:
    """Published goals this eval applies to, by name. Proposed goals stay off this list."""
    eval_topics = topics_of(card)
    matched = []
    for goal in all_cards(KIND_GOALS):
        if goal.is_draft:
            continue
        if eval_applies_to_goal(eval_topics, topics_of(goal)):
            matched.append(goal)
    return sort_cards(matched, "name")


def goal_page(slug: str) -> GoalPage:
    goal = find_by_slug(GoalDefinition, slug)
    card = goal_card(goal)
    topics = set(card.labels.get("content_category") or [])
    body = plain_titles_to_headings(goal.body)
    evals = evals_for_topics(topics)
    eval_filter = {"content_category": sorted(topics | {"general"})}
    return GoalPage(
        goal=goal,
        card=card,
        prompt=render_prompt(body),
        labels=label_links(KIND_GOALS, card.labels),
        evals=evals[:RELATED_LIST_LIMIT],
        eval_count=len(evals),
        evals_url=browse_url(KIND_EVALS, eval_filter),
        coverage_url=f"{reverse('explorer:bench_coverage')}?goal={card.slug}",
    )
