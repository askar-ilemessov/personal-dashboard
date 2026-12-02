"""Check-in (one question at a time), My daily list and the questions that
come back to the check-in. Plain screen functions, no Telegram."""

from datetime import timedelta

from bot import screens
from parsing.grammar import parse
from tracking import daily, days, logbook, metrics
from tracking.models import AppSettings, Tracker


def data(reply) -> list[str]:
    return [d for row in reply.buttons for _, d in row]


def labels(reply) -> list[str]:
    return [label for row in reply.buttons for label, _ in row]


def tap(data_: str):
    """What the bot does with a callback (bot/handlers.py `tap`)."""
    kind, _, rest = data_.partition(":")
    if kind == "v":
        return screens.render(rest)
    if kind == "l":
        screen, text = rest.split(":", 1)
        return screens.log(screen, text)
    if kind == "t":
        return screens.toggle(rest)
    raise AssertionError(data_)


def log(text: str):
    logbook.apply(parse(text).intents, source="web")


def only(*keys):
    """Keep just `keys` on the daily list."""
    for item in daily.items():
        if item["on"] != (item["key"] in keys):
            daily.toggle(item["key"])


def test_the_daily_list_and_what_is_missing():
    assert metrics.daily_list() == [
        "sleep.duration", "tracker:read", "tracker:meditate", "tracker:vitamins", "tracker:coffee",
        "tracker:mood", "tracker:energy", "expenses.total"]  # alcohol, junk, screen, stretch start off
    assert daily.toggle("tracker:alcohol") == ("Alcohol", True)
    assert daily.toggle("sleep.duration") == ("Sleep", False)
    assert daily.toggle("expenses.total") == ("Spending", False)
    s = AppSettings.load()
    assert not s.daily_sleep and not s.daily_spending
    day = days.today()
    assert "sleep.duration" not in metrics.unlogged(day) and "tracker:alcohol" in metrics.unlogged(day)


def test_check_in_walks_the_missing_items_in_order():
    only("tracker:mood", "tracker:coffee", "tracker:read")
    first = screens.render("ci")
    assert "Read 20 min?" in first.text and "0 of 3" in first.text
    assert data(first) == ["l:ci.t0:read", "l:ci.t0:read no", "v:ci.t1", "v:home"]
    after = tap("l:ci.t0:read no")
    assert after.text.startswith("✓ Read 20 min: not done") and "Coffee today?" in after.text
    assert data(after)[1:7] == ["l:ci.t0:coffee 0", "l:ci.t0:coffee =1", "l:ci.t0:coffee =2", "l:ci.t0:coffee =3",
                                "l:ci.t0:coffee =4", "v:ci.t1"]
    skipped = tap("v:ci.t1")  # Skip coffee
    assert "Mood: how are you feeling?" in skipped.text
    end = tap("l:ci.t1:mood 4")
    assert "That's everything for now" in end.text and "☕ Coffee — skipped" in end.text
    assert ("🔁 Ask the 1 skipped again", "v:ci.t") in end.buttons[1]
    again = tap("v:ci.t")
    assert "Coffee today?" in again.text
    done = tap("l:ci.t0:coffee =2")
    assert "🎉 <b>Today is logged</b>" in done.text and "☕ Coffee <b>2</b>" in done.text
    assert metrics.value("tracker:coffee", days.today()) == 2


def test_check_in_for_yesterday_logs_yesterday():
    only("tracker:mood")
    yesterday = days.today() - timedelta(days=1)
    home = screens.render("home")
    assert ("↩️ Finish yesterday · 1 left", "v:ci.y") in [b for row in home.buttons for b in row]
    card = screens.render("ci.y")
    assert card.text.startswith(f"<b>Yesterday · {yesterday:%a}") and "l:ci.y0:yesterday mood 3" in data(card)
    done = tap("l:ci.y0:yesterday mood 3")
    assert "🎉 <b>Yesterday is logged</b>" in done.text
    assert metrics.value("tracker:mood", yesterday) == 3 and metrics.value("tracker:mood", days.today()) is None
    assert "Finish yesterday" not in str(screens.render("home").buttons)


def test_sleep_offers_your_usual_times():
    only("sleep.duration")
    assert data(screens.render("ci"))[-3:] == ["p:sleep@nt.tc", "v:ci.t1", "v:home"]
    today = days.today()
    for n, (bed, wake) in enumerate([("23:30", "7:10"), ("23:20", "7:00"), ("0:10", "7:40")], start=1):
        log(f"{(today - timedelta(days=n)).isoformat()} slept {bed}-{wake}")
    card = screens.render("ci")
    assert ("🌙 23:30 → 7:10 · your usual", "l:nt.tc:slept 23:30-7:10") in card.buttons[0]
    night = tap("l:nt.tc:slept 23:30-7:10")  # then the night card, with "Next" back to the check-in
    assert "Did you wake up in the night?" in night.text and ("Next ›", "v:ci.t0") in night.buttons[-1]
    assert "🎉" in tap("v:ci.t0").text and metrics.value("sleep.duration", today) == 460


def test_spending_stays_open_after_a_purchase():
    only("expenses.total")
    log("spent 5.25 eating-out coffee")
    log("spent 5.25 eating-out coffee")  # a frequent purchase becomes a preset
    from tracking.models import Expense

    Expense.objects.update(day=days.today() - timedelta(days=3))
    card = screens.render("ci")
    assert "Did you spend anything?" in card.text
    assert data(card)[:3] == ["l:ci.t0:nothing spent", "l:ci.t0s:spent 5.25 eating-out", "p:spendany@ci.t0s"]
    stay = tap("l:ci.t0s:spent 5.25 eating-out")
    assert "Spent $5.25 so far.</b> Anything else?" in stay.text and ("That's all ›", "v:ci.t0") in stay.buttons[-2]
    assert "🎉" in tap("v:ci.t0").text


def test_nothing_spent_is_one_tap():
    only("expenses.total")
    done = tap("l:ci.t0:nothing spent")
    assert done.text.startswith("✓ Nothing spent") and "💸 Spending <b>nothing spent</b>" in done.text
    assert not metrics.spending_unlogged(days.today())


def test_questions_from_a_check_in_come_back_to_it():
    only("tracker:screen", "tracker:mood")
    q = screens.question("track.screen@ci.y0")
    assert q.screen == "ci.y0" and "For yesterday." in q.text
    assert screens.grammar_for("track.screen@ci.y0", "1h 20m") == "yesterday screen 1h 20m"
    assert screens.grammar_for("sleep@ci.y0", "23:00-6:30") == "yesterday slept 23:00-6:30"
    assert screens.grammar_for("spendany@ci.t0s", "12.50 food lunch") == "spent 12.50 food lunch"
    reply, saved = screens.answer("track.screen@ci.y0", "1h 20m")
    assert saved and reply.screen == "ci.y0" and "Mood" in reply.text
    assert metrics.value("tracker:screen", days.today() - timedelta(days=1)) == 80
    reply, saved = screens.answer("spendany@ci.t0s", "lunch")
    assert not saved and "Start with the amount" in reply.text


def test_my_daily_list_screen():
    reply = screens.render("daily")
    assert reply.text.startswith("<b>My daily list</b> · 8 things") and "Evening reminder: <b>21:00</b>" in reply.text
    assert "t:tracker:alcohol" in data(reply) and "⬜ 🍷 Alcohol" in labels(reply)
    assert "• ⏰ 21:00" in labels(reply)
    on = tap("t:tracker:alcohol")
    assert on.text.startswith("✓ Alcohol added to your daily list") and "✅ 🍷 Alcohol" in labels(on)
    assert Tracker.objects.get(slug="alcohol").daily
    assert tap("t:rem.22").text.startswith("⏰ Evening reminder at 22:00")
    s = AppSettings.load()
    assert s.reminder_enabled and s.reminder_time.hour == 22
    tap("t:rem.off")
    assert not AppSettings.load().reminder_enabled and "• Off" in labels(screens.render("daily"))
    assert tap("t:tracker:gone").toast == "⚠️ That isn't something you track any more."


def test_log_something_else_lists_everything():
    log("2 alcohol")
    reply = screens.render("other")
    assert "✓ 🍷 Alcohol" in labels(reply) and "☕ Coffee ★" in labels(reply)
    assert "v:item.alcohol" in data(reply)
    card = screens.render("item.alcohol")
    assert "So far: 2" in card.text and "l:other:alcohol =3" in data(card) and "v:other" in data(card)
    assert all(len(d.encode()) <= 64 for d in data(card))


def test_home_with_an_empty_daily_list():
    only()
    reply = screens.render("home")
    assert "Your daily list is empty" in reply.text and "v:ci" not in data(reply)
