"""The night editor (`/night/<date>/`): bedtime and getting up, the times you
were awake (with or without a time), how long it took to fall asleep, why
you woke and how rested you feel. Saved as one NightLog, so one Undo puts
the whole night back. Also the nights strip on the Sleep page."""

import json
from datetime import date, datetime, timedelta

from django.shortcuts import render
from django.urls import reverse
from django.views.decorators.http import require_POST

from parsing.describe import describe
from tracking import days, fmt, logbook, metrics
from tracking.logbook import LogError, NightLog
from tracking.models import AppSettings, SleepNight

from .views import _error, _events, _parse_day

AXIS_START = 20  # the night bar runs from 20:00 the evening before to 12:00 on the wake day
AXIS_MIN = 16 * 60


def _hhmm(moment, tz) -> str:
    return f"{moment.astimezone(tz):%H:%M}"


def _offset(moment, tz) -> int:
    local = moment.astimezone(tz)
    return ((local.hour - AXIS_START) % 24) * 60 + local.minute


def bar(n: metrics.Night | None, tz) -> dict | None:
    """Percent positions for drawing a night on the 20:00–12:00 axis."""
    if n is None or not n.stretches:
        return None

    def pct(minutes):
        return round(max(0, min(AXIS_MIN, minutes)) / AXIS_MIN * 100, 2)

    start = _offset(n.bedtime, tz)
    end = start + n.in_bed
    gaps = [{"left": pct(_offset(a, tz)), "width": pct(_offset(b, tz)) - pct(_offset(a, tz)), "at": _hhmm(a, tz)}
            for a, b in n.breaks]
    vague = []
    untimed = max(0, (n.wakeups or 0) - len(n.breaks))
    for i in range(untimed):  # wake-ups with no time: spread through the night, drawn as a thin mark
        mid = start + (end - start) * (i + 1) / (untimed + 1)
        vague.append({"left": pct(mid - 5), "width": pct(10)})
    latency = {"left": pct(start), "width": pct(start + n.latency) - pct(start)} if n.latency else None
    return {"left": pct(start), "width": pct(end) - pct(start), "gaps": gaps, "vague": vague, "latency": latency}


def _state(day: date, n: metrics.Night | None, s: AppSettings) -> dict:
    """What the editor starts from: the saved night, or your usual one."""
    usual = metrics.usual_night()
    usual_bed, usual_up = (f"{int(t.split(':')[0]):02d}:{t.split(':')[1]}" for t in usual) if usual else ("23:00", "07:00")
    if n is None or not n.stretches:
        details = n.details if n else None
        return {"logged": False, "bed": usual_bed, "up": usual_up, "latency": details.latency_min if details else 0,
                "answered": bool(details and details.wakeups is not None), "wakes": [],
                "reasons": details.reason_list if details else [], "rested": details.rested if details else None,
                "usual": [usual_bed, usual_up]}
    wakes = [{"at": _hhmm(a, s.tz), "min": int((b - a).total_seconds() // 60)} for a, b in n.breaks]
    reported = n.details.wakeups if n.details else None
    extra = max(0, (reported or 0) - len(wakes))
    if extra:
        left = None
        if n.details.awake_min is not None:
            left = max(0, n.details.awake_min - n.break_min) // extra
        wakes += [{"at": None, "min": left} for _ in range(extra)]
    return {"logged": True, "bed": _hhmm(n.bedtime, s.tz), "up": _hhmm(n.wake_time, s.tz), "latency": n.latency,
            "answered": n.wakeups is not None, "wakes": wakes,
            "reasons": n.details.reason_list if n.details else [], "rested": n.rested,
            "usual": [usual_bed, usual_up]}


def night(request, day):
    d = _parse_day(day)
    s = AppSettings.load()
    today = days.today(s)
    n = metrics.night_summary(d)
    context = {
        "nav": "sleep", "day": d, "today": today, "prev": d - timedelta(days=1),
        "next": d + timedelta(days=1) if d < today else None,
        "night": n, "bar": bar(n, s.tz), "state": _state(d, n, s),
        "reasons": list(SleepNight.REASONS.items()),
        "save_url": reverse("web:night_save", args=[d.isoformat()]),
    }
    return render(request, "web/night.html", context)


def _moment(day: date, hhmm: str, s: AppSettings, evening_before: bool) -> datetime:
    """"23:15" on the wake day's night: times from noon on are the evening before."""
    try:
        hour, minute = (int(x) for x in hhmm.split(":"))
        moment = datetime.combine(day, datetime.min.time(), tzinfo=s.tz).replace(hour=hour, minute=minute)
    except (AttributeError, ValueError, TypeError):
        raise LogError(f"“{hhmm}” isn't a time.") from None
    return moment - timedelta(days=1) if evening_before and hour >= 12 else moment


def _int(value, label):
    if value in (None, ""):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        raise LogError(f"{label} needs a number.") from None


def intent_from(day: date, data: dict, s: AppSettings) -> NightLog:
    """The editor's JSON as one NightLog."""
    bed = _moment(day, data.get("bed"), s, evening_before=True)
    up = _moment(day, data.get("up"), s, evening_before=False)
    if up <= bed:  # got up before noon is the wake day; anything else is a typo we can't guess
        raise LogError("Getting up has to be after going to bed.")
    answered = bool(data.get("answered"))
    wakes = data.get("wakes") or [] if answered else []
    breaks, minutes = [], []
    for w in wakes:
        length = _int(w.get("min"), "Time awake")
        minutes.append(length)
        if w.get("at") and length:
            start = _moment(day, w["at"], s, evening_before=True)
            breaks.append((start, start + timedelta(minutes=length)))
    if not answered:
        wakeups, awake = None, None
    else:
        wakeups = len(wakes)
        awake = None if any(m is None for m in minutes) else sum(minutes)
    reasons = tuple(r for r in data.get("reasons") or [] if isinstance(r, str))
    return NightLog(day=day, bedtime=bed, wake_time=up, breaks=tuple(sorted(breaks)), wakeups=wakeups,
                    awake_min=awake, latency_min=_int(data.get("latency"), "Time to fall asleep") or 0,
                    reasons=reasons if answered else (), rested=_int(data.get("rested"), "Rested"))


@require_POST
def night_save(request, day):
    d = _parse_day(day)
    s = AppSettings.load()
    try:
        data = json.loads(request.POST.get("night") or "{}")
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return _error("Couldn't read that night. Reload the page and try again.")
    try:
        intent = intent_from(d, data, s)
        op = logbook.apply([intent], source="web", raw_text=f"night of {d.isoformat()}")
    except LogError as e:
        return _error(e)
    n = metrics.night_summary(d)
    message = f"Night saved · {fmt.minutes(n.asleep)} asleep" if n and n.asleep is not None else describe(intent)
    return _events(refresh={}, toast={"message": message, "op": op.pk})


def strip(start: date, end: date, s: AppSettings) -> list[dict]:
    """One row per night for the Sleep page, newest first."""
    found = metrics.nights(start, end)
    rows = []
    for d in days.daterange(start, end):
        n = found.get(d)
        rows.append({
            "day": d, "bar": bar(n, s.tz), "url": reverse("web:night", args=[d.isoformat()]),
            "asleep": fmt.minutes(n.asleep) if n and n.asleep is not None else "",
            "about": bool(n and n.about),
            "wakeups": n.wakeups if n and n.stretches else None,
        })
    return list(reversed(rows))


def stats(start: date, end: date) -> list[dict]:
    """Wake-ups, time awake, time asleep in bed and rested, over the nights
    where each was answered (unanswered nights never count as 0)."""
    found = [n for n in metrics.nights(start, end).values() if n.stretches]
    answered = [n for n in found if n.wakeups is not None]
    rested = [n.rested for n in metrics.nights(start, end).values() if n.rested]
    out = []
    if answered:
        out.append({"label": f"Wake-ups a night ({len(answered)} answered)",
                    "value": f"{sum(n.wakeups for n in answered) / len(answered):.1f}"})
        out.append({"label": "Awake in the night", "value": fmt.minutes(sum(n.awake for n in answered) / len(answered))})
    if found:
        out.append({"label": "Of time in bed asleep",
                    "value": f"{round(sum(n.asleep for n in found) / sum(n.in_bed for n in found) * 100)}%"})
    if rested:
        out.append({"label": "Rested", "value": f"{sum(rested) / len(rested):.1f} of 5"})
    return out
