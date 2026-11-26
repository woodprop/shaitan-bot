"""Pure evaluation of a message against an immutable ``Ruleset``, plus ``Engine``.

No I/O, no logging, no printing, no concurrency primitive (D-26, A11). The caller
logs ids only. ``Engine.reload`` awaits an injected loader and swaps one attribute
(D-25, A5).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable

from .models import Evaluation, Match, PatternIndex, Ruleset
from .norm import normalize, snippet_around, token_spans


def _scan(
    index: PatternIndex, spans: tuple[tuple[str, int], ...]
) -> dict[tuple[str, int], tuple[str, int]]:
    """Hits of one niche index as ``{(rule_type, rule_id): (pattern, offset)}``.

    Spans are visited in message order, so the first hit recorded for a rule is the
    one with the smallest offset.
    """
    hits: dict[tuple[str, int], tuple[str, int]] = {}
    toks = [token for token, _ in spans]

    for position, (token, offset) in enumerate(spans):
        for ref in index.exact.get(token, ()):
            hits.setdefault(("keyword", ref.rule_id), (ref.pattern, offset))

        for stem_length, table in index.prefix:
            if len(token) < stem_length:
                break
            for ref in table.get(token[:stem_length], ()):
                hits.setdefault(("keyword", ref.rule_id), (ref.pattern, offset))

        for phrase in index.phrases.get(token, ()):
            end = position + len(phrase.tokens)
            if tuple(toks[position:end]) == phrase.tokens:
                hits.setdefault(("phrase", phrase.rule_id), (phrase.pattern, offset))

    return hits


def evaluate(ruleset: Ruleset, text: str, niche_ids: Iterable[int]) -> Evaluation:
    """Evaluate ``text`` against ``ruleset`` for the requested niches."""
    norm = normalize(text)
    spans = token_spans(norm)

    found: dict[tuple[int, str, int], tuple[str, int]] = {}
    for niche_id in sorted(set(niche_ids)):
        index = ruleset.keywords.get(niche_id)
        if index is None:
            continue
        for (rule_type, rule_id), hit in _scan(index, spans).items():
            found[(niche_id, rule_type, rule_id)] = hit

    matches = [
        Match(
            niche_id=niche_id,
            rule_id=rule_id,
            rule_type=rule_type,
            pattern=pattern,
            snippet=snippet_around(norm, offset),
        )
        for (niche_id, rule_type, rule_id), (pattern, offset) in sorted(found.items())
    ]
    return Evaluation(
        matches=matches,
        vetoed={},
        skipped_regex_ids=ruleset.skipped_regex_ids,
    )


def match(ruleset: Ruleset, text: str, niche_ids: Iterable[int]) -> list[Match]:
    """The matches of ``evaluate``; the RULE-01 entry point."""
    return evaluate(ruleset, text, niche_ids).matches


class Engine:
    """Holds the current ``Ruleset`` and swaps it atomically on ``reload``."""

    def __init__(
        self,
        loader: Callable[[], Awaitable[Ruleset]] | None,
        ruleset: Ruleset,
    ) -> None:
        self._loader = loader
        self._ruleset = ruleset
        self._started = 0
        self._applied = 0

    @property
    def ruleset(self) -> Ruleset:
        return self._ruleset

    def evaluate(self, text: str, niche_ids: Iterable[int]) -> Evaluation:
        return evaluate(self._ruleset, text, niche_ids)

    def match(self, text: str, niche_ids: Iterable[int]) -> list[Match]:
        return match(self._ruleset, text, niche_ids)

    def niches_for_chat(self, chat_id: int) -> tuple[int, ...]:
        return self._ruleset.chat_niches.get(chat_id, ())

    async def reload(self) -> bool:
        """Load a fresh ``Ruleset`` and swap it in.

        Returns True when applied and False when a reload that started later has
        already been applied. A loader exception propagates before any state changes,
        so the previous ``Ruleset`` stays in force.
        """
        if self._loader is None:
            raise TypeError("Engine has no loader")
        self._started += 1
        sequence = self._started
        fresh = await self._loader()
        if not isinstance(fresh, Ruleset):
            raise TypeError(f"loader returned {type(fresh).__name__}, not Ruleset")
        if sequence < self._applied:
            return False
        self._applied = sequence
        self._ruleset = fresh
        return True
