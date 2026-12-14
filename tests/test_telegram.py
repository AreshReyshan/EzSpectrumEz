from __future__ import annotations

from datetime import timedelta

import pytest

from ezspectrum import db
from ezspectrum.spectrum.client import SpectrumClient
from ezspectrum.telegram_bot import BotRouter, TelegramClient, create_link_code
from ezspectrum.timeutil import now_iso, to_iso, utcnow


class FakeBot:
    def __init__(self):
        self.messages = []
        self.answers = []

    def send(self, chat_id, text, keyboard=None, parse_mode="HTML"):
        self.messages.append({"chat_id": chat_id, "text": text, "keyboard": keyboard})

    def answer_callback(self, callback_id, text="", alert=False):
        self.answers.append({"id": callback_id, "text": text, "alert": alert})

    def get_me(self):
        return {"username": "eztest"}


@pytest.fixture()
def bot():
    return FakeBot()


def router_for(bot, db_path, attendance=None):
    client = TelegramClient("token", transport=object())
    client.send = bot.send  # type: ignore[assignment]
    client.answer_callback = bot.answer_callback  # type: ignore[assignment]
    return BotRouter(client, db_path=db_path, attendance=attendance)


def message(chat_id, text):
    return {"message": {"chat": {"id": chat_id, "first_name": "Test"}, "text": text}}


def test_unlinked_chat_is_refused(db_path, bot):
    router = router_for(bot, db_path)
    router.handle_update(message(99, "/deadlines"))
    assert bot.messages
    assert "not linked" in bot.messages[0]["text"].lower()


def test_start_with_link_code_links_chat(db_path, bot):
    code = create_link_code(db_path)
    router = router_for(bot, db_path)
    router.handle_update(message(99, f"/start {code}"))
    with db.session(db_path) as conn:
        row = conn.execute("SELECT * FROM telegram_chats WHERE chat_id='99'").fetchone()
    assert row is not None
    assert row["active"] == 1
    assert "linked" in bot.messages[0]["text"].lower()


def test_start_without_code_does_not_link(db_path, bot):
    router = router_for(bot, db_path)
    router.handle_update(message(99, "/start"))
    with db.session(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM telegram_chats").fetchone()["n"] == 0
    assert "code" in bot.messages[0]["text"].lower()


def test_deadlines_lists_real_events(db_path, bot, conn):
    from ezspectrum import events as event_store

    event_store.upsert_event(
        conn,
        {
            "source": "spectrum",
            "type": "assignment",
            "ext_id": "a1",
            "course_id": "c1",
            "course_name": "Data Structures",
            "title": "Lab 4 report",
            "due_at": to_iso(utcnow() + timedelta(days=2)),
        },
    )
    code = create_link_code(db_path)
    router = router_for(bot, db_path)
    router.handle_update(message(5, f"/start {code}"))
    router.handle_update(message(5, "/deadlines"))
    assert any("Lab 4 report" in entry["text"] for entry in bot.messages)


def test_courses_command(db_path, bot, conn):
    conn.execute(
        "INSERT INTO courses(id, fullname, shortname, first_seen_at, last_seen_at) VALUES('c1','Data Structures','WIX1002',?,?)",
        (now_iso(), now_iso()),
    )
    code = create_link_code(db_path)
    router = router_for(bot, db_path)
    router.handle_update(message(5, f"/start {code}"))
    router.handle_update(message(5, "/courses"))
    assert any("Data Structures" in entry["text"] for entry in bot.messages)


def test_toggle_changes_settings(db_path, bot, conn):
    from ezspectrum import settings as settings_store

    code = create_link_code(db_path)
    router = router_for(bot, db_path)
    router.handle_update(message(5, f"/start {code}"))
    before = settings_store.get(conn, "attendance_notify")
    router.handle_callback(
        {
            "id": "cb1",
            "data": "toggle:attendance_notify",
            "message": {"chat": {"id": 5}, "message_id": 10},
        }
    )
    with db.session(db_path) as fresh:
        after = settings_store.get(fresh, "attendance_notify")
    assert after is not before


def test_done_callback_completes_event(db_path, bot, conn):
    from ezspectrum import events as event_store

    row = event_store.upsert_event(
        conn,
        {
            "source": "spectrum",
            "type": "assignment",
            "ext_id": "a9",
            "course_id": "c1",
            "title": "Lab 9",
            "due_at": to_iso(utcnow()),
        },
    )
    code = create_link_code(db_path)
    router = router_for(bot, db_path)
    router.handle_update(message(5, f"/start {code}"))
    router.handle_callback({"id": "cb2", "data": f"done:{row['uid']}", "message": {"chat": {"id": 5}}})
    with db.session(db_path) as fresh:
        event = event_store.get(fresh, row["uid"])
    assert event["completed_at"] is not None
    assert any("done" in answer["text"].lower() for answer in bot.answers)


def test_attendance_callback_asks_for_confirmation(db_path, bot, conn):
    conn.execute(
        """INSERT INTO attendance_sessions(uid, course_id, course_name, name, url, status,
               submission_status, first_seen_at, last_seen_at, raw)
           VALUES('att-9', 'c1', 'Data Structures', 'Week 6', 'http://x', 'open', 'not_submitted', ?, ?, '{}')""",
        (now_iso(), now_iso()),
    )
    session_id = conn.execute("SELECT id FROM attendance_sessions").fetchone()["id"]
    service = AttendanceServiceStub()
    code = create_link_code(db_path)
    router = router_for(bot, db_path, attendance=service)
    router.handle_update(message(5, f"/start {code}"))
    router.handle_callback({"id": "cb3", "data": f"attend:{session_id}", "message": {"chat": {"id": 5}}})
    assert service.calls == []
    assert any("Submit attendance?" in entry["text"] for entry in bot.messages)
    assert any(entry["keyboard"] for entry in bot.messages)


class AttendanceServiceStub:
    def __init__(self):
        self.calls = []

    def submit(self, session, *, confirm, password=None, qr=None):
        self.calls.append({"session": session, "confirm": confirm})

        class Result:
            ok = True
            message = "Spectrum confirmed the attendance record"

        return Result()


def test_linking_a_chat_discards_the_backlog(db_path, bot, conn):
    from ezspectrum import notifications as engine
    from ezspectrum.timeutil import to_iso, utcnow

    conn.execute(
        "INSERT INTO notifications(dedupe_key, category, title, body, scheduled_for, status, created_at) "
        "VALUES('due:old:1d:r1','due','Old','⏰ missed reminder',?,'pending',?)",
        (to_iso(utcnow() - timedelta(hours=3)), now_iso()),
    )
    code = create_link_code(db_path)
    router = router_for(bot, db_path)
    router.handle_update(message(7, f"/start {code}"))
    with db.session(db_path) as fresh:
        row = fresh.execute("SELECT status FROM notifications WHERE dedupe_key='due:old:1d:r1'").fetchone()
        assert row["status"] == "expired"
        assert engine.dispatch(fresh, bot)["sent"] == 0


def test_after_linking_new_reminders_still_send(db_path, bot, conn):
    from ezspectrum import notifications as engine
    from ezspectrum.timeutil import to_iso, utcnow

    code = create_link_code(db_path)
    router = router_for(bot, db_path)
    router.handle_update(message(7, f"/start {code}"))
    with db.session(db_path) as fresh:
        fresh.execute(
            "INSERT INTO notifications(dedupe_key, category, title, body, scheduled_for, status, created_at) "
            "VALUES('due:new:1d:r1','due','New','⏰ fresh reminder',?,'pending',?)",
            (to_iso(utcnow() - timedelta(minutes=1)), now_iso()),
        )
        result = engine.dispatch(fresh, bot)
    assert result["sent"] == 1
    assert any("fresh reminder" in entry["text"] for entry in bot.messages)
