# EzSpectrumEz

Academic automation assistant for Universiti Malaya students. It watches Spectrum (UM's Moodle) in the background, keeps attendance sessions, deadlines, quizzes, exams and announcements in one place, and only pings you on Telegram when something actually needs you.

Local-first: the server binds to `127.0.0.1`, the database is SQLite on your machine, and Spectrum/Telegram credentials are encrypted at rest.

![Dashboard](docs/dashboard.png)

## What is implemented

| Area | State |
|---|---|
| Spectrum REST collection (courses, assignments, quizzes, calendar, forums, course contents) | Implemented, unit-tested against Moodle-shaped fixtures |
| Attendance session detection (Attendance plugin pages) | Implemented, unit-tested; needs a session cookie |
| Attendance submission | Implemented with two-step confirmation; never automatic |
| Unified event store, duplicate detection, change tracking | Implemented and tested |
| Calendar (day / week / month), filters, tasks, completion | Implemented |
| Telegram notifications (7d/3d/24h, changes, announcements, materials) | Implemented and tested |
| Telegram commands and inline buttons | Implemented and tested |
| Quiet hours, digest mode, per-category and per-course preferences | Implemented and tested |
| Persistent notification queue with restart recovery and retries | Implemented and tested |
| ICS import/export | Implemented and tested |
| Optional Google Calendar sync | Implemented, off unless you configure OAuth |
| Live run against `spectrum.um.edu.my` | Verified with a real student token: 7 courses, 71 events, 46 announcements, 472 materials, zero collector errors |
| Live attendance submission | **Not exercised** — needs a browser session cookie and an open session the student is attending |

## Quick start

```bash
git clone <this repo> && cd EzSpectrumEz
python -m venv .venv && .venv\Scripts\activate      # Windows
pip install -r requirements.txt
copy .env.example .env                              # then edit
python run.py serve
```

Open <http://127.0.0.1:8000>. The dashboard works immediately: add personal tasks, or import an `.ics` calendar from Spectrum (`Calendar export` in Moodle) to get deadlines on screen before you connect an account.

Useful commands:

```bash
python run.py status            # what is connected, what is stored
python run.py sync              # one Spectrum sync, then exit
python run.py link-code         # code to link your Telegram chat
python run.py notify-test       # send a test message
python run.py init-db           # create/migrate the SQLite schema
```

## Connecting Spectrum

Two credential modes, both entered in **Settings → Spectrum connection** (stored encrypted, never logged):

**Web-service token (preferred).** Unlocks the documented Moodle Mobile API this app uses:
`core_webservice_get_site_info`, `core_enrol_get_users_courses`, `mod_assign_get_assignments`, `mod_quiz_get_quizzes_by_courses`, `core_calendar_get_action_events_by_timesort`, `mod_forum_get_forums_by_courses`, `mod_forum_get_forum_discussions`, `core_course_get_contents`.
UM's login is SSO, so a token normally comes from the Spectrum mobile app's web-service configuration rather than `/login/token.php`. If your account cannot issue one, use cookie mode.

**Session cookie.** Log in to Spectrum in your browser, copy the `MoodleSession` cookie value from DevTools → Application → Cookies, and paste it in. Cookie mode reads the course pages and the Attendance plugin (which has no web service). Sessions expire; the app reports "session expired" instead of silently returning empty data.

Only the features supported by the credential you provide are attempted — the dashboard tells you which mode is active and what failed.

## Telegram

EzSpectrumEz reuses the bot this project already used. Set `TELEGRAM_BOT_TOKEN` in `.env`; do not create a second bot.

- Generate a link code in **Settings → Telegram**, then send `/start CODE` to the bot. Codes are single-use and expire after 15 minutes. Allow-listed chat ids (`TELEGRAM_ALLOWED_CHAT_IDS`) link automatically.
- Commands: `/today`, `/week`, `/deadlines`, `/calendar`, `/attendance`, `/courses`, `/settings`, `/help`.
- Only one process may poll a bot token. If the Hermes gateway already owns it, set `TELEGRAM_SEND_ONLY=1` (outgoing messages still work, commands are handled elsewhere), or stop the other poller. A 409 conflict is logged explicitly.

## Attendance rules

- Monitoring runs in the background and records every session it sees, whether or not notifications are enabled.
- **Attendance notifications are OFF by default.** Monitoring does not depend on them.
- **Nothing is submitted automatically.** Every submission is a single request triggered by two explicit taps ("Submit attendance…" → "I confirm I am physically attending" → "Confirm and submit"), and it only runs while the session is open.
- Submissions go through the Attendance plugin's own form (`attendance.php` with `sessid` + `sesskey`). If Spectrum does not expose a self-record form (QR, password or manual roll call), the app says so instead of guessing.
- The result is whatever Spectrum returned: confirmed only on a success marker, otherwise `unconfirmed`/`failed` with the page excerpt.

## Notifications

Default policy: 7 days, 3 days and 24 hours before a deadline; immediate alert on a changed date, a newly published activity or a new announcement. New materials are summarised once per course per day. Missed reminder windows are never replayed — if the app was offline for the 7-day window you get at most one "due soon" alert, not a backlog. All categories are individually switchable, per course as well, with quiet hours (23:00–07:00 by default) and an optional daily digest.

Delivery is a persistent queue in SQLite: each notification has a stable de-duplication key, failed attempts back off, and pending rows survive restarts (`resume()` runs at startup). Times are stored in UTC and rendered in `Asia/Kuala_Lumpur`.

## Architecture

```
ezspectrum/
  config.py        environment + paths
  db.py            SQLite schema, WAL connections
  settings.py      validated preferences and defaults
  events.py        unified event store, dedupe, change tracking
  notifications.py plan → queue → dispatch, quiet hours, digest, retries
  services.py      read models shared by the API and the bot
  ics.py           iCalendar import/export
  gcal.py          optional Google Calendar OAuth + sync
  scheduler.py     background sync + notification loop (one thread)
  telegram_bot.py  Bot API client, command router, long-poll thread
  api.py           Flask app: JSON API + dashboard host
  cli.py           python run.py …
  spectrum/
    client.py      auth modes, rate limiting, retries, error mapping
    scraper.py     REST collectors + Attendance HTML parsing
    attendance.py  session inspection and confirmed submission
  web/             dashboard (vanilla JS, no build step)
tools/seed_demo.py explicitly-invoked demo data for UI review
tests/             85 tests; see below
```

Data flow: `scraper → events (dedupe/change) → notifications.plan → queue → telegram`, with `services` reading the same tables for the dashboard. Spectrum failures never block the dashboard, and a partial scrape never cancels events from a collector that failed.

### API surface

`GET /api/health`, `/api/overview`, `/api/events`, `/api/courses`, `/api/attendance`, `/api/announcements`, `/api/materials`, `/api/settings`, `/api/notifications`, `/api/spectrum/status`, `/api/telegram/status`, `/api/sync/status`, `/api/export.ics`
`POST /api/events`, `/api/attendance/<id>/submit`, `/api/import/ics`, `/api/sync`, `/api/spectrum/credentials`, `/api/telegram/link-code`, `/api/notifications/test`
`PATCH /api/events/<uid>`, `/api/settings` · `DELETE /api/events/<uid>`, `/api/spectrum/credentials`

`POST /events` accepts the payload shape the original prototype's "Export for bot" button sent, so that integration keeps working.

## Tests

```bash
python -m pytest
```

85 tests cover duplicate detection, change tracking, notification planning/idempotency/quiet hours/digest/retries/backlog suppression, attendance confirmation gates, ICS round-trip, scraper ingestion and calendar-mirror de-duplication, credential checks and URL joining, read models, API validation, basic-auth gating, and the Telegram command router.

```bash
pip install -r requirements-dev.txt   # runtime deps + pytest
python -m pytest
```

```bash
python tools/seed_demo.py --yes-i-know   # optional: demo data for UI review
```

## Deployment

See [DEPLOY.md](DEPLOY.md). Short version: this needs a long-running process and a
persistent disk, so it does **not** run on Vercel/serverless. Use Docker on a small
VPS (or Fly.io/Railway with a volume), set `EZSPECTRUM_PASSWORD` and put HTTPS in
front. One instance serves one student — friends need their own deployment and their
own Spectrum token.

## Limitations

- **Attendance needs a session cookie.** The Attendance plugin exposes no web service, so cookie mode is required for session detection and submission. The REST collectors are verified against the live site; the attendance HTML parser is verified against synthetic pages only.
- Attendance pages vary by plugin version and course settings. Unrecognised layouts degrade to `status: unknown` rather than invented data.
- Google Calendar sync is implemented (OAuth code exchange, create/patch/delete with a mapping table) but has not been exercised against a live Google project.
- Notifications are sent to every linked chat; multi-user hosting is out of scope. Run it on your own machine.
- The dashboard is served by Flask's development server. For anything beyond localhost use, put it behind a real WSGI server and set `EZSPECTRUM_SECRET_KEY`.

## Privacy

Academic data stays in `data/ezspectrum.db`. Spectrum tokens/cookies and the Google refresh token are encrypted with Fernet when `cryptography` is installed (the key lives in `data/.secret.key`), never written to logs. `.env` and `data/` are git-ignored.

## License

MIT — see [LICENSE](LICENSE).
