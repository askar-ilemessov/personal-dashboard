"""Habits you choose to track: add one (from a suggestion or by name), say
how often, put it on the daily list or not, count it as a workout, pause it
or delete it. Web (/habits/manage/) and the bot's "My habits" both call this.

Habits are `Tracker` rows of kind habit, so this is configuration, not a
logged row: changes are not undoable. Deleting removes the history too
(`logbook.delete_tracker`), so front ends ask first; pausing keeps it."""

import re
from dataclasses import dataclass

from django.utils.text import slugify

from . import logbook
from .models import Goal, Tracker


class HabitError(ValueError):
    """Shown to the user verbatim."""


@dataclass(frozen=True)
class Suggestion:
    slug: str
    name: str
    icon: str
    per_week: int  # 7 = every day
    workout: bool


SUGGESTIONS = (
    Suggestion("boxing", "Boxing", "🥊", 2, True),
    Suggestion("tennis", "Tennis", "🎾", 1, True),
    Suggestion("climbing", "Climbing", "🧗", 2, True),
    Suggestion("swimming", "Swimming", "🏊", 2, True),
    Suggestion("running", "Running", "🏃", 3, True),
    Suggestion("yoga", "Yoga", "🧘", 3, True),
    Suggestion("cycling", "Cycling", "🚴", 2, True),
    Suggestion("football", "Football", "⚽", 1, True),
    Suggestion("guitar", "Guitar", "🎸", 7, False),
    Suggestion("language", "Language practice", "🗣", 7, False),
    Suggestion("coldshower", "Cold shower", "🧊", 7, False),
    Suggestion("journal", "Journal", "✍️", 7, False),
)
ICONS = ("✅", "🥊", "🎾", "🧗", "🏊", "🏃", "🧘", "🚴", "⚽", "🏀", "🎸", "📚", "🗣", "🧊", "✍️", "💊", "🧹", "🌱")
MAX_NAME = 40


def suggestion(slug: str) -> Suggestion | None:
    return next((s for s in SUGGESTIONS if s.slug == slug), None)


def suggestions() -> list[Suggestion]:
    """The ones this account doesn't have yet (paused counts as having it)."""
    taken = set(Tracker.objects.values_list("slug", flat=True))
    return [s for s in SUGGESTIONS if s.slug not in taken]


def listed() -> list[Tracker]:
    """Every habit, active first, then paused."""
    return sorted(Tracker.objects.filter(kind=Tracker.Kind.HABIT), key=lambda t: (not t.is_active, t.sort_order, t.name))


def get(slug: str) -> Tracker:
    tracker = Tracker.objects.filter(slug=slug, kind=Tracker.Kind.HABIT).first()
    if tracker is None:
        raise HabitError("That habit doesn't exist any more.")
    return tracker


def often(per_week: int | None) -> str:
    return "Every day" if not per_week or per_week >= 7 else f"{per_week}× a week"


def slug_for(name: str) -> str:
    """Telegram commands allow only letters, digits and underscores: "Cold shower" -> coldshower."""
    return slugify(name).replace("-", "")[:40]


def create(name: str, *, icon: str = "", per_week: int | None = None, workout: bool | None = None,
           daily: bool | None = None) -> Tracker:
    """A new habit. A suggestion's name fills in its icon, how often and
    whether it is a workout. Sports a few times a week stay off the daily
    list (they'd show as missing every other day); every-day ones go on it."""
    name = " ".join((name or "").split())
    name = name[:1].upper() + name[1:]
    slug = slug_for(name)
    if not slug:
        raise HabitError("Give the habit a name.")
    if len(name) > MAX_NAME:
        raise HabitError(f"Keep the name under {MAX_NAME} characters.")
    known = suggestion(slug)
    existing = Tracker.objects.filter(slug=slug).first() or next(
        (t for t in Tracker.objects.all() if name.lower() in (t.name.lower(), *t.aliases)), None)
    if existing:
        if not existing.is_active:
            raise HabitError(f"“{existing.name}” is paused. Resume it to bring it back with its history.")
        raise HabitError(f"You already track “{existing.name}”.")
    if per_week is None:
        per_week = known.per_week if known else 7
    if not 1 <= per_week <= 7:
        raise HabitError("Pick how many days a week, from 1 to 7.")
    tracker = Tracker.objects.create(
        slug=slug, name=name, kind=Tracker.Kind.HABIT, icon=(icon or (known.icon if known else ""))[:8],
        weekly_target=None if per_week == 7 else per_week,
        workout=bool(known and known.workout) if workout is None else workout,
        daily=per_week == 7 if daily is None else daily,
        aliases=[name.lower()] if name.lower() != slug else [],
        sort_order=Tracker.objects.count(),
    )
    return tracker


def set_often(tracker: Tracker, per_week: int, *, daily_follows: bool = False) -> None:
    """How many days a week. `daily_follows` (right after adding) also puts an
    every-day habit on the daily list and takes the others off."""
    if not 1 <= per_week <= 7:
        raise HabitError("Pick how many days a week, from 1 to 7.")
    tracker.weekly_target = None if per_week == 7 else per_week
    fields = ["weekly_target"]
    if daily_follows:
        tracker.daily = per_week == 7
        fields.append("daily")
    tracker.save(update_fields=fields)


def flip(tracker: Tracker, field: str) -> bool:
    """Switch daily list, workout, or paused (is_active). Returns the new value."""
    if field not in ("daily", "workout", "is_active"):
        raise HabitError("That can't be changed here.")
    setattr(tracker, field, not getattr(tracker, field))
    tracker.save(update_fields=[field])
    return getattr(tracker, field)


def delete(tracker: Tracker) -> int:
    """Delete the habit, its history and goals on it. Returns the days removed."""
    Goal.objects.filter(metric=f"tracker:{tracker.slug}").delete()
    return logbook.delete_tracker(tracker)


def logged_days(tracker: Tracker) -> int:
    return tracker.entries.values("day").distinct().count()


NEW = re.compile(
    r"^/?(?:new|add)[\s_]*habit:?\s+(?P<name>.+?)"
    r"(?:[\s,]+(?:(?P<n>[1-7])\s*(?:x|×|times?)?\s*(?:a|per|/|each)\s*week|(?P<every>every\s*day|daily)))?\s*$",
    re.IGNORECASE,
)


def parse_new(text: str) -> tuple[str, int | None] | None:
    """"new habit climbing 2 a week" -> ("climbing", 2); None if it isn't one."""
    m = NEW.match((text or "").strip())
    if not m:
        return None
    return m["name"], 7 if m["every"] else int(m["n"]) if m["n"] else None


def added_message(tracker: Tracker) -> str:
    where = "on your daily list" if tracker.daily else "not on your daily list"
    return f"{tracker.icon or '✅'} {tracker.name} added · {often(tracker.weekly_target).lower()} · {where}"
