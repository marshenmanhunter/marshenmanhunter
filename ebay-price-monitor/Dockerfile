# pricewatch as a container for a NAS (ZimaOS, Unraid, Synology) or any Docker host.
# Everything you edit or keep lives in /data: config.yaml, pricewatch.db, pricewatch.log.
FROM python:3.12-slim

LABEL org.opencontainers.image.title="pricewatch" \
      org.opencontainers.image.description="Scans eBay for chosen items and alerts on underpriced listings" \
      org.opencontainers.image.source="https://github.com/marshenmanhunter/marshenmanhunter"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PRICEWATCH_DATA=/data \
    PRICEWATCH_EVERY=60

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt
COPY config.example.yaml .
COPY pricewatch ./pricewatch

VOLUME /data
CMD ["python", "-m", "pricewatch", "serve"]
