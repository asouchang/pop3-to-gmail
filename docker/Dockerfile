FROM docker.io/library/python:3.15-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    POP3_TO_GMAIL_CONFIG=/config.toml \
    POP3_TO_GMAIL_STATE_DIR=/data

RUN useradd --create-home --uid 1000 --shell /usr/sbin/nologin appuser \
    && mkdir -p /data \
    && chown 1000:1000 /data \
    && chmod 0700 /data

COPY pyproject.toml LICENSE README.md ./
COPY src ./src

RUN pip install --no-cache-dir --break-system-packages .

VOLUME ["/data"]
USER appuser

ENTRYPOINT ["pop3-to-gmail"]
CMD ["daemon"]
