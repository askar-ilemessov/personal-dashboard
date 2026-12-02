"""The night on Telegram: one button at a time during the night, and the
night card's questions in the morning. Plain screen functions; time is
fixed so nothing depends on when the tests run."""

from datetime import datetime, timedelta
from unittest import mock

import pytest

from bot import screens
from tracking import days, metrics
from tracking.models import AppSettings


def data(reply) -> list[str]:
    return [d for row in reply.buttons for _, d in row]


def tap(data_: str):
    kind, _, rest = data_.partition(":")
    if kind == "v":
        return screens.render(rest)
    screen, text = rest.split(":", 1)
    return screens.log(screen, text)


@pytest.fixture
def clock():
    """Set the time of day (today's date, local) with clock.at(h, m)."""
    today = days.today()
    tz = AppSettings.load().tz

    class Clock:
        def at(self, h, m=0, day=0):
            moment = datetime.combine(today + timedelta(days=day), datetime.min.time(), tzinfo=tz).replace(hour=h, minute=m)
            self.patch.return_value = moment
            return moment

    c = Clock()
    with mock.patch("django.utils.timezone.now") as c.patch:
        c.today = today
        yield c


def test_a_night_tapped_as_it_happens(clock):
    clock.at(23, 15, day=-1)
    bed = tap("l:sleep:slept")
    assert "In bed since 23:15" in bed.text and data(bed)[1:3] == ["l:sleep:woke", "l:nt.t:woke"]
    clock.at(3, 10)
    awake = tap("l:sleep:woke")
    assert "Up since 03:10" in awake.text and data(awake)[1:3] == ["l:sleep:slept", "v:nt.tu"]
    clock.at(3, 50)
    assert "In bed since 03:50" in tap("l:sleep:slept").text
    clock.at(7, 5)
    card = tap("l:nt.t:woke")
    n = metrics.night_summary(clock.today)
    assert (n.in_bed, n.asleep, n.wakeups, n.awake) == (470, 430, 1, 40)
    assert "😴 <b>7h 10m</b> asleep" in card.text and "Woke once · 40m awake (at 03:10)" in card.text


def test_up_for_the_day_long_after_awake_asks_if_you_dropped_off(clock):
    clock.at(23, 0, day=-1)
    tap("l:sleep:slept")
    clock.at(3, 0)
    tap("l:sleep:woke")  # never tapped Back to sleep
    clock.at(7, 0)
    card = screens.render("nt.tu")
    assert "You were up at 03:00. <b>Did you fall back asleep?</b>" in card.text
    assert data(card)[:4] == ["l:nt.t:slept 03:20-07:00", "l:nt.t:slept 03:45-07:00", "l:nt.t:slept 04:15-07:00",
                              "v:nt.t"]
    tap("l:nt.t:slept 03:20-07:00")
    n = metrics.night_summary(clock.today)
    assert (n.in_bed, n.wakeups, n.awake) == (480, 1, 20)


def test_morning_questions_wake_ups_length_and_why(clock):
    clock.at(9)
    tap("l:nt.t:slept 23:00-7:00")
    card = screens.render("nt.t")
    assert "Did you wake up in the night?" in card.text
    assert data(card)[:4] == ["l:nt.t:slept through", "v:nt.t.w1", "v:nt.t.w2", "v:nt.t.w"]
    length = tap("v:nt.t.w2")
    assert "how long were you awake" in length.text and "l:nt.t.r:woke twice 30m" in data(length)
    why = tap("l:nt.t.r:woke twice 30m")
    assert "Anything wake you?" in why.text and "l:nt.t:woken by kid" in data(why)
    done = tap("l:nt.t:woken by kid")
    assert "Woke twice · 30m awake · kid" in done.text and "Did you wake up" not in done.text
    assert all(len(d.encode()) <= 64 for d in data(done))


def test_nudges_and_rested(clock):
    clock.at(9)
    tap("l:nt.t:slept 23:00-7:00")
    tap("l:nt.t:bedtime -15m")
    card = tap("l:nt.t:rested 4")
    assert "🌙 22:45 → ☀️ 07:00 · 8h 15m in bed" in card.text and "Rested 4/5" in card.text
    assert ("• 4 •", "l:nt.t:rested 4") in card.buttons[-2]


def test_slept_through_and_dont_remember(clock):
    clock.at(9)
    tap("l:nt.t:slept 23:00-7:00")
    assert "Slept through" in tap("l:nt.t:slept through").text
    assert metrics.value("sleep.wakeups", clock.today) == 0
    tap("l:nt.t:don't remember waking")
    assert metrics.value("sleep.wakeups", clock.today) is None


def test_yesterdays_night_from_the_check_in(clock):
    clock.at(9)
    card = screens.render("nt.yc")
    assert card.text.startswith("<b>The night before yesterday</b>") and "l:nt.yc:yesterday slept 7h" in data(card)
    after = tap("l:nt.yc:yesterday slept 7h")
    assert ("Next ›", "v:ci.y0") in after.buttons[-1] and "l:nt.yc:yesterday slept through" in data(after)
    assert metrics.value("sleep.duration", clock.today - timedelta(days=1)) == 420
    q = screens.question("sleep@nt.yc")
    assert q.screen == "nt.yc" and screens.grammar_for("sleep@nt.yc", "23-7") == "yesterday slept 23-7"
