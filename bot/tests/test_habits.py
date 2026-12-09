"""My habits on Telegram: add from a suggestion or by name, how often,
daily list, workout, pause, delete. Screens are plain functions; the typed
paths go end to end through the dispatcher."""

from asgiref.sync import sync_to_async

from bot import screens
from bot.tests.test_bot import chat, deletes, edits, menu, sends  # noqa: F401  (chat is a fixture)
from tracking import logbook
from tracking.logbook import TrackerLog
from tracking.models import Entry, Tracker


def data(reply) -> list[str]:
    return [d for row in reply.buttons for _, d in row]


def test_home_and_habits_lead_to_my_habits():
    assert "v:hb" in data(screens.render("home"))
    assert "v:hb" in data(screens.render("habits"))
    page = screens.render("hb")
    assert page.text.startswith("<b>🎯 My habits</b>") and "🧘 Meditate · every day ★" in page.text
    assert "v:hb.meditate" in data(page) and "v:hbn" in data(page)


def test_adding_a_suggestion_then_how_often():
    new = screens.render("hbn")
    assert "m:add.boxing" in data(new) and "p:habit" in data(new) and "v:hb" in data(new)
    asked = screens.manage("add.boxing")
    assert "🥊 <b>Boxing</b> added" in asked.text and "m:f.boxing.2.n" in data(asked)
    done = screens.manage("f.boxing.7.n")
    t = Tracker.objects.get(slug="boxing")
    assert (t.weekly_target, t.daily, t.workout) == (None, True, True)
    assert done.screen == "hb" and done.text.startswith("✓ 🥊 Boxing added · every day · on your daily list")
    assert "m:add.boxing" not in data(screens.render("hbn"))


def test_one_habits_switches():
    screens.manage("add.tennis")
    page = screens.render("hb.tennis")
    assert "1× a week · counts as a workout" in page.text and "Not on your daily list" in page.text
    assert "• 1×" in [label for row in page.buttons for label, _ in row]
    assert all(len(d.encode()) <= 64 for d in data(page))
    screens.manage("f.tennis.3")
    screens.manage("d.tennis")
    screens.manage("w.tennis")
    t = Tracker.objects.get(slug="tennis")
    assert (t.weekly_target, t.daily, t.workout) == (3, True, False)
    paused = screens.manage("p.tennis")
    assert "paused" in paused.text and not Tracker.objects.get(slug="tennis").is_active
    assert "⏸ <s>Tennis</s> · paused" in screens.render("hb").text
    assert "Tennis" not in screens.render("habits").text  # paused habits can't be ticked
    screens.manage("p.tennis")
    assert Tracker.objects.get(slug="tennis").is_active


def test_delete_asks_first():
    screens.manage("add.climbing")
    logbook.apply([TrackerLog(tracker="climbing", value=1)], source="telegram")
    sure = screens.render("hb.climbing.x")
    assert "Delete <b>Climbing</b> and its 1 logged day?" in sure.text and "m:x.climbing" in data(sure)
    assert Tracker.objects.filter(slug="climbing").exists()
    gone = screens.manage("x.climbing")
    assert gone.text.startswith("🗑 Climbing deleted with 1 logged day")
    assert not Tracker.objects.filter(slug="climbing").exists() and not Entry.objects.exists()
    assert screens.manage("p.climbing").toast.startswith("⚠️ That habit doesn't exist")


def test_a_name_that_exists_says_so():
    reply = screens.add_habit("meditate")
    assert reply.toast.startswith("⚠️ You already track") and reply.screen == "hbn"


async def test_typing_a_new_habit(chat):  # noqa: F811
    calls = await chat.say("new habit climbing 2 a week")
    assert chat.n in deletes(calls)
    assert sends(calls)[0].text.startswith("✓ 🧗 Climbing added · 2× a week · not on your daily list")
    t = await sync_to_async(Tracker.objects.get)(slug="climbing")
    assert t.weekly_target == 2 and t.workout


async def test_newhabit_command_and_the_name_question(chat):  # noqa: F811
    assert sends(await chat.say("/newhabit"))[0].text.startswith("<b>➕ New habit</b>")
    assert "How often" in sends(await chat.say("/newhabit Piano"))[0].text
    panel = await menu(chat, "/newhabit")
    [question] = sends(await chat.press("p:habit", on=panel))
    assert question.reply_markup.force_reply
    calls = await chat.say("cold shower", reply_to=chat.session.sent[-1])
    [edit] = edits(calls)
    assert "🧊 <b>Cold shower</b> added" in edit.text
    assert await sync_to_async(Tracker.objects.filter(slug="coldshower").exists)()
    calls = await chat.say("/coldshower")  # the new habit is a command straight away
    assert sends(calls)[0].text.startswith("✓")
