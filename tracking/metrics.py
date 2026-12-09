"""Read side: daily series by metric key.

Metric keys (also used by Goal.metric):
    tracker:<slug>      the tracker's daily value
    sleep.duration      minutes asleep, by wake day (stretches minus time awake)
    sleep.wakeups       times awake in the night (None when not answered)
    sleep.awake         minutes awake in the night (None when not answered)
    sleep.inbed         minutes from first bedtime to last wake-up
    sleep.rested        how rested, 1-5
    expenses.total      spend in the default currency
    exercise.minutes    total workout minutes
    exercise.sessions   number of workouts, plus workout habits done that day

A value of None means "not logged". Trackers and sleep return None for days
without rows. Expenses and exercise are event logs where no row genuinely
means none, so they return 0.
"""

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from itertools import pairwise

from django.db.models import Count, Min, Sum

from . import days
from .models import (
    AppSettings,
    Budget,
    Entry,
    Expense,
    ExpenseCategory,
    NoSpendDay,
    SleepNight,
    SleepSession,
    Tracker,
    Workout,
)

Series = dict[date, Decimal | None]


def _empty(start: date, end: date, fill=None) -> Series:
    return {d: fill for d in days.daterange(start, end)}


def tracker_series(tracker: Tracker, start: date, end: date) -> Series:
    out = _empty(start, end)
    rows = Entry.objects.filter(tracker=tracker, day__range=(start, end)).order_by("occurred_at", "id")
    is_sum = tracker.aggregation == Tracker.Aggregation.SUM
    for day, value in rows.values_list("day", "value"):
        out[day] = (out[day] or Decimal(0)) + value if is_sum else value
    return out


@dataclass
class Night:
    """One night, by wake day: its stretches of sleep and what was reported
    about it (SleepNight). Minutes are ints; None means not logged or not
    answered, never 0."""

    day: date
    stretches: list = field(default_factory=list)
    details: SleepNight | None = None

    @property
    def breaks(self) -> list:
        """(woke, asleep again) between stretches: wake-ups with known times."""
        return [(a.wake_time, b.bedtime) for a, b in pairwise(self.stretches)]

    @property
    def break_min(self) -> int:
        return sum(int((b - a).total_seconds() // 60) for a, b in self.breaks)

    @property
    def bedtime(self):
        return self.stretches[0].bedtime if self.stretches else None

    @property
    def wake_time(self):
        return self.stretches[-1].wake_time if self.stretches else None

    @property
    def in_bed(self) -> int | None:
        return int((self.wake_time - self.bedtime).total_seconds() // 60) if self.stretches else None

    @property
    def latency(self) -> int:
        return self.details.latency_min if self.details else 0

    @property
    def wakeups(self) -> int | None:
        reported = self.details.wakeups if self.details else None
        if reported is None:
            return len(self.breaks) or None
        return max(reported, len(self.breaks))

    @property
    def awake(self) -> int | None:
        """Minutes awake in the night (not counting falling asleep)."""
        if self.wakeups is None:
            return None
        return max(self.details.awake_min or 0 if self.details else 0, self.break_min)

    @property
    def about(self) -> bool:
        """Some wake-ups have no length, so asleep time is a little high."""
        reported = self.details.wakeups if self.details else None
        return bool(reported and reported > len(self.breaks) and self.details.awake_min is None)

    @property
    def asleep(self) -> int | None:
        if not self.stretches:
            return None
        slept = sum(int((x.wake_time - x.bedtime).total_seconds() // 60) for x in self.stretches)
        extra = max(0, (self.details.awake_min or 0) - self.break_min) if self.details else 0
        return max(0, slept - self.latency - extra)

    @property
    def rested(self) -> int | None:
        return self.details.rested if self.details else None

    @property
    def reasons(self) -> list[str]:
        return [SleepNight.REASONS[r] for r in self.details.reason_list if r in SleepNight.REASONS] if self.details else []

    @property
    def efficiency(self) -> int | None:
        """Share of time in bed spent asleep, in percent."""
        return round(self.asleep / self.in_bed * 100) if self.in_bed else None


def nights(start: date, end: date) -> dict[date, Night]:
    """Every night between `start` and `end` (wake days) with finished
    stretches or reported details."""
    out: dict[date, Night] = {}
    for x in SleepSession.objects.filter(day__range=(start, end), bedtime__isnull=False,
                                         wake_time__isnull=False).order_by("bedtime"):
        out.setdefault(x.day, Night(x.day)).stretches.append(x)
    for d in SleepNight.objects.filter(day__range=(start, end)):
        out.setdefault(d.day, Night(d.day)).details = d
    return out


def night_summary(day: date) -> Night | None:
    return nights(day, day).get(day)


def _night_series(start: date, end: date, attr: str) -> Series:
    out = _empty(start, end)
    for d, n in nights(start, end).items():
        if not n.stretches and attr != "rested":
            continue
        v = getattr(n, attr)
        out[d] = None if v is None else Decimal(v)
    return out


def sleep_series(start: date, end: date) -> Series:
    return _night_series(start, end, "asleep")


def usual_night(days_back: int = 21) -> tuple[str, str] | None:
    """Typical first bedtime and last wake-up over the last three weeks (the
    median, to 5 minutes), once at least three nights are logged: ("23:30", "7:10")."""
    s = AppSettings.load()
    today = days.today(s)
    found = [n for n in nights(today - timedelta(days=days_back), today).values() if n.stretches]
    if len(found) < 3:
        return None

    def median(moments, anchor):
        offsets = sorted(((m.astimezone(s.tz).hour - anchor) % 24) * 60 + m.astimezone(s.tz).minute for m in moments)
        mid = offsets[len(offsets) // 2]
        total = (round(mid / 5) * 5 + anchor * 60) % (24 * 60)
        return f"{total // 60}:{total % 60:02d}"

    return median([n.bedtime for n in found], 12), median([n.wake_time for n in found], 0)


def _clock_series(start: date, end: date, field: str, anchor_hour: int) -> Series:
    """Time of day as minutes after `anchor_hour`, by wake day. Bedtimes are
    measured from noon so that 23:30 and 00:30 are an hour apart, not 23."""
    tz = AppSettings.load().tz
    out = _empty(start, end)
    sessions = SleepSession.objects.filter(day__range=(start, end), **{f"{field}__isnull": False})
    # A night with a break has several stretches: bedtime is when the night
    # started (the earliest), wake-up when it ended (the latest).
    for s in sessions.order_by("day", field if field == "wake_time" else f"-{field}"):
        local = getattr(s, field).astimezone(tz)
        out[s.day] = Decimal(((local.hour - anchor_hour) % 24) * 60 + local.minute)
    return out


def night(day: date) -> list:
    """The finished stretches of sleep that end on `day`, in order. One for an
    unbroken night; more when you woke up and slept again."""
    return list(SleepSession.objects.filter(day=day, wake_time__isnull=False).order_by("bedtime", "wake_time"))


def _grouped(queryset, aggregate, start, end) -> Series:
    out = _empty(start, end, Decimal(0))
    for row in queryset.filter(day__range=(start, end)).values("day").annotate(v=aggregate):
        out[row["day"]] = Decimal(row["v"] or 0)
    return out


def series(metric: str, start: date, end: date) -> Series:
    if metric.startswith("tracker:"):
        return tracker_series(Tracker.objects.get(slug=metric.split(":", 1)[1]), start, end)
    if metric == "sleep.duration":
        return sleep_series(start, end)
    if metric == "expenses.total":
        return _grouped(Expense.objects, Sum("amount_base"), start, end)
    if metric == "expenses.discretionary":
        return _grouped(Expense.objects.filter(recurring__isnull=True), Sum("amount_base"), start, end)
    if metric in _NIGHT_ATTRS:
        return _night_series(start, end, _NIGHT_ATTRS[metric])
    if metric == "sleep.bedtime":
        return _clock_series(start, end, "bedtime", 12)
    if metric == "sleep.wake":
        return _clock_series(start, end, "wake_time", 0)
    if metric == "exercise.minutes":
        return _grouped(Workout.objects, Sum("duration_min"), start, end)
    if metric == "exercise.sessions":
        # Workouts, plus habits that count as one (boxing, tennis…) on the days they were done.
        out = _grouped(Workout.objects, Count("id"), start, end)
        habits = _grouped(Entry.objects.filter(tracker__workout=True, tracker__kind=Tracker.Kind.HABIT, value__gte=1),
                          Count("id"), start, end)
        return {d: out[d] + habits[d] for d in out}
    raise KeyError(f"Unknown metric {metric!r}")


_NIGHT_ATTRS = {"sleep.wakeups": "wakeups", "sleep.awake": "awake", "sleep.inbed": "in_bed",
                "sleep.rested": "rested"}


def value(metric: str, day: date) -> Decimal | None:
    return series(metric, day, day)[day]


def daily_list() -> list[str]:
    """Metric keys on the daily list, in the order check-in asks: sleep,
    trackers, spending. Only these count as missing when not logged."""
    s = AppSettings.load()
    keys = ["sleep.duration"] if s.daily_sleep else []
    keys += [f"tracker:{slug}" for slug in
             Tracker.objects.filter(is_active=True, daily=True).values_list("slug", flat=True)]
    if s.daily_spending and ExpenseCategory.objects.filter(is_active=True).exists():
        keys.append("expenses.total")
    return keys


def unlogged(day: date, keys: list[str] | None = None) -> list[str]:
    """The daily-list keys (or `keys`) with nothing logged for `day`. Spending
    counts as logged once the day has an expense or a "nothing spent"."""
    keys = daily_list() if keys is None else keys
    logged = set(Entry.objects.filter(day=day).values_list("tracker__slug", flat=True))
    missing = []
    for key in keys:
        if key == "sleep.duration":
            gap = not SleepSession.objects.filter(day=day, wake_time__isnull=False).exists()
        elif key == "expenses.total":
            gap = spending_unlogged(day)
        else:
            gap = key.removeprefix("tracker:") not in logged
        if gap:
            missing.append(key)
    return missing


def spending_unlogged(day: date) -> bool:
    """No expense and no "nothing spent" for `day` (and spending is in use).
    Spending is an event log, so this is only a nudge, never a gap in charts."""
    if not ExpenseCategory.objects.filter(is_active=True).exists():
        return False
    return not Expense.objects.filter(day=day).exists() and not NoSpendDay.objects.filter(day=day).exists()


def loggable() -> list[str]:
    """What `unlogged` checks: the daily list."""
    return daily_list()


def logged_share(day: date) -> float:
    """How much of `day` is logged, 0–1, for the week strip."""
    keys = daily_list()
    return 1 - len(unlogged(day, keys)) / len(keys) if keys else 0.0


def habit_streaks(tracker: Tracker, today: date) -> tuple[int, int]:
    """(current, longest) run of consecutive done days. Today not being
    logged yet does not break the current streak. A day marked not done
    (today included) or an unlogged earlier day does."""
    logged = dict(
        Entry.objects.filter(tracker=tracker, day__lte=today)
        .order_by("occurred_at", "id")
        .values_list("day", "value")
    )
    done = {day for day, v in logged.items() if v >= 1}
    longest = run = 0
    previous = None
    for day in sorted(done):
        run = run + 1 if previous and day - previous == timedelta(days=1) else 1
        longest = max(longest, run)
        previous = day
    cursor = today if today in logged else today - timedelta(days=1)
    current = 0
    while cursor in done:
        current += 1
        cursor -= timedelta(days=1)
    return current, longest


def expenses_by_category(start: date, end: date) -> dict[str, Decimal]:
    out = defaultdict(Decimal)
    rows = Expense.objects.filter(day__range=(start, end)).values("category__slug").annotate(v=Sum("amount_base"))
    for row in rows:
        out[row["category__slug"]] = row["v"]
    return dict(out)


# --- Metric catalog --------------------------------------------------------


@dataclass(frozen=True)
class Metric:
    key: str
    name: str
    kind: str  # habit, counter, duration, scale, sleep, expenses, exercise
    fmt: str  # how a single day's value is shown (see tracking.fmt.value)
    unit: str = ""
    agg: str = "mean"  # how a range is summarised: mean of logged days, or sum

    @property
    def agg_fmt(self) -> str:
        return "percent" if self.kind == "habit" else self.fmt

    @property
    def agg_label(self) -> str:
        if self.kind == "habit":
            return "Completion"
        return "Total" if self.agg == "sum" else "Daily average"

    @property
    def adds_up(self) -> bool:
        """Whether a week/month goal compares against a sum rather than a mean."""
        return self.kind in ("counter", "expenses", "exercise")


_FIXED = {
    "sleep.duration": Metric("sleep.duration", "Sleep", "sleep", "minutes"),
    "expenses.total": Metric("expenses.total", "Spending", "expenses", "money", agg="sum"),
    "exercise.minutes": Metric("exercise.minutes", "Exercise", "exercise", "minutes", agg="sum"),
    "exercise.sessions": Metric("exercise.sessions", "Workouts", "exercise", "count", agg="sum"),
    # Not shown as cards; used by insights.
    "expenses.discretionary": Metric("expenses.discretionary", "Spending without recurring bills", "expenses",
                                     "money", agg="sum"),
    "sleep.bedtime": Metric("sleep.bedtime", "Bedtime", "sleep", "bedtime"),
    "sleep.wake": Metric("sleep.wake", "Wake-up time", "sleep", "clock"),
    "sleep.wakeups": Metric("sleep.wakeups", "Wake-ups", "sleep", "count"),
    "sleep.awake": Metric("sleep.awake", "Awake in the night", "sleep", "minutes"),
    "sleep.inbed": Metric("sleep.inbed", "Time in bed", "sleep", "minutes"),
    "sleep.rested": Metric("sleep.rested", "Rested", "sleep", "count"),
}
_TRACKER_FMT = {"habit": "habit", "counter": "count", "duration": "minutes", "scale": "count"}


def for_tracker(tracker: Tracker) -> Metric:
    return Metric(f"tracker:{tracker.slug}", tracker.name, tracker.kind, _TRACKER_FMT[tracker.kind], tracker.unit)


def get(key: str) -> Metric:
    if key in _FIXED:
        return _FIXED[key]
    if key.startswith("tracker:"):
        return for_tracker(Tracker.objects.get(slug=key.split(":", 1)[1]))
    raise KeyError(f"Unknown metric {key!r}")


def catalog(habits: bool = True) -> list[Metric]:
    """Everything worth a card or a chart, in display order. Spending is
    left out for someone who switched off every category."""
    trackers = [for_tracker(t) for t in Tracker.objects.filter(is_active=True)]
    out = [_FIXED["sleep.duration"]]
    out += [m for m in trackers if m.kind != "habit"]
    out.append(_FIXED["exercise.minutes"])
    if ExpenseCategory.objects.filter(is_active=True).exists():
        out.append(_FIXED["expenses.total"])
    if habits:
        out += [m for m in trackers if m.kind == "habit"]
    return out


def aggregate(metric: Metric, values: Series) -> Decimal | None:
    """Summarise a range. Unlogged days are left out, never counted as 0."""
    logged = [v for v in values.values() if v is not None]
    if not logged:
        return None
    total = sum(logged, Decimal(0))
    return total if metric.agg == "sum" else total / len(logged)


# --- Goals and budgets -----------------------------------------------------


def period_start(period: str, today: date) -> date:
    if period == "week":
        return today - timedelta(days=today.weekday())
    if period == "month":
        return today.replace(day=1)
    return today


def goal_progress(goal, today: date) -> dict | None:
    try:
        metric = get(goal.metric)
    except (KeyError, Tracker.DoesNotExist):
        return None
    logged = [v for v in series(goal.metric, period_start(goal.period, today), today).values() if v is not None]
    if not logged:
        current = None
    elif goal.period == "day" or metric.adds_up:
        current = sum(logged, Decimal(0))
    else:
        current = sum(logged, Decimal(0)) / len(logged)
    ratio = None if current is None else float(min(Decimal(1), current / goal.target)) if goal.target else 1.0
    return {"goal": goal, "metric": metric, "value": current, "met": goal.is_met(current), "ratio": ratio}


def budgets(today: date) -> list[dict]:
    """This month's spend against each category's current budget."""
    spent = expenses_by_category(today.replace(day=1), today)
    out, seen = [], set()
    rows = Budget.objects.filter(effective_from__lte=today).select_related("category")
    for b in rows.order_by("category__sort_order", "-effective_from"):
        if b.category_id in seen or not b.category.is_active:
            continue
        seen.add(b.category_id)
        if not b.monthly_amount:
            continue  # a zero row means "no budget from this month on"
        used = spent.get(b.category.slug, Decimal(0))
        out.append({
            "category": b.category, "spent": used, "budget": b.monthly_amount,
            "ratio": float(min(Decimal(1), used / b.monthly_amount)) if b.monthly_amount else 1.0,
            "over": used > b.monthly_amount,
        })
    return out


def first_day() -> date | None:
    """Earliest day with anything logged. Periods before it have no data,
    which is different from having zeros."""
    firsts = [m.objects.aggregate(d=Min("day"))["d"] for m in (Entry, Expense, SleepSession, Workout)]
    return min((d for d in firsts if d), default=None)


def comparable(previous: Series, first: date | None) -> Series | None:
    """The previous period, or None when it starts before any data exists
    (comparing against a partly empty period would mislead)."""
    if first is None or not previous or min(previous) < first:
        return None
    return previous
