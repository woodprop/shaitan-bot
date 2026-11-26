"""Pure evaluation of a message against an immutable ``Ruleset``, plus ``Engine``.

No I/O, no logging, no printing, no concurrency primitive (D-26, A11). The caller
logs ids only. ``Engine.reload`` awaits an injected loader and swaps one attribute
(D-25, A5).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable

from .models import Evaluation, Match, PatternIndex, Ruleset, VetoedBy
from .norm import normalize, snippet_around, token_spans

# Regex input cap (D-21 item 1). Serves direct callers and tests; the composition root
# passes ``settings.rules_max_text_len``. Keywords, phrases and stop-words are not capped.
DEFAULT_MAX_TEXT_LEN = 4096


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


def _first_stopword(
    index: PatternIndex, spans: tuple[tuple[str, int], ...]
) -> int | None:
    """The lowest stop-word id that hits, or None. Rule type does not matter."""
    hits = _scan(index, spans)
    if not hits:
        return None
    return min(rule_id for _, rule_id in hits)


def evaluate(
    ruleset: Ruleset,
    text: str,
    niche_ids: Iterable[int],
    *,
    max_text_len: int = DEFAULT_MAX_TEXT_LEN,
) -> Evaluation:
    """Evaluate ``text`` against ``ruleset`` for the requested niches.

    Regexes see the normalized text truncated to ``max_text_len`` characters once per
    call (D-21); keyword, phrase and stop-word scanning always sees the whole message.

    Stop-words veto per niche (D-19 as amended by A6): only a niche that would
    otherwise match is vetoed, a niche-scope stop-word outranks a global one, and
    the lowest stop-word id of the winning scope is reported.
    """
    if max_text_len < 1:
        raise ValueError(f"max_text_len must be at least 1, got {max_text_len}")
    norm = normalize(text)
    spans = token_spans(norm)
    regex_text = norm[:max_text_len]

    found: dict[int, dict[tuple[str, int], tuple[str, int]]] = {}
    for niche_id in sorted(set(niche_ids)):
        index = ruleset.keywords.get(niche_id)
        if index is None:
            continue
        hits = _scan(index, spans)
        for rule in ruleset.regexes.get(niche_id, ()):
            hit = rule.compiled.search(regex_text)
            if hit is not None:
                hits.setdefault(("regex", rule.rule_id), (rule.pattern, hit.span()[0]))
        if hits:
            found[niche_id] = hits

    vetoed: dict[int, VetoedBy] = {}
    global_stop_id: int | None = None
    global_scanned = False
    for niche_id in list(found):
        niche_index = ruleset.niche_stop.get(niche_id)
        niche_stop_id = (
            _first_stopword(niche_index, spans) if niche_index is not None else None
        )
        if niche_stop_id is not None:
            vetoed[niche_id] = VetoedBy(stopword_id=niche_stop_id, scope="niche")
            del found[niche_id]
            continue
        if not global_scanned:
            global_stop_id = _first_stopword(ruleset.global_stop, spans)
            global_scanned = True
        if global_stop_id is not None:
            vetoed[niche_id] = VetoedBy(stopword_id=global_stop_id, scope="global")
            del found[niche_id]

    matches = [
        Match(
            niche_id=niche_id,
            rule_id=rule_id,
            rule_type=rule_type,
            pattern=pattern,
            snippet=snippet_around(norm, offset),
        )
        for niche_id in sorted(found)
        for (rule_type, rule_id), (pattern, offset) in sorted(found[niche_id].items())
    ]
    return Evaluation(
        matches=matches,
        vetoed=vetoed,
        skipped_regex_ids=ruleset.skipped_regex_ids,
    )


def match(
    ruleset: Ruleset,
    text: str,
    niche_ids: Iterable[int],
    *,
    max_text_len: int = DEFAULT_MAX_TEXT_LEN,
) -> list[Match]:
    """The matches of ``evaluate``; the RULE-01 entry point."""
    return evaluate(ruleset, text, niche_ids, max_text_len=max_text_len).matches


class Engine:
    """Holds the current ``Ruleset`` and swaps it atomically on ``reload``."""

    def __init__(
        self,
        loader: Callable[[], Awaitable[Ruleset]] | None,
        ruleset: Ruleset,
        *,
        max_text_len: int = DEFAULT_MAX_TEXT_LEN,
    ) -> None:
        if max_text_len < 1:
            raise ValueError(f"max_text_len must be at least 1, got {max_text_len}")
        self._max_text_len = max_text_len
        self._loader = loader
        self._ruleset = ruleset
        self._started = 0
        self._applied = 0

    @property
    def ruleset(self) -> Ruleset:
        return self._ruleset

    def evaluate(self, text: str, niche_ids: Iterable[int]) -> Evaluation:
        return evaluate(self._ruleset, text, niche_ids, max_text_len=self._max_text_len)

    def match(self, text: str, niche_ids: Iterable[int]) -> list[Match]:
        return match(self._ruleset, text, niche_ids, max_text_len=self._max_text_len)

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
