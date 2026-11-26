"""Text normalization and tokenization for the pure rule engine.

Patterns are normalized at save time and messages are normalized once per match
call, with this exact function, so both sides always compare like with like
(D-15 as amended by A2).

Imports are limited to ``re`` and ``unicodedata`` (D-26, A11).
"""

from __future__ import annotations

import re
import unicodedata

# Cyrillic capital Yo (U+0401) and small yo (U+0451) both map to small ie (U+0435).
# Built from code points so the source cannot silently hold a Latin look-alike.
_CYRILLIC_IE = chr(0x0435)
_YO_TO_IE = {0x0401: _CYRILLIC_IE, 0x0451: _CYRILLIC_IE}

# Format characters (zero-width, bidi controls, soft hyphen, BOM) and non-spacing
# marks (combining stress marks) never belong to a token.
_STRIPPED_CATEGORIES = frozenset({"Cf", "Mn"})

_TOKEN = re.compile(r"\w+")

SNIPPET_WIDTH = 80
_SNIPPET_LEAD = SNIPPET_WIDTH // 2


def normalize(text: str) -> str:
    """Normalize ``text`` for matching.

    Order matters and is part of the contract: NFKC, casefold, NFKC again (compose
    what casefold decomposed, for example U+01F0), yo-to-ie, then strip every
    ``Cf`` and ``Mn`` character. The result is idempotent over the whole BMP.
    """
    folded = unicodedata.normalize("NFKC", text)
    folded = folded.casefold()
    folded = unicodedata.normalize("NFKC", folded)
    folded = folded.translate(_YO_TO_IE)
    return "".join(
        ch for ch in folded if unicodedata.category(ch) not in _STRIPPED_CATEGORIES
    )


def token_spans(norm: str) -> tuple[tuple[str, int], ...]:
    """``(token, offset)`` for every ``\\w+`` run of an already-normalized string.

    Offsets come from ``Match.span()``; the zero-argument start accessor is
    forbidden under ``src/shaitan`` by the repository policy test.
    """
    return tuple((m.group(), m.span()[0]) for m in _TOKEN.finditer(norm))


def tokens(norm: str) -> tuple[str, ...]:
    """Tokens of an already-normalized string. Underscore and digits are token characters."""
    return tuple(_TOKEN.findall(norm))


def snippet_around(norm: str, offset: int) -> str:
    """At most ``SNIPPET_WIDTH`` characters of ``norm`` beginning 40 characters before ``offset``."""
    begin = max(0, offset - _SNIPPET_LEAD)
    return norm[begin : begin + SNIPPET_WIDTH]
