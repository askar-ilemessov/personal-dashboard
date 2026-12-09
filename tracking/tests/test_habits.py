"""Adding, changing, pausing and deleting habits (tracking.habits)."""

from datetime import date

import pytest

from tracking import habits, logbook, metrics
from tracking.habits import HabitError
from tracking.logbook import LogError, TrackerLog, WorkoutLog
from tracking.models import Entry, Goal, Tracker

D = date(2026, 3, 10)


def test_a_suggestion_fills_in_the_rest():
    t = habits.create("boxing")
    assert (t.slug, t.name, t.icon, t.weekly_target, t.workout, t.daily, t.kind) == (
        "boxing", "Boxing", "🥊", 2, True, False, "habit")


def test_your_own_name_is_every_day_and_on_the_daily_list():
    t = habits.create("cold  water swim", icon="🧊")
    assert (t.slug, t.name, t.weekly_target, t.daily, t.workout) == ("coldwaterswim", "Cold water swim", None, True, False)
    assert logbook.resolve_tracker("cold water swim") == t  # the name is typeable as well as the slug


def test_choices_override_the_suggestion():
    t = habits.create("Tennis", per_week=3, workout=False, daily=True)
    assert (t.weekly_target, t.workout, t.daily) == (3, False, True)


@pytest.mark.parametrize("name, message", [("", "Give the habit a name"), ("Meditate", "already track"),
                                           ("x" * 50, "under 40")])
def test_names_that_dont_work(name, message):
    with pytest.raises(HabitError, match=message):
        habits.create(name)


def test_a_paused_habit_is_resumed_not_added_again():
    habits.flip(habits.get("meditate"), "is_active")
    with pytest.raises(HabitError, match="paused"):
        habits.create("meditate")
    assert "meditate" not in [s.slug for s in habits.suggestions()]


def test_suggestions_leave_out_what_you_have():
    habits.create("Climbing")
    assert "climbing" not in [s.slug for s in habits.suggestions()]


def test_how_often_and_switches():
    t = habits.create("Yoga")
    habits.set_often(t, 7, daily_follows=True)
    assert (t.weekly_target, t.daily) == (None, True)
    habits.set_often(t, 2)
    assert (t.weekly_target, t.daily) == (2, True)
    assert habits.flip(t, "workout") is False and habits.flip(t, "daily") is False
    with pytest.raises(HabitError):
        habits.set_often(t, 9)
    with pytest.raises(HabitError):
        habits.flip(t, "slug")


def test_pausing_keeps_history():
    t = habits.create("Boxing")
    logbook.apply([TrackerLog(tracker="boxing", value=1, day=D)], source="web")
    habits.flip(t, "is_active")
    assert Entry.objects.filter(tracker=t).count() == 1
    assert "tracker:boxing" not in metrics.daily_list()


def test_delete_removes_history_and_goals_and_old_undo_says_why():
    t = habits.create("Boxing")
    op = logbook.apply([TrackerLog(tracker="boxing", value=1, day=D)], source="web")
    logbook.apply([TrackerLog(tracker="boxing", value=1, day=date(2026, 3, 11))], source="web")
    Goal.objects.create(metric="tracker:boxing", comparator="gte", target=2, period="week")
    edit = logbook.edit(Entry.objects.get(day=D), "web", value=0)
    assert habits.logged_days(t) == 2
    assert habits.delete(t) == 2
    assert not Tracker.objects.filter(slug="boxing").exists() and not Goal.objects.filter(metric="tracker:boxing").exists()
    with pytest.raises(LogError, match="since deleted"):
        logbook.undo(edit)
    logbook.undo(op)  # undoing a creation just finds nothing to remove


def test_workout_habits_count_as_sessions():
    habits.create("Boxing")
    habits.create("Guitar")
    logbook.apply([TrackerLog(tracker="boxing", value=1, day=D), TrackerLog(tracker="guitar", value=1, day=D),
                   WorkoutLog(type="legs", duration_min=40, day=D)], source="web")
    logbook.apply([TrackerLog(tracker="boxing", value=0, day=date(2026, 3, 11))], source="web")
    assert metrics.value("exercise.sessions", D) == 2
    assert metrics.value("exercise.sessions", date(2026, 3, 11)) == 0


@pytest.mark.parametrize("text, expected", [
    ("new habit boxing", ("boxing", None)),
    ("New habit climbing 2 a week", ("climbing", 2)),
    ("add habit cold shower every day", ("cold shower", 7)),
    ("/newhabit tennis, 1x per week", ("tennis", 1)),
    ("habit boxing", None),
    ("boxing", None),
])
def test_typed_new_habit(text, expected):
    assert habits.parse_new(text) == expected
