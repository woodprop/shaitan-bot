"""Immutable data types for the pure rule engine.

``frozen=True`` is shallow, so every collection reachable from a ``Ruleset`` is a
tuple or a ``types.MappingProxyType`` view, never a ``dict`` or ``list`` (D-24).
No I/O imports (D-26).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Literal


def _empty_mapping() -> Mapping:
    return MappingProxyType({})


# --- results (D-20, D-27) ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Match:
    """One rule firing.

    ``snippet`` is sampled from the normalized message (lowercased, yo-folded, with
    ``Cf`` and ``Mn`` characters stripped), so callers must label it as the
    normalized form. ``pattern`` is the normalized stem for keywords and phrases and
    the raw pattern for regexes.
    """

    niche_id: int
    rule_id: int
    rule_type: Literal["keyword", "phrase", "regex"]
    pattern: str
    snippet: str


@dataclass(frozen=True, slots=True)
class VetoedBy:
    """The stop-word that suppressed a niche."""

    stopword_id: int
    scope: Literal["global", "niche"]


@dataclass(frozen=True, slots=True)
class Evaluation:
    """Structured result of one evaluation (D-20).

    An empty ``matches`` together with an empty ``vetoed`` is the signal that no
    candidate rule hit. There is deliberately no separate boolean flag because D-20
    fixes exactly these three fields.
    """

    matches: list[Match]
    vetoed: dict[int, VetoedBy]
    skipped_regex_ids: tuple[int, ...]


# --- input rows (D-26) ------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Niche:
    id: int
    name: str


@dataclass(frozen=True, slots=True)
class ChatNiche:
    chat_id: int
    niche_id: int


@dataclass(frozen=True, slots=True)
class Keyword:
    id: int
    niche_id: int
    pattern_normalized: str
    is_prefix: bool
    is_phrase: bool


@dataclass(frozen=True, slots=True)
class Stopword:
    id: int
    scope: Literal["global", "niche"]
    niche_id: int | None
    pattern_normalized: str
    is_prefix: bool
    is_phrase: bool


@dataclass(frozen=True, slots=True)
class RegexRule:
    id: int
    niche_id: int
    pattern: str


# --- compiled index (D-24) --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Ref:
    rule_id: int
    pattern: str


@dataclass(frozen=True, slots=True)
class PhraseRef:
    rule_id: int
    pattern: str
    tokens: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class PatternIndex:
    """Lookup structures over normalized patterns.

    ``exact`` maps a token to the rules that need that exact token. ``prefix`` is a
    tuple of ``(stem length, {stem: refs})`` sorted by ascending length. ``phrases``
    maps a phrase's first token to the phrases that start with it.
    """

    exact: Mapping[str, tuple[Ref, ...]] = field(default_factory=_empty_mapping)
    prefix: tuple[tuple[int, Mapping[str, tuple[Ref, ...]]], ...] = ()
    phrases: Mapping[str, tuple[PhraseRef, ...]] = field(default_factory=_empty_mapping)


@dataclass(frozen=True, slots=True)
class CompiledRegex:
    rule_id: int
    pattern: str
    compiled: re.Pattern[str]


def _empty_index() -> PatternIndex:
    return PatternIndex()


@dataclass(frozen=True, slots=True)
class Ruleset:
    """Immutable snapshot of every rule, swapped into the engine as one object (D-24)."""

    niche_names: Mapping[int, str]
    chat_niches: Mapping[int, tuple[int, ...]]
    keywords: Mapping[int, PatternIndex]
    global_stop: PatternIndex = field(default_factory=_empty_index)
    niche_stop: Mapping[int, PatternIndex] = field(default_factory=_empty_mapping)
    regexes: Mapping[int, tuple[CompiledRegex, ...]] = field(
        default_factory=_empty_mapping
    )
    skipped_regex_ids: tuple[int, ...] = ()
