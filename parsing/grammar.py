"""Deterministic quick-log grammar: the first tier of the shared parser.

Turns short text into logbook intents without any network call. Used by the
command palette, bot commands and (phase 4) as the fast path before the LLM.

    coffee                      2 coffees               no alcohol
    spent 12.5 food milk        $40 usd dining          18 transport uber
    gym legs 60                 cardio 35m easy run     screen 3h20
    woke 7:10                   slept 23:30             slept 23:30-7:10
    slept 22:00-1:00, 1:30-6:40 (a night with a break: each stretch is a sleep session)
    slept 7h30 (ends at your usual wake-up)   went to bed at 11 woke up at 7   slept 2330-0710
    woke twice ~30m             up at 3 for 40m         slept through
    took 30m to fall asleep     woken by kid            rested 4
    mood 4, energy 3            read                    skip meditate
    #sick #travel               note: long day          yesterday coffee 3
    nothing spent
"""

import re
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta

from django.utils import timezone

from tracking import days, metrics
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
from tracking.models import AppSettings, ExchangeRate, ExpenseCategory, SleepNight, Tracker, Workout


@dataclass
class Parsed:
    intents: list = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.intents) and not self.errors


class _Unparsed(Exception):
    pass


# --- Small value parsers (also used by web forms) --------------------------

_DURATION = re.compile(
    r"^(?:(?P<h>\d+(?:\.\d+)?)\s*h(?:ours?|rs?)?)?\s*(?:(?P<m>\d+)\s*(?:m(?:in(?:utes?|s)?)?)?)?$"
)


def parse_duration(text: str) -> int | None:
    """Minutes from "3h20", "3h 20m", "1.5h", "45m", "200" or "3:20"."""
    s = (text or "").strip().lower()
    if not s:
        return None
    if m := re.fullmatch(r"(\d{1,2}):(\d{2})", s):
        return int(m[1]) * 60 + int(m[2])
    m = _DURATION.match(s)
    if not m or (m["h"] is None and m["m"] is None):
        return None
    return round(float(m["h"] or 0) * 60) + int(m["m"] or 0)


def parse_clock(text: str) -> time | None:
    """Time of day from "7", "7:10", "7am", "7:10pm", "23:30"."""
    m = re.fullmatch(r"(\d{1,2})(?:[:.h](\d{2}))?\s*(am|pm)?", (text or "").strip().lower())
    if not m:
        return None
    hour, minute, half = int(m[1]), int(m[2] or 0), m[3]
    if half:
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if half == "pm" else 0)
    if hour > 23 or minute > 59:
        return None
    return time(hour, minute)


_AMOUNT = re.compile(r"^\$?(\d+(?:[.,]\d{1,2})?)\$?([a-z]{3})?$")


def _amount(token: str):
    """("12.50", "USD" | None) or None."""
    m = _AMOUNT.match(token.lower())
    return (m[1].replace(",", "."), (m[2] or "").upper() or None) if m else None


def _count(token: str):
    m = re.fullmatch(r"[x+]?(\d+(?:\.\d+)?)x?", token.lower())
    return m[1] if m else None


# --- Parser ----------------------------------------------------------------

_WORKOUT_WORDS = {"gym", "workout", "exercise", "trained", "training"}
_EXPENSE_WORDS = {"spent", "spend", "paid", "expense", "bought"}
_WAKE_WORDS = {"woke", "wake", "awake"}
_BED_WORDS = {"slept", "sleep", "bed", "bedtime", "asleep"}
_ZERO_WORDS = {"no", "skip", "skipped", "zero", "none"}
_NO_SPEND = {"nothing spent", "spent nothing", "no spend", "no spending", "no-spend day", "no spend day"}
_DONE_WORDS = {"done", "yes", "did", "✓"}
_SLEPT_THROUGH = re.compile(r"^(?:slept through(?: the night)?|no wake-?ups?|didn'?t wake(?: up)?(?: in the night)?)$")
_LATENCY = re.compile(r"^(?:took (?P<a>.+?) to (?:fall asleep|get to sleep|sleep)|fell asleep after (?P<b>.+))$")
_REASON = re.compile(r"^(?:woken|woke) (?:up )?(?:by|because(?: of)?|from)\s+(?P<why>.+)$")
_REASON_WORDS = {
    "bathroom": "bathroom", "toilet": "bathroom", "pee": "bathroom", "loo": "bathroom",
    "kid": "kid", "kids": "kid", "baby": "kid", "child": "kid", "children": "kid", "toddler": "kid",
    "noise": "noise", "noisy": "noise", "neighbours": "noise", "neighbors": "noise",
    "restless": "restless", "couldn't sleep": "restless", "couldnt sleep": "restless", "thoughts": "restless",
    "anxiety": "restless", "stress": "restless", "pain": "pain", "other": "other",
    **{label.lower(): key for key, label in SleepNight.REASONS.items()},
}
_COUNT_WORDS = {"once": 1, "twice": 2, "thrice": 3}
_ROUGHLY = {"~", "about", "around", "roughly", "for", "total", "in", "all", "maybe", "approx", "~about"}
_FILLER = {"on", "for", "at", "in", "of"}


class _Parser:
    def __init__(self, now: datetime | None):
        self.settings = AppSettings.load()
        self.now = (now or timezone.now()).astimezone(self.settings.tz)
        self.day: date | None = None  # explicit backfill day
        self.trackers = self._names(Tracker.objects.filter(is_active=True))
        self.categories = self._names(ExpenseCategory.objects.filter(is_active=True))
        self.currencies = {self.settings.default_currency, *ExchangeRate.objects.values_list("currency", flat=True)}

    @staticmethod
    def _names(queryset) -> dict:
        out = {}
        for obj in queryset:
            for name in (obj.slug, obj.name.lower(), *obj.aliases):
                out.setdefault(name, obj)
                out.setdefault(name + "s", obj)
        return out

    @staticmethod
    def _match(names: dict, tokens: list[str]):
        """Longest leading run of tokens that names something -> (obj, rest)."""
        for k in (3, 2, 1):
            if len(tokens) >= k and (obj := names.get(" ".join(tokens[:k]).lower())):
                return obj, tokens[k:]
        return None, tokens

    def _when(self) -> dict:
        return {"day": self.day} if self.day else {}

    # -- whole input --

    def parse(self, text: str) -> Parsed:
        out = Parsed()
        text = " ".join((text or "").split())
        if not text:
            return out
        text = self._take_day(text)
        if m := re.match(r"^note[:\s]\s*(.+)$", text, re.IGNORECASE):  # notes keep their commas
            out.intents.append(DayNoteLog(note=m[1], **self._when()))
            return out
        for clause in re.split(r"\s*(?:,(?!\d)|;)\s*|\s+and\s+|\s+&\s+", text):
            if not clause:
                continue
            try:
                last = out.intents[-1] if out.intents else None
                if (isinstance(last, SleepLog) and last.bedtime and last.wake_time
                        and parse_clock(re.split(r"[-–→\s]", clause, maxsplit=1)[0])):
                    # "slept 22:00-1:00, 1:30-6:40": another stretch of the same night
                    out.intents.append(self._sleep(clause.split(), stretch=True))
                else:
                    out.intents.extend(self._clause(clause.split()))
            except _Unparsed as e:
                out.errors.append(str(e) or f"Couldn't understand “{clause}”.")
        out.intents = chain_sleep(out.intents)
        return out

    def _take_day(self, text: str) -> str:
        first, _, rest = text.partition(" ")
        today = days.logical_day(self.now, self.settings)
        word = first.lower().rstrip(":")
        if word == "yesterday":
            self.day = today - timedelta(days=1)
        elif word == "today":
            self.day = None
        elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", word):
            try:
                self.day = date.fromisoformat(word)
            except ValueError:
                return text
        else:
            return text
        return rest

    # -- one clause --

    def _clause(self, t: list[str]) -> list:
        head = t[0].lower().rstrip(":")
        joined = " ".join(t).lower()
        if joined in _NO_SPEND:
            return [NoSpendLog(**self._when())]
        if night := self._night_phrase(joined):
            return [night]
        if all(x.startswith("#") and len(x) > 1 for x in t):
            return [DayTagLog(tags=[x[1:] for x in t], **self._when())]
        if head in ("tag", "tags") and len(t) > 1:
            return [DayTagLog(tags=[x.lstrip("#") for x in t[1:]], **self._when())]
        if head == "note" and len(t) > 1:
            return [DayNoteLog(note=" ".join(t[1:]), **self._when())]
        if head in _EXPENSE_WORDS:
            return [self._expense(t[1:])]
        if head in _WORKOUT_WORDS or head in Workout.Type.values:
            return [self._workout(t)]
        if head == "went" and len(t) > 2 and t[1].lower() == "to" and t[2].lower() in ("bed", "sleep"):
            return self._sleep_clause(t[3:])
        if head == "got" and len(t) > 1 and t[1].lower() == "up":
            return [self._wake(t[2:])]
        if head == "up" and "for" in (x.lower() for x in t):
            return [self._wake(t[1:])]
        if head in _WAKE_WORDS:
            return [self._wake(t[1:])]
        if head in _BED_WORDS:
            return self._sleep_clause(t[1:])
        if head == "rested" and len(t) == 2 and "rested" not in self.trackers:
            n = _count(t[1])
            if n is None or not n.isdigit() or not 1 <= int(n) <= 5:
                raise _Unparsed("Rested is 1 to 5, e.g. “rested 4”.")
            return [NightLog(rested=int(n), **self._when())]
        if head in _ZERO_WORDS and len(t) > 1:
            tracker, rest = self._match(self.trackers, t[1:])
            if tracker and not rest:
                return [TrackerLog(tracker=tracker.slug, value=0, mode="set", **self._when())]
            raise _Unparsed

        tracker, rest = self._match(self.trackers, t)
        if tracker:
            return [self._tracker(tracker, rest)]

        if re.match(r"^\d{1,2}(?:[:.h]?\d{2})?\s*(?:am|pm)?\s*(?:-|–|→|to\b|till?\b|until\b)", joined):
            return self._sleep_clause(t)  # "10pm till 1am": a night, no "slept" needed
        if _amount(t[0]) and len(t) > 1:
            # "2 coffees" is a count; "12.5 food" is money.
            tracker, rest = self._match(self.trackers, t[1:])
            if tracker and _count(t[0]):
                return [self._tracker(tracker, [t[0], *rest])]
            return [self._expense(t)]
        raise _Unparsed

    def _tracker(self, tracker: Tracker, rest: list[str]) -> TrackerLog:
        base = {"tracker": tracker.slug, **self._when()}
        if not rest:
            if tracker.kind in (Tracker.Kind.SCALE, Tracker.Kind.DURATION):
                raise _Unparsed(f"{tracker.name} needs a value, e.g. “{tracker.slug} {self._example(tracker)}”.")
            return TrackerLog(**base)
        word = rest[0].lower()
        note = " ".join(rest[1:])
        if word in _DONE_WORDS:
            return TrackerLog(value=1, note=note, **base)
        if word in _ZERO_WORDS:
            return TrackerLog(value=0, mode="set", note=note, **base)
        if tracker.kind == Tracker.Kind.DURATION:
            # Allow "screen 3h 20m": take as many tokens as still parse.
            for k in (2, 1):
                if (mins := parse_duration(" ".join(rest[:k]))) is not None:
                    return TrackerLog(value=mins, note=" ".join(rest[k:]), **base)
            raise _Unparsed(f"Couldn't read “{' '.join(rest)}” as a duration. Try “{tracker.slug} 3h20”.")
        if word.startswith("=") and (n := _count(word[1:])):
            return TrackerLog(value=n, mode="set", note=note, **base)
        if n := _count(word):
            mode = "set" if n == "0" else "auto"
            return TrackerLog(value=n, mode=mode, note=note, **base)
        if tracker.kind in (Tracker.Kind.HABIT, Tracker.Kind.COUNTER):
            return TrackerLog(note=" ".join(rest), **base)  # "coffee flat white"
        raise _Unparsed(f"{tracker.name} needs a number, e.g. “{tracker.slug} {self._example(tracker)}”.")

    @staticmethod
    def _example(tracker: Tracker) -> str:
        return "3h20" if tracker.kind == Tracker.Kind.DURATION else "4"

    def _expense(self, t: list[str]) -> ExpenseLog:
        if not t or not (amount := _amount(t[0])):
            raise _Unparsed("Expenses look like “spent 12.50 food lunch”.")
        value, currency = amount
        rest = t[1:]
        if rest and not currency and rest[0].upper() in self.currencies and len(rest[0]) == 3:
            currency, rest = rest[0].upper(), rest[1:]
        while rest and rest[0].lower() in _FILLER:
            rest = rest[1:]
        category, note = self._match(self.categories, rest)
        if category is None:
            known = ", ".join(c.slug for c in dict.fromkeys(self.categories.values()))
            what = f"Unknown category “{rest[0]}”" if rest else "Which category?"
            raise _Unparsed(f"{what} Known: {known}.")
        return ExpenseLog(amount=value, currency=currency, category=category.slug, note=" ".join(note), **self._when())

    def _workout(self, t: list[str]) -> WorkoutLog:
        rest = t[1:] if t[0].lower() in _WORKOUT_WORDS else t
        kind = "other"
        if rest and rest[0].lower() in Workout.Type.values:
            kind, rest = rest[0].lower(), rest[1:]
        duration = None
        for k in (2, 1):
            if len(rest) >= k and (mins := parse_duration(" ".join(rest[:k]))) is not None:
                duration, rest = mins, rest[k:]
                break
        return WorkoutLog(type=kind, duration_min=duration, notes=" ".join(rest), **self._when())

    # -- sleep --

    def _clock(self, tokens: list[str]) -> tuple[time | None, list[str]]:
        tokens = [x for x in tokens if x.lower() not in ("at", "up", "to", "until", "till", "til", "from", "around")]
        if tokens and (m := re.fullmatch(r"([01]\d|2[0-3])([0-5]\d)", tokens[0])):  # "2330"
            return time(int(m[1]), int(m[2])), tokens[1:]
        for k in (2, 1):  # "7 am"
            if len(tokens) >= k and (c := parse_clock("".join(tokens[:k]))):
                return c, tokens[k:]
        return None, tokens

    # -- the details of a night --

    def _night_phrase(self, text: str):
        """Whole-clause phrases about last night, or None."""
        if m := re.fullmatch(r"(bedtime|bed|up|wake-?up|woke|wake) ([+-]\d{1,3}) ?m(?:in)?", text):
            shift = int(m[2])  # "bedtime -15m": the bot's nudge buttons
            return NightLog(**({"shift_bed": shift} if m[1].startswith("bed") else {"shift_wake": shift}), **self._when())
        if re.fullmatch(r"(?:don'?t|do not) remember (?:waking(?: up)?|wake-?ups?)|wake-?ups? unknown", text):
            return NightLog(wakeups=None, awake_min=None, **self._when())
        if _SLEPT_THROUGH.match(text):
            return NightLog(wakeups=0, **self._when())
        if m := _LATENCY.match(text):
            minutes = _rough_minutes((m["a"] or m["b"]).split())
            if minutes is None:
                raise _Unparsed(f"Couldn't read “{m['a'] or m['b']}” as a length. Try “took 30m to fall asleep”.")
            return NightLog(latency_min=minutes, **self._when())
        if m := _REASON.match(text):
            why = m["why"].removeprefix("the ").removeprefix("a ").strip()
            reason = _REASON_WORDS.get(why) or _REASON_WORDS.get(why.split()[0])
            if reason is None:
                raise _Unparsed(f"Couldn't tell what “{why}” is. Try one of: {', '.join(SleepNight.REASONS)}.")
            return NightLog(add_reason=reason, **self._when())
        return None

    def _wakeups(self, rest: list[str]) -> NightLog | None:
        """"twice ~30m", "2x 30m", "3 times for about an hour" -> wake-ups and time awake."""
        words = [x.lower() for x in rest]
        if words and words[0] == "up":
            words = words[1:]
        count = None
        if words and words[0] in _COUNT_WORDS:
            count, words = _COUNT_WORDS[words[0]], words[1:]
        elif words and (m := re.fullmatch(r"(\d{1,2})(x|\+)", words[0])):
            count, words = int(m[1]), words[1:]
        elif len(words) >= 2 and words[0].isdigit() and words[1] in ("times", "time", "x"):
            count, words = int(words[0]), words[2:]
        if count is None:
            return None
        while words and words[0] in ("in", "the", "night", "during"):
            words = words[1:]
        awake = None
        if words:
            awake = _rough_minutes(words)
            if awake is None:
                raise _Unparsed(f"Couldn't read “{' '.join(words)}” as time awake. Try “woke twice ~30m”.")
        return NightLog(wakeups=count, awake_min=awake, **self._when())

    def _break(self, rest: list[str]) -> NightLog | None:
        """"at 3 for 40m" or "3-3:40": a wake-up with a time."""
        words = [x.lower() for x in rest if x.lower() not in ("up",)]
        if "for" in words:
            i = words.index("for")
            clock, extra = self._clock(words[:i])
            minutes = _rough_minutes(words[i + 1:])
            if clock is None or extra or minutes is None:
                raise _Unparsed(f"Couldn't read “{' '.join(rest)}”. Try “up at 3 for 40m”.")
            return NightLog(add_break=(clock, minutes), **self._when())
        parts = re.split(r"\s*(?:-|–|→|\bto\b|\btill?\b|\buntil\b)\s*", " ".join(words), maxsplit=1)
        if len(parts) == 2:
            a, extra_a = self._clock(parts[0].split())
            b, extra_b = self._clock(parts[1].split())
            if a and b and not extra_a and not extra_b:
                minutes = ((b.hour * 60 + b.minute) - (a.hour * 60 + a.minute)) % (24 * 60)
                return NightLog(add_break=(a, minutes), **self._when())
        return None

    def _wake(self, rest: list[str]):
        if (night := self._wakeups(rest)) or (night := self._break(rest)):
            return night
        clock, extra = self._clock(rest)
        if extra:
            raise _Unparsed(f"Couldn't read “{' '.join(rest)}” as a time. Try “woke 7:10”.")
        if clock is None and self.day:
            raise _Unparsed("Add a time when backfilling, e.g. “yesterday woke 7:10”.")
        return sleep_intent(None, clock or "now", self.day, self.now, self.settings)

    def _sleep_clause(self, rest: list[str]) -> list:
        """"slept 23-7 through" is a night and "slept through"."""
        words = [x for x in rest if x.lower() not in ("the", "night")] if rest and rest[-1].lower() == "night" else rest
        if words and words[-1].lower() == "through":
            return [self._sleep(words[:-1]), NightLog(wakeups=0, **self._when())]
        return [self._sleep(rest)]

    def _sleep(self, rest: list[str], stretch: bool = False) -> SleepLog:
        joined = " ".join(rest).lower().replace(",", " ")
        hours = not stretch and re.search(r"\d\s*h|hours?|hrs?", joined) and parse_duration(joined)
        if hours and hours <= 16 * 60:  # "slept 7h30": the hours, ending at your usual wake-up
            return hours_intent(hours, self.day, self.now, self.settings)
        parts = re.split(r"\s*(?:-|–|→|\bto\b|\btill?\b|\buntil\b|\b(?:and )?(?:woke|got)(?: up)?(?: at)?\b)\s*",
                         joined, maxsplit=1)
        bed, extra = self._clock(parts[0].split())
        if extra or (rest and bed is None):
            raise _Unparsed(f"Couldn't read “{' '.join(rest)}”. Try “slept 23:30” or “slept 23:30-7:10”.")
        wake = None
        if len(parts) == 2:
            wake, extra = self._clock(parts[1].split())
            if wake is None or extra:
                raise _Unparsed(f"Couldn't read “{parts[1]}” as a wake time.")
        if stretch and (bed is None or wake is None):
            raise _Unparsed(f"Give each stretch of sleep both times, like “1:30-6:40” (not “{' '.join(rest)}”).")
        if bed is None and self.day:
            raise _Unparsed("Add a time when backfilling, e.g. “yesterday slept 23:30”.")
        return sleep_intent(bed or "now", wake, self.day, self.now, self.settings)


def _rough_minutes(words: list[str]) -> int | None:
    """"~30m", "about an hour", "half an hour", "40 min" -> minutes."""
    words = [w.lstrip("~") for w in words if w.lstrip("~") and w not in _ROUGHLY]
    text = " ".join(words)
    if text in ("an hour", "a hour", "hour", "1 hour"):
        return 60
    if text in ("half an hour", "half hour"):
        return 30
    if text in ("a few minutes", "few minutes", "a few min", "a bit", "a while"):
        return None
    if re.fullmatch(r"\d+", text):  # a bare number is minutes
        return int(text)
    return parse_duration(text)


def hours_intent(minutes: int, day: date | None, now: datetime, settings: AppSettings) -> SleepLog:
    """Only the length of a night: it ends at your usual wake-up time (07:00
    until three nights are logged), or now if that hasn't come yet today."""
    tz = settings.tz
    now = now.astimezone(tz)
    usual = metrics.usual_night()
    wake = parse_clock(usual[1]) if usual else time(7, 0)
    if day:
        wake_at = datetime.combine(day, wake, tzinfo=tz)
    else:
        wake_at = datetime.combine(now.date(), wake, tzinfo=tz)
        wake_at = min(wake_at, now)
    return SleepLog(bedtime=wake_at - timedelta(minutes=minutes), wake_time=wake_at)


LONGEST_NIGHT = timedelta(hours=14)


def sleep_intent(bed, wake, day: date | None, now: datetime, settings: AppSettings) -> SleepLog:
    """Turn clock times into a SleepLog. `bed` and `wake` are a time, the
    string "now", or None. Shared by the grammar and the LLM tier so that
    dates are always worked out here, never by the model.

    Without a day, a time means the most recent moment the clock showed it.
    With a day (backfill), the wake time is on that day and an evening
    bedtime is the night before."""
    tz = settings.tz
    now = now.astimezone(tz)

    def recent(t: time) -> datetime:
        moment = datetime.combine(now.date(), t, tzinfo=tz)
        if moment > now + timedelta(minutes=30):  # slack for typing "woke 7:10" at 7:05
            moment -= timedelta(days=1)
        return moment

    def on_day(t: time, offset: int = 0) -> datetime:
        return datetime.combine(day + timedelta(days=offset), t, tzinfo=tz)

    def moment(t, offset=0):
        if t == "now":
            return now
        return on_day(t, offset) if day else recent(t)

    if bed and wake:
        wake_at = moment(wake)
        if bed == "now":
            return SleepLog(bedtime=now, wake_time=wake_at)
        bed_at = datetime.combine(wake_at.date(), bed, tzinfo=tz)
        if bed_at >= wake_at:
            bed_at -= timedelta(days=1)
        if wake_at - bed_at > LONGEST_NIGHT and bed.hour < 12:
            bed_at += timedelta(hours=12)  # "slept 11-7" means 23:00, not 11:00 the morning before
        return SleepLog(bedtime=bed_at, wake_time=wake_at)
    if wake:
        return SleepLog(wake_time=moment(wake))
    if bed:
        if day and bed != "now":  # evening times are the night before the wake day
            return SleepLog(bedtime=on_day(bed, -1 if bed.hour >= 15 else 0), day=day)
        return SleepLog(bedtime=moment(bed))
    raise ValueError("sleep needs a bedtime or a wake time")


def chain_sleep(intents: list) -> list:
    """Stretches of one night typed together ("22:00-1:00, 1:30-6:40").

    Each stretch was dated on its own; here the last one stays put and every
    earlier stretch is moved back by whole days until it ends at or before
    the next one starts. All of them get the last stretch's wake day, so the
    night is counted once, on the day you finally got up. Shared by the
    grammar and the LLM tier."""
    nights = [i for i, x in enumerate(intents) if isinstance(x, SleepLog) and x.bedtime and x.wake_time]
    if len(nights) < 2:
        return intents
    out = list(intents)
    last = out[nights[-1]]
    day = last.day or last.wake_time.date()
    following = last
    for i in reversed(nights[:-1]):
        x = out[i]
        shift = timedelta(0)
        while x.wake_time + shift > following.bedtime:
            shift -= timedelta(days=1)
        while x.wake_time + shift + timedelta(days=1) <= following.bedtime:
            shift += timedelta(days=1)
        x = replace(x, bedtime=x.bedtime + shift, wake_time=x.wake_time + shift, day=day)
        out[i] = following = x
    out[nights[-1]] = replace(last, day=day)
    return out


def parse(text: str, now: datetime | None = None) -> Parsed:
    return _Parser(now).parse(text)
