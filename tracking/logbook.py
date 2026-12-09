"""The shared logging service.

Every writer (web, Telegram bot, Shortcuts endpoint, parser, seed, recurring
rules) builds a list of intents and calls `apply`. Nothing else creates,
edits or deletes logged rows, so day assignment, validation and undo behave
identically everywhere.

    op = apply([TrackerLog(tracker="coffee")], source="telegram", raw_text="/coffee")
    undo(op)
"""

import calendar
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import pairwise

from django.apps import apps
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify

from . import days
from .models import (
    AppSettings,
    DayNote,
    DayTag,
    Entry,
    ExchangeRate,
    Expense,
    ExpenseCategory,
    NoSpendDay,
    Operation,
    RecurringExpense,
    SleepNight,
    SleepSession,
    Tag,
    Tracker,
    Workout,
)


class LogError(ValueError):
    """Invalid intent. The message is safe to show to the user."""


# --- Intents ---------------------------------------------------------------


@dataclass(frozen=True, kw_only=True)
class Intent:
    at: datetime | None = None  # when it happened; defaults to now
    day: date | None = None  # explicit logical day (backfill); overrides the one derived from `at`


@dataclass(frozen=True, kw_only=True)
class TrackerLog(Intent):
    """Habit, counter, duration or scale. `value` defaults to 1 for habits
    and counters. mode: "add" appends an entry, "set" replaces the day's
    value, "auto" picks add for sum trackers and set for the rest."""

    tracker: str
    value: Decimal | int | float | str | None = None
    mode: str = "auto"
    note: str = ""


@dataclass(frozen=True, kw_only=True)
class ExpenseLog(Intent):
    amount: Decimal | int | float | str
    category: str
    currency: str | None = None
    note: str = ""


@dataclass(frozen=True, kw_only=True)
class SleepLog(Intent):
    """Bedtime only opens a session; wake time only closes the open one;
    both together record a whole night."""

    bedtime: datetime | None = None
    wake_time: datetime | None = None


class _Unset:
    def __repr__(self):
        return "UNSET"


UNSET = _Unset()  # NightLog: "leave this as it is"


@dataclass(frozen=True, kw_only=True)
class NightLog(Intent):
    """The details of one night, by wake day: `day`, or None for the latest
    night (one that ended in the last 18 hours, else today's). Fields left
    UNSET keep what is there.

    Times: bedtime + wake_time (and breaks, ((awake from, asleep again), ...))
    replace the night's stretches; add_break (clock time, minutes) splits the
    stretch it falls in; shift_bed / shift_wake move the first bedtime / the
    last wake-up by minutes.
    Details (SleepNight): wakeups and awake_min are totals for the night
    (None = not answered / not known), latency_min, reasons (keys of
    SleepNight.REASONS; add_reason adds one), rested 1-5."""

    bedtime: datetime | None = None
    wake_time: datetime | None = None
    breaks: tuple = ()
    add_break: tuple | None = None
    shift_bed: int = 0
    shift_wake: int = 0
    wakeups: object = UNSET
    awake_min: object = UNSET
    latency_min: object = UNSET
    reasons: object = UNSET
    add_reason: str = ""
    rested: object = UNSET


@dataclass(frozen=True, kw_only=True)
class WorkoutLog(Intent):
    type: str
    duration_min: int | None = None
    notes: str = ""


@dataclass(frozen=True, kw_only=True)
class DayNoteLog(Intent):
    note: str
    append: bool = True


@dataclass(frozen=True, kw_only=True)
class DayTagLog(Intent):
    tags: tuple[str, ...] | list[str]


@dataclass(frozen=True, kw_only=True)
class NoSpendLog(Intent):
    """Nothing was spent that day."""


# --- Lookup ----------------------------------------------------------------


def _resolve(model, text: str, label: str):
    key = (text or "").strip().lower()
    if not key:
        raise LogError(f"Missing {label}.")
    for obj in model.objects.filter(is_active=True):
        if key in (obj.slug, obj.name.lower(), *obj.aliases):
            return obj
    known = ", ".join(model.objects.filter(is_active=True).values_list("slug", flat=True))
    raise LogError(f"Unknown {label} “{text}”. Known: {known}.")


def resolve_tracker(text: str) -> Tracker:
    return _resolve(Tracker, text, "tracker")


def resolve_category(text: str) -> ExpenseCategory:
    return _resolve(ExpenseCategory, text, "category")


# --- Change recording ------------------------------------------------------


def _snapshot(obj) -> dict:
    """Field values as JSON-safe data. Datetimes are written out in full
    because the JSON encoder would truncate them to milliseconds."""
    out = {}
    for f in obj._meta.concrete_fields:
        value = f.value_from_object(obj)
        out[f.attname] = value.isoformat() if isinstance(value, datetime) else value
    return out


@dataclass
class _Ctx:
    settings: AppSettings
    operation: Operation
    now: datetime
    changes: list = field(default_factory=list)

    def _record(self, obj, action, before=None):
        self.changes.append(
            {"model": obj._meta.label_lower, "pk": obj.pk, "action": action, "before": before}
        )

    def create(self, model, **fields):
        obj = model.objects.create(operation=self.operation, source=self.operation.source, **fields)
        self._record(obj, "create")
        return obj

    def update(self, obj, **fields):
        before = _snapshot(obj)
        for name, value in fields.items():
            setattr(obj, name, value)
        obj.save()
        self._record(obj, "update", before)
        return obj

    def delete(self, obj):
        before, pk = _snapshot(obj), obj.pk
        obj.delete()
        obj.pk = pk
        self._record(obj, "delete", before)

    def when(self, intent: Intent) -> tuple[datetime, date]:
        """(timestamp, logical day) for an intent."""
        if intent.at is not None:
            at = days.to_aware(intent.at, self.settings)
            return at, intent.day or days.logical_day(at, self.settings)
        if intent.day is not None:
            return days.local_noon(intent.day, self.settings), intent.day
        return self.now, days.logical_day(self.now, self.settings)

    def timed(self, intent: Intent) -> dict:
        at, day = self.when(intent)
        return {"occurred_at": at, "day": day, "utc_offset_min": days.utc_offset_min(at, self.settings)}


# --- Validation ------------------------------------------------------------


def _decimal(value, label="value") -> Decimal:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise LogError(f"“{value}” is not a number.") from None
    if not d.is_finite():
        raise LogError(f"“{value}” is not a number.")
    if d.as_tuple().exponent < -2:
        d = d.quantize(Decimal("0.01"))
    if abs(d) >= Decimal(100000000):
        raise LogError(f"{label.capitalize()} is too large.")
    return d


def _tracker_value(tracker: Tracker, value) -> Decimal:
    if value is None:
        if tracker.kind in (Tracker.Kind.HABIT, Tracker.Kind.COUNTER):
            return Decimal(1)
        raise LogError(f"{tracker.name} needs a value.")
    if isinstance(value, bool):
        value = int(value)
    d = _decimal(value)
    if d < 0:
        raise LogError(f"{tracker.name} can't be negative.")
    if tracker.kind == Tracker.Kind.HABIT and d not in (0, 1):
        raise LogError(f"{tracker.name} is a habit: use 1 (done) or 0 (not done).")
    if tracker.min_value is not None and d < tracker.min_value:
        raise LogError(f"{tracker.name} must be at least {tracker.min_value.normalize():f}.")
    if tracker.max_value is not None and d > tracker.max_value:
        raise LogError(f"{tracker.name} must be at most {tracker.max_value.normalize():f}.")
    return d


def _base_amount(amount: Decimal, currency: str, settings: AppSettings) -> Decimal:
    if currency == settings.default_currency:
        return amount
    rate = ExchangeRate.objects.filter(currency=currency).first()
    if rate is None:
        raise LogError(f"No exchange rate for {currency}. Add one in Settings first.")
    return (amount * rate.rate).quantize(Decimal("0.01"))


# --- Intent handlers -------------------------------------------------------


def _apply_tracker(intent: TrackerLog, ctx: _Ctx):
    tracker = resolve_tracker(intent.tracker)
    value = _tracker_value(tracker, intent.value)
    if intent.mode not in ("auto", "add", "set"):
        raise LogError(f"Unknown mode “{intent.mode}”.")
    is_sum = tracker.aggregation == Tracker.Aggregation.SUM
    if intent.mode == "add" and not is_sum:
        raise LogError(f"{tracker.name} holds one value per day; it can't be added to.")
    replace = intent.mode == "set" or not is_sum

    timed = ctx.timed(intent)
    if replace:
        existing = list(Entry.objects.filter(tracker=tracker, day=timed["day"]).order_by("id"))
        if len(existing) == 1:
            # Keep the row (and its original timestamp unless one was given).
            fields = {"value": value}
            if intent.note:
                fields["note"] = intent.note
            if intent.at is not None:
                fields |= {"occurred_at": timed["occurred_at"], "utc_offset_min": timed["utc_offset_min"]}
            ctx.update(existing[0], **fields)
            return
        for row in existing:
            ctx.delete(row)
    ctx.create(Entry, tracker=tracker, value=value, note=intent.note, **timed)


def _apply_expense(intent: ExpenseLog, ctx: _Ctx):
    amount = _decimal(intent.amount, "amount")
    if amount <= 0:
        raise LogError("Amount must be more than zero.")
    currency = (intent.currency or ctx.settings.default_currency).upper()
    ctx.create(
        Expense,
        amount=amount,
        currency=currency,
        amount_base=_base_amount(amount, currency, ctx.settings),
        category=resolve_category(intent.category),
        note=intent.note,
        **ctx.timed(intent),
    )


OPEN_SESSION_WINDOW = timedelta(hours=20)
# Two stretches of sleep this close together are one night with a break
# (woke at 1:00, back asleep at 1:30), counted on the final wake day.
NIGHT_GAP = timedelta(hours=2)


def _join_night(session: SleepSession, ctx: "_Ctx"):
    """Keep the stretches of one night on one wake day: the day of the last
    stretch. Logged in order, earlier stretches move to this one's day;
    logged out of order, this one takes the later stretch's day."""
    if not (session.bedtime and session.wake_time):
        return
    later = (SleepSession.objects.exclude(pk=session.pk)
             .filter(bedtime__gte=session.wake_time, bedtime__lte=session.wake_time + NIGHT_GAP)
             .order_by("bedtime").first())
    if later and later.day != session.day:
        ctx.update(session, day=later.day)
    for earlier in (SleepSession.objects.exclude(pk=session.pk)
                    .filter(wake_time__lte=session.bedtime, wake_time__gte=session.bedtime - NIGHT_GAP)
                    .exclude(day=session.day)):
        ctx.update(earlier, day=session.day)


def _apply_sleep(intent: SleepLog, ctx: _Ctx):
    s = ctx.settings
    bed = days.to_aware(intent.bedtime, s) if intent.bedtime else None
    wake = days.to_aware(intent.wake_time, s) if intent.wake_time else None
    if not bed and not wake:
        raise LogError("Sleep needs a bedtime, a wake time, or both.")

    def wake_day(moment):
        return intent.day or moment.astimezone(s.tz).date()

    if bed and wake:
        if not timedelta(0) < wake - bed <= timedelta(hours=24):
            raise LogError("Wake time must be after bedtime, within 24 hours.")
        # A stretch that overlaps one already logged (or an open "went to
        # bed") replaces it, so sending the same night twice (an iOS Shortcut
        # that runs again, a correction) never counts it twice. Stretches
        # that don't overlap are a night with a break and are both kept.
        overlapping = (
            SleepSession.objects.filter(bedtime__lt=wake, wake_time__gt=bed).first()
            or SleepSession.objects.filter(wake_time__isnull=True, bedtime__lt=wake,
                                           bedtime__gte=bed - NIGHT_GAP).order_by("-bedtime").first()
        )
        if overlapping:
            night = ctx.update(overlapping, bedtime=bed, wake_time=wake, day=wake_day(wake))
            # Retyping a whole night over one with a break replaces all of it.
            for other in SleepSession.objects.exclude(pk=night.pk).filter(bedtime__lt=wake, wake_time__gt=bed):
                ctx.delete(other)
        else:
            night = ctx.create(SleepSession, bedtime=bed, wake_time=wake, day=wake_day(wake))
        _join_night(night, ctx)
    elif bed:
        provisional = intent.day or days.logical_day(bed, s) + timedelta(days=1)
        ctx.create(SleepSession, bedtime=bed, day=provisional)
    else:
        open_session = (
            SleepSession.objects.filter(
                wake_time__isnull=True, bedtime__lt=wake, bedtime__gte=wake - OPEN_SESSION_WINDOW
            )
            .order_by("-bedtime")
            .first()
        )
        if open_session:
            _join_night(ctx.update(open_session, wake_time=wake, day=wake_day(wake)), ctx)
        else:
            ctx.create(SleepSession, wake_time=wake, day=wake_day(wake))


LATEST_NIGHT = timedelta(hours=18)
MAX_NIGHT = timedelta(hours=16)


def _night_day(intent: NightLog, ctx: _Ctx) -> date:
    tz = ctx.settings.tz
    if intent.day:
        return intent.day
    if intent.wake_time:
        return days.to_aware(intent.wake_time, ctx.settings).astimezone(tz).date()
    latest = (SleepSession.objects.filter(wake_time__isnull=False, wake_time__gte=ctx.now - LATEST_NIGHT)
              .order_by("-wake_time").first())
    return latest.day if latest else ctx.now.astimezone(tz).date()


def _stretches(day: date) -> list:
    return list(SleepSession.objects.filter(day=day, bedtime__isnull=False, wake_time__isnull=False)
                .order_by("bedtime"))


def _minutes(value, label: str, low: int, high: int, allow_none: bool = True):
    if value is None and allow_none:
        return None
    try:
        n = int(_decimal(value, label))
    except LogError:
        raise LogError(f"{label.capitalize()} needs a number.") from None
    if not low <= n <= high:
        raise LogError(f"{label.capitalize()} must be between {low} and {high}.")
    return n


def _replace_night(intent: NightLog, day: date, ctx: _Ctx) -> None:
    s = ctx.settings
    if not (intent.bedtime and intent.wake_time):
        raise LogError("A night needs both a bedtime and a time you got up.")
    bed, wake = days.to_aware(intent.bedtime, s), days.to_aware(intent.wake_time, s)
    if not timedelta(0) < wake - bed <= MAX_NIGHT:
        raise LogError("Getting up has to be after going to bed, within 16 hours.")
    edges, last = [bed], bed
    for start, end in sorted((days.to_aware(a, s), days.to_aware(b, s)) for a, b in intent.breaks):
        if not last < start < end < wake:
            raise LogError("Each time awake has to be inside the night, with sleep around it, and not overlap another.")
        edges += [start, end]
        last = end
    edges.append(wake)
    old = SleepSession.objects.filter(day=day) | SleepSession.objects.filter(bedtime__lt=wake, wake_time__gt=bed) \
        | SleepSession.objects.filter(wake_time__isnull=True, bedtime__gte=bed - NIGHT_GAP, bedtime__lt=wake)
    for row in old.distinct():
        ctx.delete(row)
    for start, end in zip(edges[::2], edges[1::2]):
        ctx.create(SleepSession, bedtime=start, wake_time=end, day=day)


def _add_break(intent: NightLog, day: date, ctx: _Ctx) -> None:
    tz = ctx.settings.tz
    clock, minutes = intent.add_break
    minutes = _minutes(minutes, "time awake", 1, 600, allow_none=False)
    stretches = _stretches(day)
    if not stretches:
        raise LogError("Log the night's times first, then when you were awake.")
    for st in stretches:
        for d in {st.bedtime.astimezone(tz).date(), st.wake_time.astimezone(tz).date()}:
            at = datetime.combine(d, clock, tzinfo=tz)
            if st.bedtime < at and at + timedelta(minutes=minutes) < st.wake_time:
                end = st.wake_time
                ctx.update(st, wake_time=at)
                ctx.create(SleepSession, bedtime=at + timedelta(minutes=minutes), wake_time=end, day=st.day)
                return
    raise LogError(f"Awake at {clock:%H:%M} for {minutes} min doesn't fit inside that night's sleep.")


def _shift(day: date, ctx: _Ctx, bed_min: int, wake_min: int) -> None:
    stretches = _stretches(day)
    if not stretches:
        raise LogError("Log the night's times first.")
    if bed_min:
        first = stretches[0]
        new = first.bedtime + timedelta(minutes=bed_min)
        if new >= first.wake_time - timedelta(minutes=10):
            raise LogError("That would leave no sleep before you first woke up.")
        ctx.update(first, bedtime=new)
    if wake_min:
        last = stretches[-1]
        new = last.wake_time + timedelta(minutes=wake_min)
        if new <= last.bedtime + timedelta(minutes=10):
            raise LogError("That would leave no sleep after you last went back to bed.")
        if new - stretches[0].bedtime > MAX_NIGHT:
            raise LogError("A night can't be longer than 16 hours.")
        ctx.update(last, wake_time=new)


def _apply_night(intent: NightLog, ctx: _Ctx):
    day = _night_day(intent, ctx)
    if intent.bedtime or intent.wake_time or intent.breaks:
        _replace_night(intent, day, ctx)
    if intent.add_break:
        _add_break(intent, day, ctx)
    if intent.shift_bed or intent.shift_wake:
        _shift(day, ctx, int(intent.shift_bed), int(intent.shift_wake))

    details = {}
    if intent.wakeups is not UNSET:
        details["wakeups"] = _minutes(intent.wakeups, "wake-ups", 0, 30)
    if intent.awake_min is not UNSET:
        details["awake_min"] = _minutes(intent.awake_min, "time awake", 0, 720)
    if intent.latency_min is not UNSET:
        details["latency_min"] = _minutes(intent.latency_min or 0, "time to fall asleep", 0, 360)
    if intent.rested is not UNSET:
        details["rested"] = _minutes(intent.rested, "rested", 1, 5)
    row = SleepNight.objects.filter(day=day).first()
    reasons = None
    if intent.reasons is not UNSET:
        reasons = list(intent.reasons or ())
    if intent.add_reason:
        reasons = [*(reasons if reasons is not None else (row.reason_list if row else [])), intent.add_reason]
    if reasons is not None:
        unknown = [r for r in reasons if r not in SleepNight.REASONS]
        if unknown:
            raise LogError(f"Unknown reason “{unknown[0]}”. Use: {', '.join(SleepNight.REASONS)}.")
        details["reasons"] = ",".join(dict.fromkeys(reasons))
    if details.get("wakeups") == 0:  # slept through: nothing awake to report
        details.setdefault("awake_min", 0)
    if details:
        if row:
            ctx.update(row, **details)
        else:
            row = ctx.create(SleepNight, day=day, **details)

    stretches = _stretches(day)
    if stretches and row:
        asleep = sum((x.wake_time - x.bedtime).total_seconds() // 60 for x in stretches)
        gaps = sum((b.bedtime - a.wake_time).total_seconds() // 60 for a, b in pairwise(stretches))
        if asleep - row.latency_min - max(0, (row.awake_min or 0) - gaps) <= 0:
            raise LogError("That's more time awake than the night was long.")


def _apply_workout(intent: WorkoutLog, ctx: _Ctx):
    kind = (intent.type or "").strip().lower()
    if kind not in Workout.Type.values:
        raise LogError(f"Unknown workout type “{intent.type}”. Use: {', '.join(Workout.Type.values)}.")
    duration = intent.duration_min
    if duration is not None:
        duration = int(_decimal(duration, "duration"))
        if not 0 < duration <= 24 * 60:
            raise LogError("Workout duration must be between 1 minute and 24 hours.")
    ctx.create(Workout, type=kind, duration_min=duration, notes=intent.notes, **ctx.timed(intent))


def _apply_note(intent: DayNoteLog, ctx: _Ctx):
    text = intent.note.strip()
    if not text:
        raise LogError("The note is empty.")
    _, day = ctx.when(intent)
    existing = DayNote.objects.filter(day=day).first()
    if existing:
        ctx.update(existing, note=f"{existing.note}\n{text}" if intent.append else text)
    else:
        ctx.create(DayNote, day=day, note=text)


def _apply_tags(intent: DayTagLog, ctx: _Ctx):
    _, day = ctx.when(intent)
    slugs = [slugify(t) for t in intent.tags]
    if not slugs or not all(slugs):
        raise LogError("Tags can't be empty.")
    for slug in dict.fromkeys(slugs):
        tag, _ = Tag.objects.get_or_create(slug=slug)
        if not DayTag.objects.filter(day=day, tag=tag).exists():
            ctx.create(DayTag, day=day, tag=tag)


def _apply_no_spend(intent: NoSpendLog, ctx: _Ctx):
    _, day = ctx.when(intent)
    if Expense.objects.filter(day=day).exists():
        raise LogError("That day already has spending logged.")
    if not NoSpendDay.objects.filter(day=day).exists():
        ctx.create(NoSpendDay, day=day)


_HANDLERS = {
    TrackerLog: _apply_tracker,
    ExpenseLog: _apply_expense,
    SleepLog: _apply_sleep,
    NightLog: _apply_night,
    WorkoutLog: _apply_workout,
    DayNoteLog: _apply_note,
    DayTagLog: _apply_tags,
    NoSpendLog: _apply_no_spend,
}


# --- Public API ------------------------------------------------------------


def _begin(source: str, raw_text: str, now: datetime | None) -> _Ctx:
    now = now or timezone.now()
    op = Operation.objects.create(source=source, raw_text=raw_text, created_at=now)
    return _Ctx(settings=AppSettings.load(), operation=op, now=now)


def _finish(ctx: _Ctx) -> Operation:
    ctx.operation.changes = ctx.changes
    ctx.operation.save(update_fields=["changes"])
    ctx.operation.refresh_from_db()  # normalise snapshots to their JSON form
    return ctx.operation


@transaction.atomic
def apply(intents, source: str, raw_text: str = "", now: datetime | None = None) -> Operation:
    """Apply intents atomically: all are saved, or LogError is raised and
    none are. Returns the Operation, which `undo` can reverse."""
    intents = list(intents)
    if not intents:
        raise LogError("Nothing to log.")
    ctx = _begin(source, raw_text, now)
    for intent in intents:
        handler = _HANDLERS.get(type(intent))
        if handler is None:
            raise LogError(f"Unsupported intent {type(intent).__name__}.")
        handler(intent, ctx)
    return _finish(ctx)


class _DryRun(Exception):
    pass


def check(intents) -> None:
    """Validate intents exactly as `apply` would, without saving anything.
    Raises LogError if they would be rejected."""
    try:
        with transaction.atomic():
            apply(intents, source="web")
            raise _DryRun
    except _DryRun:
        pass


_EDITABLE = {
    Entry: {"value", "note", "day", "occurred_at"},
    Expense: {"amount", "currency", "category", "note", "day", "occurred_at"},
    SleepSession: {"bedtime", "wake_time", "day"},
    Workout: {"type", "duration_min", "notes", "day", "occurred_at"},
    DayNote: {"note"},
}


@transaction.atomic
def edit(row, source: str, **fields) -> Operation:
    """Inline edit of an existing row, with the same validation as logging."""
    allowed = _EDITABLE.get(type(row))
    if allowed is None or not fields or set(fields) - allowed:
        raise LogError("Those fields can't be edited.")
    ctx = _begin(source, "", None)
    s = ctx.settings
    for name in ("occurred_at", "bedtime", "wake_time"):
        if fields.get(name):
            fields[name] = days.to_aware(fields[name], s)

    if isinstance(row, Entry) and "value" in fields:
        fields["value"] = _tracker_value(row.tracker, fields["value"])
    if isinstance(row, Expense):
        if isinstance(fields.get("category"), str):
            fields["category"] = resolve_category(fields["category"])
        amount = _decimal(fields.get("amount", row.amount), "amount")
        if amount <= 0:
            raise LogError("Amount must be more than zero.")
        currency = fields.get("currency", row.currency).upper()
        if "amount" in fields or "currency" in fields:
            fields |= {
                "amount": amount,
                "currency": currency,
                "amount_base": _base_amount(amount, currency, s),
            }
    if isinstance(row, SleepSession):
        bed = fields.get("bedtime", row.bedtime)
        wake = fields.get("wake_time", row.wake_time)
        if bed and wake and not timedelta(0) < wake - bed <= timedelta(hours=24):
            raise LogError("Wake time must be after bedtime, within 24 hours.")
        if not bed and not wake:
            raise LogError("Sleep needs a bedtime, a wake time, or both.")
        if fields.get("wake_time") and "day" not in fields:
            fields["day"] = wake.astimezone(s.tz).date()  # sleep belongs to the wake day
    if isinstance(row, Workout):
        if "type" in fields and fields["type"] not in Workout.Type.values:
            raise LogError(f"Unknown workout type “{fields['type']}”.")
        d = fields.get("duration_min")
        if d is not None and not 0 < int(d) <= 24 * 60:
            raise LogError("Workout duration must be between 1 minute and 24 hours.")
    if isinstance(row, DayNote) and not fields["note"].strip():
        raise LogError("The note is empty. Delete it instead.")
    if "occurred_at" in fields and "day" not in fields:
        fields["day"] = days.logical_day(fields["occurred_at"], s)
        fields["utc_offset_min"] = days.utc_offset_min(fields["occurred_at"], s)

    ctx.update(row, **fields)
    return _finish(ctx)


@transaction.atomic
def remove(row, source: str) -> Operation:
    """Delete a logged row. Undoable."""
    if type(row) not in (*_EDITABLE, DayTag):
        raise LogError("That can't be deleted here.")
    ctx = _begin(source, "", None)
    ctx.delete(row)
    return _finish(ctx)


def _check_parents(model, values):
    """A row can't come back if what it belonged to was deleted since (a
    habit deleted with its history)."""
    for f in model._meta.concrete_fields:
        pk = values.get(f.attname) if f.is_relation and f.related_model is not Operation else None
        if pk is not None and not f.related_model._base_manager.filter(pk=pk).exists():
            raise LogError("That was logged for something you've since deleted, so it can't be put back.")


def delete_tracker(tracker: Tracker) -> int:
    """Delete a tracker and everything logged for it. Not undoable: callers
    ask first. Returns how many days had something logged."""
    with transaction.atomic():
        entries = Entry.objects.filter(tracker=tracker)
        logged_days = entries.values("day").distinct().count()
        entries.delete()
        tracker.delete()
    return logged_days


@transaction.atomic
def undo(operation: Operation) -> Operation:
    """Reverse an operation: created rows are deleted, edited and deleted
    rows are restored to their previous state."""
    operation = Operation.objects.select_for_update().get(pk=operation.pk)
    if operation.undone_at:
        raise LogError("Already undone.")
    for change in reversed(operation.changes):
        model = apps.get_model(change["model"])
        if change["action"] == "create":
            model.objects.filter(pk=change["pk"]).delete()
        else:
            values = {
                f.attname: f.to_python(change["before"][f.attname])
                for f in model._meta.concrete_fields
                if f.attname in change["before"]
            }
            _check_parents(model, values)
            model(**values).save()
    operation.undone_at = timezone.now()
    operation.save(update_fields=["undone_at"])
    return operation


# --- Recurring expenses ----------------------------------------------------


def _next_occurrence(rule: RecurringExpense, after: date) -> date:
    """First scheduled date strictly after `after`, anchored on start_date
    so that a rule starting on the 31st does not drift to the 28th."""
    start = rule.start_date
    if rule.frequency == RecurringExpense.Frequency.WEEKLY:
        weeks = max(0, (after - start).days // 7 + 1)
        return start + timedelta(weeks=weeks)
    step = 12 if rule.frequency == RecurringExpense.Frequency.YEARLY else 1
    k = 0
    while True:
        months = start.month - 1 + k * step
        year, month = start.year + months // 12, months % 12 + 1
        candidate = date(year, month, min(start.day, calendar.monthrange(year, month)[1]))
        if candidate > after:
            return candidate
        k += 1


@transaction.atomic
def materialize_recurring(today: date | None = None) -> Operation | None:
    """Create the expenses that recurring rules owe up to `today`. Safe to
    run any number of times."""
    settings = AppSettings.load()
    today = today or days.today(settings)
    due = RecurringExpense.objects.select_for_update().filter(is_active=True, next_due__lte=today)
    if not due.exists():
        return None
    ctx = _begin("recurring", "", None)
    for rule in due:
        next_due = rule.next_due
        while next_due <= today:
            day = next_due
            if not Expense.objects.filter(recurring=rule, day=day).exists():
                at = days.local_noon(day, settings)
                currency = rule.currency.upper()
                ctx.create(
                    Expense,
                    amount=rule.amount,
                    currency=currency,
                    amount_base=_base_amount(rule.amount, currency, settings),
                    category=rule.category,
                    note=rule.name,
                    recurring=rule,
                    day=day,
                    occurred_at=at,
                    utc_offset_min=days.utc_offset_min(at, settings),
                )
            next_due = _next_occurrence(rule, day)
        ctx.update(rule, next_due=next_due)  # recorded, so undo rewinds the schedule too
    return _finish(ctx)
