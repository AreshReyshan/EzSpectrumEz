# Original prototype (kept for reference)

These two files are the starting point this project grew from, copied unchanged:

- `spectrum_telegram_bot.py` — a local Telegram bot that accepted a JSON event list over
  `http://127.0.0.1:8765/events` and reminded the student 15 minutes before a class.
- `index.html` — a single-page dashboard that parsed an imported `.ics` calendar in the
  browser and could POST those events to the bot.

They are **superseded by the application in `ezspectrum/`** and are not started by
`python run.py serve`. They are kept so the original behaviour stays auditable.

What carried over:

| Prototype behaviour | Where it lives now |
|---|---|
| `.ics` parsing and event classification | `ezspectrum/ics.py` (+ `tests/test_ics.py`) |
| Local HTTP event ingest | `POST /events` and `POST /api/compat/events` in `ezspectrum/api.py` |
| Telegram reminders with inline buttons | `ezspectrum/notifications.py`, `ezspectrum/telegram_bot.py` |
| "Attendance is manual" guardrail | `ezspectrum/spectrum/attendance.py` (explicit confirmation required) |

The old script uses the same `TELEGRAM_BOT_TOKEN`; do not run it alongside the app —
two pollers on one bot token cause a 409 conflict, which the app logs explicitly.
