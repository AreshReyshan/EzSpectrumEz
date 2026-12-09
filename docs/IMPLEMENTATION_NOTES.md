# Implementation notes

What the brief asked for, where it lives, and how it was verified. Kept short on
purpose — the code is the specification.

| Brief item | Implementation | Verified by |
|---|---|---|
| Rename to EzSpectrumEz | package, dashboard brand, Telegram copy, CLI, README | `tests/test_api.py::test_health`, UI screenshots |
| Background attendance monitoring, silent by default | `scheduler.py` + `spectrum/scraper.py`; `attendance_notify` defaults to `False` | `tests/test_notifications.py::test_attendance_notifications_are_off_by_default`, `test_api.py::test_settings_defaults_match_the_brief` |
| Attendance submission only with confirmation | `spectrum/attendance.py` (`confirm=True` gate, closed-session guard, no scheduler path) | `tests/test_attendance.py` (5 cases) |
| Independent monitoring vs notifications | separate settings keys; monitoring runs in `Scheduler.run_sync`, notifications in `notifications.plan` | `tests/test_settings...`, settings UI |
| Unified calendar + dedupe + change detection | `events.py` (`uid`, `content_hash`, `event_changes`), `services.py` read models | `tests/test_events.py`, `tests/test_notifications.py::test_change_notification_created_once` |
| Day / week / month views, filters, completion, personal tasks | `web/app.js` (`renderCalendar`, `renderTasks`) | manual browser QA + screenshots; API tests |
| Telegram reminder offsets 7d/3d/24h, dedupe, retries, restart recovery | `notifications.py` (`plan`, `dispatch`, `resume`, `MAX_ATTEMPTS`) | `tests/test_notifications.py` (8 cases) |
| Quiet hours, digest, per-category and per-course settings | `settings.py` + `timeutil.in_quiet_hours` + `_dispatch_digest` | `tests/test_notifications.py::test_quiet_hours_push_notification_to_the_morning`, `test_digest_groups_messages` |
| Announcements / materials alerts only on change | `announcements`/`materials` tables with unique `uid` + `INSERT … ON CONFLICT` | `tests/test_scraper.py` |
| Telegram commands and buttons | `telegram_bot.py` (`BotRouter`, `TelegramPoller`) | `tests/test_telegram.py` (8 cases) |
| One bot, no duplicate connection | reuses `TELEGRAM_BOT_TOKEN`; 409 conflict is logged; `TELEGRAM_SEND_ONLY` for a shared token | `test_health` reports polling state |
| Secure credentials | `secrets.py` Fernet, key in `data/.secret.key`; nothing logged | `protection` field in `/api/health`, settings copy |
| Optional Google Calendar | `gcal.py` OAuth + create/patch/delete with `google_sync` mapping | not exercised against a live Google project |
| Scraper robustness | per-collector error isolation, rate limiting, retry/backoff, `AuthExpired`, `scrape_runs` audit | `tests/test_scraper.py` |
| Persistence and restart safety | SQLite WAL, `notifications.resume()` on start, `scrape_runs` | `test_failed_delivery_retries_then_gives_up` |

## Deliberate design choices

- **No second bot framework.** `python-telegram-bot` was dropped in favour of ~150 lines
  of Bot API calls. Same behaviour, one less dependency, and the poller can live inside
  the scheduler process under our own control.
- **No frontend build step.** The dashboard is plain ES2020 + CSS custom properties; it
  renders from `/api/*` and has no bundled state of its own.
- **Notifications store text, not templates.** Each queued row keeps the message that
  will be sent, so a later scrape cannot silently rewrite history in the delivery log.
- **`event_changes` is append-only.** The dashboard shows the last few, the notification
  layer marks rows `notified=1`; nothing is overwritten.

## Known gaps (honest list)

1. **No live Spectrum run.** No UM account was available while building this, so the
   REST paths were validated against documented Moodle payloads (see
   `tests/test_scraper.py`) and the Attendance parser against a synthetic page. Expect
   small field differences on the real site; `scrape_runs` will name them.
2. **Attendance cookie mode is best-effort HTML.** Session rows that cannot be parsed
   are stored as `status: unknown` rather than guessed.
3. **Google Calendar** code path has no integration test; it needs a real OAuth client.
4. **Single student, single machine.** There is no multi-tenant auth layer; the server
   binds to localhost and documents that.
