"""Label vocabularies and the one rule for filtering content by label.

The rule: an empty group (dimension) includes everything; within a group any selected value
matches; across groups every group must match. ``explorer/static/explorer/facets.js`` (browse
pages) and ``label_pools.js`` (form chips) mirror it for live counts in the browser; this module
is the authority the views and forms use.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from careerbench_runner.content.models import ContentSnapshot

LabelSelection = dict[str, list[str]]

PERSONA_DIMENSION_TITLES = {
    "career_stage": "Career stage",
    "region": "Region",
    "engagement_style": "How they engage",
    "realism": "Realism",
}

GOAL_DIMENSION_TITLES = {
    "content_category": "Topic",
    "goal_type": "Goal type",
    "journey_stage": "Journey stage",
}

# Shown to people instead of the raw dimension key, per kind. Candidate kinds are keyed
# "candidate_<kind>" so their pages can title a dimension differently from the bench's.
DIMENSION_TITLES = {
    "evals": {
        "content_category": "Career topic",
        "skill_area": "Skill area",
        "confidence": "Judge confidence",
    },
    "personas": PERSONA_DIMENSION_TITLES,
    "goals": GOAL_DIMENSION_TITLES,
    "candidate_evals": {"theme": "Theme"},
    "candidate_personas": PERSONA_DIMENSION_TITLES,
    "candidate_goals": {**GOAL_DIMENSION_TITLES, "content_category": "Career topic"},
}

VALUE_LABELS = {
    "unspecified": "Not specified",
    "pending_validation": "Pending validation",
    "not_applicable": "N/A",
    "cover_letter": "Cover letter",
    "job_search": "Job search",
    "safety_and_trust": "Safety and trust",
}

# Dimensions whose values read as place names: every word capitalised except "and".
TITLE_CASE_DIMENSIONS = frozenset({"region"})

# Values of ordered dimensions, most important first (used for sorting cards).
VALUE_ORDER = {
    # not_applicable: grounded in partner research, so kappa doesn't apply; it sorts with the
    # trusted evals rather than with the unvalidated ones.
    "confidence": ["strong", "not_applicable", "moderate", "directional", "pending_validation"],
    "journey_stage": ["explore", "prepare", "get_the_job", "grow_on_the_job"],
    "realism": [
        "solo_validated_high",
        "batch_validated_high",
        "solo_validated_medium",
        "batch_validated_medium",
        "solo_validated_low",
        "batch_validated_low",
        "pending_validation",
    ],
}


# Judge confidence, by the content repo's rule (evals/README.md#how-confidence-is-computed).
# Cohen's kappa between a judge and expert labels on the test set sets a band. An eval with an
# applicability gate takes the lower of its judge's band and its gate's band. An eval with
# ``research_grounding`` is ``not_applicable`` instead. The content repo doesn't store the band,
# so the loader computes it (see ``loader.eval_labels``).
KAPPA_STRONG_MIN = 0.6
KAPPA_MODERATE_MIN = 0.4
CONFIDENCE_PENDING = "pending_validation"
CONFIDENCE_NOT_APPLICABLE = "not_applicable"


def confidence_band(stats: Mapping[str, Any] | None) -> str:
    """The band for one ``validation_stats`` block, a judge's or an applicability gate's."""
    if not isinstance(stats, Mapping):
        return CONFIDENCE_PENDING
    kappa = stats.get("cohens_kappa")
    if isinstance(kappa, bool) or not isinstance(kappa, (int, float)):
        return CONFIDENCE_PENDING
    if kappa >= KAPPA_STRONG_MIN:
        return "strong"
    if kappa >= KAPPA_MODERATE_MIN:
        return "moderate"
    return "directional"


def eval_confidence_band(
    judge_stats: Mapping[str, Any] | None,
    applicability_stats: Mapping[str, Any] | None,
    has_applicability: bool,
    research_grounding: str | None = None,
) -> str:
    """The eval's band: N/A when research-grounded, else the judge's, or the gate's when lower.

    A gate with no ``validation_stats`` counts as pending validation.
    """
    if research_grounding:
        return CONFIDENCE_NOT_APPLICABLE
    bands = [confidence_band(judge_stats)]
    if has_applicability:
        bands.append(confidence_band(applicability_stats))
    return max(bands, key=lambda band: value_rank("confidence", band))


def humanize_value(dimension: str, value: str) -> str:
    if value in VALUE_LABELS:
        return VALUE_LABELS[value]
    words = value.split("_")
    if dimension in TITLE_CASE_DIMENSIONS:
        titled = []
        for word in words:
            titled.append(word if word == "and" else word.capitalize())
        return " ".join(titled)
    sentence = " ".join(words)
    return sentence[:1].upper() + sentence[1:]


def value_display(spec: Mapping[str, Any], dimension: str, value: str) -> tuple[str, str]:
    """A value's display label and description from its dimension's vocabulary entry.

    A vocabulary value is either a description string (the bench's files) or a mapping with
    its own ``label`` and ``description`` (candidate eval themes); without a label the value
    is humanized.
    """
    described_values = spec.get("values") or {}
    described = described_values.get(value)
    if isinstance(described, Mapping):
        label = str(described.get("label") or humanize_value(dimension, value))
        return label, str(described.get("description") or "")
    return humanize_value(dimension, value), str(described or "")


def dimension_title(kind: str, dimension: str) -> str:
    titles = DIMENSION_TITLES.get(kind, {})
    if dimension in titles:
        return titles[dimension]
    return humanize_value("", dimension)


def label_values(labels: Mapping[str, Any], dimension: str) -> list[str]:
    """A dimension's values as a list, whether the label file gave one value or many."""
    raw = labels.get(dimension)
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(value) for value in raw]
    return [str(raw)]


def matches(labels: Mapping[str, Any], selection: Mapping[str, Iterable[str]]) -> bool:
    for dimension, wanted in selection.items():
        wanted_values = set(wanted)
        if not wanted_values:
            continue
        if wanted_values.isdisjoint(label_values(labels, dimension)):
            return False
    return True


def parse_selection(tokens: Iterable[str]) -> LabelSelection:
    """``["skill_area:domain_guidance", "confidence:strong"]`` → ``{"skill_area": ["domain_guidance"], ...}``."""
    selection: LabelSelection = {}
    for token in tokens:
        dimension, separator, value = token.partition(":")
        if not separator or not dimension or not value:
            continue
        selection.setdefault(dimension, [])
        if value not in selection[dimension]:
            selection[dimension].append(value)
    return selection


def selection_tokens(selection: Mapping[str, Iterable[str]]) -> list[str]:
    tokens = []
    for dimension, values in selection.items():
        for value in values:
            tokens.append(f"{dimension}:{value}")
    return tokens


def latest_snapshot() -> ContentSnapshot | None:
    return ContentSnapshot.objects.order_by("-loaded_at", "-id").first()


def vocabulary(kind: str, snapshot: ContentSnapshot | None = None) -> dict[str, Any]:
    """The kind's ``dimensions`` block from the latest load ({} before the first load)."""
    if snapshot is None:
        snapshot = latest_snapshot()
    if snapshot is None:
        return {}
    vocabularies = snapshot.vocabularies or {}
    return vocabularies.get(kind) or {}


@dataclass
class FacetOption:
    value: str
    label: str
    description: str
    count: int
    total: int
    checked: bool


@dataclass
class FacetGroup:
    dimension: str
    title: str
    description: str
    multiple: bool
    options: list[FacetOption] = field(default_factory=list)


def dimension_order(kind: str, item_labels: list[Mapping[str, Any]], vocab: Mapping[str, Any]) -> list[str]:
    """Vocabulary order first, then any dimension the label files use that the vocabulary lacks."""
    ordered = sorted(vocab, key=lambda dimension: (vocab[dimension] or {}).get("position", 0))
    for labels in item_labels:
        for dimension in labels:
            if dimension not in ordered:
                ordered.append(dimension)
    return ordered


def facet_groups(
    kind: str,
    item_labels: list[Mapping[str, Any]],
    selection: Mapping[str, Iterable[str]],
    vocab: Mapping[str, Any] | None = None,
    dimensions: list[str] | None = None,
) -> list[FacetGroup]:
    """Chip or facet groups with counts.

    An option's ``count`` is how many items would match if it were added to the current selection
    (counting against every *other* group's filter), so zero means "picking this empties the list".
    Values no item carries at all are left out.
    """
    if vocab is None:
        vocab = vocabulary(kind)
    if dimensions is None:
        dimensions = dimension_order(kind, item_labels, vocab)

    groups = []
    for dimension in dimensions:
        spec = vocab.get(dimension) or {}
        selected = set(selection.get(dimension, []))
        other_groups = {}
        for other_dimension, values in selection.items():
            if other_dimension != dimension:
                other_groups[other_dimension] = values

        totals: dict[str, int] = {}
        counts: dict[str, int] = {}
        for labels in item_labels:
            values = label_values(labels, dimension)
            passes_others = matches(labels, other_groups)
            for value in values:
                totals[value] = totals.get(value, 0) + 1
                if passes_others:
                    counts[value] = counts.get(value, 0) + 1

        vocabulary_order = spec.get("order") or list(spec.get("values") or {})
        ordered_values = [value for value in vocabulary_order if value in totals or value in selected]
        for value in sorted(totals):
            if value not in ordered_values:
                ordered_values.append(value)
        if not ordered_values:
            continue

        group = FacetGroup(
            dimension=dimension,
            title=dimension_title(kind, dimension),
            description=str(spec.get("description") or ""),
            multiple=bool(spec.get("multiple", False)),
        )
        for value in ordered_values:
            label, description = value_display(spec, dimension, value)
            group.options.append(
                FacetOption(
                    value=value,
                    label=label,
                    description=description,
                    count=counts.get(value, 0),
                    total=totals.get(value, 0),
                    checked=value in selected,
                )
            )
        groups.append(group)
    return groups


def value_rank(dimension: str, value: str) -> int:
    """Position in an ordered dimension (confidence, realism); unknown values sort last."""
    order = VALUE_ORDER.get(dimension, [])
    if value in order:
        return order.index(value)
    return len(order)
