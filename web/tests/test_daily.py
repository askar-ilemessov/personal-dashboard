"""The daily list on the web: only items on it show as missing (Home, Day,
Week), and Settings → Daily list switches them."""

import json
from datetime import timedelta

import pytest

from tracking import daily, days, metrics
from tracking.models import AppSettings, Tracker
from tracking.owner import acting_as


@pytest.fixture
def client(client, owner):
    client.force_login(owner)
    return client


def events(response):
    return json.loads(response["HX-Trigger"])


def _row(html, name):
    today = html.split('id="today-title"')[1]
    return next(chunk for chunk in today.split('<div class="logrow') if f">{name}</a>" in chunk)


def test_only_the_daily_list_shows_as_missing_on_home(client):
    html = client.get("/").content.decode()
    assert _row(html, "Coffee").startswith(' missing"')  # on the list, not logged
    assert not _row(html, "Alcohol").startswith(' missing"')  # off the list: shown, never missing
    left = html.split('id="left-title"')[1].split('id="today-title"')[0]
    assert ">Coffee<" in left and ">Alcohol<" not in left


def test_settings_switches_the_daily_list(client):
    page = client.get("/settings/").content.decode()
    assert "Daily list" in page and '"key": "tracker:alcohol"' in page
    ev = events(client.post("/settings/daily/", {"key": "tracker:alcohol"}))
    assert ev["toast"]["message"] == "Alcohol is on your daily list."
    assert Tracker.objects.get(slug="alcohol").daily
    ev = events(client.post("/settings/daily/", {"key": "sleep.duration"}))
    assert ev["toast"]["message"].startswith("Sleep is off your daily list.")
    assert not AppSettings.load().daily_sleep and "sleep.duration" not in metrics.daily_list()
    assert events(client.post("/settings/daily/", {"key": "nonsense"}))["toast"]["error"]


def test_day_view_folds_away_what_is_not_daily(client):
    yesterday = days.today() - timedelta(days=1)
    html = client.get(f"/day/{yesterday.isoformat()}/").content.decode()
    fill = html.split('id="fill-title"')[1].split("Not on your daily list")[0]
    assert "0 of 8 logged" in fill and ">Coffee<" in fill and ">Alcohol<" not in fill
    others = html.split("Not on your daily list")[1].split('id="add-title"')[0]
    assert ">Alcohol<" in others and ">Coffee<" not in others


def test_week_cards_ask_only_about_the_daily_list(client):
    for item in daily.items():
        if item["on"] != (item["key"] == "tracker:coffee"):
            daily.toggle(item["key"])
    html = client.get("/week/").content.decode()
    assert "+ Coffee" in html and "+ Sleep" not in html and "+ Spending" not in html


def test_the_daily_list_is_per_account(client, django_user_model):
    other = django_user_model.objects.create_user("friend", password="x")
    with acting_as(other):
        daily.toggle("tracker:coffee")
        daily.toggle("sleep.duration")
        assert "tracker:coffee" not in metrics.daily_list()
    assert "tracker:coffee" in metrics.daily_list() and AppSettings.load().daily_sleep
