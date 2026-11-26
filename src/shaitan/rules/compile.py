"""Build an immutable ``Ruleset`` from plain rows. No I/O (D-26).

Rows are expected to carry ``pattern_normalized`` values already produced by
``shaitan.rules.norm.normalize``. A corrupt row fails the build loudly instead of
silently mis-matching later (D-24). Later plans add stopword and regex parameters to
``build_ruleset``. Stop-words share the keyword grammar and index (A6).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from types import MappingProxyType
from typing import Protocol

from .models import (
    ChatNiche,
    Keyword,
    Niche,
    PatternIndex,
    PhraseRef,
    Ref,
    Ruleset,
    Stopword,
)
from .norm import tokens


class RulesetBuildError(ValueError):
    """A rule row cannot be compiled into the index."""


class _PatternRow(Protocol):
    """The columns a keyword or a stop-word row shares."""

    id: int
    pattern_normalized: str
    is_prefix: bool
    is_phrase: bool


def _freeze_refs(table: dict[str, list]) -> Mapping[str, tuple]:
    return MappingProxyType(
        {
            key: tuple(sorted(refs, key=lambda r: r.rule_id))
            for key, refs in table.items()
        }
    )


def _build_index(rows: Iterable[_PatternRow], label: str = "keyword") -> PatternIndex:
    exact: dict[str, list[Ref]] = {}
    prefix: dict[int, dict[str, list[Ref]]] = {}
    phrases: dict[str, list[PhraseRef]] = {}

    for row in rows:
        pattern = row.pattern_normalized
        toks = tokens(pattern)
        if row.is_phrase:
            if len(toks) < 2:
                raise RulesetBuildError(
                    f"{label} {row.id}: phrase {pattern!r} has {len(toks)} token(s), need at least 2"
                )
            phrases.setdefault(toks[0], []).append(PhraseRef(row.id, pattern, toks))
            continue
        if toks != (pattern,):
            raise RulesetBuildError(
                f"{label} {row.id}: pattern {pattern!r} is not exactly one token"
            )
        ref = Ref(row.id, pattern)
        if row.is_prefix:
            prefix.setdefault(len(pattern), {}).setdefault(pattern, []).append(ref)
        else:
            exact.setdefault(pattern, []).append(ref)

    return PatternIndex(
        exact=_freeze_refs(exact),
        prefix=tuple(
            (length, _freeze_refs(prefix[length])) for length in sorted(prefix)
        ),
        phrases=MappingProxyType(
            {
                first: tuple(sorted(refs, key=lambda r: r.rule_id))
                for first, refs in phrases.items()
            }
        ),
    )


def build_ruleset(
    *,
    niches: Iterable[Niche],
    chat_niches: Iterable[ChatNiche],
    keywords: Iterable[Keyword],
    stopwords: Iterable[Stopword] = (),
) -> Ruleset:
    """Compile plain rows into a fully frozen ``Ruleset``."""
    names: dict[int, str] = {}
    for niche in niches:
        if niche.id in names:
            raise RulesetBuildError(f"duplicate niche id {niche.id}")
        names[niche.id] = niche.name

    by_niche: dict[int, list[Keyword]] = {niche_id: [] for niche_id in names}
    for row in keywords:
        if row.niche_id not in by_niche:
            raise RulesetBuildError(
                f"keyword {row.id} references unknown niche {row.niche_id}"
            )
        by_niche[row.niche_id].append(row)

    chat_map: dict[int, set[int]] = {}
    for link in chat_niches:
        chat_map.setdefault(link.chat_id, set()).add(link.niche_id)

    global_rows: list[Stopword] = []
    niche_rows: dict[int, list[Stopword]] = {}
    for stop in stopwords:
        if stop.scope == "global":
            if stop.niche_id is not None:
                raise RulesetBuildError(
                    f"stopword {stop.id}: global scope must not carry niche {stop.niche_id}"
                )
            global_rows.append(stop)
        elif stop.scope == "niche":
            if stop.niche_id is None:
                raise RulesetBuildError(
                    f"stopword {stop.id}: niche scope requires a niche id"
                )
            if stop.niche_id not in names:
                raise RulesetBuildError(
                    f"stopword {stop.id} references unknown niche {stop.niche_id}"
                )
            niche_rows.setdefault(stop.niche_id, []).append(stop)
        else:
            raise RulesetBuildError(f"stopword {stop.id}: invalid scope {stop.scope!r}")

    return Ruleset(
        niche_names=MappingProxyType(names),
        chat_niches=MappingProxyType(
            {chat: tuple(sorted(ids)) for chat, ids in chat_map.items()}
        ),
        keywords=MappingProxyType(
            {niche_id: _build_index(rows) for niche_id, rows in by_niche.items()}
        ),
        global_stop=_build_index(global_rows, "stopword"),
        niche_stop=MappingProxyType(
            {
                niche_id: _build_index(rows, "stopword")
                for niche_id, rows in niche_rows.items()
            }
        ),
    )
