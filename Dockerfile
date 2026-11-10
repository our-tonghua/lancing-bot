# Optional: BidPilot in Docker, for leaving it running on an always-on machine.
# The normal (and cheapest) way is to run it on your own computer: python -m bot ui
# See README, "Running in Docker (optional)".
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    BIDPILOT_DOCKER=1 \
    BIDPILOT_DATA=/data \
    BIDPILOT_HOST=0.0.0.0 \
    BIDPILOT_HEADLESS=1 \
    XDG_CONFIG_HOME=/device

WORKDIR /app
COPY requirements.txt .
RUN apt-get update \
 && apt-get install -y --no-install-recommends tzdata \
 && pip install --no-cache-dir -r requirements.txt \
 && python -m playwright install --with-deps chromium \
 && chmod -R a+rX /ms-playwright \
 && rm -rf /var/lib/apt/lists/* /root/.cache

COPY bot ./bot
COPY config.example.yaml profile.md ./
COPY docker/entrypoint.sh /usr/local/bin/entrypoint.sh
RUN chmod 0755 /usr/local/bin/entrypoint.sh \
 && useradd --create-home --uid 1000 --user-group bidpilot \
 && mkdir -p /data /device \
 && chown bidpilot:bidpilot /data /device

EXPOSE 8787
VOLUME ["/data", "/device"]
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["python", "-m", "bot", "ui", "--config", "/data/config.yaml", "--no-browser"]

