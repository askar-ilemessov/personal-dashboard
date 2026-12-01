"""The daily list: what someone wants to log every day. Check-in on Telegram,
the missing dots on the web, the Day view's "Fill in", Week's "+ missing"
and the evening reminder ask only about these (`metrics.daily_list`).
Everything else can still be logged; it just never counts as missing.

Keys are metric keys: "sleep.duration", "expenses.total", "tracker:<slug>".
This is configuration, not a logged row, so changes are not undoable."""

from .models import AppSettings, ExpenseCategory, Tracker


class UnknownItem(ValueError):
    pass


def items() -> list[dict]:
    """Everything that can be on the list, in check-in order, with whether it is."""
    s = AppSettings.load()
    out = [{"key": "sleep.duration", "name": "Sleep", "kind": "sleep", "on": s.daily_sleep}]
    out += [{"key": f"tracker:{t.slug}", "name": t.name, "kind": t.kind, "on": t.daily, "slug": t.slug}
            for t in Tracker.objects.filter(is_active=True)]
    if ExpenseCategory.objects.filter(is_active=True).exists():
        out.append({"key": "expenses.total", "name": "Spending", "kind": "spend", "on": s.daily_spending})
    return out


def toggle(key: str) -> tuple[str, bool]:
    """Put an item on the list or take it off. Returns (its name, now on)."""
    if key in ("sleep.duration", "expenses.total"):
        s = AppSettings.load()
        field = "daily_sleep" if key == "sleep.duration" else "daily_spending"
        setattr(s, field, not getattr(s, field))
        s.save(update_fields=[field])
        return ("Sleep" if key == "sleep.duration" else "Spending"), getattr(s, field)
    if key.startswith("tracker:"):
        tracker = Tracker.objects.filter(slug=key.removeprefix("tracker:"), is_active=True).first()
        if tracker:
            tracker.daily = not tracker.daily
            tracker.save(update_fields=["daily"])
            return tracker.name, tracker.daily
    raise UnknownItem("That isn't something you track any more.")
