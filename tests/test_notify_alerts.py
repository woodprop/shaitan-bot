"""Silence decisions, the D-106 reference and the notice texts (OPS-03, D-77, D-78, D-106)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from shaitan.notify.alerts import (
    REMINDER_INTERVAL_S,
    AlertState,
    SilenceAction,
    decide_silence,
    render_deaf_notice,
    render_silence_alert,
    render_silence_recovery,
    render_silence_reminder,
    render_startup_notice,
    silence_reference,
)

T0 = datetime(2026, 11, 30, 12, 0, 0, tzinfo=UTC)
HOUR = 3600
THRESHOLD = 6 * HOUR


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def decide(now, reference=T0, *, threshold=THRESHOLD, last_message=None, alert=None):
    return decide_silence(
        now=now,
        reference=reference,
        threshold_s=threshold,
        last_message_at=last_message,
        alert=alert,
    )


def existing_alert(*, silent_since=T0, reminded=None) -> AlertState:
    return AlertState(
        silent_since=silent_since,
        alerted_at=at(THRESHOLD + 1),
        last_reminded_at=reminded if reminded is not None else at(THRESHOLD + 1),
    )


def test_silence_boundary_is_strict():
    assert decide(at(THRESHOLD)).action is SilenceAction.NONE
    over = decide(at(THRESHOLD + 1))
    assert over.action is SilenceAction.ALERT
    assert over.silent_s == THRESHOLD + 1


def test_not_silent_without_an_alert_is_none():
    assert decide(at(60)).action is SilenceAction.NONE


def test_reminder_only_after_24_hours():
    alert = existing_alert(reminded=at(THRESHOLD + 1))
    base = THRESHOLD + 1

    assert decide(at(base + REMINDER_INTERVAL_S - 1), alert=alert).action is SilenceAction.NONE
    due = decide(at(base + REMINDER_INTERVAL_S), alert=alert)
    assert due.action is SilenceAction.REMIND
    assert due.silent_s == base + REMINDER_INTERVAL_S


def test_recovery_reports_the_silent_duration():
    alert = existing_alert(silent_since=T0)
    message_at = at(THRESHOLD + 3 * HOUR)

    decision = decide(
        at(THRESHOLD + 3 * HOUR + 10),
        reference=message_at,
        last_message=message_at,
        alert=alert,
    )

    assert decision.action is SilenceAction.RECOVER
    assert decision.silent_s == THRESHOLD + 3 * HOUR


def test_recovery_never_reports_a_negative_duration():
    alert = existing_alert(silent_since=at(100))

    decision = decide(at(50), reference=at(40), last_message=at(40), alert=alert)

    assert decision.action is SilenceAction.RECOVER
    assert decision.silent_s == 0


@pytest.mark.parametrize("alert", [None, "alert"])
def test_zero_threshold_clears(alert):
    state = existing_alert() if alert else None

    decision = decide(at(10 * THRESHOLD), threshold=0, alert=state)

    assert decision.action is SilenceAction.CLEAR


# --- D-106: the silence reference ----------------------------------------------------

ADDED = at(-30 * HOUR)
LAST_MESSAGE = at(-10 * HOUR)
SERVICE_START = T0


def reference(*, last_message=LAST_MESSAGE, prev_alive=None, threshold=THRESHOLD):
    return silence_reference(last_message, ADDED, prev_alive, SERVICE_START, threshold)


def test_reference_without_previous_run_uses_service_start():
    assert reference(prev_alive=None) == SERVICE_START
    # the later of the three, so a chat added after the start keeps its own added_at
    later = silence_reference(None, at(500), None, SERVICE_START, THRESHOLD)
    assert later == at(500)


def test_short_downtime_keeps_the_silence_clock():
    # gap exactly equal to the threshold
    assert reference(prev_alive=SERVICE_START - timedelta(seconds=THRESHOLD)) == LAST_MESSAGE
    # a short gap
    assert reference(prev_alive=SERVICE_START - timedelta(minutes=2)) == LAST_MESSAGE
    # zero gap and a negative gap (clock moved back) have no measurable downtime
    assert reference(prev_alive=SERVICE_START) == LAST_MESSAGE
    assert reference(prev_alive=SERVICE_START + timedelta(seconds=30)) == LAST_MESSAGE


def test_long_downtime_resets_to_service_start():
    gap = SERVICE_START - timedelta(seconds=THRESHOLD + 1)

    assert reference(prev_alive=gap) == SERVICE_START


def test_reference_without_a_message_falls_back_to_added_at():
    ref = silence_reference(None, ADDED, SERVICE_START - timedelta(minutes=1), SERVICE_START, 60)

    assert ref == ADDED


def test_a_message_newer_than_the_start_wins_the_reference():
    newer = at(30)

    ref = silence_reference(newer, ADDED, None, SERVICE_START, THRESHOLD)

    assert ref == newer


def test_silent_chat_restarted_every_two_hours_still_alerts_once_threshold_passes():
    last_message = at(-1 * HOUR)  # the chat went quiet an hour before the first start
    first_start = T0
    alerted_at = None
    prev_alive = None
    for restart in range(12):
        service_start = first_start + timedelta(hours=2 * restart)
        ref = silence_reference(last_message, ADDED, prev_alive, service_start, THRESHOLD)
        # the service runs for two hours, ticking every five minutes
        for tick in range(24):
            now = service_start + timedelta(minutes=5 * tick)
            decision = decide_silence(
                now=now,
                reference=ref,
                threshold_s=THRESHOLD,
                last_message_at=last_message,
                alert=None,
            )
            if decision.action is SilenceAction.ALERT:
                alerted_at = now
                break
            prev_alive = now
        if alerted_at is not None:
            break

    assert alerted_at is not None
    # the alert fires as soon as the silence since the last message passes the threshold
    # (within one tick), not six hours after the most recent restart
    assert alerted_at - last_message > timedelta(seconds=THRESHOLD)
    assert alerted_at - last_message <= timedelta(seconds=THRESHOLD, minutes=5)


# --- notices -------------------------------------------------------------------------


def test_alert_texts_escape_the_title():
    title = '<b>Chat</b> & "x"'
    for text in (
        render_silence_alert(title, 3 * HOUR, 6 * HOUR),
        render_silence_reminder(title, 30 * HOUR),
        render_silence_recovery(title, 8 * HOUR),
    ):
        assert "<b>" not in text
        assert "&lt;b&gt;Chat&lt;/b&gt; &amp; &quot;x&quot;" in text


def test_durations_floor_in_notices():
    assert "молчит 2 ч 59 мин (порог 6 ч)" in render_silence_alert("C", 3 * HOUR - 1, THRESHOLD)
    assert "молчит 1 мин " in render_silence_alert("C", 119, 60)
    assert "тишина длилась 1 д 2 ч" in render_silence_recovery("C", 26 * HOUR + 3599)
    assert "уже 1 д" in render_silence_reminder("C", 86400 + 59)


def test_notice_prefixes_and_text():
    assert render_startup_notice(12, 3) == "🟢 Shaitan запущен · чатов 12 · неотправленных лидов 3"
    assert render_silence_alert("C", 3 * HOUR, 6 * HOUR).startswith("🔕 Чат «C» молчит 3 ч ")
    assert "всё ещё молчит" in render_silence_reminder("C", HOUR)
    assert render_silence_recovery("C", HOUR) == "✅ Чат «C» снова активен, тишина длилась 1 ч"
    assert "31" in render_deaf_notice(31)
    assert render_deaf_notice(31).startswith("🛑 ")
