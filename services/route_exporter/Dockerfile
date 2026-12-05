# syntax=docker/dockerfile:1
# Build context: ./services (so the shared routing_common package is available)

# ---- build stage: resolve wheels into an isolated virtualenv ---------------
FROM python:3.12.8-slim-bookworm AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
COPY route_exporter/requirements.txt /tmp/requirements.txt
RUN pip install -r /tmp/requirements.txt
COPY common /tmp/common
RUN pip install /tmp/common

# ---- runtime stage: no build tooling, non-root --------------------------
FROM python:3.12.8-slim-bookworm
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SERVICE_NAME=route-exporter
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --no-create-home --shell /usr/sbin/nologin app
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
COPY route_exporter/*.py /app/
USER 10001:10001
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
  CMD python -m routing_common.runtime ${HEALTH_MAX_AGE:-600}
CMD ["python", "exporter.py"]
