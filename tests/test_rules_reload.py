"""Engine.reload: atomic swap, failure safety, ordering and visibility (D-25, A5, RULE-07)."""

from __future__ import annotations

import asyncio
import itertools

import pytest

from shaitan.rules import Engine, build_ruleset
from shaitan.rules.models import ChatNiche, Keyword, Niche, Ruleset


def ruleset_with(*words: tuple[int, str]) -> Ruleset:
    """A ruleset with niche 1 and one exact keyword per ``(id, word)``."""
    return build_ruleset(
        niches=[Niche(1, "repair")],
        chat_niches=[ChatNiche(-100, 1)],
        keywords=[Keyword(rule_id, 1, word, False, False) for rule_id, word in words],
    )


class Gated:
    """A loader whose n-th call blocks on its own gate and then returns the n-th ruleset."""

    def __init__(self, *rulesets: Ruleset) -> None:
        self._rulesets = list(rulesets)
        self.gates = [asyncio.Event() for _ in rulesets]
        self.entered = [asyncio.Event() for _ in rulesets]
        self.calls = 0

    async def __call__(self) -> Ruleset:
        index = self.calls
        self.calls += 1
        self.entered[index].set()
        await self.gates[index].wait()
        return self._rulesets[index]


OLD = ruleset_with((10, "ремонт"))
NEW = ruleset_with((10, "ремонт"), (11, "сайт"))
NEWER = ruleset_with((10, "ремонт"), (11, "сайт"), (12, "доставка"))


async def test_reload_swaps_one_attribute_and_returns_true():
    async def loader():
        return NEW

    engine = Engine(loader, OLD)
    assert engine.match("сайт", [1]) == []
    assert await engine.reload() is True
    assert engine.ruleset is NEW
    assert [m.rule_id for m in engine.match("сайт", [1])] == [11]
    assert engine.niches_for_chat(-100) == (1,)


async def test_loader_exception_keeps_the_previous_ruleset():
    class LoaderBoom(RuntimeError):
        pass

    async def loader():
        raise LoaderBoom

    engine = Engine(loader, OLD)
    with pytest.raises(LoaderBoom):
        await engine.reload()
    assert engine.ruleset is OLD


async def test_non_ruleset_result_raises_type_error_and_keeps_the_old_one():
    async def loader():
        return {"not": "a ruleset"}

    engine = Engine(loader, OLD)
    with pytest.raises(TypeError, match="Ruleset"):
        await engine.reload()
    assert engine.ruleset is OLD


async def test_failed_reload_does_not_block_a_later_good_one():
    results: list = [RuntimeError("first fails"), NEW]

    async def loader():
        item = results.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    engine = Engine(loader, OLD)
    with pytest.raises(RuntimeError):
        await engine.reload()
    assert engine.ruleset is OLD
    assert await engine.reload() is True
    assert engine.ruleset is NEW


async def test_engine_without_loader_refuses_reload():
    engine = Engine(None, OLD)
    with pytest.raises(TypeError, match="no loader"):
        await engine.reload()
    assert engine.ruleset is OLD


async def test_newer_reload_finishing_first_wins_over_the_older_one():
    loader = Gated(NEW, NEWER)  # call 0 is the older reload, call 1 the newer
    engine = Engine(loader, OLD)

    older = asyncio.create_task(engine.reload())
    await loader.entered[0].wait()
    newer = asyncio.create_task(engine.reload())
    await loader.entered[1].wait()

    loader.gates[1].set()
    assert await newer is True
    assert engine.ruleset is NEWER

    loader.gates[0].set()
    assert await older is False
    assert engine.ruleset is NEWER, "an older snapshot must never replace a newer one"
    assert [m.rule_id for m in engine.match("доставка", [1])] == [12]


async def test_older_reload_finishing_first_is_applied_then_superseded():
    loader = Gated(NEW, NEWER)
    engine = Engine(loader, OLD)

    older = asyncio.create_task(engine.reload())
    await loader.entered[0].wait()
    newer = asyncio.create_task(engine.reload())
    await loader.entered[1].wait()

    loader.gates[0].set()
    assert await older is True
    assert engine.ruleset is NEW

    loader.gates[1].set()
    assert await newer is True
    assert engine.ruleset is NEWER


async def test_stale_result_is_dropped_even_after_a_third_reload():
    loader = Gated(NEW, NEWER, NEW)
    engine = Engine(loader, OLD)

    tasks = []
    for index in range(3):
        tasks.append(asyncio.create_task(engine.reload()))
        await loader.entered[index].wait()

    loader.gates[2].set()
    assert await tasks[2] is True
    installed = engine.ruleset

    loader.gates[1].set()
    loader.gates[0].set()
    assert await tasks[1] is False
    assert await tasks[0] is False
    assert engine.ruleset is installed


async def test_evaluate_during_a_pending_reload_sees_the_previous_complete_ruleset():
    loader = Gated(NEW)
    engine = Engine(loader, OLD)

    pending = asyncio.create_task(engine.reload())
    await loader.entered[0].wait()

    during = engine.evaluate("ремонт сайт", [1])
    assert [m.rule_id for m in during.matches] == [10]
    assert engine.ruleset is OLD

    loader.gates[0].set()
    assert await pending is True

    after = engine.evaluate("ремонт сайт", [1])
    assert [m.rule_id for m in after.matches] == [10, 11]


async def test_ruleset_identity_changes_exactly_once_per_applied_reload():
    loader = Gated(NEW, NEWER)
    engine = Engine(loader, OLD)
    seen = [engine.ruleset]

    first = asyncio.create_task(engine.reload())
    await loader.entered[0].wait()
    seen.append(engine.ruleset)  # still waiting: no change yet
    loader.gates[0].set()
    await first
    seen.append(engine.ruleset)

    second = asyncio.create_task(engine.reload())
    await loader.entered[1].wait()
    seen.append(engine.ruleset)
    loader.gates[1].set()
    await second
    seen.append(engine.ruleset)

    assert [s is p for s, p in itertools.pairwise(seen)] == [
        True,
        False,
        True,
        False,
    ]
    assert seen[-1] is NEWER
