"""Manage habits (`/habits/manage/`): add one from a suggestion or by name,
change how often, the daily list and workout switches, pause or delete.
All of it goes through `tracking.habits`, which the bot uses too."""

from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_POST

from tracking import habits
from tracking.habits import HabitError
from tracking.models import Tracker

from .views import _error, _events

OFTEN = [(7, "Every day"), (1, "1× a week"), (2, "2× a week"), (3, "3× a week"), (4, "4× a week"),
         (5, "5× a week"), (6, "6× a week")]


def manage(request):
    rows = [{"t": t, "often": habits.often(t.weekly_target), "per_week": t.weekly_target or 7,
             "days": habits.logged_days(t)} for t in habits.listed()]
    suggestions = [{"slug": s.slug, "name": s.name, "icon": s.icon, "often": s.per_week, "workout": s.workout}
                   for s in habits.suggestions()]
    return render(request, "web/habits_manage.html", {
        "nav": "habits", "active": [r for r in rows if r["t"].is_active], "paused": [r for r in rows if not r["t"].is_active],
        "suggestions": suggestions, "icons": habits.ICONS, "often": OFTEN,
    })


def _saved(message: str):
    return _events(refresh={}, toast={"message": message})


def _int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


@require_POST
def add(request):
    p = request.POST
    try:
        tracker = habits.create(p.get("name", ""), icon=p.get("icon", ""), per_week=_int(p.get("often")) or None,
                                workout=p.get("workout") == "1", daily=p.get("daily") == "1")
    except HabitError as e:
        return _error(e)
    return _saved(f"{habits.added_message(tracker)}. Log it with “{tracker.slug}” or /{tracker.slug} in Telegram.")


@require_POST
def change(request, pk, action):
    tracker = get_object_or_404(Tracker, pk=pk, kind=Tracker.Kind.HABIT)
    try:
        if action == "often":
            habits.set_often(tracker, _int(request.POST.get("often")))
            return _saved(f"{tracker.name}: {habits.often(tracker.weekly_target).lower()}.")
        if action == "daily":
            on = habits.flip(tracker, "daily")
            return _saved(f"{tracker.name} is {'on' if on else 'off'} your daily list.")
        if action == "workout":
            on = habits.flip(tracker, "workout")
            return _saved(f"{tracker.name} {'counts' if on else 'no longer counts'} as a workout.")
        if action == "pause":
            on = habits.flip(tracker, "is_active")
            return _saved(f"{tracker.name} is back, with its history." if on
                          else f"{tracker.name} paused. Its history is kept.")
        if action == "delete":
            if request.POST.get("confirm") != "yes":
                return _error("Confirm the delete first.")
            removed = habits.delete(tracker)
            return _saved(f"{tracker.name} deleted, with {removed} logged day{'s' if removed != 1 else ''}.")
    except HabitError as e:
        return _error(e)
    return _error("That can't be changed here.")
