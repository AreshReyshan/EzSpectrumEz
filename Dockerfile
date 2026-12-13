# EzSpectrumEz — production image.
# One process, many threads: the scheduler and Telegram poller run in-process.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EZSPECTRUM_DATA_DIR=/data \
    EZSPECTRUM_PORT=8000 \
    EZSPECTRUM_HOST=0.0.0.0

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
RUN mkdir -p /data

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3)"

CMD ["waitress-serve", "--listen=0.0.0.0:8000", "--threads=8", "wsgi:app"]
