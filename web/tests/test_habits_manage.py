"""Manage habits on the web (/habits/manage/) and "new habit …" in the palette."""

import json

import pytest

from tracking import logbook
from tracking.logbook import TrackerLog
from tracking.models import Entry, Tracker
from tracking.owner import acting_as


@pytest.fixture
def client(client, owner):
    client.force_login(owner)
    return client


def events(response):
    return json.loads(response["HX-Trigger"])


def test_the_page_lists_habits_and_suggestions(client):
    page = client.get("/habits/manage/").content.decode()
    assert "Meditate" in page and '"slug": "boxing"' in page and "+ New habit" in page
    assert "/habits/manage/" in client.get("/habits/").content.decode()


def test_adding_a_habit(client):
    ev = events(client.post("/habits/manage/new/", {"name": "Boxing", "icon": "🥊", "often": "2", "workout": "1",
                                                     "daily": "0"}))
    assert ev["toast"]["message"].startswith("🥊 Boxing added · 2× a week · not on your daily list") and "refresh" in ev
    t = Tracker.objects.get(slug="boxing")
    assert (t.weekly_target, t.workout, t.daily, t.icon) == (2, True, False, "🥊")
    again = events(client.post("/habits/manage/new/", {"name": "boxing"}))
    assert again["toast"]["error"] and "already track" in again["toast"]["message"]


def test_changing_pausing_and_deleting(client):
    t = Tracker.objects.get(slug="meditate")
    url = f"/habits/manage/{t.pk}"
    client.post(f"{url}/often/", {"often": "3"})
    client.post(f"{url}/daily/")
    client.post(f"{url}/workout/")
    t.refresh_from_db()
    assert (t.weekly_target, t.daily, t.workout) == (3, False, True)
    assert "paused" in events(client.post(f"{url}/pause/"))["toast"]["message"]
    assert "Paused" in client.get("/habits/manage/").content.decode()
    logbook.apply([TrackerLog(tracker="read", value=1)], source="web")
    read = Tracker.objects.get(slug="read")
    refused = events(client.post(f"/habits/manage/{read.pk}/delete/"))
    assert refused["toast"]["error"] and Tracker.objects.filter(slug="read").exists()
    done = events(client.post(f"/habits/manage/{read.pk}/delete/", {"confirm": "yes"}))
    assert done["toast"]["message"] == "Read 20 min deleted, with 1 logged day."
    assert not Entry.objects.exists()
    assert events(client.post(f"{url}/rename/"))["toast"]["error"]


def test_only_habits_can_be_managed(client):
    coffee = Tracker.objects.get(slug="coffee")
    assert client.post(f"/habits/manage/{coffee.pk}/delete/", {"confirm": "yes"}).status_code == 404


def test_someone_elses_habit_is_out_of_reach(client, django_user_model):
    other = django_user_model.objects.create_user("other")
    with acting_as(other):
        theirs = Tracker.objects.get(slug="meditate")
    assert client.post(f"/habits/manage/{theirs.pk}/delete/", {"confirm": "yes"}).status_code == 404
    assert client.post(f"/habits/manage/{theirs.pk}/pause/").status_code == 404
    with acting_as(other):
        assert Tracker.objects.get(slug="meditate").is_active


def test_new_habit_from_the_palette(client):
    preview = client.post("/palette/parse/", {"text": "new habit climbing 2 a week"}).content.decode()
    assert "Add the habit “Climbing” · 2× a week" in preview
    ev = events(client.post("/palette/confirm/", {"text": "new habit climbing 2 a week"}))
    assert ev["toast"]["message"].startswith("🧗 Climbing added") and "palette-close" in ev
    assert Tracker.objects.get(slug="climbing").weekly_target == 2
