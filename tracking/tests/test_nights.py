"""A night as time in bed with the times you were awake inside it:
NightLog, SleepNight and the night metrics."""

from datetime import date, time

import pytest

from conftest import local
from parsing.grammar import parse
from tracking import logbook, metrics
from tracking.logbook import LogError, NightLog, SleepLog
from tracking.models import SleepNight, SleepSession

D = date(2026, 3, 10)  # the wake day
MORNING = local(2026, 3, 10, 8, 0)


def night(**details):
    """23:00 → 7:00 on D, plus details."""
    ops = [logbook.apply([SleepLog(bedtime=local(2026, 3, 9, 23), wake_time=local(2026, 3, 10, 7))], source="web")]
    if details:
        ops.append(logbook.apply([NightLog(day=D, **details)], source="web"))
    return ops


def v(key):
    return metrics.value(key, D)


def test_a_plain_night_has_no_answer_about_waking_up():
    night()
    assert (v("sleep.duration"), v("sleep.inbed")) == (480, 480)
    assert v("sleep.wakeups") is None and v("sleep.awake") is None  # not asked is not 0


def test_slept_through_is_an_answer():
    night(wakeups=0)
    assert (v("sleep.wakeups"), v("sleep.awake"), v("sleep.duration")) == (0, 0, 480)


def test_wake_ups_without_times_take_their_length_off_sleep():
    night(wakeups=2, awake_min=30)
    assert (v("sleep.duration"), v("sleep.wakeups"), v("sleep.awake"), v("sleep.inbed")) == (450, 2, 30, 480)
    n = metrics.night_summary(D)
    assert n.efficiency == 94 and not n.about


def test_a_wake_up_without_a_length_is_counted_and_marked_about():
    night(wakeups=3)
    n = metrics.night_summary(D)
    assert (n.wakeups, n.awake, n.asleep, n.about) == (3, 0, 480, True)


def test_a_wake_up_with_a_time_splits_the_night():
    night(add_break=(time(3, 0), 40))
    assert SleepSession.objects.count() == 2
    assert (v("sleep.duration"), v("sleep.wakeups"), v("sleep.awake"), v("sleep.inbed")) == (440, 1, 40, 480)
    # Reported totals include the break: only the extra 10 minutes come off.
    logbook.apply([NightLog(day=D, wakeups=2, awake_min=50)], source="web")
    assert (v("sleep.duration"), v("sleep.wakeups"), v("sleep.awake")) == (430, 2, 50)


def test_time_to_fall_asleep_is_not_sleep():
    night(latency_min=30, rested=4, reasons=("kid",), add_reason="noise")
    n = metrics.night_summary(D)
    assert (n.asleep, n.latency, n.wakeups, n.rested) == (450, 30, None, 4)
    assert n.reasons == ["Kid", "Noise"] and v("sleep.rested") == 4


def test_details_are_one_row_per_night_and_undo_restores_them():
    _, first = night(wakeups=1, awake_min=20)
    second = logbook.apply([NightLog(day=D, wakeups=0)], source="web")
    assert SleepNight.objects.count() == 1 and v("sleep.wakeups") == 0
    logbook.undo(second)
    assert v("sleep.wakeups") == 1 and v("sleep.awake") == 20
    logbook.undo(first)
    assert not SleepNight.objects.exists() and v("sleep.wakeups") is None


def test_replacing_a_night_rewrites_its_stretches_and_undo_puts_them_back():
    night(add_break=(time(3, 0), 40))
    op = logbook.apply([NightLog(day=D, bedtime=local(2026, 3, 9, 22, 30), wake_time=local(2026, 3, 10, 6, 30),
                                 breaks=((local(2026, 3, 10, 1), local(2026, 3, 10, 1, 15)),
                                         (local(2026, 3, 10, 4), local(2026, 3, 10, 4, 30))))], source="web")
    n = metrics.night_summary(D)
    assert len(n.stretches) == 3 and (n.in_bed, n.asleep, n.wakeups) == (480, 435, 2)
    logbook.undo(op)
    n = metrics.night_summary(D)
    assert len(n.stretches) == 2 and n.asleep == 440


def test_nudging_bedtime_and_getting_up():
    night(add_break=(time(3, 0), 40))
    logbook.apply([NightLog(day=D, shift_bed=-15, shift_wake=15)], source="web")
    n = metrics.night_summary(D)
    assert (n.in_bed, n.asleep, n.wakeups) == (510, 470, 1)


def test_without_a_day_it_is_the_night_that_just_ended():
    night()
    logbook.apply([NightLog(wakeups=1, awake_min=10)], source="web", now=MORNING)
    assert v("sleep.wakeups") == 1


def test_retyping_a_whole_night_replaces_one_with_a_break():
    night(add_break=(time(3, 0), 40))
    logbook.apply([SleepLog(bedtime=local(2026, 3, 9, 23, 30), wake_time=local(2026, 3, 10, 7))], source="web")
    assert SleepSession.objects.count() == 1 and v("sleep.duration") == 450


@pytest.mark.parametrize("details, message", [
    ({"wakeups": 2, "awake_min": 500}, "more time awake"),
    ({"add_break": (time(12, 0), 20)}, "doesn't fit"),
    ({"rested": 6}, "between 1 and 5"),
    ({"reasons": ("snoring",)}, "Unknown reason"),
    ({"shift_bed": 500}, "no sleep before"),
    ({"bedtime": local(2026, 3, 9, 23), "wake_time": local(2026, 3, 10, 7),
      "breaks": ((local(2026, 3, 10, 6, 50), local(2026, 3, 10, 7, 10)),)}, "inside the night"),
])
def test_impossible_nights_are_refused(details, message):
    night()
    with pytest.raises(LogError, match=message):
        logbook.apply([NightLog(day=D, **details)], source="web")
    assert v("sleep.duration") == 480


def test_a_break_needs_a_night():
    with pytest.raises(LogError, match="times first"):
        logbook.apply([NightLog(day=D, add_break=(time(3), 20))], source="web")


def test_usual_night_is_the_median_of_recent_nights():
    for day, (bed, wake) in enumerate([((22, 50), (6, 40)), ((23, 30), (7, 10)), ((0, 10), (7, 30))], start=1):
        logbook.apply([SleepLog(bedtime=local(2026, 3, day, *bed) if bed[0] else local(2026, 3, day + 1, *bed),
                                wake_time=local(2026, 3, day + 1, *wake))], source="web", now=local(2026, 3, 5, 9))
    from unittest import mock

    with mock.patch("tracking.days.today", return_value=date(2026, 3, 5)):
        assert metrics.usual_night() == ("23:30", "7:10")


# --- Typing it ----------------------------------------------------------------


def typed(text, now=MORNING):
    parsed = parse(text, now=now)
    assert parsed.ok, parsed.errors
    logbook.apply(parsed.intents, source="web", raw_text=text, now=now)


@pytest.mark.parametrize("text, asleep, wakeups, awake", [
    ("slept 23:00-7:00, woke twice ~30m", 450, 2, 30),
    ("slept 23:00-7:00, up at 3 for 40m", 440, 1, 40),
    ("slept 23:00-7:00, woke at 3 for 40m", 440, 1, 40),
    ("slept 23-7 through", 480, 0, 0),
    ("slept 11-7", 480, None, None),
    ("slept 2330-0700", 450, None, None),
    ("went to bed at 11 woke up at 7", 480, None, None),
    ("11pm till 1am, 1:30am till 7am", 450, 1, 30),
    ("slept 23:00-7:00, woke up 3 times for about an hour", 420, 3, 60),
])
def test_typed_nights(text, asleep, wakeups, awake):
    typed(text)
    assert (v("sleep.duration"), v("sleep.wakeups"), v("sleep.awake")) == (asleep, wakeups, awake)


def test_details_typed_after_the_night():
    typed("slept 23-7")
    for text in ("woke twice", "took 20m to fall asleep", "woken by the baby", "rested 4", "bedtime -15m"):
        typed(text)
    n = metrics.night_summary(D)
    assert (n.wakeups, n.latency, n.reasons, n.rested, n.in_bed) == (2, 20, ["Kid"], 4, 495)


def test_only_the_hours_end_at_the_usual_wake_up():
    typed("slept 7h30")  # fewer than three nights logged: 07:00
    n = metrics.night_summary(D)
    assert n.asleep == 450 and n.wake_time == local(2026, 3, 10, 7)


def test_only_the_hours_before_the_usual_wake_up_end_now():
    typed("slept 6h", now=local(2026, 3, 10, 6, 30))
    assert metrics.night_summary(D).wake_time == local(2026, 3, 10, 6, 30)


def test_slept_7h30_is_not_a_bedtime():
    assert parse("slept 7h30", now=MORNING).intents[0].wake_time is not None


@pytest.mark.parametrize("text", ["rested 9", "woken by snoring", "woke twice for ages", "took forever to fall asleep"])
def test_unreadable_night_phrases_say_so(text):
    assert parse(text, now=MORNING).errors


def test_ask_my_data_lists_nights_not_stretches():
    from insights import ask

    night(add_break=(time(3, 0), 40))
    logbook.apply([NightLog(day=D, wakeups=2, awake_min=50, reasons=("kid",), rested=2)], source="web")
    result = ask.list_entries({"kind": "sleep", "start": "2026-03-04", "end": "2026-03-10"})
    assert result["rows"] == [{"wake_day": "2026-03-10", "bedtime": "23:00", "got_up": "07:00", "asleep": "7h 10m",
                               "in_bed": "8h", "wake_ups": 2, "awake_in_the_night": "50m", "woken_by": "Kid",
                               "took_to_fall_asleep": "0m", "rested_1_to_5": 2}]
    assert metrics.get("sleep.wakeups") in ask._all_metrics()
