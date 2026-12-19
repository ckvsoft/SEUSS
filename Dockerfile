# SEUSS test/observation container.
# Production installs on VenusOS stay with scripts/seuss_install.sh --
# this image exists so SEUSS logic can run (in observation mode)
# against a live Victron without touching a device filesystem.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

EXPOSE 5000

# docker/observation_entrypoint.py refuses to start a *controlling*
# SEUSS when SEUSS_OBSERVATION_ONLY=1 but the mounted config has an
# enabled ESS unit without only_observation. Without that env var it
# simply execs seuss.py.
ENTRYPOINT ["python", "docker/observation_entrypoint.py"]
