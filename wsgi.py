"""WSGI entry point for production servers.

    waitress-serve --listen=0.0.0.0:8000 --threads=8 wsgi:app

Run **one** process: the scheduler and the Telegram poller live in-process, so
scaling to multiple workers would duplicate both. Threads are fine.
"""

from __future__ import annotations

from ezspectrum.api import create_app

app = create_app()


if __name__ == "__main__":  # convenience: python wsgi.py
    from waitress import serve

    cfg = app.config["EZ_CFG"]
    print(f"serving on http://0.0.0.0:{cfg.port} (data: {cfg.db_path})")
    serve(app, host="0.0.0.0", port=cfg.port, threads=8)
