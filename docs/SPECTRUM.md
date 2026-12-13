# Spectrum integration notes

Everything here is about the *real* constraints of Moodle at `spectrum.um.edu.my`.
Read this before changing the collector.

## Why two credential modes

UM's Spectrum is Moodle behind SSO. That has two consequences:

1. `/login/token.php` (username/password → web-service token) usually refuses SSO
   accounts, so a token has to come from the mobile-app web-service configuration.
2. The Attendance plugin (`mod_attendance`) is a third-party plugin with **no core
   web service**. Even with a token, its sessions cannot be listed over REST.

Therefore:

| Mode | Can read | Cannot read |
|---|---|---|
| `token` | courses, assignments, quizzes, calendar events, forum announcements, course contents (materials) | attendance sessions |
| `cookie` | courses, course pages, attendance sessions and forms | structured assignment/quiz fields |

The app reports this honestly in `GET /api/spectrum/status` and on the dashboard.
Attendance collection is skipped (with a note in `result.stats`) when only a token is
configured.

## Web services used (token mode)

| Function | Purpose | Required capability |
|---|---|---|
| `core_webservice_get_site_info` | userid + site name, verifies the token | `webservice/rest:use` |
| `core_enrol_get_users_courses` | enrolled courses | `moodle/course:viewparticipants` |
| `mod_assign_get_assignments` | assignments, due/cutoff dates, intro | `mod/assign:view` |
| `mod_quiz_get_quizzes_by_courses` | quizzes, open/close windows | `mod/quiz:view` |
| `core_calendar_get_action_events_by_timesort` | calendar events not covered above | `moodle/calendar:manageentries` (read) |
| `mod_forum_get_forums_by_courses` | find the news/announcements forum | `mod/forum:viewdiscussion` |
| `mod_forum_get_forum_discussions` | announcement posts | `mod/forum:viewdiscussion` |
| `core_course_get_contents` | sections, resources, files, attendance module ids | `moodle/course:view` |

A site may disable individual functions. Every collector is wrapped in its own
`try/except SpectrumError`; one disabled function never aborts the scrape, and the
error is stored in `scrape_runs.stats.errors` for the dashboard to show.

## Attendance HTML parsing

Only two pages are touched:

- `GET /mod/attendance/view.php?id=<cmid>` — the session list. Each `attendance.php`
  link yields a `sessid`; the row's date cell and status cell are parsed defensively.
- `GET /mod/attendance/attendance.php?id=<cmid>&sessid=<n>` — the self-record form.
  `sesskey` is read from the page (`M.cfg` or a hidden input), and the presence of a
  `status` field / `studentpassword` / `qr` determines what the UI asks for.

Submission is a single `POST` to that form. Success is only reported when the response
contains a known confirmation string; otherwise it is recorded as `unconfirmed` or
`failed` with a page excerpt. **There is no background submission path anywhere in the
codebase** — `AttendanceService.submit()` refuses to run without `confirm=True`, and no
scheduler calls it.

If a course uses QR codes or manual roll call, Spectrum exposes no self-record form and
the app says so rather than faking success.

## Two live-site quirks worth remembering

- **Arrays are PHP-style.** Moodle's REST endpoint wants `courseids[0]=101&courseids[1]=102`.
  A comma-joined value is accepted syntactically but returns
  `invalidparameter Invalid parameter value detected` from `mod_assign_get_assignments`,
  `mod_quiz_get_quizzes_by_courses` and `mod_forum_get_forums_by_courses`.
- **`core_calendar_get_action_events_by_timesort` caps `limitnum` at 50.** Larger values
  fail with `Limit must be between 1 and 50`. The collector pages through results with
  `timesortfrom` instead.

## Etiquette and failure handling

- Requests are spaced by `SPECTRUM_REQUEST_INTERVAL` (default 1.2 s).
- `429`/`5xx` retry with exponential backoff; `401/403` and login redirects raise
  `AuthExpired` and mark the credential as expired instead of returning empty data.
- A collector that returns nothing does not delete existing rows: `mark_missing()` is
  only applied to the kinds that succeeded, with a non-empty "seen" set.
- Attendance sessions are closed when a published `closes_at` passes, not when a page
  happens to fail.

## Verifying against your account

1. Settings → Spectrum connection → paste a token (or cookie) → **Save & test**.
2. `python run.py sync --attendance` and read the JSON summary.
3. Inspect `scrape_runs` (`sqlite3 data/ezspectrum.db "select * from scrape_runs"`) for
   per-function errors.
4. If a payload shape differs from what the tests assume, the fix belongs in
   `ezspectrum/spectrum/scraper.py` plus a fixture in `tests/` — not in the UI.
