# Deployment

## Short answer

**Not Vercel.** Vercel runs serverless functions: no long-lived process, no
persistent filesystem, no background threads. EzSpectrumEz needs all three — a
scheduler thread that polls Spectrum, a Telegram long-poll thread, and a SQLite
file that must survive restarts (`data/ezspectrum.db`). Deployed to Vercel it
would cold-start per request, lose the database on every deploy, and never run a
single sync.

## The bigger constraint: this build is single-student

Every deployment holds **one** Spectrum credential and one academic record. Two
people on one instance would share one person's courses and could read each
other's attendance.

So "my friends want to try it" has three honest shapes:

| Shape | What it costs | What they get |
|---|---|---|
| Each friend runs it on their own laptop | 5 minutes, free | Full app, their own token, their own data |
| One small VPS container per friend (or per group of roommates) | ~RM 20/month each | Same app, always on, reachable by phone |
| One shared instance with accounts | a real feature change (auth, per-user rows, per-user scheduler state, encrypted per-user tokens) | A product, not a deploy |

If they only want to *look* at it, the cheapest option is a demo instance seeded
with `tools/seed_demo.py` and no real token — but the dashboard has no login, so
put the password gate on regardless.

## Option 1 — quickest shared demo (no server, no cost)

Expose your running instance through a Cloudflare quick tunnel:

```bash
# terminal 1
python run.py serve                # localhost:8000

# terminal 2 (install cloudflared first)
cloudflared tunnel --url http://127.0.0.1:8000
```

Set `EZSPECTRUM_PASSWORD` in `.env` **before** doing this — the tunnel is public.
Cloudflare prints an `https://…trycloudflare.com` URL; share it with the password
and stop the tunnel when you are done. Your machine must stay on.

## Option 2 — one container on a VPS (recommended)

Any 1 GB VPS with Docker (Hetzner, DigitalOcean, Vultr, Linode). Nothing else is
needed: the image is ~200 MB and idle CPU is near zero.

```bash
# on the server
git clone <your repo> ezspectrumez && cd ezspectrumez
cp .env.example .env
nano .env      # TELEGRAM_BOT_TOKEN, EZSPECTRUM_PASSWORD, SPECTRUM_TOKEN
mkdir -p data
docker compose up -d --build
docker compose logs -f
```

Then put HTTPS in front. Caddy is two lines:

```caddyfile
# /etc/caddy/Caddyfile
ez.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

`sudo systemctl reload caddy` and you have automatic certificates. Point an A
record at the VPS first.

What matters in this setup:

- `./data` is a bind mount — the SQLite database, the Fernet key and credentials
  survive `docker compose up --build`.
- **One container only.** The scheduler and Telegram poller are in-process; a
  second replica would poll Telegram with the same token and get a 409.
- `EZSPECTRUM_PASSWORD` is required. Basic auth over plain HTTP is readable on
  the wire, so keep it behind Caddy (or Cloudflare).
- Health endpoint for uptime checks: `GET /healthz` (no auth).

### Manual, without Docker

```bash
git clone <your repo> && cd ezspectrumez
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export EZSPECTRUM_DATA_DIR=/var/lib/ezspectrumez \
       EZSPECTRUM_PASSWORD='something-long' \
       TELEGRAM_BOT_TOKEN='…'
waitress-serve --listen=0.0.0.0:8000 --threads=8 wsgi:app
```

Wrap it in a systemd unit so it restarts after a reboot.

## Option 3 — platform-as-a-service

Render, Railway, Fly.io and Koyeb can all run the Dockerfile. The deciding
feature is **a persistent disk**:

| Platform | Note |
|---|---|
| Fly.io | `fly volumes create` + `[mounts]` in `fly.toml`; cheapest fit for this app |
| Railway | Add a volume mounted at `/data`; set `EZSPECTRUM_DATA_DIR=/data` |
| Render | Works, but persistent disks are a paid add-on; free instances sleep and lose the DB |
| Koyeb | Fine, same volume requirement |

On any of them: one instance, no autoscaling, no multiple replicas. Set the same
env vars as `.env.example`, mount the volume at `/data`, and point the health
check at `/healthz`.

Example `fly.toml`:

```toml
app = "ezspectrumez"
primary_region = "sin"

[build]
  dockerfile = "Dockerfile"

[env]
  EZSPECTRUM_DATA_DIR = "/data"

[[mounts]]
  source = "ezspectrumez_data"
  destination = "/data"

[http_service]
  internal_port = 8000
  force_https = true
  min_machines_running = 1
  auto_stop_machines = false
```

## Before you share the URL

1. `EZSPECTRUM_PASSWORD` set, long, unique — the app is otherwise fully open.
2. HTTPS in front (Caddy, Fly, Cloudflare). Basic auth is not encryption.
3. `.env` and `data/` never committed; `docker compose config` shows no secrets in
   the image.
4. Do not hand out your Spectrum token. Each friend needs their own — a shared
   instance serves one student's data.
5. If you ever paste a token in chat or a screenshot, revoke it in Spectrum and
   re-add it in Settings.
