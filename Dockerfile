FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DATA_DIR=/data \
    HOST=127.0.0.1 \
    PORT=8330

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app ./app
COPY static ./static

# Runs as uid 1000 (the usual first user on a Pi), so ./data stays owned by you.
RUN useradd --uid 1000 --no-create-home --shell /usr/sbin/nologin naspifly \
    && mkdir -p /data && chown 1000:1000 /data
USER 1000:1000

HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os, urllib.request; urllib.request.urlopen('http://%s:%s/api/health' % (os.environ.get('HOST', '127.0.0.1'), os.environ.get('PORT', '8330')), timeout=4)" || exit 1

# --log-level warning keeps uvicorn's access log off: no record of what you looked at.
CMD ["sh", "-c", "exec uvicorn app.main:app --host \"$HOST\" --port \"$PORT\" --no-server-header --log-level warning"]
