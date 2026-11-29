"""Contract tests for lead ids (D-36): canonical uuid7 strings that sort in creation order."""

from __future__ import annotations

import time
import uuid

from shaitan.lead.ids import new_lead_id


def test_lead_id_is_a_canonical_36_character_uuid7():
    lead_id = new_lead_id()

    assert len(lead_id) == 36
    parsed = uuid.UUID(lead_id)
    assert parsed.version == 7
    assert str(parsed) == lead_id


def test_lead_id_is_never_empty():
    assert all(new_lead_id() for _ in range(100))


def test_ids_minted_in_a_tight_loop_are_distinct_and_already_sorted():
    ids = [new_lead_id() for _ in range(5000)]

    assert len(set(ids)) == len(ids)
    assert ids == sorted(ids)


def test_ids_minted_across_a_sleep_sort_in_call_order():
    first = new_lead_id()
    time.sleep(0.002)
    second = new_lead_id()

    assert first < second
