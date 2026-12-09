"""The bot's menu: one message that is edited in place as you tap, like a
small app. Each screen is a plain function returning (text, buttons); taps
that log something re-render the screen with a status line on top and an
Undo button. Nothing here sends anything: bot/handlers.py delivers it.

Callback data (Telegram allows 64 bytes):
    v:<screen>            show a screen; "gym.legs" is screen "gym" with argument "legs"
                          Check-in is "ci.<t|y><skipped>[s]": today or yesterday, how many
                          items were skipped, and "s" to stay on spending after a purchase.
    l:<screen>:<text>     log <text> with the shared grammar, then show <screen>
    u:<screen>:<op id>    undo an operation, then show <screen>
    h:<slug>              toggle a habit, then show the habits screen
    t:<key>               My daily list: "t:tracker:coffee" puts it on or off, "t:rem.21" sets the reminder
    p:<question>          ask for typed input (see QUESTIONS), e.g. p:spend.groceries
    m:<change>            My habits: "add.boxing", "f.boxing.2" (".n" right after adding), "d.boxing" daily list,
                          "w.boxing" workout, "p.boxing" pause/resume, "x.boxing" delete (after the confirm screen)
"""

from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal
from html import escape

from django.db.models import Sum
from django.utils import timezone

from parsing.describe import describe
from parsing.grammar import parse, parse_duration
from tracking import days, defaults, fmt, logbook, metrics
from tracking import habits as habit_config
from tracking.daily import UnknownItem
from tracking.daily import items as daily_items
from tracking.daily import toggle as toggle_daily
from tracking.logbook import LogError, TrackerLog
from tracking.models import (
    AppSettings,
    Entry,
    Expense,
    ExpenseCategory,
    Goal,
    Operation,
    SleepSession,
    Tracker,
    Workout,
)

SOURCE = "telegram"

ICONS = defaults.ICONS  # for trackers made before Tracker.icon existed
KIND_ICONS = {"counter": "🔢", "duration": "⏱", "scale": "🎚", "habit": "🔁"}
WORKOUT_ICONS = {"push": "💪", "pull": "🧗", "legs": "🦵", "cardio": "🏃", "other": "🤸"}
WORKOUT_MINUTES = (30, 45, 60, 75, 90)


def icon(tracker: Tracker) -> str:
    return tracker.icon or ICONS.get(tracker.slug, KIND_ICONS.get(tracker.kind, "•"))


@dataclass
class Reply:
    text: str
    buttons: list[list[tuple[str, str]]] = field(default_factory=list)
    toast: str = ""  # shown briefly over the chat when a button was tapped
    screen: str = ""  # set for menu screens: which one this is


@dataclass
class Flash:
    """The status line above a screen after a tap."""

    text: str  # plain text; escaped when rendered
    mark: str = "✓"
    op: int | None = None


def _data(*parts) -> str | None:
    data = ":".join(str(p) for p in parts)
    return data if len(data.encode()) <= 64 else None


def _button(label: str, *parts) -> tuple[str, str] | None:
    data = _data(*parts)
    return (label, data) if data else None


def _rows(buttons, per_row: int) -> list[list[tuple[str, str]]]:
    buttons = [b for b in buttons if b]
    return [buttons[i : i + per_row] for i in range(0, len(buttons), per_row)]


def _value(key: str, form: str, day) -> str:
    v = metrics.value(key, day)
    return "—" if v is None else f"<b>{fmt.value(form, v)}</b>"


def _today():
    return days.today(AppSettings.load())


def _trackers(kind: str | None = None):
    qs = Tracker.objects.filter(is_active=True)
    return list(qs.filter(kind=kind) if kind else qs)


def _habit_count(day) -> tuple[int, int]:
    habits = _trackers("habit")
    done = Entry.objects.filter(day=day, tracker__in=habits, value__gte=1).values("tracker").distinct().count()
    return done, len(habits)


def _spending_on() -> bool:
    return ExpenseCategory.objects.filter(is_active=True).exists()


def summary(intent, settings) -> str:
    """One plain-text line for something just logged, with today's running
    total for counters: "Coffee +1 · 3 today"."""
    text = describe(intent, settings)
    if isinstance(intent, TrackerLog):
        tracker = logbook.resolve_tracker(intent.tracker)
        if tracker.kind == Tracker.Kind.COUNTER:
            day = intent.day or days.today(settings)
            total = metrics.value(f"tracker:{tracker.slug}", day)
            text += f" · {fmt.number(total or 0)} {'today' if not intent.day else 'that day'}"
    return text


# --- Screens ----------------------------------------------------------------


def _bar(done: int, total: int, width: int = 10) -> str:
    filled = round(done / total * width) if total else width
    return "▰" * filled + "▱" * (width - filled)


def _item_icon(key: str, trackers: dict) -> str:
    if key == "sleep.duration":
        return "😴"
    if key == "expenses.total":
        return "💸"
    t = trackers.get(key.removeprefix("tracker:"))
    return icon(t) if t else "•"


def _shown(key: str, day) -> str | None:
    """A logged value for `key` on `day`, formatted; None when not logged."""
    if key == "expenses.total":
        if metrics.spending_unlogged(day):
            return None
        total = metrics.value(key, day)
        return fmt.money(total) if total else "nothing spent"
    v = metrics.value(key, day)
    if v is None:
        return None
    m = metrics.get(key)
    if m.kind == "habit":
        return "done" if v >= 1 else "not done"
    return fmt.value(m.fmt, v)


def _names(keys, trackers) -> list[str]:
    out = []
    for key in keys:
        if key == "sleep.duration":
            out.append("Sleep")
        elif key == "expenses.total":
            out.append("Spending")
        elif t := trackers.get(key.removeprefix("tracker:")):
            out.append(t.name)
    return out


def _all_trackers() -> dict:
    return {t.slug: t for t in _trackers()}


def home(arg=""):
    day = _today()
    trackers = _all_trackers()
    keys = metrics.daily_list()
    missing = metrics.unlogged(day, keys)
    done = len(keys) - len(missing)
    lines = [f"<b>{day:%A}, {day:%B} {day.day}</b>"]
    if keys:
        lines.append(f"{_bar(done, len(keys))} {done} of {len(keys)} logged")
    lines.append("")
    for key in keys:
        if key not in missing:
            lines.append(f"{_item_icon(key, trackers)} {escape(_names([key], trackers)[0])} <b>{escape(_shown(key, day) or '')}</b>")
    also = [f"{icon(t)} {escape(t.name)} {escape(v)}" for t in trackers.values()
            if f"tracker:{t.slug}" not in keys and (v := _shown(f"tracker:{t.slug}", day))]
    minutes = metrics.value("exercise.minutes", day)
    if minutes:
        also.append(f"🏋️ Exercise {fmt.minutes(minutes)}")
    if also:
        lines.append("<i>Also: " + " · ".join(also) + "</i>")
    if lines[-1]:
        lines.append("")
    if not keys:
        lines.append("Your daily list is empty. Pick what you want to log every day under <b>My daily list</b>.")
    elif missing:
        lines.append(f"<i>Still to log: {escape(', '.join(_names(missing, trackers)))}</i>")
    else:
        lines.append("🎉 Everything on your daily list is logged.")

    rows = []
    if keys:
        rows.append([(f"▶️ Log today · {len(missing)} left", "v:ci") if missing else ("✅ Today is logged", "v:ci")])
    yesterday = metrics.unlogged(day - timedelta(days=1), keys)
    if yesterday:
        rows.append([(f"↩️ Finish yesterday · {len(yesterday)} left", "v:ci.y")])
    counters = [trackers[k.removeprefix("tracker:")] for k in keys
                if k.startswith("tracker:") and trackers.get(k.removeprefix("tracker:"))
                and trackers[k.removeprefix("tracker:")].kind == "counter"]
    rows += _rows([_button(f"{icon(t)} {t.name} +1", "l", "home", t.slug) for t in counters], 3)
    rows.append([("➕ Log something else", "v:other")])
    rows.append([("⚙️ My daily list", "v:daily"), ("🎯 My habits", "v:hb")])
    rows.append([("📈 Week", "v:week"), ("💬 Ask", "p:ask"), ("❔ Help", "v:help")])
    return "\n".join(lines), rows


# --- Check-in: one question at a time ---------------------------------------------------


def _checkin_arg(arg: str) -> tuple[bool, int, bool]:
    """"y2s" -> (yesterday, skipped 2, stay on spending)."""
    yesterday = arg.startswith("y")
    rest = arg.lstrip("ty")
    stay = rest.endswith("s")
    digits = rest.rstrip("s")
    return yesterday, int(digits) if digits.isdigit() else 0, stay


def _usual_sleep() -> tuple[str, str] | None:
    return metrics.usual_night()


def _presets() -> list[tuple[str, str]]:
    """Frequent recent purchases (recurring bills left out): (label, grammar)."""
    from collections import Counter

    day = _today()
    recent = (Expense.objects.filter(day__gte=day - timedelta(days=60), recurring__isnull=True)
              .select_related("category").order_by("-occurred_at")[:200])
    counts = Counter((e.category.slug, e.category.name, e.amount, e.currency) for e in recent)
    settings = AppSettings.load()
    out = []
    for (slug, name, amount, currency), _ in counts.most_common(3):
        cur = "" if currency == settings.default_currency else f" {currency}"
        out.append((f"{name} {fmt.money(amount, currency)}", f"spent {amount.normalize():f}{cur} {slug}"))
    return out


def card(key: str, day, back: str) -> tuple[str, list]:
    """The question for one item and its one-tap answers. Answers log with
    the grammar and then show `back`."""
    yesterday = day != _today()
    when = "yesterday " if yesterday else ""
    tag = f"@{back}"
    rows = []
    if key == "sleep.duration":
        text = f"😴 <b>How did you sleep{' the night before' if yesterday else ' last night'}?</b>"
        return text, _sleep_time_rows(when, f"nt.{'y' if yesterday else 't'}c")
    if key == "expenses.total":
        return _spend_card(day, back, stay=False)
    tracker = Tracker.objects.get(slug=key.removeprefix("tracker:"))
    name = escape(tracker.name)
    current = _shown(key, day)
    now = f"\n<i>So far: {escape(current)}</i>" if current else ""
    slug = tracker.slug
    if tracker.kind == "scale":
        lo, hi = int(tracker.min_value or 1), int(tracker.max_value or 5)
        text = f"{icon(tracker)} <b>{name}{': how are you feeling?' if slug == 'mood' else '?'}</b>\n<i>{lo} low · {hi} high</i>"
        rows += _rows([_button(str(n), "l", back, f"{when}{slug} {n}") for n in range(lo, hi + 1)], 6)
    elif tracker.kind == "counter":
        text = f"{icon(tracker)} <b>{name} {'that day' if yesterday else 'today'}?</b>"
        rows += _rows([_button("None", "l", back, f"{when}{slug} 0"),
                       *(_button(str(n), "l", back, f"{when}{slug} ={n}") for n in (1, 2, 3, 4))], 5)
    elif tracker.kind == "habit":
        text = f"{icon(tracker)} <b>{name}?</b>"
        rows.append([b for b in [_button("✓ Did it", "l", back, f"{when}{slug}"),
                                 _button("✗ Didn't", "l", back, f"{when}{slug} no")] if b])
    else:
        text = f"{icon(tracker)} <b>{name}?</b>"
        rows += _rows([_button(label, "l", back, f"{when}{slug} {length}")
                       for label, length in (("30m", "30m"), ("1h", "1h"), ("2h", "2h"), ("3h", "3h"))], 4)
        rows.append([b for b in [_button("✏️ Other…", "p", f"track.{slug}{tag}")] if b])
    return text + now, rows


def _spend_card(day, back: str, stay: bool) -> tuple[str, list]:
    when = "yesterday " if day != _today() else ""
    total = metrics.value("expenses.total", day)
    after = back if back.endswith("s") or not back.startswith("ci.") else back + "s"
    rows = []
    if stay and total:
        text = f"💸 <b>Spent {fmt.money(total)} so far.</b> Anything else?"
    else:
        text = "💸 <b>Did you spend anything?</b>\n<i>Your usual purchases are one tap.</i>"
        rows.append([b for b in [_button("🙅 Nothing spent", "l", back.rstrip("s"), f"{when}nothing spent")] if b])
    rows += [[b] for b in (_button(label, "l", after, f"{when}{text_}") for label, text_ in _presets()) if b]
    rows.append([b for b in [_button("✏️ Other amount…", "p", f"spendany@{after}")] if b])
    if stay and total:
        rows.append([("That's all ›", f"v:{back.rstrip('s')}")])
    return text, rows


def checkin(arg=""):
    yesterday, skipped, stay = _checkin_arg(arg)
    day = _today() - timedelta(days=1) if yesterday else _today()
    prefix = "y" if yesterday else "t"
    trackers = _all_trackers()
    keys = metrics.daily_list()
    missing = metrics.unlogged(day, keys)
    done = len(keys) - len(missing)
    title = f"Yesterday · {day:%a} {day:%b} {day.day}" if yesterday else "Today"
    head = f"<b>{title}</b> · {_bar(done, len(keys))} {done} of {len(keys)}\n\n"
    if stay:
        text, rows = _spend_card(day, f"ci.{prefix}{skipped}", stay=True)
    elif skipped < len(missing):
        text, rows = card(missing[skipped], day, f"ci.{prefix}{skipped}")
        rows.append([("Skip ›", f"v:ci.{prefix}{skipped + 1}"), ("Done for now", "v:home")])
        return head + text, rows
    else:
        return _checkin_end(day, yesterday, keys, missing, trackers)
    rows.append([("Done for now", "v:home")])
    return head + text, rows


def _checkin_end(day, yesterday, keys, missing, trackers):
    rows = []
    if not keys:
        return ("<b>Your daily list is empty</b>\n\nPick what you want to log every day.",
                [[("⚙️ My daily list", "v:daily")]])
    lines = []
    for key in keys:
        shown = _shown(key, day)
        lines.append(f"{_item_icon(key, trackers)} {escape(_names([key], trackers)[0])} "
                     + (f"<b>{escape(shown)}</b>" if shown else "— skipped"))
    when = "Yesterday" if yesterday else "Today"
    if missing:
        text = "<b>That's everything for now</b>\n\n" + "\n".join(lines)
        rows.append([(f"🔁 Ask the {len(missing)} skipped again", f"v:ci.{'y' if yesterday else 't'}")])
    else:
        text = f"🎉 <b>{when} is logged</b>\n\n" + "\n".join(lines)
    if not yesterday:
        left = metrics.unlogged(day - timedelta(days=1), keys)
        if left:
            rows.append([(f"↩️ Finish yesterday · {len(left)} left", "v:ci.y")])
    return text, rows


# --- Log something else, and one item at a time -----------------------------------------------


def other(arg=""):
    day = _today()
    daily = set(metrics.daily_list())

    def label(key, name, mark):
        logged = "✓ " if _shown(key, day) is not None else ""
        return f"{logged}{mark} {name}{' ★' if key in daily else ''}"

    buttons = [(label("sleep.duration", "Sleep", "😴"), "v:sleep")]
    for t in _trackers():
        buttons.append(_button(label(f"tracker:{t.slug}", t.name, icon(t)), "v", f"item.{t.slug}"))
    if _spending_on():
        buttons.append((label("expenses.total", "Spending", "💸"), "v:spend"))
    buttons.append(("🏋️ Workout", "v:gym"))
    rows = _rows(buttons, 2)
    rows.append([("📝 Note", "p:note"), ("🏷 Tag the day", "p:tag")])
    rows.append([("🧠 Weekly review", "v:review")])
    text = ("<b>Log something else</b>\n<i>Everything you track. ✓ logged today · ★ on your daily list.</i>\n\n"
            "You can also just type, e.g. <code>2 coffees, spent 12 groceries lunch</code>.")
    return text, rows


def item(arg=""):
    tracker = Tracker.objects.filter(slug=arg, is_active=True).first()
    if tracker is None:
        return other()
    text, rows = card(f"tracker:{tracker.slug}", _today(), "other")
    return "<b>Today</b>\n\n" + text, rows


# --- My daily list ---------------------------------------------------------------------


REMINDER_TIMES = ("20", "21", "22")


def daily_list(arg=""):
    s = AppSettings.load()
    items = daily_items()
    on = sum(1 for i in items if i["on"])
    reminder = f"{s.reminder_time:%H:%M}" if s.reminder_enabled else "off"
    text = (f"<b>My daily list</b> · {on} {'thing' if on == 1 else 'things'}\n\n"
            "Pick what you want to log every day. Check-in, Home and the evening reminder ask only about "
            "these; the web app shows only these as missing. Everything else stays under "
            "“Log something else”, or just type it.\n\n"
            f"⏰ Evening reminder: <b>{reminder}</b>")
    trackers = _all_trackers()
    rows = _rows([_button(f"{'✅' if i['on'] else '⬜'} {_item_icon(i['key'], trackers)} {i['name']}", "t", i["key"])
                  for i in items], 2)
    current = s.reminder_time.strftime("%H") if s.reminder_enabled and s.reminder_time.minute == 0 else None
    rows.append([(f"{'• ' if current == h else ''}⏰ {h}:00", f"t:rem.{h}") for h in REMINDER_TIMES]
                + [(f"{'• ' if not s.reminder_enabled else ''}Off", "t:rem.off")])
    return text, rows


def rate(arg=""):
    day = _today()
    lines, rows = ["<b>How are you feeling?</b>", ""], []
    for t in _trackers("scale"):
        current = metrics.value(f"tracker:{t.slug}", day)
        lines.append(f"{icon(t)} {escape(t.name)}: {'—' if current is None else f'<b>{fmt.number(current)}</b>'}")
        lo, hi = int(t.min_value or 1), int(t.max_value or 5)
        labels = [f"• {n} •" if current == n else str(n) for n in range(lo, hi + 1)]
        labels[0] = f"{icon(t)} {labels[0]}"
        rows += _rows([_button(label, "l", "rate", f"{t.slug} {n}") for label, n in zip(labels, range(lo, hi + 1))], 6)
    if not rows:
        lines.append("No scale trackers. Add one in the app under Settings → Trackers.")
    return "\n".join(lines), rows


def habits(arg=""):
    day = _today()
    logged = dict(Entry.objects.filter(day=day, tracker__kind="habit").values_list("tracker__slug", "value"))
    lines, rows = [], []
    for t in _trackers("habit"):
        value = logged.get(t.slug)
        mark = "⬜" if value is None else "✅" if value >= 1 else "❌"
        current, _ = metrics.habit_streaks(t, day)
        streak = f" · 🔥 {current}" if current > 1 else ""
        lines.append(f"{mark} {escape(t.name)}{streak}")
        rows.append([b for b in [_button(f"{mark} {t.name}{streak}", "h", t.slug)] if b])
    if not lines:
        return ("<b>Habits</b>\n\nNo habits yet. Add boxing, tennis, climbing or anything else you want to keep up.",
                [[("➕ New habit", "v:hbn")]])
    done, total = _habit_count(day)
    rows.append([("🎯 Manage habits", "v:hb")])
    return f"<b>Habits today · {done} of {total}</b>\n<i>Tap to mark done; tap again for not done.</i>", rows


# --- My habits: add, change, pause, delete ----------------------------------------------

OFTEN = (1, 2, 3, 4, 5, 6)


def _often_rows(slug: str, current: int | None, suffix: str = "") -> list:
    current = current or 7
    mark = lambda n, label: f"• {label}" if n == current and not suffix else label
    every = _button(mark(7, "Every day"), "m", f"f.{slug}.7{suffix}")
    weekly = [_button(mark(n, f"{n}×"), "m", f"f.{slug}.{n}{suffix}") for n in OFTEN]
    return [[b for b in [every] if b], [b for b in weekly[:3] if b], [b for b in weekly[3:] if b]]


def my_habits(arg=""):
    """Screen "hb" (the list) and "hb.<slug>[.f|.x]" (one habit; .f asks how
    often right after adding; .x asks before deleting)."""
    if arg:
        slug, _, step = arg.partition(".")
        return _habit_screen(slug, step)
    found = habit_config.listed()
    lines = ["<b>🎯 My habits</b>", "<i>★ on your daily list · 🏋️ counts as a workout</i>", ""]
    for t in found:
        if t.is_active:
            marks = (" ★" if t.daily else "") + (" 🏋️" if t.workout else "")
            lines.append(f"{icon(t)} {escape(t.name)} · {habit_config.often(t.weekly_target).lower()}{marks}")
        else:
            lines.append(f"⏸ <s>{escape(t.name)}</s> · paused")
    if not found:
        lines.append("No habits yet.")
    lines += ["", "Tap one to change it, or add a new one."]
    rows = _rows([_button(f"{icon(t) if t.is_active else '⏸'} {t.name}", "v", f"hb.{t.slug}") for t in found], 2)
    rows.append([("➕ New habit", "v:hbn")])
    return "\n".join(lines), rows


def _habit_screen(slug: str, step: str):
    tracker = Tracker.objects.filter(slug=slug, kind="habit").first()
    if tracker is None:
        return my_habits()
    name = escape(tracker.name)
    if step == "f":
        return (f"{icon(tracker)} <b>{name}</b> added.\n\nHow often do you want to do it?\n"
                + "<i>Every day puts it on your daily list; a few times a week keeps it off, with a weekly target.</i>",
                _often_rows(tracker.slug, None, ".n"))
    if step == "x":
        n = habit_config.logged_days(tracker)
        history = f" and its {n} logged day{'s' if n != 1 else ''}" if n else ""
        return (f"🗑 Delete <b>{name}</b>{history}?\n\nThis can't be undone. ⏸ Pause keeps the history.",
                [[("🗑 Yes, delete", f"m:x.{tracker.slug}"), ("Keep it", f"v:hb.{tracker.slug}")]])
    n = habit_config.logged_days(tracker)
    lines = [f"{icon(tracker)} <b>{name}</b>"]
    if tracker.is_active:
        lines.append(habit_config.often(tracker.weekly_target) + (" · counts as a workout" if tracker.workout else ""))
        lines.append("★ On your daily list" if tracker.daily else "Not on your daily list")
        lines.append(f"{n} day{'s' if n != 1 else ''} logged · log it with /{tracker.slug}")
        rows = _often_rows(tracker.slug, tracker.weekly_target)
        rows.append([b for b in [
            _button("☆ Take off daily list" if tracker.daily else "★ Put on daily list", "m", f"d.{tracker.slug}"),
            _button("Not a workout" if tracker.workout else "🏋️ Count as workout", "m", f"w.{tracker.slug}")] if b])
    else:
        lines.append(f"⏸ Paused · {n} day{'s' if n != 1 else ''} of history kept")
        rows = []
    rows.append([b for b in [_button("⏸ Pause" if tracker.is_active else "▶️ Resume", "m", f"p.{tracker.slug}"),
                             _button("🗑 Delete", "v", f"hb.{tracker.slug}.x")] if b])
    return "\n".join(lines), rows


def new_habit(arg=""):
    offers = habit_config.suggestions()[:9]
    rows = _rows([_button(f"{s.icon} {s.name}", "m", f"add.{s.slug}") for s in offers], 3)
    rows.append([("✏️ Type a name", "p:habit")])
    return ("<b>➕ New habit</b>\n\nPick one, or type your own name.\n"
            "<i>You can also send</i> <code>new habit climbing 2 a week</code>"), rows


def add_habit(name: str, per_week: int | None = None) -> Reply:
    """A typed name (or /newhabit, or "new habit …"): add it, then ask how
    often unless that was said."""
    try:
        tracker = habit_config.create(name, per_week=per_week)
    except habit_config.HabitError as e:
        return render("hbn", Flash(str(e), mark="⚠️"))
    if per_week:
        return render("hb", Flash(habit_config.added_message(tracker) + f" · /{tracker.slug} to log"))
    return render(f"hb.{tracker.slug}.f")


def manage(what: str) -> Reply:
    """A tap on My habits (callback "m:<what>")."""
    action, _, rest = what.partition(".")
    if action == "add":
        known = habit_config.suggestion(rest)
        return add_habit(known.name) if known else render("hbn")
    slug, _, arg = rest.partition(".")
    try:
        tracker = habit_config.get(slug)
        if action == "f":
            per_week, _, after_add = arg.partition(".")
            habit_config.set_often(tracker, int(per_week or 0), daily_follows=bool(after_add))
            if after_add:
                return render("hb", Flash(habit_config.added_message(tracker) + f" · /{tracker.slug} to log"))
            message = f"{tracker.name}: {habit_config.often(tracker.weekly_target).lower()}"
        elif action == "d":
            on = habit_config.flip(tracker, "daily")
            message = f"{tracker.name} {'added to' if on else 'removed from'} your daily list"
        elif action == "w":
            on = habit_config.flip(tracker, "workout")
            message = f"{tracker.name} {'counts' if on else 'no longer counts'} as a workout"
        elif action == "p":
            on = habit_config.flip(tracker, "is_active")
            message = f"{tracker.name} is back" if on else f"{tracker.name} paused · history kept"
        elif action == "x":
            removed = habit_config.delete(tracker)
            return render("hb", Flash(f"{tracker.name} deleted with {removed} logged day{'s' if removed != 1 else ''}",
                                      mark="🗑"))
        else:
            return render("hb")
    except (habit_config.HabitError, ValueError) as e:
        return render("hb", Flash(str(e) if isinstance(e, habit_config.HabitError) else "Pick 1 to 7.", mark="⚠️"))
    return render(f"hb.{tracker.slug}", Flash(message))


def _times(n: int) -> str:
    return "once" if n == 1 else "twice" if n == 2 else f"{n} times"


def _sleep_time_rows(when: str, back: str) -> list:
    """Your usual night in one tap, just the hours, or typed times. Answers
    log with the grammar and then show `back` (a night card)."""
    rows = []
    usual = _usual_sleep()
    if usual:
        bed, wake = usual
        rows.append([b for b in [_button(f"🌙 {bed} → {wake} · your usual", "l", back, f"{when}slept {bed}-{wake}")] if b])
    rows += _rows([_button(f"⏱ {h}", "l", back, f"{when}slept {h}") for h in ("6h", "7h", "8h", "9h")], 4)
    rows.append([b for b in [_button("✏️ Other times…", "p", f"sleep@{back}")] if b])
    return rows


def _night_lines(n) -> list[str]:
    """A night in a few lines: asleep, in bed, wake-ups, rested."""
    tz = AppSettings.load().tz
    if n is None or not n.stretches:
        return ["Not logged yet."]
    asleep = ("about " if n.about else "") + fmt.minutes(n.asleep)
    lines = [f"😴 <b>{asleep}</b> asleep",
             f"🌙 {fmt.clock(n.bedtime, tz)} → ☀️ {fmt.clock(n.wake_time, tz)} · {fmt.minutes(n.in_bed)} in bed"]
    if n.wakeups is None:
        lines.append("<i>Woke up in the night? Not answered</i>")
    elif n.wakeups == 0:
        lines.append("Slept through")
    else:
        text = f"Woke {_times(n.wakeups)}"
        if n.awake:
            text += f" · {fmt.minutes(n.awake)} awake"
        if n.breaks:
            text += " (at " + ", ".join(fmt.clock(a, tz) for a, _ in n.breaks) + ")"
        if n.reasons:
            text += " · " + ", ".join(r.lower() for r in n.reasons)
        lines.append(escape(text))
    if n.latency:
        lines.append(f"Took {fmt.minutes(n.latency)} to fall asleep")
    if n.rested:
        lines.append(f"Rested {n.rested}/5")
    return lines


def _last_stretch():
    return SleepSession.objects.filter(wake_time__isnull=False, bedtime__isnull=False).order_by("-wake_time").first()


def sleep(arg=""):
    """Going to bed, awake in the night, back to sleep, up for the day: one
    big button at a time, so it works half asleep."""
    s = AppSettings.load()
    now = timezone.now()
    day = days.today(s)
    open_night = (SleepSession.objects.filter(wake_time__isnull=True, bedtime__isnull=False,
                                              bedtime__gte=now - logbook.OPEN_SESSION_WINDOW)
                  .order_by("-bedtime").first())
    if open_night:
        text = (f"🌙 <b>In bed since {fmt.clock(open_night.bedtime, s.tz)}</b>\n\n"
                "Sleep well. If you wake up in the night, tap 😶 Awake, then 😴 Back to sleep.")
        return text, [[("😶 Awake", "l:sleep:woke")], [("☀️ I'm up for the day", "l:nt.t:woke")]]
    last = _last_stretch()
    if last and now - last.wake_time < logbook.NIGHT_GAP:
        text = f"😶 <b>Up since {fmt.clock(last.wake_time, s.tz)}</b>\n\nGoing back to sleep, or up for the day?"
        return text, [[("😴 Back to sleep", "l:sleep:slept")], [("☀️ Up for the day", "v:nt.tu")]]

    n = metrics.night_summary(day)
    lines = ["<b>Sleep</b>", "", f"<b>Last night</b> · {day:%a} {day:%b} {day.day}", *_night_lines(n)]
    week = [v for v in metrics.series("sleep.duration", day - timedelta(days=6), day).values() if v is not None]
    if week:
        lines += ["", f"7-day average: <b>{fmt.minutes(sum(week) / len(week))}</b> over {len(week)} nights"]
    rows = [[("🌙 Going to bed", "l:sleep:slept")]]
    if n and n.stretches:
        rows.append([("📝 Last night: wake-ups, rested…", "v:nt.t")])
    else:
        rows += _sleep_time_rows("", "nt.t")
    return "\n".join(lines), rows


REST_LABELS = {1: "1 😫", 2: "2", 3: "3", 4: "4", 5: "5 🤩"}
AWAKE_LENGTHS = (("5m", "5m"), ("15m", "15m"), ("30m", "30m"), ("45m", "45m"), ("1h", "1h"), ("1h 30m", "90m"))
REASON_BUTTONS = (("🚽 Bathroom", "bathroom"), ("👶 Kid", "kid"), ("🔊 Noise", "noise"),
                  ("🌀 Couldn't sleep", "restless"), ("🤕 Pain", "pain"), ("• Other", "other"))


def night(arg=""):
    """One night's card: what was logged and the questions still open.
    Screen "nt.<t|y>[c][u][.step]": today's or yesterday's night; c = from the
    check-in (Next goes back to it); u = just got up (asks whether you fell
    back asleep); step w = how many wake-ups, w<n> = how long awake, r = why."""
    head, _, step = arg.partition(".")
    yesterday = head.startswith("y")
    chained = "c" in head
    base = ("y" if yesterday else "t") + ("c" if chained else "")
    me = f"nt.{base}"
    day = _today() - timedelta(days=1) if yesterday else _today()
    when = "yesterday " if yesterday else ""
    s = AppSettings.load()
    n = metrics.night_summary(day)
    title = f"<b>{'The night before yesterday' if yesterday else 'Last night'}</b> · {day:%a} {day:%b} {day.day}"
    rows = []

    def done(text):
        if chained:
            rows.append([("Next ›", f"v:ci.{base[0]}0"), ("Done for now", "v:home")])
        else:
            rows.append([("‹ Sleep", "v:sleep"), ("🏠 Home", "v:home")])
        return text, rows

    if n is None or not n.stretches:
        rows.extend(_sleep_time_rows(when, me))
        return done(f"{title}\n\n😴 <b>How did you sleep?</b>")
    summary = f"{title}\n" + "\n".join(_night_lines(n))

    if step == "w":
        rows.append([("No, slept through", f"l:{me}:{when}slept through")])
        rows += _rows([("Once", f"v:{me}.w1"), ("Twice", f"v:{me}.w2"), ("3", f"v:{me}.w3"), ("4+", f"v:{me}.w4")], 4)
        rows.append([b for b in [_button("Don't remember", "l", me, f"{when}don't remember waking")] if b])
        return done(f"{summary}\n\n<b>How many times did you wake up?</b>")
    if step[:1] == "w" and step[1:].isdigit():
        count = int(step[1:])
        said = "once" if count == 1 else "twice" if count == 2 else f"{count}x"
        rows += _rows([_button(label, "l", f"{me}.r", f"{when}woke {said} {length}") for label, length in AWAKE_LENGTHS], 3)
        rows.append([b for b in [_button("Not sure", "l", f"{me}.r", f"{when}woke {said}")] if b])
        return done(f"{summary}\n\n<b>Roughly how long were you awake, all together?</b>")
    if step == "r":
        rows += _rows([_button(label, "l", me, f"{when}woken by {key}") for label, key in REASON_BUTTONS], 3)
        rows.append([("Skip ›", f"v:{me}")])
        return done(f"{summary}\n\n<b>Anything wake you?</b> <i>(optional)</i>")

    questions = []
    last = n.stretches[-1]
    now = timezone.now()
    if "u" in head and timedelta(minutes=30) <= now - last.wake_time <= timedelta(hours=8):
        # Tapped "Up for the day" long after "Awake": maybe you dropped off again without tapping.
        local_now = now.astimezone(s.tz)
        guesses = []
        for minutes in (20, 45, 75):
            g = last.wake_time + timedelta(minutes=minutes)
            g -= timedelta(minutes=g.minute % 5, seconds=g.second, microseconds=g.microsecond)
            if g < now - timedelta(minutes=15):
                guesses.append(_button(f"~{fmt.clock(g, s.tz)}", "l", me, f"slept {fmt.clock(g, s.tz)}-{local_now:%H:%M}"))
        if guesses:
            questions.append(f"😶 You were up at {fmt.clock(last.wake_time, s.tz)}. <b>Did you fall back asleep?</b>")
            rows += _rows(guesses, 3)
            rows.append([(f"No, up since {fmt.clock(last.wake_time, s.tz)}", f"v:{me}")])
    if not questions and n.wakeups is None:
        questions.append("<b>Did you wake up in the night?</b>")
        rows.append([("No, slept through", f"l:{me}:{when}slept through")])
        rows += _rows([("Once", f"v:{me}.w1"), ("Twice", f"v:{me}.w2"), ("3+", f"v:{me}.w")], 3)
    if not questions:
        change = [("✏️ Wake-ups", f"v:{me}.w")]
        if n.wakeups:
            change.append(("Why?", f"v:{me}.r"))
        rows.append(change)
    rows.append([b for b in (_button(label, "l", me, f"{when}{what} {d}")
                             for label, what, d in (("🌙 −15", "bedtime", "-15m"), ("🌙 +15", "bedtime", "+15m"),
                                                    ("☀️ −15", "up", "-15m"), ("☀️ +15", "up", "+15m"))) if b])
    rows.append([b for b in (_button(f"• {v} •" if n.rested == v else label, "l", me, f"{when}rested {v}")
                             for v, label in REST_LABELS.items()) if b])
    text = summary + "\n\n" + ("\n".join(questions) + "\n" if questions else "")
    text += "<i>Nudge bedtime 🌙 or getting up ☀️ by 15 minutes. How rested do you feel, 1–5?</i>"
    return done(text)


def spend(arg=""):
    day = _today()
    month = Expense.objects.filter(day__gte=day.replace(day=1), day__lte=day).aggregate(t=Sum("amount_base"))["t"]
    lines = ["<b>Spending</b>", "",
             f"Today {_value('expenses.total', 'money', day)} · This month <b>{fmt.money(month or 0)}</b>"]
    budgets = metrics.budgets(day)
    if budgets:
        lines.append("")
        for b in budgets:
            filled = round(b["ratio"] * 8)
            bar = "▰" * filled + "▱" * (8 - filled)
            mark = " ⚠️" if b["over"] else ""
            lines.append(f"{escape(b['category'].name)}  {bar}  {fmt.money(b['spent'])} of {fmt.money(b['budget'])}{mark}")
    recent = Expense.objects.filter(day=day).select_related("category")[:3]
    if recent:
        lines += ["", "<b>Today</b>"]
        lines += [f"• {fmt.money(e.amount, e.currency)} {escape(e.category.name)}"
                  f"{' · ' + escape(e.note) if e.note else ''}" for e in recent]
    lines += ["", "<i>Pick a category, then type the amount.</i>"]
    categories = ExpenseCategory.objects.filter(is_active=True)
    return "\n".join(lines), _rows([_button(c.name, "p", f"spend.{c.slug}") for c in categories], 3)


def gym(arg=""):
    day = _today()
    if arg:
        label = dict(Workout.Type.choices).get(arg, arg.title())
        rows = _rows([_button(f"{n} min", "l", "gym", f"{arg} {n}") for n in WORKOUT_MINUTES], 3)
        rows.append([("✏️ Other length", f"p:gym.{arg}")])
        return f"<b>{WORKOUT_ICONS.get(arg, '🏋️')} {escape(label)}</b>\n\nHow long?", rows
    start = day - timedelta(days=day.weekday())
    week = Workout.objects.filter(day__gte=start, day__lte=day)
    minutes = sum(w.duration_min or 0 for w in week)
    lines = ["<b>Workouts</b>", "", f"This week: <b>{week.count()}</b> · {fmt.minutes(minutes)}"]
    last = Workout.objects.first()
    if last:
        when = "today" if last.day == day else "yesterday" if last.day == day - timedelta(days=1) else f"{last.day:%b} {last.day.day}"
        lines.append(f"Last: {last.get_type_display()}{' · ' + fmt.minutes(last.duration_min) if last.duration_min else ''} · {when}")
    buttons = [_button(f"{WORKOUT_ICONS.get(v, '')} {label}".strip(), "v", f"gym.{v}") for v, label in Workout.Type.choices]
    return "\n".join(lines), _rows(buttons, 3)


def week(arg=""):
    end = _today()
    start, before = end - timedelta(days=6), end - timedelta(days=13)
    first = metrics.first_day()
    lines = [f"<b>Last 7 days</b> · {start:%b} {start.day} – {end:%b} {end.day}", ""]
    for m in metrics.catalog():
        series = metrics.series(m.key, before, end)
        current = {d: v for d, v in series.items() if d >= start}
        previous = metrics.comparable({d: v for d, v in series.items() if d < start}, first)
        now = metrics.aggregate(m, current)
        if now is None:
            lines.append(f"{escape(m.name)} —")
            continue
        logged = sum(1 for v in current.values() if v is not None)
        if m.kind == "habit":
            done = sum(1 for v in current.values() if v is not None and v >= 1)
            lines.append(f"{escape(m.name)} <b>{done} of {logged}</b> days")
            continue
        text = f"{escape(m.name)} <b>{fmt.value(m.agg_fmt, now)}</b> {'total' if m.agg == 'sum' else 'avg'}"
        before_value = metrics.aggregate(m, previous) if previous else None
        if before_value:
            change = float((now - before_value) / before_value)
            if abs(change) >= 0.005:
                text += f" {'▲' if change > 0 else '▼'}{abs(change) * 100:.0f}%"
        lines.append(text)
    lines += ["", "<i>▲▼ compare with the 7 days before.</i>"]
    goals = [g for g in (metrics.goal_progress(g, end) for g in Goal.objects.filter(is_active=True)) if g]
    if goals:
        lines += ["", "<b>Goals</b>"]
        for g in goals:
            m, goal, value = g["metric"], g["goal"], g["value"]
            pending = goal.comparator == Goal.Comparator.AT_LEAST and goal.period != "day"
            mark = "▫️" if value is None else "✅" if g["met"] else "⏳" if pending else "⚠️"
            shown = "not logged" if value is None else f"{fmt.value(m.fmt, value)} of {fmt.value(m.fmt, goal.target)}"
            lines.append(f"{mark} {escape(goal.name)} · {shown}")
    return "\n".join(lines), [[("🧠 Weekly review", "v:review")]]


def help_(arg=""):
    return HELP, []


def review(arg=""):
    text = ("<b>Weekly review</b>\n\nA short write-up of this week so far, from your numbers. "
            "It arrives as its own message so you can keep it.")
    return text, [[("✍️ Write it now", "review")]]


HELP = """<b>How this works</b>

This message is your dashboard. Tap to log; it updates in place.
<b>Log today</b> asks about your daily list one thing at a time. Choose what's on it under <b>My daily list</b>.

<b>Or just type</b>, and I'll show what I understood before saving:
<code>2 coffees, spent 12.5 groceries lunch</code>
<code>yesterday slept 23:30-7:10</code>
<code>slept 11-7, woke twice ~30m</code> · <code>rested 4</code>
<code>legs 60</code> · <code>mood 4</code> · <code>screen 3h20</code>

<b>Commands</b>
/menu — this dashboard at the bottom of the chat
/check — log today, one question at a time
/daily — choose what you log every day
/habits /sleep /spend /gym /week — jump to a screen
/night — last night: wake-ups, how rested
/review — this week's review
/ask how did I sleep this month?
/undo — undo the last thing logged here
/newhabit boxing — track a new habit (or 🎯 My habits on the menu)
Any tracker works as a command too: <code>/coffee 2</code>"""


SCREENS = {"home": home, "rate": rate, "habits": habits, "sleep": sleep, "spend": spend, "gym": gym,
           "ci": checkin, "other": other, "item": item, "daily": daily_list, "week": week, "help": help_,
           "review": review, "nt": night, "hb": my_habits, "hbn": new_habit,
           "check": checkin, "more": other}  # older buttons
# Where Back goes from a screen with an argument / a sub-screen.
PARENT = {"gym": "gym", "review": "other", "item": "other", "hb": "hb", "hbn": "hb"}
NO_NAV = {"ci", "check", "nt"}  # check-in and night cards carry their own way out


def render(screen: str = "home", flash: Flash | None = None) -> Reply:
    name, _, arg = screen.partition(".")
    if name not in SCREENS:
        name, arg, screen = "home", "", "home"
    text, rows = SCREENS[name](arg)
    buttons = []
    if flash:
        text = f"{flash.mark} {escape(flash.text)}\n\n{text}"
        if flash.op:
            buttons.append([b for b in [_button("↩ Undo", "u", screen, flash.op)] if b])
    buttons += rows
    if name not in ("home", *NO_NAV):
        back = PARENT.get(name, "home") if arg or name in ("review", "hbn") else "home"
        nav = [("‹ Back", f"v:{back}")] if back != "home" else []
        buttons.append([*nav, ("🏠 Home", "v:home")])
    return Reply(text, [row for row in buttons if row], toast=f"{flash.mark} {flash.text}"[:190] if flash else "",
                 screen=screen if len(screen) <= 32 else name)


# --- Actions ------------------------------------------------------------------


def log(screen: str, text: str) -> Reply:
    """Save `text` (grammar only: buttons never need Claude) and redraw."""
    parsed = parse(text)
    if not parsed.ok:
        return render(screen, Flash("; ".join(parsed.errors) or "Nothing to log.", mark="⚠️"))
    return apply(screen, parsed.intents, text)


def apply(screen: str, intents, raw_text: str) -> Reply:
    return _apply(screen, intents, raw_text)[0]


def _apply(screen: str, intents, raw_text: str) -> tuple[Reply, bool]:
    try:
        op = logbook.apply(intents, source=SOURCE, raw_text=raw_text)
    except LogError as e:
        return render(screen, Flash(str(e), mark="⚠️")), False
    settings = AppSettings.load()
    return render(screen, Flash(" · ".join(summary(i, settings) for i in intents), op=op.pk)), True


def undo(screen: str, op_id: int) -> Reply:
    op = Operation.objects.filter(pk=op_id).first()
    if op is None or op.undone_at:
        return render(screen, Flash("That was undone already.", mark="↩"))
    try:
        logbook.undo(op)
    except LogError as e:
        return render(screen, Flash(str(e), mark="⚠️"))
    return render(screen, Flash(f"Undone: {op.raw_text}" if op.raw_text else "Undone", mark="↩"))


def toggle_habit(slug: str) -> Reply:
    """Unlogged or not done -> done; done -> not done."""
    try:
        tracker = logbook.resolve_tracker(slug)
    except LogError as e:
        return render("habits", Flash(str(e), mark="⚠️"))
    current = metrics.value(f"tracker:{tracker.slug}", days.today())
    done = not (current is not None and current >= 1)
    op = logbook.apply([TrackerLog(tracker=tracker.slug, value=1 if done else 0)], source=SOURCE,
                       raw_text=f"{tracker.slug}{'' if done else ' no'}")
    return render("habits", Flash(f"{tracker.name}: {'done' if done else 'not done'}", op=op.pk))


def toggle(what: str) -> Reply:
    """A switch on My daily list: an item ("tracker:coffee") or the reminder ("rem.21", "rem.off")."""
    if what.startswith("rem."):
        s = AppSettings.load()
        hour = what.removeprefix("rem.")
        if hour == "off":
            s.reminder_enabled = False
            message = "Evening reminder off"
        elif hour in REMINDER_TIMES:
            from datetime import time

            s.reminder_enabled, s.reminder_time = True, time(int(hour))
            message = f"Evening reminder at {hour}:00"
        else:
            return render("daily")
        s.save(update_fields=["reminder_enabled", "reminder_time"])
        return render("daily", Flash(message, mark="⏰"))
    try:
        name, on = toggle_daily(what)
    except UnknownItem as e:
        return render("daily", Flash(str(e), mark="⚠️"))
    return render("daily", Flash(f"{name} {'added to' if on else 'removed from'} your daily list"))


def undo_last(screen: str = "home") -> Reply:
    op = Operation.objects.filter(source=SOURCE, undone_at__isnull=True).first()
    if op is None:
        return render(screen, Flash("Nothing to undo.", mark="↩"))
    return undo(screen, op.pk)


# --- Questions (typed input) --------------------------------------------------


@dataclass(frozen=True)
class Question:
    text: str  # HTML
    placeholder: str
    screen: str  # shown after the answer is saved


def _parts(key: str) -> tuple[str, str, str]:
    """"track.read@ci.y0" -> ("track", "read", "ci.y0"): the question, its
    argument, and the screen to return to (check-in cards set it)."""
    key, _, back = key.partition("@")
    kind, _, arg = key.partition(".")
    return kind, arg, back


def _for_yesterday(back: str) -> bool:
    return back.startswith(("ci.y", "nt.y"))


def question(key: str) -> Question | None:
    q = _question(key)
    kind, _, back = _parts(key)
    if q is None or not back:
        return q
    text = q.text + ("\n<i>For yesterday.</i>" if _for_yesterday(back) and kind != "sleep" else "")
    return Question(text, q.placeholder, back)


def _question(key: str) -> Question | None:
    kind, arg, back = _parts(key)
    if kind == "spendany":
        return Question("💸 <b>How much, and on what?</b>\n<i>The amount and a category, e.g. 12.50 groceries lunch.</i>",
                        "12.50 groceries lunch", "spend")
    if kind == "spend":
        category = ExpenseCategory.objects.filter(slug=arg, is_active=True).first()
        if category:
            return Question(f"💸 <b>{escape(category.name)}</b> · how much?", "12.50 lunch", "spend")
    elif kind == "track":
        tracker = Tracker.objects.filter(slug=arg, is_active=True).first()
        if tracker:
            hint = "3h20" if tracker.kind == "duration" else "2"
            return Question(f"{icon(tracker)} <b>{escape(tracker.name)}</b> · how much today?", hint, "home")
    elif kind == "gym":
        label = dict(Workout.Type.choices).get(arg)
        if label:
            return Question(f"{WORKOUT_ICONS.get(arg, '🏋️')} <b>{label}</b> · how many minutes?", "50", "gym")
    elif kind == "sleep":
        if _for_yesterday(back):
            return Question("😴 <b>When did you sleep the night before yesterday?</b>\n<i>Bed and wake times, "
                            "like 23:30-7:10 or 11pm till 7. Woke up? Add it: 23-7, woke twice ~30m</i>",
                            "23:30-7:10", "nt.y")
        return Question("😴 <b>When did you sleep?</b>\n<i>Bed and wake times, like 23:30-7:10 or 11pm till 7; "
                        "start with “yesterday” for an earlier night. Woke up? Add it: 23-7, woke twice ~30m</i>",
                        "23:30-7:10", "nt.t")
    elif kind == "note":
        return Question("📝 <b>Note for today</b>", "Felt great after the run", "home")
    elif kind == "tag":
        return Question("🏷 <b>Tag today</b>\n<i>One or more words, e.g. sick travel.</i>", "travel", "home")
    elif kind == "ask":
        return Question("💬 <b>Ask about your data</b>", "How did I sleep this month?", "home")
    elif kind == "habit":
        return Question("🎯 <b>What's the new habit called?</b>\n<i>Just the name, e.g. boxing. "
                        "Add how often if you like: climbing 2 a week.</i>", "Boxing", "hb")
    return None


def grammar_for(key: str, answer: str) -> str:
    """The grammar text an answer stands for: "12.50 lunch" to spend.groceries
    becomes "spent 12.50 groceries lunch"."""
    kind, arg, back = _parts(key)
    answer = " ".join(answer.split())
    if _for_yesterday(back) and not answer.lower().startswith(("yesterday", "today")):
        return "yesterday " + grammar_for(key.partition("@")[0], answer)
    if kind == "spendany":
        return answer if answer.split()[0].lower() in ("spent", "spend", "paid") else f"spent {answer}"
    if kind == "spend":
        amount, _, rest = answer.partition(" ")
        return f"spent {amount} {arg} {rest}".strip()
    if kind == "track":
        return f"{arg} {answer}"
    if kind == "gym":
        return f"{arg} {answer}"
    if kind == "sleep":
        first, _, rest = answer.partition(" ")
        if first.lower() in ("slept", "woke", "bed", "went"):
            return answer
        return f"yesterday slept {rest}" if first.lower() == "yesterday" else f"slept {answer}"
    if kind == "note":
        return f"note {answer}"
    if kind == "tag":
        return "tag " + " ".join(f"#{w.lstrip('#')}" for w in answer.split())
    return answer


def _check(key: str, answer: str) -> str:
    """Answers that need a number must start with one; otherwise the grammar
    would happily log "legs" with no length, or read "a while" as a note."""
    kind, arg, _ = _parts(key)
    first = (answer.split() or [""])[0]
    if kind == "spendany" and first.lower() in ("spent", "spend", "paid"):
        first = (answer.split() + ["", ""])[1]
    if kind in ("spend", "spendany"):
        try:
            Decimal(first.replace(",", "."))
        except ArithmeticError:
            return "Start with the amount, like 12.50 lunch."
    elif kind == "gym" and parse_duration(first) is None:
        return "Send the length in minutes, like 50."
    elif kind == "track":
        tracker = Tracker.objects.filter(slug=arg).first()
        if tracker and tracker.kind == "duration" and parse_duration(answer) is None:
            return "Send a length, like 3h20 or 45m."
    return ""


def answer(key: str, text: str) -> tuple[Reply, bool]:
    """Log the answer to a question. Returns the screen to show and whether
    it was saved (if not, the question stays open)."""
    q = question(key)
    screen = q.screen if q else "home"
    if _parts(key)[0] == "habit":
        name, per_week = habit_config.parse_new(f"new habit {text}") or (text, None)
        reply = add_habit(name, per_week)
        return reply, not reply.toast.startswith("⚠️")
    problem = _check(key, text)
    if problem:
        return render(screen, Flash(problem, mark="⚠️")), False
    parsed = parse(grammar_for(key, text))
    if not parsed.ok:
        return render(screen, Flash("; ".join(parsed.errors) or "I couldn't read that.", mark="⚠️")), False
    return _apply(screen, parsed.intents, text)
