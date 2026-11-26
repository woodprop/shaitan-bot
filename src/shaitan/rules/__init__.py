"""Pure rule engine: normalization, rule compilation and matching with no I/O.

``load`` (the only module that may import aiosqlite) is deliberately not imported here.
"""

from .compile import build_ruleset
from .engine import Engine, evaluate, match
from .models import Evaluation, Match, Ruleset, VetoedBy
from .norm import normalize

__all__ = [
    "Engine",
    "Evaluation",
    "Match",
    "Ruleset",
    "VetoedBy",
    "build_ruleset",
    "evaluate",
    "match",
    "normalize",
]
