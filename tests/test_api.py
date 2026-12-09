from __future__ import annotations

from io import BytesIO

ICS = b"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:test-1@example
SUMMARY:Assignment: Reflection essay
DTSTART:20261218T020000Z
DTEND:20261220T155500Z
LOCATION:WIX1002
END:VEVENT
END:VCALENDAR
"""


def test_health(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    payload = response.get_json()
    assert payload["app"] == "EzSpectrumEz"
    assert payload["spectrum"]["mode"] == "none"
    assert payload["telegram"]["configured"] is False


def test_dashboard_is_served(client):
    response = client.get("/")
    assert response.status_code == 200
    assert b"EzSpectrumEz" in response.data


def test_personal_task_crud(client):
    created = client.post("/api/events", json={"title": "Print lab report", "due_at": "2026-12-15T10:00:00Z"})
    assert created.status_code == 201
    event = created.get_json()["event"]
    assert event["type"] == "personal"

    listed = client.get("/api/events").get_json()["events"]
    assert any(item["uid"] == event["uid"] for item in listed)

    done = client.patch(f"/api/events/{event['uid']}", json={"completed": True})
    assert done.status_code == 200
    assert done.get_json()["event"]["completed_at"] is not None

    deleted = client.delete(f"/api/events/{event['uid']}")
    assert deleted.status_code == 200
    assert client.get("/api/events").get_json()["events"] == []


def test_event_requires_title(client):
    response = client.post("/api/events", json={"due_at": "2026-12-15T10:00:00Z"})
    assert response.status_code == 400


def test_spectrum_events_cannot_be_edited(client, conn):
    from ezspectrum import events as event_store

    row = event_store.upsert_event(conn, {"source": "spectrum", "type": "assignment", "ext_id": "a1", "title": "Lab"})
    response = client.patch(f"/api/events/{row['uid']}", json={"title": "Renamed"})
    assert response.status_code == 403


def test_settings_defaults_match_the_brief(client):
    settings = client.get("/api/settings").get_json()["settings"]
    assert settings["attendance_monitor"] is True
    assert settings["attendance_notify"] is False
    assert settings["timezone"] == "Asia/Kuala_Lumpur"
    assert settings["reminder_offsets"] == [10080, 4320, 1440]


def test_settings_patch_validates_values(client):
    response = client.patch("/api/settings", json={"reminder_offsets": [9999999, 1440, 1440], "quiet_hours_start": "99:99"})
    assert response.status_code == 200
    settings = response.get_json()["settings"]
    assert settings["reminder_offsets"] == [1440]
    assert settings["quiet_hours_start"] == "23:00"


def test_ics_import_and_export(client):
    response = client.post(
        "/api/import/ics",
        data={"file": (BytesIO(ICS), "moodle.ics")},
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    assert response.get_json()["created"] == 1
    events = client.get("/api/events").get_json()["events"]
    assert events[0]["title"] == "Assignment: Reflection essay"
    exported = client.get("/api/export.ics")
    assert exported.status_code == 200
    assert b"BEGIN:VCALENDAR" in exported.data


def test_legacy_events_endpoint(client):
    payload = [
        {
            "title": "Data Structures lecture",
            "start_iso": "2026-12-11T02:00:00+00:00",
            "end_iso": "2026-12-11T04:00:00+00:00",
            "type": "class",
            "location": "DKB",
            "attendance_url": "https://spectrum.um.edu.my/mod/attendance/view.php?id=1",
        }
    ]
    response = client.post("/events", json=payload)
    assert response.status_code == 200
    assert response.get_json()["saved"] == 1
    events = client.get("/api/events").get_json()["events"]
    assert len(events) == 1


def test_overview_shape(client):
    client.post("/api/events", json={"title": "Essay", "due_at": "2026-12-12T10:00:00Z"})
    payload = client.get("/api/overview").get_json()
    assert "counts" in payload
    assert "workload" in payload
    assert len(payload["workload"]) == 7
    assert payload["counts"]["courses"] == 0


def test_attendance_submit_requires_confirmation(client):
    response = client.post("/api/attendance/1/submit", json={})
    assert response.status_code == 403
    assert "confirmation" in response.get_json()["error"]


def test_attendance_submit_unknown_session(client):
    response = client.post("/api/attendance/999/submit", json={"confirm": True})
    assert response.status_code == 404


def test_spectrum_credentials_validation(client):
    response = client.post("/api/spectrum/credentials", json={})
    assert response.status_code == 400


def test_telegram_link_code_flow(client, conn):
    code = client.post("/api/telegram/link-code").get_json()["code"]
    assert len(code) == 6
    from ezspectrum.telegram_bot import consume_link_code

    assert consume_link_code(conn, code) is True
    assert consume_link_code(conn, code) is False


def test_google_unconfigured(client):
    payload = client.get("/api/google/status").get_json()
    assert payload["configured"] is False
    response = client.post("/api/google/sync")
    assert response.status_code == 400
