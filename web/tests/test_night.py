"""The night editor and the nights on the Sleep page."""

import json
from datetime import date

import pytest

from conftest import local
from tracking import logbook, metrics
from tracking.logbook import NightLog, SleepLog
from tracking.models import Operation, SleepNight, SleepSession
from tracking.owner import acting_as

D = date(2026, 3, 10)


@pytest.fixture
def client(client, owner):
    client.force_login(owner)
    return client


def events(response):
    return json.loads(response["HX-Trigger"])


def save(client, **night):
    data = {"bed": "23:00", "up": "07:00", "latency": 0, "answered": False, "wakes": [], "reasons": [],
            "rested": None, **night}
    return events(client.post(f"/night/{D}/save/", {"night": json.dumps(data)}))


def test_a_new_night_starts_from_your_usual_times(client):
    page = client.get(f"/night/{D}/").content.decode()
    assert "Not saved yet" in page and '"bed": "23:00"' in page and '"up": "07:00"' in page


def test_saving_a_night_with_wake_ups(client):
    ev = save(client, answered=True, latency=15, rested=3, reasons=["kid"],
              wakes=[{"at": "03:10", "min": 40}, {"at": None, "min": 10}])
    assert ev["toast"]["message"] == "Night saved · 6h 55m asleep" and ev["toast"]["op"] and "refresh" in ev
    n = metrics.night_summary(D)
    assert (n.in_bed, n.asleep, n.wakeups, n.awake, n.latency, n.rested, n.reasons) == (480, 415, 2, 50, 15, 3, ["Kid"])
    assert len(n.stretches) == 2 and n.bedtime == local(2026, 3, 9, 23)
    page = client.get(f"/night/{D}/").content.decode()
    assert '"at": "03:10", "min": 40' in page and '"at": null, "min": 10' in page


def test_saving_again_replaces_and_undo_restores(client):
    save(client, answered=True, wakes=[{"at": "03:00", "min": 30}])
    save(client, bed="22:30", answered=True, wakes=[])
    n = metrics.night_summary(D)
    assert (len(n.stretches), n.wakeups, n.in_bed) == (1, 0, 510)
    logbook.undo(Operation.objects.order_by("-id").first())
    n = metrics.night_summary(D)
    assert (len(n.stretches), n.wakeups, n.in_bed) == (2, 1, 480)


def test_not_sure_how_long_leaves_awake_time_unknown(client):
    save(client, answered=True, wakes=[{"at": None, "min": None}, {"at": None, "min": 20}])
    n = metrics.night_summary(D)
    assert (n.wakeups, n.details.awake_min, n.about) == (2, None, True)


@pytest.mark.parametrize("night, message", [
    ({"up": "22:00"}, "after going to bed"),
    ({"bed": "lunch"}, "isn't a time"),
    ({"answered": True, "wakes": [{"at": "07:30", "min": 20}]}, "inside the night"),
    ({"answered": True, "wakes": [{"at": None, "min": 600}]}, "more time awake"),
    ({"rested": 9}, "between 1 and 5"),
])
def test_impossible_nights_are_a_toast(client, night, message):
    ev = save(client, **night)
    assert ev["toast"]["error"] and message in ev["toast"]["message"]
    assert not SleepSession.objects.exists()


def test_garbage_is_a_toast(client):
    ev = events(client.post(f"/night/{D}/save/", {"night": "[1, 2]"}))
    assert ev["toast"]["error"]


def test_the_sleep_page_shows_nights_and_wake_up_stats(client):
    logbook.apply([SleepLog(bedtime=local(2026, 3, 9, 23), wake_time=local(2026, 3, 10, 7)),
                   NightLog(day=D, wakeups=2, awake_min=30, rested=4)], source="web")
    page = client.get("/sleep/?range=custom&start=2026-03-04&end=2026-03-10").content.decode()
    assert 'href="/night/2026-03-10/"' in page and "7h 30m · 2×" in page
    assert "Wake-ups a night (1 answered)" in page and "4.0 of 5" in page and "94%" in page
    assert page.count('class="unlogged"') == 6  # the other nights: dashed, not zero


def test_home_links_to_the_night(client):
    page = client.get("/").content.decode()
    assert "Set times ›" in page and "/night/" in page


def test_the_editor_only_sees_your_own_night(client, django_user_model):
    other = django_user_model.objects.create_user("other", password="x")
    with acting_as(other):
        logbook.apply([SleepLog(bedtime=local(2026, 3, 9, 21), wake_time=local(2026, 3, 10, 5)),
                       NightLog(day=D, wakeups=4, rested=1)], source="web")
    page = client.get(f"/night/{D}/").content.decode()
    assert "Not saved yet" in page and '"rested": null' in page
    save(client, answered=True, wakes=[])
    with acting_as(other):
        n = metrics.night_summary(D)
        assert (n.wakeups, n.rested, n.bedtime) == (4, 1, local(2026, 3, 9, 21))
    assert SleepNight.all_users.count() == 2
