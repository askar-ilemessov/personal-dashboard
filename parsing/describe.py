"""Plain-language description of intents, for previews, toasts and bot replies."""

from tracking import days, fmt, logbook
from tracking.logbook import (
    DayNoteLog,
    DayTagLog,
    ExpenseLog,
    NightLog,
    NoSpendLog,
    SleepLog,
    TrackerLog,
    WorkoutLog,
)
from tracking.models import AppSettings, SleepNight, Tracker


def describe(intent, settings: AppSettings | None = None) -> str:
    settings = settings or AppSettings.load()
    text = _describe(intent, settings)
    if intent.day and not isinstance(intent, SleepLog):
        text += f" ({intent.day:%b} {intent.day.day})"
    return text


def _describe(intent, s: AppSettings) -> str:
    if isinstance(intent, TrackerLog):
        tracker = logbook.resolve_tracker(intent.tracker)
        note = f" · {intent.note}" if intent.note else ""
        v = intent.value
        if tracker.kind == Tracker.Kind.HABIT:
            return f"{tracker.name}: {'done' if v is None or float(v) >= 1 else 'not done'}{note}"
        if tracker.kind == Tracker.Kind.DURATION:
            return f"{tracker.name}: {fmt.minutes(v)}{note}"
        if tracker.kind == Tracker.Kind.SCALE:
            return f"{tracker.name}: {fmt.number(v)}{note}"
        if intent.mode == "set":
            return f"{tracker.name} = {fmt.number(v)}{note}"
        return f"{tracker.name} +{fmt.number(1 if v is None else v)}{note}"
    if isinstance(intent, ExpenseLog):
        category = logbook.resolve_category(intent.category)
        amount = fmt.money(intent.amount, (intent.currency or s.default_currency).upper(), s.default_currency)
        return " · ".join(x for x in (amount, category.name, intent.note) if x)
    if isinstance(intent, SleepLog):
        bed = days.to_aware(intent.bedtime, s) if intent.bedtime else None
        wake = days.to_aware(intent.wake_time, s) if intent.wake_time else None
        if bed and wake:
            length = fmt.minutes((wake - bed).total_seconds() // 60)
            return f"Slept {fmt.clock(bed, s.tz)} → {fmt.clock(wake, s.tz)} ({length})"
        if bed:
            return f"Bedtime {bed.astimezone(s.tz):%a %H:%M}"
        if wake:
            return f"Woke up {wake.astimezone(s.tz):%a %H:%M}"
        return "Sleep"
    if isinstance(intent, NightLog):
        return _night(intent, s)
    if isinstance(intent, WorkoutLog):
        parts = [intent.type.capitalize()]
        if intent.duration_min:
            parts.append(fmt.minutes(intent.duration_min))
        if intent.notes:
            parts.append(intent.notes)
        return "Workout: " + " · ".join(parts)
    if isinstance(intent, DayNoteLog):
        return f"Note: {intent.note}"
    if isinstance(intent, NoSpendLog):
        return "Nothing spent"
    if isinstance(intent, DayTagLog):
        return "Tags: " + " ".join(f"#{t}" for t in intent.tags)
    return str(intent)


def _times(n: int) -> str:
    return "once" if n == 1 else "twice" if n == 2 else f"{n} times"


def _night(intent: NightLog, s: AppSettings) -> str:
    """"Woke twice · 30m awake", "Awake 03:00 for 40m", "Rested 4/5"."""
    unset = logbook.UNSET
    parts = []
    if intent.bedtime and intent.wake_time:
        bed, wake = days.to_aware(intent.bedtime, s), days.to_aware(intent.wake_time, s)
        text = f"Night {fmt.clock(bed, s.tz)} → {fmt.clock(wake, s.tz)}"
        if intent.breaks:
            text += f", awake {_times(len(intent.breaks))}"
        parts.append(text)
    if intent.add_break:
        clock, minutes = intent.add_break
        parts.append(f"Awake {clock:%H:%M} for {fmt.minutes(minutes)}")
    for label, shift in (("Bedtime", intent.shift_bed), ("Up", intent.shift_wake)):
        if shift:
            parts.append(f"{label} {fmt.minutes(abs(shift))} {'later' if shift > 0 else 'earlier'}")
    if intent.wakeups is not unset:
        if intent.wakeups is None:
            parts.append("Wake-ups: not saying")
        elif intent.wakeups == 0:
            parts.append("Slept through")
        else:
            awake = intent.awake_min if intent.awake_min is not unset else None
            parts.append(f"Woke {_times(intent.wakeups)}" + (f" · {fmt.minutes(awake)} awake" if awake else ""))
    elif intent.awake_min not in (unset, None):
        parts.append(f"{fmt.minutes(intent.awake_min)} awake in the night")
    if intent.latency_min is not unset:
        parts.append(f"Took {fmt.minutes(intent.latency_min)} to fall asleep" if intent.latency_min
                     else "Fell asleep quickly")
    reasons = list(intent.reasons) if intent.reasons is not unset and intent.reasons else []
    if intent.add_reason:
        reasons.append(intent.add_reason)
    if reasons:
        parts.append("Woken by: " + ", ".join(SleepNight.REASONS.get(r, r).lower() for r in reasons))
    if intent.rested not in (unset, None):
        parts.append(f"Rested {intent.rested}/5")
    return " · ".join(parts) or "Night"
