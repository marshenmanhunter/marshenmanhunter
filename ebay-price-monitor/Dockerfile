# pricewatch as a container for a NAS (ZimaOS, Unraid, Synology) or any Docker host.
# Everything you edit or keep lives in /data: config.yaml, pricewatch.db, pricewatch.log.
# The web page listens on port 8399.
FROM python:3.12-slim

LABEL org.opencontainers.image.title="pricewatch" \
      org.opencontainers.image.description="Scans eBay for chosen items and alerts on underpriced listings" \
      org.opencontainers.image.source="https://github.com/marshenmanhunter/marshenmanhunter"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PRICEWATCH_DATA=/data \
    PRICEWATCH_EVERY=60 \
    PRICEWATCH_WEB_HOST=0.0.0.0 \
    PRICEWATCH_WEB_PORT=8399

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY config.example.yaml .
COPY pricewatch ./pricewatch

VOLUME /data
EXPOSE 8399
HEALTHCHECK --interval=60s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/' % os.environ.get('PRICEWATCH_WEB_PORT','8399'), timeout=4)" || exit 1
# Set by the GitHub build; the web page compares it with the newest image to offer updates.
ARG PRICEWATCH_REVISION=""
ENV PRICEWATCH_REVISION=$PRICEWATCH_REVISION
CMD ["python", "-m", "pricewatch", "serve"]
