# SEUSS production container (server / NAS).
# Production installs on VenusOS stay with scripts/seuss_install.sh --
# this image runs SEUSS against a live Victron over MQTT (locally or
# via VRM) without touching a device filesystem.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

EXPOSE 5000

ENTRYPOINT ["python", "seuss.py"]
