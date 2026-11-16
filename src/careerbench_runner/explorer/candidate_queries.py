"""Read models for the Candidates tab on each bench browse page, and the candidate detail pages.

Candidates come from the content repo's candidates/ tree: evals, personas and goals that haven't
been human graded or statistically validated yet. They share the browse page's layout and
``facets.js`` with the bench, but use their own label dimensions and copy.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from django.http import Http404, QueryDict
from django.urls import reverse

from careerbench_runner.content import labels as content_labels
from careerbench_runner.content.models import Candidate
from careerbench_runner.explorer.bench_queries import (
    BROWSE_COPY,
    KIND_EVALS,
    KIND_GOALS,
    KIND_PERSONAS,
    ActiveChip,
    BenchCard,
    BrowsePage,
    CandidateBanner,
    CardAttribute,
    LabelLink,
    RenderedPrompt,
    all_cards,
    bold_labels_to_headings,
    browse_tabs,
    content_version,
    facet_groups_with_live_counts,
    normalized_labels,
    published_count,
    render_prompt,
    selection_from_params,
    text_matches,
)

CANDIDATE_KINDS = (KIND_EVALS, KIND_PERSONAS, KIND_GOALS)

# Only personas and goals have a body worth a page; a candidate eval's body is its criterion,
# which the list row already shows in full.
KINDS_WITH_DETAIL_PAGES = (KIND_PERSONAS, KIND_GOALS)

# The facet groups and card pills, in order. Candidate personas use the bench vocabulary minus
# realism; facet_groups drops a dimension no candidate uses, so region and engagement style
# appear only once some candidate carries them.
CANDIDATE_DIMENSIONS = {
    KIND_EVALS: ["theme"],
    KIND_PERSONAS: ["career_stage", "region", "engagement_style"],
    KIND_GOALS: ["content_category", "goal_type", "journey_stage"],
}

# Which snapshot vocabulary each kind's values are described in.
VOCABULARY_KEYS = {
    KIND_EVALS: "candidate_evals",
    KIND_PERSONAS: "personas",
    KIND_GOALS: "goals",
}

CANDIDATE_TITLE = "Candidates for future inclusion in the bench"
CANDIDATE_CARD_FOOTER = "Awaiting validation · not used in benchmark runs"

# Where every candidate came from, and how to help. Shared by the three candidate banners.
CANDIDATE_SOURCE = (
    "They come from a community elicitation, run by the Collective Intelligence Project and the AI for "
    "Career Development Coalition, in which dozens of career practitioners and other subject-matter "
    "experts described real career situations and what good AI coaching should do in each one."
)
CANDIDATE_INVITE = (
    "To suggest new candidates, or to help grade conversations so that more of them can join the "
    "bench, email hello@careerbench.org."
)

CANDIDATE_COPY = {
    KIND_EVALS: CandidateBanner(
        title=CANDIDATE_TITLE,
        text=(
            f"These criteria are candidates. {CANDIDATE_SOURCE} They are awaiting further processing, "
            "including human grading and statistical validation. Until then, they aren't used in "
            f"benchmark runs. {CANDIDATE_INVITE}"
        ),
    ),
    KIND_PERSONAS: CandidateBanner(
        title=CANDIDATE_TITLE,
        text=(
            f"These personas are candidates. {CANDIDATE_SOURCE} Each persona is the learner from one of "
            "those situations. They are awaiting further processing, including human grading and "
            "statistical validation of their realism. Until then, they aren't used in benchmark runs. "
            f"{CANDIDATE_INVITE}"
        ),
        card_footer=CANDIDATE_CARD_FOOTER,
    ),
    KIND_GOALS: CandidateBanner(
        title=CANDIDATE_TITLE,
        text=(
            f"These goals are candidates. {CANDIDATE_SOURCE} Each goal is what the learner wanted in one "
            "of those situations. They are awaiting further processing, including human grading and "
            "statistical validation. Until then, they aren't used in benchmark runs. "
            f"{CANDIDATE_INVITE}"
        ),
        card_footer=CANDIDATE_CARD_FOOTER,
    ),
}


def require_kind(kind: str) -> None:
    if kind not in CANDIDATE_KINDS:
        raise Http404(f"No candidate kind {kind!r}")


def title_kind(kind: str) -> str:
    return f"candidate_{kind}"


def candidate_vocabulary(kind: str) -> dict[str, Any]:
    return content_labels.vocabulary(VOCABULARY_KEYS[kind])


def candidate_attributes(
    kind: str, labels: Mapping[str, list[str]], vocab: Mapping[str, Any]
) -> list[CardAttribute]:
    """Card pills with display names from the vocabulary (theme names, not their codes)."""
    attributes = []
    for dimension in CANDIDATE_DIMENSIONS[kind]:
        title = content_labels.dimension_title(title_kind(kind), dimension)
        spec = vocab.get(dimension) or {}
        for value in labels.get(dimension) or []:
            if value == "unspecified":
                continue
            label, _description = content_labels.value_display(spec, dimension, value)
            attributes.append(CardAttribute(dimension=dimension, title=title, label=label))
    return attributes


def candidate_card(candidate: Candidate, vocab: Mapping[str, Any]) -> BenchCard:
    labels = normalized_labels(candidate.labels or {})
    url = ""
    if candidate.kind in KINDS_WITH_DETAIL_PAGES:
        url = reverse("explorer:bench_candidate", args=[candidate.kind, candidate.slug])
    return BenchCard(
        kind=candidate.kind,
        slug=candidate.slug,
        name=candidate.name,
        description=candidate.description,
        url=url,
        is_draft=False,
        labels=labels,
        attributes=candidate_attributes(candidate.kind, labels, vocab),
    )


def candidate_chips(selection: content_labels.LabelSelection, vocab: Mapping[str, Any]) -> list[ActiveChip]:
    chips = []
    for dimension, values in selection.items():
        spec = vocab.get(dimension) or {}
        for value in values:
            label, _description = content_labels.value_display(spec, dimension, value)
            chips.append(ActiveChip(dimension=dimension, value=value, label=label))
    return chips


def candidate_browse_page(kind: str, params: QueryDict) -> BrowsePage:
    require_kind(kind)
    vocab = candidate_vocabulary(kind)
    dimensions = CANDIDATE_DIMENSIONS[kind]
    selection = selection_from_params(dimensions, params)
    query = params.get("q", "").strip()

    cards = []
    for candidate in Candidate.objects.filter(kind=kind).order_by("name"):
        cards.append(candidate_card(candidate, vocab))
    searched = [card for card in cards if text_matches(card, query)]
    shown_count = 0
    for card in cards:
        card.visible = text_matches(card, query) and content_labels.matches(card.labels, selection)
        if card.visible:
            shown_count += 1

    bench_count = published_count(all_cards(kind))
    copy = BROWSE_COPY[kind]
    return BrowsePage(
        kind=kind,
        title=copy["title"],
        lede=copy["lede"],
        singular=copy["singular"],
        plural=copy["plural"],
        with_article=copy["with_article"],
        cards=cards,
        groups=facet_groups_with_live_counts(title_kind(kind), cards, searched, selection, vocab, dimensions),
        chips=candidate_chips(selection, vocab),
        query=query,
        sort="name",
        sorts=[],
        show_drafts=False,
        draft_count=0,
        shown_count=shown_count,
        total_count=len(cards),
        content_version=content_version(),
        card_dimensions=dimensions,
        default_sort="",
        tabs=browse_tabs(kind, bench_count, len(cards), on_candidates=True),
        is_candidate=True,
        banner=CANDIDATE_COPY[kind],
    )


@dataclass
class CandidatePage:
    kind: str
    card: BenchCard
    banner: CandidateBanner
    prompt: RenderedPrompt
    labels: list[LabelLink]
    browse_url: str


def candidate_label_links(kind: str, labels: Mapping[str, list[str]], vocab: Mapping[str, Any]) -> list[LabelLink]:
    """One link per label value, to the Candidates tab filtered to it."""
    base = reverse("explorer:bench_candidates", args=[kind])
    links = []
    for dimension in CANDIDATE_DIMENSIONS[kind]:
        title = content_labels.dimension_title(title_kind(kind), dimension)
        spec = vocab.get(dimension) or {}
        for value in labels.get(dimension) or []:
            label, _description = content_labels.value_display(spec, dimension, value)
            url = f"{base}?{urlencode([(dimension, value)])}"
            links.append(LabelLink(title=title, value=label, url=url))
    return links


def candidate_page(kind: str, slug: str) -> CandidatePage:
    require_kind(kind)
    if kind not in KINDS_WITH_DETAIL_PAGES:
        raise Http404(f"Candidate {kind} have no detail page")
    candidate = Candidate.objects.filter(kind=kind, slug=slug).first()
    if candidate is None:
        raise Http404(f"No candidate {kind} {slug!r}")
    vocab = candidate_vocabulary(kind)
    card = candidate_card(candidate, vocab)
    body = bold_labels_to_headings(candidate.body)
    return CandidatePage(
        kind=kind,
        card=card,
        banner=CANDIDATE_COPY[kind],
        prompt=render_prompt(body),
        labels=candidate_label_links(kind, card.labels, vocab),
        browse_url=reverse("explorer:bench_candidates", args=[kind]),
    )
